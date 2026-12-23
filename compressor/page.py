# -*- coding: utf-8 -*-
"""压片页面 CompressorPage。

由原独立程序 ffmpeg_compressor.py 的主窗口搬迁而来，改造点：

* 基类 QMainWindow -> QWidget：可作为一页嵌入宿主窗口的堆叠控件，
  不再自己 setWindowTitle / resize / setCentralWidget；
* 关闭钩子 closeEvent -> shutdown()，由宿主在退出前调用（保存上次配置）；
* 配置文件路径改为 paths 模块的可注入路径。

其余逻辑（三层参数页、编码器动态显隐、批量队列、进度与统计）保持原样。
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import traceback
from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QTimer, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QFileDialog, QGridLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea,
                               QSlider, QSpinBox, QTabWidget, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from .builder import CommandBuilder
from . import runlog
from .config import EncodeConfig
from .dialects import (ALL_DIALECTS, CONTAINERS, FAMILIES, FAMILY_COPY,
                       FAMILY_H264, FPS_VALUES, LEVEL_VALUES,
                       RESOLUTION_MODES, VIDEO_EXTS, Dialect)
from .media import MediaInfo
from .naming import DEFAULT_NAMING_TEMPLATE, render_output_stem
from .paths import last_config_path, preset_path
from .presets import load_presets, save_presets
from .queue import QueueItem
from .registry import CodecRegistry
from .util import fmt_bitrate, fmt_clock, fmt_size, parse_bitrate
from .quality_panel import QualityPanel
from .worker import ProbeThread, TranscodeWorker
from ui_kit import install_wheel_scroll_filter

class CompressorPage(QWidget):
    def __init__(self):
        super().__init__()
        install_wheel_scroll_filter()
        self.setAcceptDrops(True)

        self.registry = CodecRegistry()
        self.registry.discover()
        self.presets = load_presets()
        self.media: MediaInfo | None = None
        self.worker = TranscodeWorker()
        self.worker.progress.connect(self.on_progress)
        self.worker.log.connect(self.log)
        self.worker.finished_ok.connect(self.on_finished_ok)
        self.worker.failed.connect(self.on_failed)
        self.worker.cancelled.connect(self.on_cancelled)
        self.elapsed = QElapsedTimer()
        self.probe_thread: ProbeThread | None = None
        self.output_manually_set = False
        # 批量队列状态
        self.queue_items: list[QueueItem] = []
        self.batch_active = False
        self.batch_stop = False
        self.batch_cfg: EncodeConfig | None = None
        self.current_item: QueueItem | None = None
        self.batch_probe: ProbeThread | None = None
        self.batch_timer = QElapsedTimer()
        self._refreshing_table = False
        self._building = True
        # 运行态与看门狗：长视频收尾信号万一丢失时兜底结束界面
        self._running = False
        self._watch_task = False
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(1000)
        self._watchdog.timeout.connect(self._on_watchdog)
        # 画质分析面板：独立任务，不参与转码流程
        self.quality_panel: QualityPanel | None = None
        self._last_done_pair: tuple[str, str] | None = None

        self._build_ui()
        self._wire_change_signals()
        self._reload_families()
        self._populate_audio_and_presets()
        self._refresh_codec_combo()
        self._building = False
        self._load_last_config()
        self._sync_controls()
        self.refresh_command()

    # -------------------------------------------------- UI
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        layout.addWidget(self._build_file_box())
        layout.addWidget(self._build_queue_box())
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_basic_tab(), "基础")
        self.tabs.addTab(self._build_advanced_tab(), "高级")
        self.tabs.addTab(self._build_raw_tab(), "原始参数")
        layout.addWidget(self.tabs)
        layout.addWidget(self._build_preset_box())
        layout.addWidget(self._build_command_box())
        layout.addWidget(self._build_status_box())
        layout.addWidget(self._build_quality_box())
        layout.addWidget(self._build_log_box(), 1)

    def _build_file_box(self) -> QGroupBox:
        box = QGroupBox("1. 文件（可直接把视频拖进窗口）")
        g = QGridLayout(box)
        g.addWidget(QLabel("输入视频："), 0, 0)
        self.ed_input = QLineEdit()
        self.ed_input.setPlaceholderText("点击右侧浏览，或把视频文件拖到本窗口")
        g.addWidget(self.ed_input, 0, 1)
        b1 = QPushButton("浏览…")
        b1.clicked.connect(self.pick_input)
        g.addWidget(b1, 0, 2)
        g.addWidget(QLabel("输出文件："), 1, 0)
        self.ed_output = QLineEdit()
        g.addWidget(self.ed_output, 1, 1)
        b2 = QPushButton("另存为…")
        b2.clicked.connect(self.pick_output)
        g.addWidget(b2, 1, 2)
        self.lbl_media = QLabel("尚未选择输入文件")
        self.lbl_media.setObjectName("mediaInfo")
        self.lbl_media.setTextInteractionFlags(Qt.TextSelectableByMouse)
        g.addWidget(self.lbl_media, 2, 0, 1, 3)
        g.setColumnStretch(1, 1)
        return box

    def _build_queue_box(self) -> QGroupBox:
        box = QGroupBox("2. 批量队列（添加多个视频，用同一套参数依次压制）")
        v = QVBoxLayout(box)

        self.tbl_queue = QTableWidget(0, 4)
        self.tbl_queue.setHorizontalHeaderLabels(
            ["#", "输入文件", "输出文件", "状态 / 备注"])
        self.tbl_queue.verticalHeader().setVisible(False)
        self.tbl_queue.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_queue.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tbl_queue.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.tbl_queue.cellChanged.connect(self._on_queue_cell_changed)
        hdr = self.tbl_queue.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.tbl_queue.setMinimumHeight(148)
        v.addWidget(self.tbl_queue)

        row1 = QHBoxLayout()
        self.btn_q_add = QPushButton("添加文件…")
        self.btn_q_add.clicked.connect(self.queue_add_files)
        row1.addWidget(self.btn_q_add)
        self.btn_q_addfolder = QPushButton("添加文件夹…")
        self.btn_q_addfolder.clicked.connect(self.queue_add_folder)
        row1.addWidget(self.btn_q_addfolder)
        self.btn_q_remove = QPushButton("移除选中")
        self.btn_q_remove.clicked.connect(self.queue_remove_selected)
        row1.addWidget(self.btn_q_remove)
        self.btn_q_clear = QPushButton("清空队列")
        self.btn_q_clear.clicked.connect(self.queue_clear)
        row1.addWidget(self.btn_q_clear)
        self.btn_q_custom = QPushButton("自定义输出…")
        self.btn_q_custom.setToolTip("为选中的一项指定完整输出路径（先选中一行）")
        self.btn_q_custom.clicked.connect(self.queue_custom_output)
        row1.addWidget(self.btn_q_custom)
        row1.addStretch(1)
        self.btn_batch = QPushButton("批量开始")
        self.btn_batch.setFixedWidth(110)
        self.btn_batch.clicked.connect(self.start_or_stop_batch)
        row1.addWidget(self.btn_batch)
        v.addLayout(row1)

        row2 = QHBoxLayout()
        self.chk_same_dir = QCheckBox("统一输出到文件夹：")
        self.chk_same_dir.toggled.connect(self._on_same_dir_toggled)
        row2.addWidget(self.chk_same_dir)
        self.ed_batch_dir = QLineEdit()
        self.ed_batch_dir.setPlaceholderText("不勾选则输出到各自源文件同目录")
        self.ed_batch_dir.setEnabled(False)
        row2.addWidget(self.ed_batch_dir, 1)
        self.btn_q_dir = QPushButton("浏览…")
        self.btn_q_dir.setEnabled(False)
        self.btn_q_dir.clicked.connect(self.queue_pick_dir)
        row2.addWidget(self.btn_q_dir)
        v.addLayout(row2)

        naming = QHBoxLayout()
        naming.addWidget(QLabel("输出命名模板："))
        self.ed_naming = QLineEdit(DEFAULT_NAMING_TEMPLATE)
        self.ed_naming.setToolTip(
            "{name} 代表源文件名（不含扩展名），输出会自动加容器扩展名。\n"
            "可用占位符：\n"
            "  {spec}    自动规格标签，如 libx264_crf23 或 hevc_nvenc_cq28_1080p\n"
            "  {codec}   视频编码器名（libx264 / hevc_nvenc / copy …）\n"
            "  {rc}      码控：crf23 / cq28 / qp23 / 4000k\n"
            "  {quality} 质量数值（仅质量模式）   {bitrate} 视频码率（仅码率模式）\n"
            "  {preset} {tune} {profile} {level} {pix_fmt}\n"
            "  {res}     分辨率为非保持原始时（720p / 1280x720）\n"
            "  {fps}     帧率为非保持原始时（30fps）\n"
            "  {audio}   音频非默认时（noaudio / acopy / aac160k / opus128k）\n"
            "例如 {name}_{spec}、{name}_{codec}_{rc}_{preset}；"
            "也可在表格里双击输出列单独改名。")
        self.ed_naming.textChanged.connect(self._on_naming_changed)
        naming.addWidget(self.ed_naming, 1)
        tip = QLabel("（{name}=源文件名；{spec}=规格标签；双击输出列可单独改名）")
        tip.setObjectName("faint")
        naming.addWidget(tip)
        v.addLayout(naming)

        row3 = QHBoxLayout()
        self.batch_progress = QProgressBar()
        self.batch_progress.setFixedHeight(14)
        row3.addWidget(self.batch_progress, 1)
        self.lbl_batch_info = QLabel("队列空")
        self.lbl_batch_info.setFixedWidth(210)
        row3.addWidget(self.lbl_batch_info)
        v.addLayout(row3)
        return box

    def _build_basic_tab(self) -> QWidget:
        w = QWidget()
        form = QGridLayout(w)
        form.setContentsMargins(12, 12, 12, 12)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setColumnStretch(1, 1)
        row = 0

        def label(text):
            lb = QLabel(text)
            lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return lb

        self.cmb_family = QComboBox()
        self.cmb_family.currentTextChanged.connect(self.on_family_change)
        form.addWidget(label("编码格式："), row, 0)
        form.addWidget(self.cmb_family, row, 1); row += 1

        self.cmb_codec = QComboBox()
        self.cmb_codec.currentIndexChanged.connect(self.on_codec_change)
        form.addWidget(label("视频编码器："), row, 0)
        form.addWidget(self.cmb_codec, row, 1); row += 1

        self.lbl_codec_note = QLabel("")
        self.lbl_codec_note.setObjectName("muted")
        form.addWidget(self.lbl_codec_note, row, 1); row += 1

        self.cmb_rate = QComboBox()
        self.cmb_rate.addItems(["固定质量（推荐）", "目标码率"])
        self.cmb_rate.currentIndexChanged.connect(self._sync_controls)
        form.addWidget(label("速率控制："), row, 0)
        form.addWidget(self.cmb_rate, row, 1); row += 1

        quality_row = QWidget()
        hl = QHBoxLayout(quality_row)
        hl.setContentsMargins(0, 0, 0, 0)
        self.lbl_quality = QLabel("CRF")
        self.lbl_quality.setFixedWidth(34)
        self.sld_quality = QSlider(Qt.Horizontal)
        self.sld_quality.setRange(0, 51)
        self.spn_quality = QSpinBox()
        self.spn_quality.setRange(0, 51)
        self.spn_quality.setValue(23)
        self.sld_quality.valueChanged.connect(self.spn_quality.setValue)
        self.spn_quality.valueChanged.connect(self.sld_quality.setValue)
        hl.addWidget(self.lbl_quality)
        hl.addWidget(self.sld_quality, 1)
        hl.addWidget(self.spn_quality)
        form.addWidget(label("质量值："), row, 0)
        form.addWidget(quality_row, row, 1)
        self.quality_row = quality_row
        row += 1

        bit_row = QWidget()
        hl2 = QHBoxLayout(bit_row)
        hl2.setContentsMargins(0, 0, 0, 0)
        self.ed_vbitrate = QLineEdit("4000k")
        self.ed_vbitrate.setFixedWidth(140)
        hl2.addWidget(self.ed_vbitrate)
        hint = QLabel("如 4000k / 4M")
        hint.setObjectName("muted")
        hl2.addWidget(hint)
        hl2.addStretch(1)
        form.addWidget(label("视频码率："), row, 0)
        form.addWidget(bit_row, row, 1)
        self.bitrate_row = bit_row
        row += 1

        self.cmb_preset = QComboBox()
        self.cmb_preset.setEditable(True)
        form.addWidget(label("Preset："), row, 0)
        form.addWidget(self.cmb_preset, row, 1); row += 1

        res_row = QWidget()
        hl3 = QHBoxLayout(res_row)
        hl3.setContentsMargins(0, 0, 0, 0)
        self.cmb_res = QComboBox()
        self.cmb_res.addItems(list(RESOLUTION_MODES.values()))
        self.cmb_res.currentIndexChanged.connect(self._sync_controls)
        hl3.addWidget(self.cmb_res, 1)
        hl3.addWidget(QLabel("宽"))
        self.ed_w = QLineEdit()
        self.ed_w.setFixedWidth(70)
        hl3.addWidget(self.ed_w)
        hl3.addWidget(QLabel("高"))
        self.ed_h = QLineEdit()
        self.ed_h.setFixedWidth(70)
        hl3.addWidget(self.ed_h)
        self.lbl_scale_hint = QLabel("留一项自动保持比例")
        self.lbl_scale_hint.setObjectName("muted")
        hl3.addWidget(self.lbl_scale_hint)
        form.addWidget(label("分辨率："), row, 0)
        form.addWidget(res_row, row, 1); row += 1

        fps_row = QWidget()
        hl4 = QHBoxLayout(fps_row)
        hl4.setContentsMargins(0, 0, 0, 0)
        self.cmb_fps = QComboBox()
        self.cmb_fps.addItems(list(FPS_VALUES.values()))
        self.cmb_fps.currentIndexChanged.connect(self._sync_controls)
        hl4.addWidget(self.cmb_fps, 1)
        self.ed_fps = QLineEdit("30")
        self.ed_fps.setFixedWidth(70)
        hl4.addWidget(self.ed_fps)
        hl4.addStretch(1)
        form.addWidget(label("帧率："), row, 0)
        form.addWidget(fps_row, row, 1); row += 1

        audio_row = QWidget()
        hl5 = QHBoxLayout(audio_row)
        hl5.setContentsMargins(0, 0, 0, 0)
        self.cmb_atracks = QComboBox()
        self.cmb_atracks.addItem("全部音轨", "all")
        self.cmb_atracks.addItem("仅第一轨", "first")
        self.cmb_atracks.setFixedWidth(108)
        hl5.addWidget(self.cmb_atracks)
        self.cmb_acodec = QComboBox()
        hl5.addWidget(self.cmb_acodec, 1)
        hl5.addWidget(QLabel("码率"))
        self.ed_abitrate = QLineEdit("128k")
        self.ed_abitrate.setFixedWidth(80)
        hl5.addWidget(self.ed_abitrate)
        form.addWidget(label("音频："), row, 0)
        form.addWidget(audio_row, row, 1); row += 1

        self.cmb_container = QComboBox()
        self.cmb_container.addItem("自动（按编码器推荐）", "auto")
        for c in CONTAINERS:
            if c != "auto":
                self.cmb_container.addItem(c, c)
        self.cmb_container.currentIndexChanged.connect(
            self._on_container_change)
        form.addWidget(label("输出格式："), row, 0)
        form.addWidget(self.cmb_container, row, 1); row += 1
        return w

    def _build_advanced_tab(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(12, 12, 12, 12)
        g.setHorizontalSpacing(16)
        g.setVerticalSpacing(10)

        def combo_row(label_text, options=(), editable=True):
            cmb = QComboBox()
            cmb.setEditable(editable)
            cmb.addItem("（自动）", "")
            for o in options:
                cmb.addItem(o, o)
            holder = QWidget()
            h = QHBoxLayout(holder)
            h.setContentsMargins(0, 0, 0, 0)
            lb = QLabel(label_text)
            lb.setFixedWidth(120)
            h.addWidget(lb)
            h.addWidget(cmb, 1)
            return holder, cmb

        def spin_row(label_text, lo, hi, default, special_text="自动"):
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setValue(default)
            sp.setSpecialValueText(special_text)
            holder = QWidget()
            h = QHBoxLayout(holder)
            h.setContentsMargins(0, 0, 0, 0)
            lb = QLabel(label_text)
            lb.setFixedWidth(120)
            h.addWidget(lb)
            h.addWidget(sp, 1)
            return holder, sp

        self.adv_profile, self.cmb_profile = combo_row("Profile")
        self.adv_level, self.cmb_level = combo_row("Level", LEVEL_VALUES)
        self.adv_pixfmt, self.cmb_pixfmt = combo_row("Pixel Format")
        self.adv_tune, self.cmb_tune = combo_row("Tune")
        self.adv_bf, self.spn_bf = spin_row("B-frames", -1, 16, -1)
        self.adv_gop, self.spn_gop = spin_row("GOP 长度", -1, 1000, -1)
        self.adv_refs, self.spn_refs = spin_row("Reference Frames", -1, 16, -1)
        self.adv_look, self.spn_look = spin_row("Lookahead", -1, 250, -1)
        self.adv_aq, self.cmb_aq = combo_row("AQ 自适应量化", editable=False)
        self.adv_threads, self.spn_threads = spin_row("线程数", 0, 128, 0)

        for wd, r, c in ((self.adv_profile, 0, 0), (self.adv_level, 0, 1),
                         (self.adv_pixfmt, 1, 0), (self.adv_tune, 1, 1),
                         (self.adv_bf, 2, 0), (self.adv_gop, 2, 1),
                         (self.adv_refs, 3, 0), (self.adv_look, 3, 1),
                         (self.adv_aq, 4, 0), (self.adv_threads, 4, 1)):
            g.addWidget(wd, r, c)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        tip = QLabel("各字段随所选编码器自动显隐；需要更底层的控制请用"
                     "“原始参数”页。")
        tip.setObjectName("faint")
        tip.setWordWrap(True)
        g.addWidget(tip, 6, 0, 1, 2)
        g.setRowStretch(7, 1)
        return w

    def _build_raw_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 12, 12, 12)
        lab = QLabel("额外 FFmpeg 参数（原样拼接到输出文件之前，"
                     "参数之间用空格分隔）：")
        v.addWidget(lab)
        self.ed_extra = QPlainTextEdit()
        self.ed_extra.setPlaceholderText(
            "例如：-movflags +faststart -tag:v hvc1\n"
            "      -ss 00:01:00 -t 30      （截取片段）")
        self.ed_extra.setFixedHeight(90)
        v.addWidget(self.ed_extra)
        v.addStretch(1)
        return w

    def _build_preset_box(self) -> QGroupBox:
        box = QGroupBox("3. 预设")
        h = QHBoxLayout(box)
        self.cmb_preset_list = QComboBox()
        h.addWidget(self.cmb_preset_list, 1)
        b_apply = QPushButton("调用预设")
        b_apply.clicked.connect(self.apply_selected_preset)
        h.addWidget(b_apply)
        b_save = QPushButton("保存当前为预设")
        b_save.clicked.connect(self.save_preset_dialog)
        h.addWidget(b_save)
        b_del = QPushButton("删除预设")
        b_del.clicked.connect(self.delete_preset)
        h.addWidget(b_del)
        return box

    def _build_command_box(self) -> QGroupBox:
        box = QGroupBox("命令预览")
        v = QVBoxLayout(box)
        self.txt_cmd = QPlainTextEdit()
        self.txt_cmd.setReadOnly(True)
        self.txt_cmd.setFixedHeight(56)
        self.txt_cmd.setObjectName("cmdPreview")
        v.addWidget(self.txt_cmd)
        return box

    def _build_status_box(self) -> QGroupBox:
        box = QGroupBox("任务状态")
        v = QVBoxLayout(box)
        row1 = QHBoxLayout()
        self.btn_run = QPushButton("开始压片")
        self.btn_run.setFixedWidth(120)
        self.btn_run.clicked.connect(self.start_or_cancel)
        row1.addWidget(self.btn_run)
        self.progress = QProgressBar()
        row1.addWidget(self.progress, 1)
        self.lbl_state = QLabel("就绪")
        self.lbl_state.setFixedWidth(160)
        f = QFont()
        f.setBold(True)
        self.lbl_state.setFont(f)
        row1.addWidget(self.lbl_state)
        v.addLayout(row1)

        grid = QGridLayout()
        self.metric_widgets = {}
        items = (("progress", "进度", 0, 0), ("speed", "速度", 0, 1),
                 ("fps", "FPS", 0, 2), ("outsize", "输出大小", 0, 3),
                 ("elapsed_t", "已处理", 1, 0), ("remain", "预计剩余", 1, 1),
                 ("bitrate", "比特率", 1, 2),
                 ("in_size", "输入大小", 2, 0),
                 ("out_size", "输出大小（最终）", 2, 1),
                 ("ratio", "压缩率", 2, 2), ("cost", "耗时", 2, 3))
        for key, text, r, c in items:
            cell = QLabel(f"{text}：—")
            cell.setStyleSheet("padding:2px 6px;")
            grid.addWidget(cell, r, c)
            self.metric_widgets[key] = (text, cell)
        v.addLayout(grid)
        return box

    def _build_log_box(self) -> QGroupBox:
        box = QGroupBox("日志")
        v = QVBoxLayout(box)
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setObjectName("compressLog")
        self.txt_log.setMaximumBlockCount(2000)
        v.addWidget(self.txt_log)
        return box

    def _build_quality_box(self) -> QWidget:
        """画质分析面板（独立任务：可单独启动/取消/重跑，失败不影响压缩）。"""
        self.quality_panel = QualityPanel()
        return self.quality_panel

    def _sync_quality_paths(self, ref: str | None = None,
                            dist: str | None = None):
        """把当前输入/输出（或指定的一对）同步给画质分析面板。"""
        try:
            panel = self.quality_panel
            if panel is None:
                return
            panel.set_paths(
                ref if ref is not None else self.ed_input.text().strip(),
                dist if dist is not None else self.ed_output.text().strip())
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_sync_quality_paths", e)

    def _auto_quality_analyze(self, ref: str | None = None,
                             dist: str | None = None):
        """压缩完成后按面板勾选自动启动画质分析（独立任务，失败不影响压缩结果）。"""
        try:
            panel = self.quality_panel
            if panel is None:
                return
            panel.auto_analyze(
                ref if ref is not None else self.ed_input.text().strip(),
                dist if dist is not None else self.ed_output.text().strip())
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_auto_quality_analyze", e)

    def _wire_change_signals(self):
        """任何参数变化都刷新命令预览。"""
        def slot(*_):
            if not self._building:
                self._sync_controls()
                # 输出框自身的变动不再回写（避免干扰手动输入/递归）
                if self.sender() is not self.ed_output:
                    self._auto_output_ext()
                # 规格标签随参数变化，队列里未手动改名的输出名也实时刷新
                if self.queue_items and not self.batch_active:
                    self._recalc_queue_outputs()
                self.refresh_command()

        for sig_owner in (self.cmb_family, self.cmb_codec, self.cmb_rate,
                          self.cmb_preset, self.cmb_res, self.cmb_fps,
                          self.cmb_atracks, self.cmb_acodec,
                          self.cmb_container,
                          self.cmb_profile, self.cmb_level, self.cmb_pixfmt,
                          self.cmb_tune, self.cmb_aq):
            sig_owner.currentIndexChanged.connect(slot)
        # 输出框被用户手动编辑过 → 之后不再自动覆盖输出名
        self.ed_output.textEdited.connect(
            lambda *_: setattr(self, "output_manually_set", True))
        for le in (self.ed_vbitrate, self.ed_w, self.ed_h, self.ed_fps,
                   self.ed_abitrate, self.ed_input, self.ed_output):
            le.textChanged.connect(slot)
        self.spn_quality.valueChanged.connect(slot)
        for sp in (self.spn_gop, self.spn_bf, self.spn_refs,
                   self.spn_look, self.spn_threads):
            sp.valueChanged.connect(slot)
        self.ed_extra.textChanged.connect(slot)

    # -------------------------------------------------- 拖放
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not urls:
            return
        paths = [u.toLocalFile() for u in urls if u.toLocalFile()]
        if len(paths) == 1 and Path(paths[0]).is_file():
            self.load_input(paths[0])
        else:
            vids = [p for p in paths
                    if Path(p).is_file() and
                    Path(p).suffix.lower() in VIDEO_EXTS]
            if vids:
                n = self._add_to_queue(vids)
                self.log(f"拖入 {n} 个视频到批量队列")

    # -------------------------------------------------- 动态编码器
    def _reload_families(self):
        self._building = True
        self.cmb_family.blockSignals(True)
        self.cmb_family.clear()
        for fam in FAMILIES:
            if fam == FAMILY_COPY or self.registry.encoders_for_family(fam):
                self.cmb_family.addItem(fam)
        self.cmb_family.blockSignals(False)
        self._building = False

    def _populate_audio_and_presets(self):
        self.cmb_acodec.blockSignals(True)
        self.cmb_acodec.clear()
        self.cmb_acodec.addItems(self.registry.audio_encoders() +
                                 ["copy", "none"])
        self.cmb_acodec.setCurrentText("aac")
        self.cmb_acodec.blockSignals(False)
        self.cmb_preset_list.clear()
        self.cmb_preset_list.addItems(sorted(self.presets.keys()))

    def _refresh_codec_combo(self):
        fam = self.cmb_family.currentText() or FAMILY_H264
        self._building = True
        self.cmb_codec.blockSignals(True)
        self.cmb_codec.clear()
        for d in self.registry.encoders_for_family(fam):
            label = d.name + (f"（{d.note}）" if d.note else "")
            self.cmb_codec.addItem(label, d.name)
        self.cmb_codec.blockSignals(False)
        self._building = False
        self._populate_codec_options()

    def current_dialect(self) -> Dialect | None:
        name = self.cmb_codec.currentData()
        return ALL_DIALECTS.get(name) if name else None

    def _populate_codec_options(self):
        """按方言 + -h 探测结果填充/显隐参数控件。"""
        d = self.current_dialect()
        self._building = True
        is_copy = d is None or d.name == "copy"

        self.cmb_preset.blockSignals(True)
        self.cmb_preset.clear()
        self.cmb_preset.addItem("（自动/默认）", "")
        if d and d.presets:
            for label_text, val in d.presets:
                self.cmb_preset.addItem(label_text, val)
        self.cmb_preset.setCurrentIndex(0)
        self.cmb_preset.blockSignals(False)

        def refill(cmb, values):
            cmb.blockSignals(True)
            cmb.clear()
            cmb.addItem("（自动）", "")
            for v in values:
                cmb.addItem(v, v)
            cmb.setCurrentIndex(0)
            cmb.blockSignals(False)

        refill(self.cmb_tune, d.tunes if d else ())
        refill(self.cmb_profile, d.profiles if d else ())
        refill(self.cmb_level, LEVEL_VALUES if d and d.has_level else ())

        pix: list[str] = []
        if d and not is_copy:
            _, pix = self.registry.help_for(d.name)
            preferred = ["yuv420p", "yuv420p10le", "nv12", "p010le",
                         "yuv422p", "yuv444p"]
            pix = [p for p in preferred if p in pix] + \
                  [p for p in pix if p not in preferred]
        refill(self.cmb_pixfmt, pix)

        self.cmb_aq.blockSignals(True)
        self.cmb_aq.clear()
        self.cmb_aq.addItem("（自动）", "")
        if d and d.aq == "x264":
            for label_text, val in (("关闭", "0"), ("均匀 Variance", "1"),
                                    ("自动方差 Auto-variance", "2"),
                                    ("暗部优化", "3")):
                self.cmb_aq.addItem(label_text, val)
        elif d and d.aq == "x265params":
            for label_text, val in (("关闭", "0"), ("均匀 AQ", "1"),
                                    ("方差 AQ", "2")):
                self.cmb_aq.addItem(label_text, val)
        elif d and d.aq == "nvenc":
            self.cmb_aq.addItem("关闭", "off")
            self.cmb_aq.addItem("空间 AQ", "spatial")
            self.cmb_aq.addItem("空间 + 时间 AQ", "spatial-temporal")
        elif d and d.aq == "amf":
            self.cmb_aq.addItem("关闭", "off")
            self.cmb_aq.addItem("VBAQ", "vbaq")
        self.cmb_aq.blockSignals(False)

        if d and d.quality:
            q = d.quality
            self.lbl_quality.setText(q.label)
            self.sld_quality.setRange(q.lo, q.hi)
            self.spn_quality.setRange(q.lo, q.hi)
            if not (q.lo <= self.spn_quality.value() <= q.hi):
                self.spn_quality.setValue(q.default)

        self.lbl_codec_note.setText(d.note if d and d.note else "")
        self._building = False
        self._sync_controls()

    # -------------------------------------------------- 收尾看门狗 / 异常日志
    def _report_ui_error(self, where: str, exc: Exception):
        """记录界面槽内的异常：写文件日志 + 日志面板，绝不向外抛。"""
        try:
            runlog.log("ui-error",
                       f"{where}: {exc}\n{traceback.format_exc()}")
        except Exception:  # noqa: BLE001
            pass
        try:
            if hasattr(self, "txt_log"):
                self.txt_log.appendPlainText(
                    f"[界面异常] {where}：{exc}（已忽略，收尾继续）")
        except Exception:  # noqa: BLE001
            pass

    def _arm_watchdog(self):
        """真正启动一个 ffmpeg 进程前调用：从此刻开始盯住收尾。"""
        self._watch_task = True
        self._watchdog.start()

    def _disarm_watchdog(self):
        """收到任一收尾信号（或主动收尾）后停止看门狗。"""
        self._watch_task = False
        self._watchdog.stop()

    def _on_watchdog(self):
        """兜底：处于运行中但 worker 进程已退出/已收尾且未收到信号时主动收尾。"""
        if not self._watch_task or not self._running:
            return
        w = self.worker
        try:
            if not w.is_finished():
                if w.is_running():
                    return  # 正常编码中
                runlog.log(
                    "watchdog",
                    f"进程已 NotRunning 但未收尾：state="
                    f"{w.process.state() if w.process else None} "
                    f"exitCode={w.process.exitCode() if w.process else None}")
                ok = w.check_finished()
                if not ok:
                    runlog.log("watchdog", "无法获取进程收尾信息，按失败兜底")
                    self._disarm_watchdog()
                    self.on_failed("编码进程已结束，但未收到收尾信号"
                                   "（已由看门狗兜底）")
                # check_finished 会同步发出收尾信号，由常规槽完成收尾
                return
            # worker 已收尾但页面仍处于运行态（信号未送达/槽被中断）
            outcome = w.last_outcome() or ("failed", "未记录的结束状态")
            runlog.log("watchdog",
                       f"worker 已收尾但界面仍在运行态：outcome={outcome!r}")
            self._disarm_watchdog()
            self._apply_worker_outcome(outcome[0], outcome[1])
        except Exception as e:  # noqa: BLE001
            runlog.log("watchdog-error", traceback.format_exc())
            self._disarm_watchdog()
            try:
                self.on_failed(f"看门狗收尾异常：{e}")
            except Exception:  # noqa: BLE001
                self._report_ui_error("_on_watchdog", e)

    def _apply_worker_outcome(self, kind: str, data):
        """按 worker 已记录的结果补走对应收尾槽（仅看门狗使用）。"""
        try:
            if kind == "ok":
                self.on_finished_ok(int(data or 0))
            elif kind == "cancelled":
                self.on_cancelled()
            else:
                self.on_failed(str(data or "未知错误"))
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_apply_worker_outcome", e)

    def _sync_controls(self):
        """界面控件联动；_sync_controls 内部异常不得影响收尾流程。"""
        try:
            self._sync_controls_impl()
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_sync_controls", e)

    def _sync_controls_impl(self):
        if self._building:
            return
        d = self.current_dialect()
        is_copy = d is None or d.name == "copy"
        quality_mode = self.cmb_rate.currentIndex() == 0
        supports_quality = bool(d and d.quality)

        if is_copy:
            self.quality_row.setVisible(False)
            self.bitrate_row.setVisible(False)
        else:
            if not supports_quality:
                self.cmb_rate.setCurrentIndex(1)
                quality_mode = False
            self.quality_row.setVisible(quality_mode)
            self.bitrate_row.setVisible(not quality_mode)
        self.cmb_rate.setEnabled(not is_copy and supports_quality)
        self.cmb_preset.setEnabled(not is_copy and bool(d and d.presets))
        self.cmb_res.setEnabled(not is_copy)
        custom_res = (not is_copy and
                      self.cmb_res.currentText() == RESOLUTION_MODES["custom"])
        self.ed_w.setEnabled(custom_res)
        self.ed_h.setEnabled(custom_res)
        self.cmb_fps.setEnabled(not is_copy)
        self.ed_fps.setEnabled(
            not is_copy and self.cmb_fps.currentText() == FPS_VALUES["custom"])

        self.adv_profile.setVisible(bool(d and d.profiles))
        self.adv_level.setVisible(bool(d and d.has_level))
        self.adv_pixfmt.setVisible(not is_copy)
        self.adv_tune.setVisible(bool(d and d.tunes))
        self.adv_bf.setVisible(bool(d and d.bframes))
        self.adv_gop.setVisible(bool(d and d.gop))
        self.adv_refs.setVisible(bool(d and d.refs))
        self.adv_look.setVisible(bool(d and d.lookahead))
        self.adv_aq.setVisible(bool(d and d.aq))
        self.adv_threads.setVisible(not is_copy)

        ac = self.cmb_acodec.currentText()
        self.ed_abitrate.setEnabled(ac not in ("copy", "none", ""))
        self.cmb_atracks.setEnabled(ac != "none")
        self.refresh_command()

    # -------------------------------------------------- 配置读写
    def collect_config(self) -> EncodeConfig:
        d = self.current_dialect()
        preset = self.cmb_preset.currentData()
        if preset is None and self.cmb_preset.isEditable():
            preset = self.cmb_preset.currentText().strip()
        return EncodeConfig(
            family=self.cmb_family.currentText(),
            video_codec=d.name if d else "copy",
            rate_mode="quality" if self.cmb_rate.currentIndex() == 0
            else "bitrate",
            quality=self.spn_quality.value(),
            video_bitrate=self.ed_vbitrate.text().strip(),
            preset=preset or "",
            tune=self.cmb_tune.currentData() or "",
            profile=self.cmb_profile.currentData() or "",
            level=self.cmb_level.currentData() or "",
            pix_fmt=self.cmb_pixfmt.currentData() or "",
            gop=self.spn_gop.value(),
            bframes=self.spn_bf.value(),
            refs=self.spn_refs.value(),
            lookahead=self.spn_look.value(),
            aq=self.cmb_aq.currentData() or "",
            threads=self.spn_threads.value(),
            resolution_mode=self._res_key(),
            scale_w=self.ed_w.text().strip(),
            scale_h=self.ed_h.text().strip(),
            fps_mode=self._fps_key(),
            fps_custom=self.ed_fps.text().strip(),
            audio_codec=self.cmb_acodec.currentText() or "aac",
            audio_bitrate=self.ed_abitrate.text().strip(),
            audio_tracks=self.cmb_atracks.currentData() or "all",
            container=self.cmb_container.currentData() or "auto",
            extra_args=self.ed_extra.toPlainText().strip(),
        )

    def apply_config(self, cfg: EncodeConfig):
        self._building = True
        fi = self.cmb_family.findText(cfg.family)
        if fi >= 0:
            self.cmb_family.setCurrentIndex(fi)
        self._refresh_codec_combo()
        ci = self.cmb_codec.findData(cfg.video_codec)
        if ci >= 0:
            self.cmb_codec.setCurrentIndex(ci)
        else:
            first = self.cmb_codec.itemData(0)
            if first:
                self.cmb_codec.setCurrentIndex(0)
                self.log(f"提示：编码器 {cfg.video_codec} 本机不可用，"
                         f"已改用 {first}")
        self._populate_codec_options()

        self.cmb_rate.setCurrentIndex(0 if cfg.rate_mode == "quality" else 1)
        d = self.current_dialect()
        if d and d.quality:
            self.spn_quality.setValue(
                max(d.quality.lo, min(d.quality.hi, int(cfg.quality))))
        self.ed_vbitrate.setText(cfg.video_bitrate)
        self._set_combo_data(self.cmb_preset, cfg.preset)
        self._set_combo_data(self.cmb_tune, cfg.tune)
        self._set_combo_data(self.cmb_profile, cfg.profile)
        self._set_combo_data(self.cmb_level, cfg.level)
        self._set_combo_data(self.cmb_pixfmt, cfg.pix_fmt)
        self.spn_gop.setValue(cfg.gop)
        self.spn_bf.setValue(cfg.bframes)
        self.spn_refs.setValue(cfg.refs)
        self.spn_look.setValue(cfg.lookahead)
        self._set_combo_data(self.cmb_aq, cfg.aq)
        self.spn_threads.setValue(cfg.threads)
        keys = list(RESOLUTION_MODES.keys())
        vals = list(RESOLUTION_MODES.values())
        self.cmb_res.setCurrentIndex(
            keys.index(cfg.resolution_mode) if cfg.resolution_mode in keys
            else 0)
        self.ed_w.setText(cfg.scale_w)
        self.ed_h.setText(cfg.scale_h)
        fkeys = list(FPS_VALUES.keys())
        fvals = list(FPS_VALUES.values())
        self.cmb_fps.setCurrentIndex(
            fkeys.index(cfg.fps_mode) if cfg.fps_mode in fkeys else 0)
        self.ed_fps.setText(cfg.fps_custom)
        self._set_combo_data(self.cmb_atracks, cfg.audio_tracks)
        ai = self.cmb_acodec.findText(cfg.audio_codec)
        self.cmb_acodec.setCurrentIndex(max(0, ai))
        self.ed_abitrate.setText(cfg.audio_bitrate)
        ci2 = self.cmb_container.findData(cfg.container)
        self.cmb_container.setCurrentIndex(max(0, ci2))
        self.ed_extra.setPlainText(cfg.extra_args)
        self._building = False
        self._sync_controls()

    @staticmethod
    def _set_combo_data(cmb: QComboBox, value: str):
        if not value:
            cmb.setCurrentIndex(0)
            return
        idx = cmb.findData(value)
        if idx >= 0:
            cmb.setCurrentIndex(idx)
        elif cmb.isEditable():
            cmb.setEditText(value)
        else:
            cmb.setCurrentIndex(0)

    def _res_key(self) -> str:
        vals = list(RESOLUTION_MODES.values())
        keys = list(RESOLUTION_MODES.keys())
        t = self.cmb_res.currentText()
        return keys[vals.index(t)] if t in vals else "keep"

    def _fps_key(self) -> str:
        vals = list(FPS_VALUES.values())
        keys = list(FPS_VALUES.keys())
        t = self.cmb_fps.currentText()
        return keys[vals.index(t)] if t in vals else "keep"

    # -------------------------------------------------- 事件
    def on_family_change(self, _text):
        if self._building:
            return
        self._refresh_codec_combo()
        self._auto_output_ext()
        self.refresh_command()

    def on_codec_change(self, _idx):
        if self._building:
            return
        self._populate_codec_options()
        self._auto_output_ext()
        self.refresh_command()

    def _on_container_change(self, _idx):
        if self._building:
            return
        self._auto_output_ext()
        self.refresh_command()

    def _auto_output_ext(self):
        """未手动指定输出路径时，按当前规格自动刷新默认输出名（含扩展名）。"""
        if self.output_manually_set:
            return
        inp = self.ed_input.text().strip()
        if inp and Path(inp).is_file():
            new = str(CommandBuilder.default_output(
                self.collect_config(), inp))
            if new != self.ed_output.text():
                self.ed_output.setText(new)
            return
        out = self.ed_output.text().strip()
        if not out:
            return
        cfg = self.collect_config()
        if cfg.container == "auto":
            if cfg.video_codec == "copy" and inp:
                ext = Path(inp).suffix or ".mp4"
            else:
                ext = FAMILIES[cfg.family]["ext"] or ".mp4"
        else:
            ext = cfg.container
        p = Path(out)
        if p.suffix:
            self.ed_output.setText(str(p.with_suffix(ext)))

    # -------------------------------------------------- 文件
    def load_input(self, path: str):
        self.ed_input.setText(path)
        if not self.output_manually_set:
            cfg = self.collect_config()
            self.ed_output.setText(
                str(CommandBuilder.default_output(cfg, path)))
        self.lbl_media.setText("正在检测媒体信息…")
        self.lbl_media.setObjectName("mediaInfo")
        if self.probe_thread and self.probe_thread.isRunning():
            self.probe_thread.wait(500)
        self.probe_thread = ProbeThread(path)
        self.probe_thread.done.connect(self._on_probe_done)
        self.probe_thread.failed.connect(self._on_probe_failed)
        self.probe_thread.start()

    def _on_probe_done(self, info: MediaInfo):
        self.media = info
        self.lbl_media.setText(info.summary())
        self.lbl_media.setObjectName("mediaInfoOk")
        self.metric_set("in_size", f"输入大小：{fmt_size(info.size)}")

    def _on_probe_failed(self, err: str):
        self.media = None
        self.lbl_media.setText(f"媒体信息检测失败：{err}")
        self.lbl_media.setObjectName("mediaInfoError")

    def pick_input(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择输入视频", "",
            "视频文件 (*.mp4 *.mkv *.mov *.avi *.flv *.webm *.ts *.wmv "
            "*.m4v *.mpg);;所有文件 (*.*)")
        if path:
            self.load_input(path)

    def pick_output(self):
        if not self.ed_input.text().strip():
            QMessageBox.information(self, "提示", "请先选择输入视频")
            return
        cfg = self.collect_config()
        default = self.ed_output.text() or str(
            CommandBuilder.default_output(cfg, self.ed_input.text()))
        path, _ = QFileDialog.getSaveFileName(
            self, "选择输出文件", default,
            "MP4 (*.mp4);;MKV (*.mkv);;WebM (*.webm);;MOV (*.mov);;"
            "AVI (*.avi);;所有文件 (*.*)")
        if path:
            self.output_manually_set = True
            self.ed_output.setText(path)

    # -------------------------------- 批量队列：管理
    def _queue_output_path(self, cfg: EncodeConfig, input_path: str,
                           used: set[str]) -> str:
        """计算某项输出路径：源同目录或统一目录，处理容器扩展名与重名去重。"""
        src = Path(input_path)
        if cfg.container != "auto":
            ext = cfg.container
        elif cfg.video_codec == "copy":
            ext = src.suffix or ".mp4"
        else:
            ext = FAMILIES[cfg.family]["ext"] or ".mp4"
        if self.chk_same_dir.isChecked() and self.ed_batch_dir.text().strip():
            outdir = Path(self.ed_batch_dir.text().strip())
        else:
            outdir = src.parent
        # 命名模板：{name}/{spec}/{codec}... 见 naming.py；默认带规格标签
        tmpl = self.ed_naming.text().strip() or DEFAULT_NAMING_TEMPLATE
        stem = render_output_stem(tmpl, cfg, src.name)
        base = outdir / stem
        candidate = outdir / (stem + ext)
        n = 1
        # 关键：输出绝不允许等于输入路径，否则 ffmpeg 读写同一文件会损坏源
        while str(candidate).lower() in used or \
                candidate.resolve() == src.resolve() or \
                (candidate.exists() and
                 candidate.resolve() != src.resolve()):
            candidate = Path(f"{base}_{n}{ext}")
            n += 1
        return str(candidate)

    def _add_to_queue(self, paths) -> int:
        existing = {q.input.lower() for q in self.queue_items}
        used = {q.output.lower() for q in self.queue_items if q.output}
        cfg = self.collect_config()
        added = 0
        for p in paths:
            p = str(p)
            if not p or p.lower() in existing or not Path(p).is_file():
                continue
            out = self._queue_output_path(cfg, p, used)
            self.queue_items.append(QueueItem(input=p, output=out))
            used.add(out.lower())
            added += 1
        if added:
            self._refresh_queue_table()
        return added

    def _queue_status_text(self, it: QueueItem) -> str:
        if it.status == "done":
            ratio = (1 - it.out_size / it.in_size) * 100 if it.in_size else 0
            return f"完成 {fmt_size(it.out_size)}（压缩 {ratio:.0f}%）"
        if it.status == "failed":
            return f"失败：{it.error}"
        if it.status == "running":
            return "编码中…"
        if it.status == "probing":
            return "检测中…"
        if it.status == "skipped":
            return "已停止/跳过"
        return "等待"

    def _refresh_queue_table(self):
        self._refreshing_table = True
        self.tbl_queue.blockSignals(True)
        self.tbl_queue.setRowCount(len(self.queue_items))
        locked = Qt.ItemIsSelectable | Qt.ItemIsEnabled
        for i, it in enumerate(self.queue_items):
            inp = Path(it.input)
            out = Path(it.output) if it.output else None
            c0 = QTableWidgetItem(str(i + 1))
            c1 = QTableWidgetItem(inp.name)
            c1.setToolTip(it.input)
            c2 = QTableWidgetItem(out.name if out else "")
            c2.setToolTip(it.output)
            c3 = QTableWidgetItem(self._queue_status_text(it))
            c0.setFlags(locked)
            c1.setFlags(locked)
            c3.setFlags(locked)
            # 进入执行/结算后输出列也锁定，避免误改
            if it.status in ("running", "probing", "done", "failed",
                             "skipped"):
                c2.setFlags(locked)
            else:
                c2.setFlags(locked | Qt.ItemIsEditable)
            for j, c in enumerate((c0, c1, c2, c3)):
                self.tbl_queue.setItem(i, j, c)
        self.tbl_queue.blockSignals(False)
        self._refreshing_table = False
        self._update_batch_info()

    # 输出列被双击改名
    def _on_queue_cell_changed(self, row: int, col: int):
        if self._refreshing_table or col != 2:
            return
        if not (0 <= row < len(self.queue_items)):
            return
        it = self.queue_items[row]
        name = self.tbl_queue.item(row, 2).text().strip()
        if not name:
            self._refresh_queue_table()
            return
        outdir = Path(it.output).parent
        cfg = self.batch_cfg if self.batch_cfg else self.collect_config()
        if Path(name).suffix:
            fname = Path(name).name
        else:
            if cfg.container != "auto":
                ext = cfg.container
            elif cfg.video_codec == "copy":
                ext = Path(it.input).suffix or ".mp4"
            else:
                ext = FAMILIES[cfg.family]["ext"] or ".mp4"
            fname = name + ext
        newout = str(outdir / fname)
        # 输出不能与输入同名
        if Path(newout).resolve() == Path(it.input).resolve():
            QMessageBox.warning(self, "命名冲突",
                                "输出文件不能与输入同名，已恢复默认命名。")
            used = {q.output.lower() for q in self.queue_items
                    if q is not it and q.output}
            it.output = self._queue_output_path(
                self.collect_config(), it.input, used)
            it.output_manual = False
            self._refresh_queue_table()
            return
        it.output = newout
        it.output_manual = True
        self.tbl_queue.blockSignals(True)
        cell = self.tbl_queue.item(row, 2)
        cell.setText(Path(newout).name)
        cell.setToolTip(newout)
        self.tbl_queue.blockSignals(False)

    def queue_custom_output(self):
        rows = sorted({i.row() for i in self.tbl_queue.selectedIndexes()})
        if len(rows) != 1:
            QMessageBox.information(self, "提示",
                                    "请先选中一行，再为其指定输出路径。")
            return
        it = self.queue_items[rows[0]]
        if it.status in ("running", "probing", "done"):
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "指定该任务的输出文件", it.output,
            "视频 (*.mp4 *.mkv *.webm *.mov *.avi);;所有文件 (*.*)")
        if path:
            if Path(path).resolve() == Path(it.input).resolve():
                QMessageBox.warning(self, "命名冲突",
                                    "输出文件不能与输入同名。")
                return
            it.output = path
            it.output_manual = True
            self._refresh_queue_table()

    def _update_batch_info(self):
        if not self.batch_active:
            n = len(self.queue_items)
            self.lbl_batch_info.setText(
                f"共 {n} 项，等待开始" if n else "队列空")

    def queue_add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择要批量压制的视频", "",
            "视频文件 (*.mp4 *.mkv *.mov *.avi *.flv *.webm *.ts *.wmv "
            "*.m4v *.mpg *.mpeg *.m2ts *.mts *.3gp *.ogv);;所有文件 (*.*)")
        if paths:
            n = self._add_to_queue(paths)
            self.log(f"已添加 {n} 个视频到批量队列")

    def queue_add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择包含视频的文件夹")
        if not d:
            return
        files = [os.path.join(r, nm)
                 for r, _ds, nms in os.walk(d)
                 for nm in nms if Path(nm).suffix.lower() in VIDEO_EXTS]
        files.sort()
        n = self._add_to_queue(files)
        self.log(f"从文件夹添加 {n} 个视频（扫描到 {len(files)} 个）")

    def queue_remove_selected(self):
        rows = sorted({i.row() for i in self.tbl_queue.selectedIndexes()},
                      reverse=True)
        for r in rows:
            if 0 <= r < len(self.queue_items):
                del self.queue_items[r]
        self._refresh_queue_table()

    def queue_clear(self):
        self.queue_items = []
        self._refresh_queue_table()
        self.batch_progress.setValue(0)

    def queue_pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择统一输出文件夹")
        if d:
            self.ed_batch_dir.setText(d)
            self._recalc_queue_outputs()

    def _on_same_dir_toggled(self, checked):
        self.ed_batch_dir.setEnabled(checked)
        self.btn_q_dir.setEnabled(checked)
        self._recalc_queue_outputs()

    def _recalc_queue_outputs(self):
        cfg = self.collect_config()
        used = set()
        for it in self.queue_items:
            if it.status in ("running", "probing", "done") or \
                    it.output_manual:
                if it.output:
                    used.add(it.output.lower())
                continue
            it.output = self._queue_output_path(cfg, it.input, used)
            used.add(it.output.lower())
        self._refresh_queue_table()

    def _on_naming_changed(self, *_):
        if not self._building:
            self._recalc_queue_outputs()

    # -------------------------------- 批量队列：执行
    def start_or_stop_batch(self):
        if self.batch_active:
            # 请求停止：取消当前项，不再启动后续
            self.batch_stop = True
            self.lbl_batch_info.setText("正在停止…")
            if self.worker.is_running():
                self.worker.cancel()
            return
        if self.worker.is_running():
            return
        if not self.queue_items:
            QMessageBox.information(self, "提示", "请先向队列添加视频")
            return
        if self.chk_same_dir.isChecked():
            d = self.ed_batch_dir.text().strip()
            if not d or not Path(d).is_dir():
                QMessageBox.critical(self, "错误",
                                     "请选择有效的统一输出文件夹")
                return
        # 快照配置
        self.batch_cfg = self.collect_config()
        used = set()
        for it in self.queue_items:
            it.status = "pending"
            it.error = ""
            it.out_size = 0
            it.media = None
            # 保留用户手动指定的输出路径；仅当与输入冲突时才回退
            if it.output_manual and it.output and \
                    Path(it.output).resolve() != Path(it.input).resolve():
                pass
            else:
                it.output_manual = False
                it.output = self._queue_output_path(
                    self.batch_cfg, it.input, used)
            used.add(it.output.lower())
        self.batch_stop = False
        self.batch_n_done = 0
        self.batch_n_failed = 0
        self.batch_total_in = 0
        self.batch_total_out = 0
        self.batch_active = True
        self.batch_timer.start()
        # 冻结参数控件
        self._set_running(True)
        self.btn_run.setText("开始压片")
        self.btn_run.setEnabled(False)
        self.btn_batch.setText("停止队列")
        self.btn_batch.setEnabled(True)
        self.chk_same_dir.setEnabled(False)
        self.ed_batch_dir.setEnabled(False)
        self.btn_q_dir.setEnabled(False)
        self._refresh_queue_table()
        self.batch_progress.setValue(0)
        self.log("═" * 70)
        self.log(f"批量开始：共 {len(self.queue_items)} 项")
        self._batch_advance()

    def _batch_advance(self):
        if self.batch_stop:
            self._batch_finish("stopped")
            return
        item = next((q for q in self.queue_items
                     if q.status == "pending"), None)
        if item is None:
            self._batch_finish("completed")
            return
        self.current_item = item
        item.status = "probing"
        self._refresh_queue_table()
        self.batch_probe = ProbeThread(item.input)
        self.batch_probe.done.connect(
            lambda info, it=item: self._batch_item_probed(it, info))
        self.batch_probe.failed.connect(
            lambda err, it=item: self._batch_item_probefail(it, err))
        self.batch_probe.start()

    def _batch_item_probed(self, item: QueueItem, info: MediaInfo):
        if self.current_item is not item:
            return
        if self.batch_stop:
            item.status = "skipped"
            self._batch_finish("stopped")
            return
        item.media = info
        item.in_size = info.size
        self.media = info
        item.status = "running"
        idx = self.queue_items.index(item) + 1
        total = len(self.queue_items)
        self.lbl_state.setText(
            f"批量 {idx}/{total}：{Path(item.input).name}")
        self.lbl_state.setObjectName("stateRun")
        try:
            argv = CommandBuilder.build(
                self.batch_cfg, item.input, item.output)
        except Exception as e:
            item.status = "failed"
            item.error = str(e)
            self.batch_n_failed += 1
            self.log(f"  命令构建失败 {Path(item.input).name}：{e}")
            self._batch_after_item()
            return
        Path(item.output).parent.mkdir(parents=True, exist_ok=True)
        self.log("─" * 70)
        self.log(subprocess.list2cmdline(argv))
        self._refresh_queue_table()
        runlog.log("encode",
                   f"批量开始单项：in={item.input} out={item.output}")
        self._arm_watchdog()
        try:
            self.worker.start(argv, item.output)
        except Exception as e:  # noqa: BLE001
            runlog.log("start-error", traceback.format_exc())
            self.on_failed(f"启动编码失败：{e}")

    def _batch_item_probefail(self, item: QueueItem, err: str):
        if self.current_item is not item:
            return
        item.status = "failed"
        item.error = f"检测失败：{err}"
        self.batch_n_failed += 1
        self.log(f"队列项检测失败，跳过：{item.input} - {err}")
        self._batch_after_item()

    def _batch_after_item(self):
        self._refresh_queue_table()
        self._batch_advance()

    def _batch_finish(self, reason: str):
        self.batch_active = False
        self.current_item = None
        self._disarm_watchdog()
        cost = self.batch_timer.elapsed() / 1000.0
        for it in self.queue_items:
            if it.status in ("pending", "probing"):
                it.status = "skipped"
        nd, nf = self.batch_n_done, self.batch_n_failed
        tin, tout = self.batch_total_in, self.batch_total_out
        ratio = (1 - tout / tin) * 100 if tin else 0
        total = len(self.queue_items)
        settled = nd + nf
        try:
            try:
                self._set_running(False)
            finally:
                # 这些控件必须覆盖 _set_running 的统一启用状态
                self.btn_batch.setText("批量开始")
                self.btn_batch.setEnabled(True)
                self.chk_same_dir.setEnabled(True)
                on = self.chk_same_dir.isChecked()
                self.ed_batch_dir.setEnabled(on)
                self.btn_q_dir.setEnabled(on)
            if reason == "completed":
                self.batch_progress.setValue(100)
                self.lbl_state.setText("批量完成")
                self.lbl_state.setObjectName("stateOk")
            else:
                self.batch_progress.setValue(
                    int(settled / total * 100) if total else 0)
                self.lbl_state.setText("批量已停止")
                self.lbl_state.setObjectName("stateIdle")
            self._refresh_queue_table()
            self.lbl_batch_info.setText(
                f"成功 {nd}  失败 {nf}  耗时 {fmt_clock(cost)}")
            self.log("═" * 70)
            self.log(f"批量结束：成功 {nd}，失败 {nf}，"
                     f"总耗时 {fmt_clock(cost)}")
            runlog.log("batch",
                       f"结束：{reason} 成功={nd} 失败={nf} "
                       f"耗时={cost:.2f}s")
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_batch_finish", e)
        title = "批量完成" if reason == "completed" else "批量已停止"
        QMessageBox.information(
            self, title,
            f"批量{('完成' if reason == 'completed' else '已停止')}。\n\n"
            f"成功：{nd} 项\n失败：{nf} 项\n\n"
            f"总输入：{fmt_size(tin)}\n总输出：{fmt_size(tout)}\n"
            f"总压缩率：{ratio:.1f}%\n总耗时：{fmt_clock(cost)}")
        # 批量只对最后完成的一项自动分析（其余项可手动在面板里选）
        if reason == "completed" and self._last_done_pair is not None:
            self._auto_quality_analyze(*self._last_done_pair)

    # -------------------------------------------------- 预设
    def apply_selected_preset(self):
        name = self.cmb_preset_list.currentText()
        cfg = self.presets.get(name)
        if cfg:
            self.apply_config(cfg)
            self._auto_output_ext()
            self.refresh_command()
            self.log(f"已加载预设：{name}")

    def save_preset_dialog(self):
        name, ok = QInputDialog.getText(self, "保存预设", "预设名称：")
        name = name.strip()
        if not ok or not name:
            return
        if name in self.presets:
            if QMessageBox.question(self, "覆盖预设",
                                    f"预设“{name}”已存在，是否覆盖？") \
                    != QMessageBox.Yes:
                return
        self.presets[name] = self.collect_config()
        save_presets(self.presets)
        self.cmb_preset_list.clear()
        self.cmb_preset_list.addItems(sorted(self.presets.keys()))
        self.cmb_preset_list.setCurrentText(name)
        QMessageBox.information(self, "已保存",
                                f"预设“{name}”已保存到\n{preset_path()}")

    def delete_preset(self):
        name = self.cmb_preset_list.currentText()
        if not name or name not in self.presets:
            QMessageBox.information(self, "提示", "请先选择要删除的预设")
            return
        if QMessageBox.question(self, "删除预设",
                                f"确定删除预设“{name}”吗？") == QMessageBox.Yes:
            del self.presets[name]
            save_presets(self.presets)
            self.cmb_preset_list.clear()
            self.cmb_preset_list.addItems(sorted(self.presets.keys()))

    # -------------------------------------------------- 上次配置
    def _load_last_config(self):
        if last_config_path().exists():
            try:
                cfg = EncodeConfig.from_dict(
                    json.loads(last_config_path().read_text(encoding="utf-8")))
                self.apply_config(cfg)
            except Exception:
                pass

    def _save_last_config(self):
        try:
            last_config_path().write_text(
                json.dumps(self.collect_config().to_dict(),
                           ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    # -------------------------------------------------- 命令预览
    def refresh_command(self):
        if not hasattr(self, "txt_cmd"):
            return
        inp = self.ed_input.text().strip() or "输入视频.mp4"
        out = self.ed_output.text().strip() or "输出视频.mp4"
        try:
            argv = CommandBuilder.build(self.collect_config(), inp, out)
            self.txt_cmd.setPlainText(subprocess.list2cmdline(argv))
        except Exception as e:
            self.txt_cmd.setPlainText(f"（参数有误：{e}）")

    # -------------------------------------------------- 校验/执行
    def validate(self) -> bool:
        inp = self.ed_input.text().strip()
        out = self.ed_output.text().strip()
        if not inp or not Path(inp).is_file():
            QMessageBox.critical(self, "错误", "请选择存在的输入视频文件")
            return False
        if not out:
            QMessageBox.critical(self, "错误", "请指定输出文件路径")
            return False
        if Path(inp).resolve() == Path(out).resolve():
            QMessageBox.critical(self, "错误", "输出文件不能与输入文件相同")
            return False
        cfg = self.collect_config()
        if cfg.video_codec != "copy":
            if cfg.rate_mode == "bitrate" and not cfg.video_bitrate.strip():
                QMessageBox.critical(self, "错误",
                                     "请填写视频码率，如 4000k")
                return False
            if cfg.resolution_mode == "custom":
                for key, label in (("scale_w", "宽"), ("scale_h", "高")):
                    v = getattr(cfg, key)
                    if v and (not v.isdigit() or int(v) < 2):
                        QMessageBox.critical(
                            self, "错误",
                            f"自定义分辨率的{label}必须是 ≥2 的整数")
                        return False
                if not cfg.scale_w and not cfg.scale_h:
                    QMessageBox.critical(self, "错误",
                                         "自定义分辨率请至少填写宽或高")
                    return False
            if cfg.fps_mode == "custom":
                try:
                    float(cfg.fps_custom)
                except ValueError:
                    QMessageBox.critical(self, "错误", "自定义帧率必须是数字")
                    return False
        if cfg.audio_codec not in ("copy", "none") and not cfg.audio_bitrate:
            QMessageBox.critical(self, "错误", "请填写音频码率，如 128k")
            return False
        try:
            shlex.split(cfg.extra_args, posix=False)
        except ValueError:
            QMessageBox.critical(self, "错误", "原始参数的引号未闭合，请检查")
            return False
        return True

    def start_or_cancel(self):
        if self.worker.is_running():
            self.worker.cancel()
            self.lbl_state.setText("正在取消…")
            return
        if not self.validate():
            return
        inp = self.ed_input.text().strip()
        out = self.ed_output.text().strip()
        cfg = self.collect_config()
        try:
            argv = CommandBuilder.build(cfg, inp, out)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"命令构建失败：{e}")
            return

        Path(out).parent.mkdir(parents=True, exist_ok=True)
        self._save_last_config()
        self.log("─" * 70)
        self.log(subprocess.list2cmdline(argv))
        self._set_running(True)
        self._reset_metrics()
        self.progress.setValue(0)
        self.lbl_state.setText("编码中…")
        self.lbl_state.setObjectName("stateRun")
        self.elapsed.start()
        runlog.log("encode", f"单文件开始：in={inp} out={out}")
        self._arm_watchdog()
        try:
            self.worker.start(argv, out)
        except Exception as e:  # noqa: BLE001
            runlog.log("start-error", traceback.format_exc())
            self.on_failed(f"启动编码失败：{e}")

    def _set_running(self, running: bool):
        self._running = running
        try:
            if running:
                self._watchdog.start()
            else:
                self._watchdog.stop()
            self.btn_run.setText("取消" if running else "开始压片")
            skip = {self.txt_log, self.txt_cmd, self.btn_run}
            if self.quality_panel is not None:
                skip |= self.quality_panel.protected_widgets()
            for w in self.findChildren(QComboBox) + \
                    self.findChildren(QLineEdit) + \
                    self.findChildren(QSpinBox) + \
                    self.findChildren(QSlider) + \
                    self.findChildren(QPlainTextEdit) + \
                    self.findChildren(QPushButton):
                if w not in skip:
                    w.setEnabled(not running)
            self.btn_run.setEnabled(True)
            if not running:
                # 恢复各控件随编码器动态显隐/启用的正确状态
                self._sync_controls()
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("_set_running", e)

    def metric_set(self, key, text):
        self.metric_widgets[key][1].setText(text)

    def _reset_metrics(self):
        for key, text in (("progress", "进度"), ("speed", "速度"),
                          ("fps", "FPS"), ("outsize", "输出大小"),
                          ("elapsed_t", "已处理"), ("remain", "预计剩余"),
                          ("bitrate", "比特率"),
                          ("in_size", "输入大小"),
                          ("out_size", "输出大小（最终）"),
                          ("ratio", "压缩率"), ("cost", "耗时")):
            self.metric_set(key, f"{text}：—")

    # -------------------------------------------------- 进度回调
    def on_progress(self, info: dict):
        try:
            media = self.media
            dur = media.duration if media else 0
            overall = 0.0
            if dur > 0:
                frac = min(1.0, info["out_time"] / dur)
                self.progress.setValue(int(frac * 100))
                self.metric_set("progress", f"进度：{frac * 100:.0f}%")
                self.metric_set("elapsed_t",
                                f"已处理：{fmt_clock(info['out_time'])}")
                if self.batch_active:
                    total = len(self.queue_items)
                    overall = ((self.batch_n_done + frac) / total
                               if total else 0)
                    self.batch_progress.setValue(int(overall * 100))
                elif info["speed_x"] > 0.01:
                    eta = (dur - info["out_time"]) / info["speed_x"]
                    self.metric_set("remain", f"预计剩余：{fmt_clock(eta)}")
            self.metric_set(
                "speed", f"速度：{info['speed'] if info['speed'] else '—'}")
            self.metric_set(
                "bitrate",
                f"比特率：{fmt_bitrate(parse_bitrate(info.get('bitrate', '')))}")
            try:
                self.metric_set("fps", f"FPS：{float(info['fps']):.1f}")
            except ValueError:
                pass
            if info["total_size"] > 0:
                self.metric_set("outsize",
                                f"输出大小：{fmt_size(info['total_size'])}")
            if media:
                self.metric_set("in_size", f"输入大小：{fmt_size(media.size)}")
            if self.batch_active:
                el = self.batch_timer.elapsed() / 1000.0
                self.metric_set("cost", f"批量耗时：{fmt_clock(el)}")
                if overall > 0.01:
                    eta_all = el / overall * (1 - overall)
                    self.metric_set("remain",
                                    f"预计剩余：{fmt_clock(eta_all)}")
            else:
                self.metric_set(
                    "cost",
                    f"耗时：{fmt_clock(self.elapsed.elapsed() / 1000.0)}")
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("on_progress", e)
        # ffmpeg 已输出 progress=end：显示层兜底把进度推到满格
        # （不弹窗、不判成功，成功与否仍由收尾信号判定）
        if info.get("ended"):
            try:
                self.progress.setValue(100)
                self.metric_set("progress", "进度：100%")
                runlog.log("ui", "收到 ended=True，进度条显示层兜底置 100")
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_progress(ended)", e)

    def on_finished_ok(self, out_size: int):
        self._disarm_watchdog()
        if self.batch_active:
            try:
                it = self.current_item
                if it is not None:
                    it.status = "done"
                    it.out_size = out_size
                    self._last_done_pair = (it.input, it.output)
                    self._sync_quality_paths(it.input, it.output)
                    self.batch_n_done += 1
                    self.batch_total_in += it.in_size
                    self.batch_total_out += out_size
                    self.log(f"  完成 {Path(it.input).name}："
                             f"{fmt_size(it.in_size)} → {fmt_size(out_size)}")
                # 批量模式当前项结束同样把单文件进度条推到 100
                self.progress.setValue(100)
                self.metric_set("progress", "进度：100%")
                runlog.log(
                    "ui", f"收到 finished_ok(size={out_size})，"
                          f"批量当前项 '{self.current_item.input if self.current_item else ''}'")
                self._batch_after_item()
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_finished_ok(batch)", e)
                try:
                    self._batch_finish("stopped")
                except Exception as e2:  # noqa: BLE001
                    self._report_ui_error("_batch_finish", e2)
            return

        cost = self.elapsed.elapsed() / 1000.0
        in_size = self.media.size if self.media else 0
        ratio = (1 - out_size / in_size) * 100 if in_size else 0
        # 先更新进度/状态/统计，再 _set_running(False)：
        # 即使 _sync_controls 抛异常，进度也已显示 100%
        try:
            self.progress.setValue(100)
            self.lbl_state.setText("编码完成")
            self.lbl_state.setObjectName("stateOk")
            self.metric_set("progress", "进度：100%")
            self.metric_set("out_size",
                            f"输出大小（最终）：{fmt_size(out_size)}")
            self.metric_set("in_size", f"输入大小：{fmt_size(in_size)}")
            self.metric_set("ratio", f"压缩率：{ratio:.1f}%")
            dur = self.media.duration if self.media else 0
            if dur > 0 and out_size > 0:
                self.metric_set(
                    "bitrate",
                    f"比特率：{fmt_bitrate(out_size * 8 / 1000.0 / dur)}")
            self.metric_set("cost", f"耗时：{fmt_clock(cost)}")
            self.metric_set("remain", "预计剩余：00:00:00")
            self.log(f"编码完成，输出 {fmt_size(out_size)}，"
                     f"耗时 {fmt_clock(cost)}")
            runlog.log("ui", f"收到 finished_ok：size={out_size} "
                             f"cost={cost:.2f}s")
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("on_finished_ok", e)
        finally:
            try:
                self._set_running(False)
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_finished_ok/_set_running", e)
        self._sync_quality_paths()
        QMessageBox.information(
            self, "编码完成",
            f"编码完成。\n\n输入：{fmt_size(in_size)}\n"
            f"输出：{fmt_size(out_size)}\n压缩率：{ratio:.1f}%\n"
            f"耗时：{fmt_clock(cost)}\n\n输出文件：\n{self.ed_output.text()}")
        self._auto_quality_analyze()

    def on_failed(self, err: str):
        self._disarm_watchdog()
        if self.batch_active:
            try:
                it = self.current_item
                if it is not None:
                    it.status = "failed"
                    it.error = err
                    self.batch_n_failed += 1
                    self.log(f"  失败 {Path(it.input).name}：{err}")
                runlog.log("ui", f"收到 failed：{err}")
                self._batch_after_item()
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_failed(batch)", e)
                try:
                    self._batch_finish("stopped")
                except Exception as e2:  # noqa: BLE001
                    self._report_ui_error("_batch_finish", e2)
            return
        try:
            self.lbl_state.setText("编码失败")
            self.lbl_state.setObjectName("stateFail")
            self.log(f"编码失败：{err}")
            runlog.log("ui", f"收到 failed：{err}")
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("on_failed", e)
        finally:
            try:
                self._set_running(False)
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_failed/_set_running", e)
        QMessageBox.critical(self, "编码失败", err)

    def on_cancelled(self):
        self._disarm_watchdog()
        if self.batch_active:
            try:
                it = self.current_item
                if it is not None:
                    it.status = "skipped"
                runlog.log("ui", "收到 cancelled，批量停止")
                self._batch_finish("stopped")
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_cancelled(batch)", e)
            return
        try:
            self.lbl_state.setText("已取消")
            self.lbl_state.setObjectName("stateIdle")
            self.log("用户取消了编码任务。")
            runlog.log("ui", "收到 cancelled")
        except Exception as e:  # noqa: BLE001
            self._report_ui_error("on_cancelled", e)
        finally:
            try:
                self._set_running(False)
            except Exception as e:  # noqa: BLE001
                self._report_ui_error("on_cancelled/_set_running", e)

    def log(self, text: str):
        self.txt_log.appendPlainText(text)

    def _wait_for_probe_threads(self, msec: int = 1500):
        """等待后台探测线程结束。

        进程/窗口退出时若 ffprobe 线程仍在运行，Qt 会在销毁时崩溃
        （Windows 上表现为退出码 0xC0000409），因此退出前必须收尾。
        """
        for thread in (self.probe_thread, self.batch_probe):
            if thread is None:
                continue
            try:
                if thread.isRunning():
                    thread.quit()
                    thread.wait(msec)
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self):
        """宿主退出前调用：停止后台探测、停任务并保存上次配置。"""
        try:
            self.batch_stop = True
            if self.worker.is_running():
                self.worker.cancel()
            if self.quality_panel is not None:
                self.quality_panel.shutdown()
            self._wait_for_probe_threads()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._save_last_config()
        except Exception:  # noqa: BLE001
            pass

    def open_paths(self, paths):
        """外部（命令行 / 拖到启动图标上）传入的视频：单个载入，多个进入队列。"""
        paths = [str(p) for p in paths]
        if len(paths) == 1:
            self.load_input(paths[0])
        elif paths:
            self._add_to_queue(paths)

    def is_busy(self) -> bool:
        """是否有正在进行的转码（单任务或批量队列）或画质分析。"""
        quality_busy = bool(self.quality_panel is not None
                            and self.quality_panel.is_running())
        return bool(self.worker.is_running() or self.batch_active
                    or quality_busy)

    def stop_all(self):
        """停止当前任务、批量队列与画质分析（宿主退出前调用）。"""
        try:
            self.batch_stop = True
            self.worker.cancel()
            if self.quality_panel is not None:
                self.quality_panel.shutdown()
        except Exception:  # noqa: BLE001
            pass
        self._wait_for_probe_threads()
