"""主窗口：片段列表为中心的轻量视频裁剪拼接工具界面。

交互要点：
  - 拖拽或点击导入多个源视频（后台探测媒体信息）；
  - 内嵌预览播放器：播放/暂停、拖动进度条、±1 秒/±1 帧步进（按住 Shift 秒步进变 10 秒），
    一键设入点/出点；
  - 入点/出点使用毫秒级时间控件（QTimeEdit，HH:mm:ss.zzz），无需手敲格式；
  - 双击片段行中的入点/出点可修改；删除/上移/下移片段；
  - 输出设置（目录、文件名、模式）+ 进度/日志/取消；成功/失败/取消三态明确区分。
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional

from PySide6.QtCore import QItemSelectionModel, QLocale, Qt, QTime, QUrl, Signal
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtMultimedia import (
    QAudioDevice,
    QAudioOutput,
    QMediaDevices,
    QMediaMetaData,
    QMediaPlayer,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from compressor.page import CompressorPage
from compressor.tools import missing_tools
from timeline import RangeTimeline
from ui_kit import (
    CollapsibleSection,
    NavBar,
    PolicySplitter,
    PreviewSurface,
    PreviewZoomPage,
    ShiftWatcher,
    app_stylesheet,
    font_status_text,
    install_wheel_scroll_filter,
)

from ffmpeg_service import (
    STATUS_CANCELLED,
    STATUS_SUCCESS,
    validate_fast_mode,
)
from models import (
    ClipItem,
    ExportMode,
    MediaInfo,
    OutputSettings,
    Project,
    format_ms_to_time,
    natural_sort_key,
)
from workers import ExportWorker, ProbeWorker

VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".ts", ".flv", ".webm",
    ".wmv", ".m4v", ".3gp", ".mpg", ".mpeg",
}

VIDEO_FILTER = (
    "视频文件 ("
    + " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTS))
    + ");;所有文件 (*.*)"
)

# ---------------------------------------------------------------------------
# 毫秒 <-> QTime（QTime 以 00:00:00 为基准；超过 24h 的视频仍以 ms 存储）
# ---------------------------------------------------------------------------

_QTIME_BASE = QTime(0, 0, 0)

# QTime 表示"时刻"而非"时长"，超过 24 小时会回绕（addMSecs(25h) 回读只有 1h）。
# 超长视频（长录屏 / 监控录像）的入点/出点只能钳制在这个上限内并给出提示。
MAX_QTIME_MS = 24 * 3600_000 - 1

# 视为“未自定义”的默认输出文件名
DEFAULT_OUTPUT_NAME = "output.mp4"
OUTPUT_SUFFIX = "_拼接"
SINGLE_OUTPUT_SUFFIX = "_截取"

# 预览区的秒步进：常规 1 秒，按住 Shift 放大 10 倍（长视频里定位更快）
STEP_SEC_MS = 1000
STEP_SEC_FAST_MS = 10_000

# 剪辑页的三种工作方式
MODE_CLIP = "clip"      # 片段剪辑：预览打点、逐条添加片段
MODE_WHOLE = "whole"    # 整片拼接：整段视频批量加入、按文件名排序后直接拼接
MODE_SINGLE = "single"  # 单片截取：时间轴直接拖出入点，不添加片段，直接导出
CLIP_SUBTITLE = (
    "从多个源视频中选取片段、调整顺序并拼接输出。预览画面上直接打点，"
    "快速模式使用流复制，兼容模式统一重编码。"
)
WHOLE_SUBTITLE = (
    "把一整批视频整段加入列表，按文件名自然排序，可拖拽调整顺序。"
    "确认后直接一次流复制拼接（concat + copy），不逐个探测、不重新编码，立即可导出。"
)
SINGLE_SUBTITLE = (
    "对单个视频快速截取一段：在时间轴上直接拖动入点 / 出点（无需添加片段），"
    "设好范围后直接导出。默认快速模式流复制、不重新编码，"
    "输出到源视频所在目录并自动在文件名后加「_截取」后缀。"
)


def whole_clip_sort_key(clip: ClipItem):
    """整片拼接列表的默认排序键：文件名自然排序，同名时按完整路径兜底。"""
    return (natural_sort_key(clip.source_name), clip.source_path.casefold())


def format_file_size(num_bytes: int) -> str:
    """字节数转可读大小（B / KB / MB / GB / TB）。"""
    size = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def ms_to_qtime(ms: int) -> QTime:
    return _QTIME_BASE.addMSecs(max(0, int(ms)))


def qtime_to_ms(t: QTime) -> int:
    return _QTIME_BASE.msecsTo(t)


def unique_output_filename(directory: str, stem: str, ext: str = ".mp4",
                           suffix: str = OUTPUT_SUFFIX) -> str:
    """生成不与现有文件冲突的输出文件名：``<stem><suffix>.mp4``，冲突时追加 _2、_3。"""
    base = f"{stem.strip()}{suffix}"
    candidate = f"{base}{ext}"
    i = 2
    while os.path.exists(os.path.join(directory, candidate)):
        candidate = f"{base}_{i}{ext}"
        i += 1
    return candidate


class TimeEditDialog(QDialog):
    """双击片段时间码时弹出的时间编辑对话框（毫秒级时间控件）。"""

    def __init__(self, parent, title: str, initial_ms: int, max_ms: int):
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        self.te = QTimeEdit(ms_to_qtime(initial_ms))
        self.te.setDisplayFormat("HH:mm:ss.zzz")
        self.te.setMinimumTime(ms_to_qtime(0))
        cap = 23 * 3600_000 + 59 * 60_000 + 59_000 + 999
        self.te.setMaximumTime(ms_to_qtime(min(max_ms, cap)))
        self.te.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        lay.addWidget(self.te)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def value_ms(self) -> int:
        return qtime_to_ms(self.te.time())


class WholeClipTable(QTableWidget):
    """整片拼接列表：支持选中行内部拖拽重排，以及把资源管理器里的视频拖进来。

    拖拽重排不使用 Qt 内置的 model move（它会复制行、容易与外部数据错位），
    只根据落点算出目标插入位置并发信号，由主窗口统一改 ``_whole_clips`` 后重建表格。
    """

    reorder_requested = Signal(list, int)  # (被拖动的行号列表, 插入位置)
    files_dropped = Signal(list)           # 外部拖入的本地文件路径列表

    def __init__(self, rows: int, columns: int, parent=None):
        super().__init__(rows, columns, parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDropIndicatorShown(True)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.verticalHeader().setVisible(False)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            super().dragEnterEvent(event)
        elif event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            super().dragMoveEvent(event)
        elif event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            rows = sorted({i.row() for i in self.selectionModel().selectedRows()})
            if not rows:
                event.ignore()
                return
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if index.isValid():
                rect = self.visualRect(index)
                insert_at = (index.row() if pos.y() < rect.center().y()
                             else index.row() + 1)
            else:
                insert_at = self.rowCount()
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self.reorder_requested.emit(rows, insert_at)
            return
        if event.mimeData().hasUrls():
            urls = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if not urls:
                event.ignore()
                return
            event.acceptProposedAction()
            self.files_dropped.emit(urls)
            return
        event.ignore()


class MainWindow(QMainWindow):
    """应用主窗口。"""

    def __init__(self):
        super().__init__()
        install_wheel_scroll_filter()
        self.setWindowTitle("视频裁剪拼接工具")
        # 初始尺寸在 _init_window_geometry() 中按屏幕可用区域计算

        # ---- 状态 ----
        self._sources: Dict[str, MediaInfo] = {}
        self._source_errors: Dict[str, str] = {}
        self._probe_workers: List[ProbeWorker] = []
        self._clips: List[ClipItem] = []
        # 整片拼接列表：每个视频整段作为一个片段（start=0, end=0；不探测时长）
        self._whole_clips: List[ClipItem] = []
        self._whole_custom_order = False  # 用户手动拖过/移动过顺序后，新加入的视频不再整体重排
        self._mode = MODE_CLIP  # 剪辑页当前工作方式：片段剪辑 / 整片拼接 / 单片截取
        self._export_worker: Optional[ExportWorker] = None
        self._exporting = False
        self._scrubbing = False  # 正在拖动预览进度条
        self._last_output_dir: str = ""
        self._last_video_dir: str = ""
        # 用户是否手动改过输出目录/文件名（手动后不再自动覆盖）
        self._output_dir_touched = False
        self._output_name_touched = False
        # 当前输出目录/文件名是按哪个源视频、哪种后缀自动填出来的：
        # 源切换时据此判断是否需要重新跟随（同一源、同一后缀重复调用保持幂等）
        self._output_auto_path = ""
        self._output_auto_suffix = ""
        # 用户是否手动改过当前源的入点/出点（改过则不再被自动重置覆盖）
        self._marks_user_set = False

        # ---- 播放器 ----
        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.8)
        self.player.setAudioOutput(self.audio_output)
        self.player.errorOccurred.connect(self._on_player_error)

        self._build_ui()
        self._apply_style()
        self._on_mode_changed(self.mode_bar.current_index())
        # 预览音频：音轨/输出设备/音量/静音控件信号
        self._media_devices = QMediaDevices(self)
        self.player.tracksChanged.connect(self._on_player_tracks_changed)
        self.player.activeTracksChanged.connect(self._sync_track_selector)
        self.audio_output.mutedChanged.connect(self._on_muted_changed)
        self.audio_output.volumeChanged.connect(self._on_volume_changed)
        self.cmb_audio_track.currentIndexChanged.connect(self._on_track_chosen)
        self.cmb_audio_device.currentIndexChanged.connect(self._on_device_chosen)
        self.btn_mute.clicked.connect(self._toggle_mute)
        self.sld_volume.valueChanged.connect(self._on_volume_slider)
        self._media_devices.audioOutputsChanged.connect(self._refresh_audio_devices)
        self._refresh_audio_devices()
        self._on_muted_changed(self.audio_output.isMuted())
        self._on_volume_changed(self.audio_output.volume())
        self._refresh_summary()
        self._update_export_buttons()
        self.setAcceptDrops(True)
        self.lbl_preview.setText("导入视频后可在此预览打点。")
        self.statusBar().showMessage(
            "提示：Ctrl+` 放大预览　·　拖动画面下方分隔条可调整预览区大小", 10000
        )
        # 字体信息写进日志（帮助对话框里也能看到），便于确认字重是否可调
        self.log_view.appendPlainText(font_status_text())

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # 中央：顶部导航（常驻）+ 堆栈
        # 堆栈页：0 = 剪辑工作区，1 = 压缩（压片）页，2 = 放大预览（Ctrl+`）
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(18, 13, 18, 11)
        outer.setSpacing(9)

        self.navbar = NavBar([
            ("剪辑", "裁剪 / 拼接片段（Ctrl+` 可在剪辑页放大预览）"),
            ("压缩", "单文件或批量转码压缩"),
        ])
        outer.addWidget(self.navbar)

        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.work_page = self._build_work_page()
        self.compress_page = self._build_compress_page()
        self.zoom_page = PreviewZoomPage()
        self.zoom_page.exit_requested.connect(self._exit_preview_zoom)
        self.stack.addWidget(self.work_page)
        self.stack.addWidget(self.compress_page)
        self.stack.addWidget(self.zoom_page)
        self.page_clip = self.stack.indexOf(self.work_page)
        self.page_compress = self.stack.indexOf(self.compress_page)
        self.page_zoom = self.stack.indexOf(self.zoom_page)
        self.navbar.currentChanged.connect(self._on_nav_changed)

        self.edit_dir.textEdited.connect(self._on_output_dir_edited)
        self.edit_name.textEdited.connect(self._on_output_name_edited)
        self.cmb_mode.currentIndexChanged.connect(
            lambda _idx: self._refresh_summary()
        )

        self._build_menu()
        self._init_window_geometry()

    def _build_compress_page(self) -> QWidget:
        """压片（转码压缩）页：由 compressor 包提供，复用主窗口主题。"""
        page = CompressorPage()
        page.setObjectName("compressorPage")
        gone = missing_tools()
        if gone:
            page.log(f"注意：未在 PATH 中找到 {'、'.join(gone)}，压片功能不可用，"
                     "请先安装 FFmpeg 并加入 PATH。")
            self.statusBar().showMessage(
                f"压片功能不可用：未找到 {'、'.join(gone)}", 12000
            )
        return page

    def _on_nav_changed(self, index: int) -> None:
        """导航切换功能页（放大预览页由 Ctrl+` 单独控制）。"""
        if index == self.stack.currentIndex():
            return
        self.stack.setCurrentIndex(index)

    def _build_work_page(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(18, 13, 18, 11)
        root.setSpacing(9)

        title = QLabel("视频裁剪拼接工具")
        title.setObjectName("appTitle")
        self.lbl_subtitle = QLabel(CLIP_SUBTITLE)
        self.lbl_subtitle.setObjectName("appSubtitle")
        self.lbl_subtitle.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(self.lbl_subtitle)
        rule = QFrame()
        rule.setObjectName("headerRule")
        rule.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(rule)

        # 剪辑页顶部的三种工作方式：片段剪辑（打点）/ 整片拼接（批量整段）/ 单片截取（时间轴直截）
        self.mode_bar = NavBar([
            ("片段剪辑", "从源视频里打点截取片段，逐条加入片段列表后拼接"),
            ("整片拼接", "一次批量加入整段视频，按文件名排序、拖拽调整顺序后直接拼接"),
            ("单片截取", "对单个视频快速截取：在时间轴上拖动入点/出点，直接导出，默认不重新编码"),
        ])
        root.addWidget(self.mode_bar)

        # 源视频与预览面板在「片段剪辑」和「单片截取」之间复用（同一时刻只挂在一个页面里）
        self.source_panel = self._build_source_panel()
        self.mode_stack = QStackedWidget()
        self.mode_stack.addWidget(self._build_clip_mode())
        self.mode_stack.addWidget(self._build_whole_mode())
        self.mode_stack.addWidget(self._build_single_mode())
        root.addWidget(self.mode_stack, 1)

        root.addWidget(self._build_output_group())
        root.addWidget(self._build_log_group())
        self.mode_bar.currentChanged.connect(self._on_mode_changed)
        return page

    def _build_clip_mode(self) -> QWidget:
        """片段剪辑方式：工具栏 + 源视频预览 / 片段列表左右分栏。"""
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(9)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.btn_add_video = QPushButton("添加视频…")
        self.btn_add_video.setObjectName("primary")
        self.btn_delete = QPushButton("删除片段")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        for b in (self.btn_add_video, self.btn_delete, self.btn_up, self.btn_down):
            toolbar.addWidget(b)
        self.btn_add_video.clicked.connect(self._browse_videos)
        self.btn_delete.clicked.connect(self._delete_selected)
        self.btn_up.clicked.connect(lambda: self._move_selected(-1))
        self.btn_down.clicked.connect(lambda: self._move_selected(1))
        toolbar.addStretch(1)
        self.lbl_total = QLabel()
        self.lbl_total.setObjectName("badge")
        toolbar.addWidget(self.lbl_total)
        root.addLayout(toolbar)

        self.split_main = QSplitter(Qt.Orientation.Horizontal)
        self.split_main.setChildrenCollapsible(False)
        self.clip_source_host = QWidget()
        clip_host_lay = QVBoxLayout(self.clip_source_host)
        clip_host_lay.setContentsMargins(0, 0, 0, 0)
        clip_host_lay.setSpacing(0)
        self._install_source_panel(self.clip_source_host)
        self.split_main.addWidget(self.clip_source_host)
        self.split_main.addWidget(self._build_clip_panel())
        self.split_main.setStretchFactor(0, 0)
        self.split_main.setStretchFactor(1, 1)
        self.split_main.setSizes([430, 720])
        root.addWidget(self.split_main, 1)
        return page

    def _build_single_mode(self) -> QWidget:
        """单片截取方式：复用源视频与预览面板（带时间轴），不显示片段列表。"""
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(9)
        self.single_source_host = QWidget()
        host_lay = QVBoxLayout(self.single_source_host)
        host_lay.setContentsMargins(0, 0, 0, 0)
        host_lay.setSpacing(0)
        root.addWidget(self.single_source_host, 1)
        return page

    def _install_source_panel(self, host: QWidget) -> None:
        """把共享的源视频与预览面板挂到指定页面的宿主容器里（Qt 会自动解绑旧父级）。"""
        if self.source_panel.parentWidget() is host:
            return
        host.layout().addWidget(self.source_panel)
        self.source_panel.show()

    def _build_whole_mode(self) -> QWidget:
        """整片拼接方式：批量加入整段视频，列表顺序即拼接顺序。"""
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(9)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.btn_whole_add = QPushButton("批量添加视频…")
        self.btn_whole_add.setObjectName("primary")
        self.btn_whole_add.setToolTip("一次选中多个视频文件加入整片拼接列表")
        self.btn_whole_delete = QPushButton("删除选中")
        self.btn_whole_up = QPushButton("上移")
        self.btn_whole_down = QPushButton("下移")
        self.btn_whole_sort = QPushButton("按文件名排序")
        self.btn_whole_sort.setToolTip("按文件名自然排序（1、2、…、10），放弃手动调整的顺序")
        self.btn_whole_clear = QPushButton("清空列表")
        for b in (self.btn_whole_add, self.btn_whole_delete, self.btn_whole_up,
                  self.btn_whole_down, self.btn_whole_sort, self.btn_whole_clear):
            toolbar.addWidget(b)
        self.btn_whole_add.clicked.connect(self._browse_whole_videos)
        self.btn_whole_delete.clicked.connect(self._whole_delete_selected)
        self.btn_whole_up.clicked.connect(lambda: self._whole_move_selected(-1))
        self.btn_whole_down.clicked.connect(lambda: self._whole_move_selected(1))
        self.btn_whole_sort.clicked.connect(self._whole_sort_by_name)
        self.btn_whole_clear.clicked.connect(self._whole_clear_list)
        toolbar.addStretch(1)
        self.lbl_whole_total = QLabel()
        self.lbl_whole_total.setObjectName("badge")
        toolbar.addWidget(self.lbl_whole_total)
        root.addLayout(toolbar)

        group = QGroupBox("整片拼接列表（从上到下即拼接顺序）")
        glay = QVBoxLayout(group)
        glay.setSpacing(6)
        hint = QLabel(
            "一次选中多个视频，或把一批视频直接拖到窗口／列表即可加入，无需探测或逐个打点。"
            "默认按文件名自然排序（1、2、…、10），可拖拽行或用「上移 / 下移」调整顺序，"
            "序号即最终拼接顺序。点「开始导出」后直接按列表顺序一次流复制拼接"
            "（同 ffmpeg -f concat -c copy），不重新编码。"
        )
        hint.setObjectName("faint")
        hint.setWordWrap(True)
        glay.addWidget(hint)

        self.whole_table = WholeClipTable(0, 3)
        self.whole_table.setHorizontalHeaderLabels(["#", "文件名", "大小"])
        header = self.whole_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.whole_table.reorder_requested.connect(self._on_whole_reorder)
        self.whole_table.files_dropped.connect(self._on_whole_files_dropped)
        glay.addWidget(self.whole_table, 1)
        root.addWidget(group, 1)
        return page

    def _on_mode_changed(self, index: int) -> None:
        """切换剪辑页的三种工作方式：片段剪辑 / 整片拼接 / 单片截取。"""
        if index == 2:
            self._mode = MODE_SINGLE
        elif index == 1:
            self._mode = MODE_WHOLE
        else:
            self._mode = MODE_CLIP
        self.mode_stack.setCurrentIndex(index)
        whole = self._mode == MODE_WHOLE
        single = self._mode == MODE_SINGLE
        # 整片拼接固定为直接流复制拼接，不需要也不显示「模式」下拉
        self.lbl_mode.setVisible(not whole)
        self.cmb_mode.setVisible(not whole)
        if whole:
            self.lbl_subtitle.setText(WHOLE_SUBTITLE)
            try:
                self.player.pause()
            except Exception:  # noqa: BLE001
                pass
            self.statusBar().showMessage(
                "整片拼接：把一批视频拖入窗口或点「批量添加视频…」，确认顺序后直接开始导出", 6000
            )
        elif single:
            self.lbl_subtitle.setText(SINGLE_SUBTITLE)
            self._install_source_panel(self.single_source_host)
            self._apply_single_mode_widgets(True)
            path = self.cmb_source.currentData()
            if path:
                self._auto_fill_output(path, suffix=SINGLE_OUTPUT_SUFFIX)
            self.statusBar().showMessage(
                "单片截取：在时间轴上拖动入点 / 出点，设好范围后直接点「开始导出」", 8000
            )
            self.split_preview.apply_policy()
        else:
            self.lbl_subtitle.setText(CLIP_SUBTITLE)
            self._install_source_panel(self.clip_source_host)
            self._apply_single_mode_widgets(False)
            path = self.cmb_source.currentData()
            if path:
                self._auto_fill_output(path, suffix=OUTPUT_SUFFIX)
            self.split_preview.apply_policy()
        self._refresh_summary()
        self._update_export_buttons()

    def _apply_single_mode_widgets(self, single: bool) -> None:
        """单片截取与片段剪辑的控件差异：时间轴 ↔ 普通进度条、「添加片段」按钮。"""
        self.timeline_bar.setVisible(single)
        self.seek_bar.setVisible(not single)
        self.btn_add_clip.setVisible(not single)
        # 单片截取多了一条时间轴，控制区需要更多高度（预览仍保留足够空间）
        self.split_preview.second_max_ratio = 0.68 if single else 0.58
        if single:
            media = self._current_media()
            cap = min(media.duration_ms, MAX_QTIME_MS) if media else 0
            self.timeline.set_duration(cap)
            if media:
                self.tl_duration.setText(media.duration_text)
            self._sync_timeline_from_marks()
            if not self.cmb_source.currentData():
                self.lbl_source_info.setText(
                    "把视频拖入窗口，或按 Ctrl+O 选择要截取的视频。"
                )
                self.lbl_preview.setText(
                    "导入视频后，在时间轴上拖动入点 / 出点即可截取。"
                )
        elif not self.cmb_source.currentData():
            self.lbl_source_info.setText("点击「添加视频…」或把视频拖入窗口。")
            self.lbl_preview.setText("导入视频后可在此预览打点。")

    def _build_menu(self) -> None:
        menubar = self.menuBar()
        file_menu = menubar.addMenu("文件")
        act_add = file_menu.addAction("添加视频…")
        act_add.setShortcut(QKeySequence("Ctrl+O"))
        act_add.triggered.connect(self._browse_active)

        view_menu = menubar.addMenu("视图")
        self.act_zoom = view_menu.addAction("放大预览")
        self.act_zoom.setShortcut(QKeySequence("Ctrl+`"))
        self.act_zoom.triggered.connect(self._toggle_preview_zoom)
        view_menu.addSeparator()
        self.act_log = view_menu.addAction("显示日志")
        self.act_log.setCheckable(True)
        self.act_log.setChecked(self.log_section.is_expanded())
        self.act_log.triggered.connect(self.log_section.set_expanded)
        self.log_section.toggled.connect(self.act_log.setChecked)

        help_menu = menubar.addMenu("帮助")
        help_menu.addAction("使用说明", self._show_help)

        # Esc 退出放大预览（不与模态对话框冲突：对话框是独立活动窗口）
        esc = QShortcut(QKeySequence("Escape"), self)
        esc.setContext(Qt.ShortcutContext.WindowShortcut)
        esc.activated.connect(self._exit_preview_zoom)

    def _init_window_geometry(self) -> None:
        """按屏幕可用区域决定初始尺寸，避免高度超出屏幕。

        同时显式设定最小尺寸：让窗口可收缩的范围比"布局自然最小高度"更大。
        """
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        if avail is None:
            self.resize(1120, 860)
            return

        want_w, want_h = 1180, 900
        # 留出任务栏与窗口装饰的余量；小屏时按比例收缩（下限同样受屏幕约束）
        max_w = int(avail.width() * 0.94)
        max_h = avail.height() - 40
        width = min(want_w, max_w)
        width = max(width, min(720, max_w))
        height = min(want_h, max_h)
        height = max(height, min(560, max_h))
        # 显式下限：让窗口可收缩的范围远大于布局的自然最小高度
        self.setMinimumSize(720, 600)
        self.resize(width, height)

        # 仍然放不下时收起日志，进一步降低所需高度
        if self.minimumSizeHint().height() > height:
            self.log_section.set_expanded(False)

        frame = self.frameGeometry()
        frame.moveCenter(avail.center())
        self.move(frame.topLeft())

    # ------------------------------------------------------------------
    # 预览放大（Ctrl+`）
    # ------------------------------------------------------------------

    def _toggle_preview_zoom(self) -> None:
        self._set_preview_zoom(self.stack.currentIndex() != self.page_zoom)

    def _exit_preview_zoom(self) -> None:
        self._set_preview_zoom(False)

    def _set_preview_zoom(self, on: bool) -> None:
        if on == (self.stack.currentIndex() == self.page_zoom):
            return
        path = self.cmb_source.currentData() or ""
        if on:
            self.stack.setCurrentIndex(self.page_zoom)
            self.player.setVideoOutput(self.zoom_page.video)
            self.zoom_page.set_source_name(os.path.basename(path) if path else "")
            self.statusBar().showMessage("放大预览中：按 Ctrl+` 或 Esc 退出", 8000)
        else:
            # 退出放大后回到导航当前所在的功能页（通常是剪辑页）
            self.stack.setCurrentIndex(self.navbar.current_index())
            self.player.setVideoOutput(self.video_view)
            self.statusBar().showMessage("", 0)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        # 首次显示后布局才稳定，此时按策略分配一次预览/控制区的初始高度
        self.split_preview.apply_policy()

    def _is_preview_zoomed(self) -> bool:
        return self.stack.currentIndex() == self.page_zoom

    def _on_output_dir_edited(self, _text: str) -> None:
        self._output_dir_touched = True

    def _on_output_name_edited(self, _text: str) -> None:
        self._output_name_touched = True

    def _build_source_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        group = QGroupBox("源视频与预览")
        glay = QVBoxLayout(group)
        glay.setSpacing(6)

        self.cmb_source = QComboBox()
        # 切换源时重置入点/出点；探测完成回调里则不重置，避免冲掉用户已打好的点
        self.cmb_source.currentIndexChanged.connect(
            lambda _idx: self._on_source_changed(reset_marks=True)
        )
        glay.addWidget(self.cmb_source)

        src_actions = QHBoxLayout()
        self.btn_remove_source = QPushButton("移除当前源")
        self.btn_remove_source.clicked.connect(self._remove_current_source)
        src_actions.addWidget(self.btn_remove_source)
        src_actions.addStretch(1)
        glay.addLayout(src_actions)

        # ---- 预览画面（高度可拖动调整） ----
        self.preview_surface = PreviewSurface()
        self.video_view = self.preview_surface.video
        self.player.setVideoOutput(self.video_view)
        # 右上角「⤢」按钮与双击画面都能放大预览
        self.preview_surface.zoom_requested.connect(self._toggle_preview_zoom)

        # 控制区放进滚动容器：窗口变矮时控件不会被挤出可视区域
        controls = self._build_preview_controls()
        self.preview_controls = controls
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(controls)
        scroll.setMinimumHeight(88)
        self.preview_scroll = scroll

        # 分隔条尺寸变化时按策略分配：控制区最多 58%，其余给画面
        self.split_preview = PolicySplitter(
            Qt.Orientation.Vertical, second_max_ratio=0.58
        )
        self.split_preview.setObjectName("previewSplitter")
        self.split_preview.setChildrenCollapsible(False)
        self.split_preview.addWidget(self.preview_surface)
        self.split_preview.addWidget(scroll)
        # 用户手动拖过分隔条后，不再按策略自动分配
        self.split_preview.splitterMoved.connect(
            lambda *_: setattr(self.split_preview, "user_adjusted", True)
        )
        glay.addWidget(self.split_preview, 1)

        panel.layout().addWidget(group)
        return panel

    def _build_preview_controls(self) -> QWidget:
        """预览播放器下方的控制区（播放/打点/音轨/源信息）。"""
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(6)

        # 播放控制：帧/秒步进 + 播放 + 静音 + 音量
        ctl = QHBoxLayout()
        ctl.setSpacing(5)
        self.btn_frame_back = QPushButton("◀帧")
        self.btn_sec_back = QPushButton()
        self.btn_play = QPushButton("▶ 播放")
        self.btn_play.setObjectName("primary")
        self.btn_sec_fwd = QPushButton()
        self.btn_frame_fwd = QPushButton("帧▶")
        self.btn_frame_back.setToolTip("后退一帧")
        self.btn_frame_fwd.setToolTip("前进一帧")
        # 秒按钮文字在「1秒 / 10秒」之间切换：宽度先锁定成最宽那档，
        # 否则按住 Shift 时整行控件会因为文字变长而抖动
        widest = 0
        for text in ("◀1秒", "◀10秒", "1秒▶", "10秒▶"):
            self.btn_sec_fwd.setText(text)
            widest = max(widest, self.btn_sec_fwd.sizeHint().width())
        self.btn_sec_fwd.setText("")
        for btn in (self.btn_sec_back, self.btn_sec_fwd):
            btn.setFixedWidth(widest)
        for b in (self.btn_frame_back, self.btn_sec_back, self.btn_play,
                  self.btn_sec_fwd, self.btn_frame_fwd):
            ctl.addWidget(b)
        self.btn_frame_back.clicked.connect(lambda: self._step(-1))
        # 秒步进：按住 Shift 放大到 10 秒（点击瞬间再核一次修饰键，见 _sec_step）
        self.btn_sec_back.clicked.connect(lambda: self._step(-self._sec_step()))
        self.btn_sec_fwd.clicked.connect(lambda: self._step(self._sec_step()))
        self.btn_frame_fwd.clicked.connect(lambda: self._step(1))
        self.btn_play.clicked.connect(self._toggle_play)
        self.player.playbackStateChanged.connect(self._on_playback_state)

        # Shift 状态全局监听，按钮文字随按住与否切换（给"我按对了"的即时反馈）
        self.shift_watch = ShiftWatcher(self)
        self.shift_watch.changed.connect(self._apply_sec_step_labels)
        self.shift_watch.attach()
        self._apply_sec_step_labels()
        lay.addLayout(ctl)

        # 进度条与时间码合成一行：当前时刻 — 进度 — 总时长（片段剪辑用）
        self.seek_bar = QWidget()
        seek_row = QHBoxLayout(self.seek_bar)
        seek_row.setContentsMargins(0, 0, 0, 0)
        seek_row.setSpacing(8)
        self.lbl_current = QLabel("00:00:00.000")
        self.lbl_current.setObjectName("timecode")
        self.lbl_duration = QLabel("00:00:00.000")
        self.lbl_duration.setObjectName("timecode")
        self.scrub = QSlider(Qt.Orientation.Horizontal)
        self.scrub.setRange(0, 0)
        self.scrub.sliderPressed.connect(self._on_scrub_pressed)
        self.scrub.sliderReleased.connect(self._on_scrub_released)
        self.scrub.sliderMoved.connect(self._on_scrub_moved)
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)
        seek_row.addWidget(self.lbl_current)
        seek_row.addWidget(self.scrub, 1)
        seek_row.addWidget(self.lbl_duration)
        lay.addWidget(self.seek_bar)

        # 时间轴（单片截取用）：直接在轨道上拖动入点 / 出点手柄，点击或拖动轨道定位
        self.timeline_bar = QWidget()
        tl_lay = QVBoxLayout(self.timeline_bar)
        tl_lay.setContentsMargins(0, 0, 0, 0)
        tl_lay.setSpacing(2)
        tl_top = QHBoxLayout()
        tl_top.setSpacing(8)
        self.tl_current = QLabel("00:00:00.000")
        self.tl_current.setObjectName("timecode")
        self.tl_duration = QLabel("00:00:00.000")
        self.tl_duration.setObjectName("timecode")
        tl_top.addWidget(self.tl_current)
        tl_top.addStretch(1)
        tl_top.addWidget(self.tl_duration)
        tl_lay.addLayout(tl_top)
        self.timeline = RangeTimeline()
        self.timeline.seek_requested.connect(self._on_timeline_seek)
        self.timeline.range_changed.connect(self._on_timeline_range_changed)
        self.timeline.drag_started.connect(self._on_timeline_drag_started)
        tl_lay.addWidget(self.timeline)
        self.lbl_single_hint = QLabel(
            "拖动时间轴上的「入」「出」手柄设置截取范围；点击或拖动轨道定位播放位置。"
        )
        self.lbl_single_hint.setObjectName("faint")
        self.lbl_single_hint.setWordWrap(True)
        tl_lay.addWidget(self.lbl_single_hint)
        self.timeline_bar.setVisible(False)
        lay.addWidget(self.timeline_bar)

        # ---- 音频：音轨 / 输出设备（次要控件，默认收起；多音轨时自动展开）----
        audio_box = QWidget()
        audio_box.setObjectName("audioPanel")
        audio_lay = QVBoxLayout(audio_box)
        audio_lay.setContentsMargins(0, 0, 0, 0)
        audio_lay.setSpacing(6)

        track_row = QHBoxLayout()
        track_row.setSpacing(6)
        track_row.addWidget(QLabel("音轨"))
        self.cmb_audio_track = QComboBox()
        self.cmb_audio_track.setToolTip("多音轨视频可在此切换预览音轨")
        self.cmb_audio_track.setEnabled(False)
        track_row.addWidget(self.cmb_audio_track, 1)
        self.btn_mute = QPushButton("静音")
        self.btn_mute.setFixedWidth(68)
        self.btn_mute.setCheckable(False)
        self.btn_mute.setToolTip("静音/取消静音")
        self.sld_volume = QSlider(Qt.Orientation.Horizontal)
        self.sld_volume.setRange(0, 100)
        self.sld_volume.setValue(80)
        self.sld_volume.setFixedWidth(88)
        self.sld_volume.setToolTip("预览音量")
        track_row.addWidget(self.btn_mute)
        track_row.addWidget(self.sld_volume)
        audio_lay.addLayout(track_row)

        device_row = QHBoxLayout()
        device_row.setSpacing(6)
        device_row.addWidget(QLabel("输出设备"))
        self.cmb_audio_device = QComboBox()
        self.cmb_audio_device.setToolTip("选择预览声音从哪个扬声器/耳机输出")
        device_row.addWidget(self.cmb_audio_device, 1)
        audio_lay.addLayout(device_row)

        self.audio_section = CollapsibleSection(
            "音轨 / 音量 / 输出设备", audio_box, collapsed=True
        )
        lay.addWidget(self.audio_section)

        self.lbl_preview = QLabel()
        self.lbl_preview.setObjectName("faint")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setMaximumHeight(30)
        lay.addWidget(self.lbl_preview)

        self.lbl_source_info = QLabel()
        self.lbl_source_info.setObjectName("muted")
        self.lbl_source_info.setWordWrap(True)
        self.lbl_source_info.setMaximumHeight(46)
        lay.addWidget(self.lbl_source_info)

        # ---- 入点 / 出点（毫秒级时间控件 + 一键打点） ----
        inrow = QHBoxLayout()
        inrow.setSpacing(6)
        inrow.addWidget(QLabel("入点"))
        self.te_in = QTimeEdit()
        self.te_in.setDisplayFormat("HH:mm:ss.zzz")
        self.te_in.setTime(ms_to_qtime(0))
        self.te_in.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        self.btn_mark_in = QPushButton("设为入点")
        self.btn_mark_in.setToolTip("将预览当前位置设为入点")
        self.btn_mark_in.clicked.connect(lambda: self._set_mark_in())
        inrow.addWidget(self.te_in, 1)
        inrow.addWidget(self.btn_mark_in)
        lay.addLayout(inrow)

        outrow = QHBoxLayout()
        outrow.addWidget(QLabel("出点"))
        self.te_out = QTimeEdit()
        self.te_out.setDisplayFormat("HH:mm:ss.zzz")
        self.te_out.setTime(ms_to_qtime(1000))
        self.te_out.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        # 用户手动改过入点/出点后，源探测完成不再覆盖这两个值
        self.te_in.editingFinished.connect(self._on_marks_edited)
        self.te_out.editingFinished.connect(self._on_marks_edited)
        self.btn_mark_out = QPushButton("设为出点")
        self.btn_mark_out.setToolTip("将预览当前位置设为出点")
        self.btn_mark_out.clicked.connect(lambda: self._set_mark_out())
        outrow.addWidget(self.te_out, 1)
        outrow.addWidget(self.btn_mark_out)
        lay.addLayout(outrow)

        self.btn_add_clip = QPushButton("＋ 添加片段")
        self.btn_add_clip.setObjectName("primary")
        self.btn_add_clip.clicked.connect(self._add_clip)
        lay.addWidget(self.btn_add_clip)
        lay.addStretch(1)
        return box

    def _build_clip_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        group = QGroupBox("片段列表")
        glay = QVBoxLayout(group)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["#", "源文件", "入点", "出点", "片段时长", "媒体信息"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        glay.addWidget(self.table)
        panel.layout().addWidget(group)
        return panel

    def _build_output_group(self) -> QWidget:
        group = QGroupBox("输出设置")
        lay = QVBoxLayout(group)
        lay.setSpacing(7)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("输出目录"))
        self.edit_dir = QLineEdit()
        self.edit_dir.setPlaceholderText("选择输出目录…")
        self.btn_browse = QPushButton("浏览…")
        self.btn_browse.clicked.connect(self._browse_output_dir)
        row1.addWidget(self.edit_dir, 1)
        row1.addWidget(self.btn_browse)
        row1.addSpacing(6)
        self.lbl_mode = QLabel("模式")
        row1.addWidget(self.lbl_mode)
        self.cmb_mode = QComboBox()
        self.cmb_mode.setToolTip(
            "片段剪辑与单片截取可选快速/兼容模式；整片拼接始终直接流复制拼接"
        )
        self.cmb_mode.addItem("快速模式（流复制）", ExportMode.FAST)
        self.cmb_mode.addItem("兼容模式（重编码，边界精确）", ExportMode.COMPAT)
        self.cmb_mode.setMinimumWidth(190)
        row1.addWidget(self.cmb_mode)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QLabel("文件名"))
        self.edit_name = QLineEdit(DEFAULT_OUTPUT_NAME)
        self.edit_name.setMinimumWidth(140)
        row2.addWidget(self.edit_name)
        self.btn_export = QPushButton("开始导出")
        self.btn_export.setObjectName("primary")
        self.btn_export.clicked.connect(self._start_export)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self._cancel_export)
        self.btn_open_folder = QPushButton("打开输出文件夹")
        self.btn_open_folder.clicked.connect(self._open_output_folder)
        row2.addWidget(self.btn_export)
        row2.addWidget(self.btn_cancel)
        row2.addWidget(self.btn_open_folder)
        row2.addSpacing(6)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        row2.addWidget(self.progress, 1)
        self.lbl_progress = QLabel("0%")
        self.lbl_progress.setObjectName("progressText")
        self.lbl_progress.setMinimumWidth(112)
        row2.addWidget(self.lbl_progress)
        lay.addLayout(row2)
        return group

    def _build_log_group(self) -> QWidget:
        """日志区：可折叠（收起后显著降低窗口所需的最小高度）。"""
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(600)
        self.log_view.setMinimumHeight(72)
        self.log_view.setMaximumHeight(140)
        self.log_view.setFont(QFont("Consolas", 9))
        self.log_section = CollapsibleSection("日志", self.log_view, collapsed=True)
        return self.log_section

    # ------------------------------------------------------------------
    # 样式（Claude 风格：暖纸色 + 陶土橙 + 衬线标题；主题定义在 ui_kit）
    # ------------------------------------------------------------------

    def _apply_style(self) -> None:
        self.setStyleSheet(app_stylesheet())

    # ------------------------------------------------------------------
    # 输出目录 / 拖拽
    # ------------------------------------------------------------------

    def _browse_output_dir(self) -> None:
        start = self._last_output_dir or os.path.expanduser("~")
        directory = QFileDialog.getExistingDirectory(self, "选择输出目录", start)
        if directory:
            self.edit_dir.setText(directory)
            self._output_dir_touched = True
            self._last_output_dir = directory

    @staticmethod
    def _split_video_paths(raw_paths: List[str]):
        """从拖入的本地路径中筛出视频文件，返回 (视频列表, 忽略数量)。"""
        paths: List[str] = []
        skipped = 0
        for raw in raw_paths:
            p = os.path.normpath(raw) if raw else ""
            if not p:
                continue
            if not os.path.isfile(p):
                skipped += 1
                continue
            if os.path.splitext(p)[1].lower() in VIDEO_EXTS:
                paths.append(p)
            else:
                skipped += 1
        return paths, skipped

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            if self._mode == MODE_WHOLE:
                self.statusBar().showMessage("松开鼠标把视频加入整片拼接列表…")
            elif self._mode == MODE_SINGLE:
                self.statusBar().showMessage("松开鼠标导入要截取的视频…")
            else:
                self.statusBar().showMessage("松开鼠标导入视频文件…")
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.statusBar().showMessage("", 0)

    def dropEvent(self, event) -> None:  # noqa: N802
        raw_paths = [url.toLocalFile() for url in event.mimeData().urls()]
        paths, skipped = self._split_video_paths(raw_paths)
        if not paths:
            self.statusBar().showMessage("未发现可导入的视频文件", 4000)
            return
        ignored = f"，忽略 {skipped} 个非视频文件" if skipped else ""
        if self._mode == MODE_WHOLE:
            self.add_whole_videos(paths)
            self.statusBar().showMessage(
                f"已把 {len(paths)} 个视频加入整片拼接列表" + ignored, 5000
            )
        elif self._mode == MODE_SINGLE:
            # 单片截取：拖入的新视频直接选中，方便立刻在时间轴上截取
            self.add_videos(paths, select_first=True)
            self.statusBar().showMessage(
                f"已导入 {len(paths)} 个视频，已选中第一个准备截取" + ignored, 5000
            )
        else:
            self.add_videos(paths)
            self.statusBar().showMessage(
                f"已导入 {len(paths)} 个视频" + ignored, 5000
            )

    # ------------------------------------------------------------------
    # 源视频：导入与探测
    # ------------------------------------------------------------------

    def _browse_active(self) -> None:
        """文件菜单 / Ctrl+O：按当前剪辑方式打开对应的文件选择对话框。"""
        if self._mode == MODE_WHOLE:
            self._browse_whole_videos()
        elif self._mode == MODE_SINGLE:
            self._browse_videos(select_first=True)
        else:
            self._browse_videos()

    def _browse_videos(self, select_first: bool = False) -> None:
        """打开文件选择对话框，多选导入视频。"""
        start = self._last_video_dir or os.path.expanduser("~")
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择视频文件", start, VIDEO_FILTER
        )
        if not paths:
            return
        paths = [os.path.normpath(p) for p in paths]
        self._last_video_dir = os.path.dirname(paths[0])
        # 即使全部是已导入的文件，也调用以保持行为一致
        self.add_videos(paths, select_first=select_first)

    def _browse_whole_videos(self) -> None:
        """整片拼接：多选视频文件加入列表。"""
        start = self._last_video_dir or os.path.expanduser("~")
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择要拼接的视频（可多选）", start, VIDEO_FILTER
        )
        if not paths:
            return
        paths = [os.path.normpath(p) for p in paths]
        self._last_video_dir = os.path.dirname(paths[0])
        self.add_whole_videos(paths)

    def add_videos(self, paths: List[str], select_first: bool = False) -> None:
        """导入视频（供按钮与测试共用）。"""
        new_paths = []
        for path in paths:
            if path in self._sources:
                continue
            self._sources[path] = None
            self.cmb_source.addItem(f"{os.path.basename(path)}（探测中…）", path)
            new_paths.append(path)
        self._start_probe(new_paths)
        if select_first and paths:
            idx = self.cmb_source.findData(paths[0])
            if idx >= 0 and idx != self.cmb_source.currentIndex():
                self.cmb_source.setCurrentIndex(idx)
        if new_paths:
            # 输出设置始终跟随「当前源」：已有当前源时保持不动，避免和预览/导出一致性错位
            self._auto_fill_output(
                self.cmb_source.currentData() or new_paths[0],
                suffix=self._current_output_suffix(),
            )

    # ---- 整片拼接：批量加入整段视频 ----

    def add_whole_videos(self, paths: List[str]) -> None:
        """把一批视频作为整段片段加入整片拼接列表（供按钮、拖拽与测试共用）。

        - 已在列表中的同一路径自动跳过；
        - 默认按文件名自然排序（1、2、…、10）；用户手动调过顺序后，
          新加入的视频按自然顺序追加到末尾，不打扰已有排列；
        - 不逐个探测：加入后即可直接导出（只读取文件大小用于显示）。
        """
        new_clips: List[ClipItem] = []
        existing = {c.source_path for c in self._whole_clips}
        for raw in paths:
            path = os.path.normpath(raw)
            if path in existing:
                continue
            existing.add(path)
            new_clips.append(ClipItem(
                source_path=path,
                source_name=os.path.basename(path),
                start_ms=0,
                end_ms=0,
            ))
        if not new_clips:
            return
        if self._whole_custom_order:
            new_clips.sort(key=whole_clip_sort_key)
            self._whole_clips.extend(new_clips)
        else:
            self._whole_clips.extend(new_clips)
            self._whole_clips.sort(key=whole_clip_sort_key)
        self._rebuild_whole_table()
        self._refresh_summary()
        self._auto_fill_output(min(new_clips, key=whole_clip_sort_key).source_path)

    def _whole_total_size(self) -> int:
        total = 0
        for clip in self._whole_clips:
            try:
                total += os.path.getsize(clip.source_path)
            except OSError:
                pass
        return total

    def _whole_paths(self) -> List[str]:
        return [c.source_path for c in self._whole_clips]

    def _active_clips(self) -> List[ClipItem]:
        """当前剪辑方式下将要导出的片段列表。"""
        if self._mode == MODE_WHOLE:
            return self._whole_clips
        return self._clips

    def _auto_fill_output(self, reference_path: str,
                          suffix: str = OUTPUT_SUFFIX) -> None:
        """让输出目录与文件名跟随 ``reference_path``（当前源视频）。

        输出目录取源所在目录、文件名取「源名 + suffix」。用户手动编辑过的字段
        不再覆盖；同一源 + 同一后缀重复调用是幂等的（不会因为探测完成等回调
        反复重算文件名）。自动生成的文件名会避让已存在的文件。
        """
        if not reference_path:
            return
        if (reference_path == self._output_auto_path
                and suffix == self._output_auto_suffix):
            return

        source_dir = os.path.dirname(reference_path)
        if not self._output_dir_touched and source_dir:
            self.edit_dir.setText(source_dir)
            self._last_output_dir = source_dir

        if not self._output_name_touched:
            current_name = self.edit_name.text().strip()
            stem = os.path.splitext(os.path.basename(reference_path))[0]
            ext = os.path.splitext(current_name)[1] or ".mp4"
            out_dir = self.edit_dir.text().strip() or source_dir
            self.edit_name.setText(
                unique_output_filename(out_dir, stem, ext, suffix))

        self._output_auto_path = reference_path
        self._output_auto_suffix = suffix

    def _clear_auto_output(self) -> None:
        """没有源视频时清掉自动生成的输出设置（手动设置过的保留）。"""
        self._output_auto_path = ""
        self._output_auto_suffix = ""
        if not self._output_dir_touched:
            self.edit_dir.clear()
        if not self._output_name_touched:
            self.edit_name.setText(DEFAULT_OUTPUT_NAME)

    def _current_output_suffix(self) -> str:
        """当前工作方式的默认文件名后缀：单片截取用 _截取，其余用 _拼接。"""
        return SINGLE_OUTPUT_SUFFIX if self._mode == MODE_SINGLE else OUTPUT_SUFFIX

    def _start_probe(self, paths: List[str]) -> None:
        if not paths:
            return
        worker = ProbeWorker(paths, self)
        worker.probed.connect(self._on_probed)
        self._probe_workers.append(worker)
        worker.finished.connect(lambda: self._on_probe_finished(worker))
        worker.start()

    def _on_probe_finished(self, worker: ProbeWorker) -> None:
        if worker in self._probe_workers:
            self._probe_workers.remove(worker)
        worker.deleteLater()

    def _on_probed(self, path: str, media: Optional[MediaInfo], error: str) -> None:
        if media is not None:
            self._sources[path] = media
            self._source_errors.pop(path, None)
            label = f"{os.path.basename(path)}（{media.summary}）"
        else:
            self._sources[path] = None
            self._source_errors[path] = error
            label = f"{os.path.basename(path)}（探测失败）"
        idx = self.cmb_source.findData(path)
        if idx >= 0:
            self.cmb_source.setItemText(idx, label)
            self._on_source_changed()

    def _on_source_changed(self, reset_marks: bool = False) -> None:
        path = self.cmb_source.currentData()
        if not path:
            if self._mode == MODE_SINGLE:
                self.lbl_source_info.setText(
                    "把视频拖入窗口，或按 Ctrl+O 选择要截取的视频。"
                )
                self.lbl_preview.setText(
                    "导入视频后，在时间轴上拖动入点 / 出点即可截取。"
                )
            else:
                self.lbl_source_info.setText("点击「添加视频…」或把视频拖入窗口。")
                self.lbl_preview.setText("导入视频后可在此预览打点。")
            self.player.stop()
            self.player.setSource(QUrl())
            self.cmb_audio_track.blockSignals(True)
            self.cmb_audio_track.clear()
            self.cmb_audio_track.setEnabled(False)
            self.cmb_audio_track.blockSignals(False)
            self._clear_auto_output()
            self._reset_timeline()
            self._marks_user_set = False
            self._refresh_summary()
            return

        # 切换源（reset_marks=True）先清掉上一个源的打点标记：即使新源还在探测中，
        # 探测完成回调（reset_marks=False）也会按新源时长重新给出默认 0~时长 范围。
        if reset_marks:
            self._marks_user_set = False

        # 当前源变了：输出目录/文件名跟随新源（用户手动改过的字段保持不变）
        self._auto_fill_output(path, suffix=self._current_output_suffix())

        if path in self._source_errors:
            self.lbl_source_info.setText(f"探测失败：{self._source_errors[path]}")
            self.lbl_preview.setText("该文件无法识别，无法预览；仍可在确认源文件后重新导入。")
            self._reset_timeline()
            self._refresh_summary()
            return
        media = self._sources.get(path)
        if media is None:
            self.lbl_source_info.setText("正在探测媒体信息…")
            self.lbl_preview.setText("正在准备预览…")
            self._reset_timeline()
            self._refresh_summary()
            return

        lines = [
            f"时长：{media.duration_text}　分辨率：{media.resolution_text}　帧率：{media.fps:.2f}",
            f"视频：{media.video_codec or '未知'}　{media.audio_summary()}",
        ]
        if media.duration_ms > MAX_QTIME_MS:
            lines.append(
                f"注意：该视频超过 24 小时，入点/出点最多可设到 {format_ms_to_time(MAX_QTIME_MS)}。"
            )
        if media.keyframe_interval_ms >= 2000:
            lines.append(
                f"关键帧间隔约 {media.keyframe_interval_ms / 1000:.1f}s："
                "快速模式的入点会吸附到关键帧，可能有偏差，需要精确请用兼容模式。"
            )
        self.lbl_source_info.setText("\n".join(lines))

        # 预览画面按源宽高比取宽，避免被拉成又宽又扁的黑条
        self.preview_surface.set_aspect(media.width, media.height)
        # 多音轨时展开音频分区，方便切换配音
        if media.audio_stream_count > 1:
            self.audio_section.set_expanded(True)

        # 时间控件范围与源时长同步（超过 24h 的部分受 QTime 限制，需钳制避免回绕）
        cap = min(media.duration_ms, MAX_QTIME_MS)
        for te in (self.te_in, self.te_out):
            te.setMinimumTime(ms_to_qtime(0))
            te.setMaximumTime(ms_to_qtime(cap))
        # 探测完成（reset_marks=False）且用户已打过点时，只做钳制，不覆盖已有值
        if reset_marks or not self._marks_user_set:
            self.te_in.setTime(ms_to_qtime(0))
            self.te_out.setTime(ms_to_qtime(cap))
            self._marks_user_set = False
        else:
            self.te_in.setTime(ms_to_qtime(min(qtime_to_ms(self.te_in.time()), cap)))
            self.te_out.setTime(ms_to_qtime(min(qtime_to_ms(self.te_out.time()), cap)))

        # 时间轴与源时长、当前入点/出点同步
        self.timeline.set_duration(cap)
        self.tl_duration.setText(media.duration_text)
        self._sync_timeline_from_marks()
        self._sync_timeline_position(0)

        # 加载预览
        self.player.stop()
        self.cmb_audio_track.blockSignals(True)
        self.cmb_audio_track.clear()
        self.cmb_audio_track.setEnabled(False)
        self.cmb_audio_track.blockSignals(False)
        self.player.setSource(QUrl.fromLocalFile(path))
        if self._mode == MODE_SINGLE:
            self.lbl_preview.setText(
                "预览就绪：在时间轴上拖动「入」「出」手柄，或播放定位后点「设为入点/出点」。"
            )
        else:
            self.lbl_preview.setText("预览就绪：播放或拖到目标位置后点「设为入点/出点」。")
        self._refresh_summary()

    def _remove_current_source(self) -> None:
        path = self.cmb_source.currentData()
        if not path:
            return
        # 只有片段剪辑的列表依赖源保持在列表中；单片截取不依赖片段列表
        if self._mode == MODE_CLIP:
            for clip in self._clips:
                if clip.source_path == path:
                    QMessageBox.warning(
                        self, "无法移除",
                        "该源视频仍有片段在列表中，请先删除相关片段。",
                    )
                    return
        self._sources.pop(path, None)
        self._source_errors.pop(path, None)
        # 移除当前源视为结束这一个视频的处理：输出设置回到「自动跟随」，
        # 之后导入/切到下一个视频时目录与文件名会跟着新源更新，不再残留旧文件名。
        self._output_dir_touched = False
        self._output_name_touched = False
        self._output_auto_path = ""
        self._output_auto_suffix = ""
        idx = self.cmb_source.currentIndex()
        self.cmb_source.blockSignals(True)
        self.cmb_source.removeItem(idx)
        self.cmb_source.blockSignals(False)
        self._on_source_changed(reset_marks=True)

    # ------------------------------------------------------------------
    # 预览播放器
    # ------------------------------------------------------------------

    def _current_media(self) -> Optional[MediaInfo]:
        path = self.cmb_source.currentData()
        return self._sources.get(path) if path else None

    def _toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            # 已播到结尾再次点击：从头播放
            if self.player.duration() > 0 and self.player.position() >= self.player.duration() - 30:
                self.player.setPosition(0)
            self.player.play()

    def _on_playback_state(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setText("⏸ 暂停" if playing else "▶ 播放")

    def _shift_active(self) -> bool:
        """Shift 步进是否生效：全局监听状态 或 点击瞬间的真实修饰键。

        两者取"或"是有意的：监听负责驱动按钮文字（不需要焦点），
        而真实修饰键负责"按下去真按到了"这一事实——万一监听漏了
        （例如按下 Shift 的同时窗口切走再切回），动作仍然正确。
        """
        if self.shift_watch.is_down():
            return True
        return bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier
        )

    def _sec_step(self) -> int:
        """当前秒步进：按住 Shift 时 10 秒，否则 1 秒。"""
        return STEP_SEC_FAST_MS if self._shift_active() else STEP_SEC_MS

    def _apply_sec_step_labels(self, *_args) -> None:
        """按钮文字/提示跟当前 Shift 状态一致。"""
        fast = self._shift_active()
        seconds = (STEP_SEC_FAST_MS if fast else STEP_SEC_MS) // 1000
        other = (STEP_SEC_MS if fast else STEP_SEC_FAST_MS) // 1000
        self.btn_sec_back.setText(f"◀{seconds}秒")
        self.btn_sec_fwd.setText(f"{seconds}秒▶")
        self.btn_sec_back.setToolTip(f"后退 {seconds} 秒（按住 Shift 改为 {other} 秒）")
        self.btn_sec_fwd.setToolTip(f"前进 {seconds} 秒（按住 Shift 改为 {other} 秒）")

    def _step(self, delta_ms: int) -> None:
        if self.player.duration() <= 0:
            return
        self.player.pause()
        if abs(delta_ms) == 1:
            # 帧步进：按源帧率换算一帧毫秒数
            media = self._current_media()
            fps = media.fps if media and media.fps > 0 else 30.0
            delta_ms = max(1, round(1000.0 / fps)) if delta_ms == 1 else -max(
                1, round(1000.0 / fps))
        target = max(0, min(self.player.duration(), self.player.position() + delta_ms))
        self.player.setPosition(target)

    def _on_position_changed(self, pos: int) -> None:
        self.lbl_current.setText(format_ms_to_time(pos))
        self._sync_timeline_position(pos)
        if not self._scrubbing:
            self.scrub.setValue(pos)

    def _on_duration_changed(self, dur: int) -> None:
        self.scrub.setRange(0, max(0, dur))
        self.lbl_duration.setText(format_ms_to_time(dur))
        if dur > 0:
            self.tl_duration.setText(format_ms_to_time(dur))
            if self.timeline.duration_ms() <= 0:
                self.timeline.set_duration(min(dur, MAX_QTIME_MS))

    def _on_scrub_pressed(self) -> None:
        self._scrubbing = True
        self.player.pause()

    def _on_scrub_moved(self, pos: int) -> None:
        self.lbl_current.setText(format_ms_to_time(pos))

    def _on_scrub_released(self) -> None:
        self.player.setPosition(self.scrub.value())
        self._scrubbing = False

    # ---- 时间轴（单片截取）：拖动入点/出点、点击定位 ----

    def _sync_timeline_from_marks(self) -> None:
        self.timeline.set_range(
            qtime_to_ms(self.te_in.time()), qtime_to_ms(self.te_out.time())
        )

    def _sync_timeline_position(self, pos: int) -> None:
        pos = max(0, int(pos))
        self.tl_current.setText(format_ms_to_time(pos))
        self.timeline.set_position(pos)

    def _reset_timeline(self) -> None:
        self.timeline.set_duration(0)
        self.timeline.set_range(0, 0)
        self.timeline.set_position(0)
        self.tl_current.setText(format_ms_to_time(0))
        self.tl_duration.setText(format_ms_to_time(0))

    def _on_timeline_drag_started(self) -> None:
        """开始拖动时间轴时暂停播放，避免播放位置与手柄拖动互相干扰。"""
        try:
            self.player.pause()
        except Exception:  # noqa: BLE001
            pass

    def _on_timeline_seek(self, ms: int) -> None:
        target = max(0, int(ms))
        if self.player.duration() > 0:
            target = min(target, self.player.duration())
            self.player.pause()
            self.player.setPosition(target)
        self._sync_timeline_position(target)

    def _on_timeline_range_changed(self, start_ms: int, end_ms: int) -> None:
        """拖动时间轴入点/出点手柄：同步到毫秒级时间控件并刷新提示与导出按钮。"""
        self._marks_user_set = True
        self.timeline.set_range(start_ms, end_ms)
        for te, ms in ((self.te_in, start_ms), (self.te_out, end_ms)):
            te.blockSignals(True)
            te.setTime(ms_to_qtime(ms))
            te.blockSignals(False)
        self._refresh_summary()

    def _on_player_error(self, error, message) -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        self.lbl_preview.setText(
            "无法预览该文件（系统解码器可能不支持此格式）。不影响导出，"
            "仍可直接在下方时间控件中输入入点/出点。"
        )

    # ---- 预览音频：音轨 / 输出设备 / 音量 ----

    @staticmethod
    def _track_label(index: int, meta) -> str:
        parts = [f"音轨 {index + 1}"]
        try:
            lang = meta.value(QMediaMetaData.Key.Language)
            if lang is not None:
                name = QLocale.languageToString(lang)
                if name and "Unspecified" not in name:
                    parts.append(name)
            title = meta.value(QMediaMetaData.Key.Title)
            if title:
                parts.append(str(title))
        except Exception:
            pass
        return " · ".join(parts)

    def _on_player_tracks_changed(self) -> None:
        """源加载完成后刷新音轨列表，并确保至少激活一条音轨。"""
        tracks = self.player.audioTracks()
        combo = self.cmb_audio_track
        combo.blockSignals(True)
        combo.clear()
        for i, meta in enumerate(tracks):
            combo.addItem(self._track_label(i, meta), i)
        combo.setEnabled(len(tracks) > 1)
        if len(tracks) > 1:
            self.audio_section.set_expanded(True)
        active = self.player.activeAudioTrack()
        if tracks:
            if active < 0:
                # 部分后端（尤其多音轨文件）不会自动激活音轨，需显式选择
                self.player.setActiveAudioTrack(0)
                active = 0
            if combo.findData(active) >= 0:
                combo.setCurrentIndex(combo.findData(active))
        combo.blockSignals(False)
        if not tracks and self.player.source().isValid():
            self.lbl_preview.setText("此视频没有音轨，预览将静音；导出时可正常处理画面。")

    def _sync_track_selector(self) -> None:
        active = self.player.activeAudioTrack()
        if active < 0:
            return
        idx = self.cmb_audio_track.findData(active)
        if idx >= 0 and self.cmb_audio_track.currentIndex() != idx:
            self.cmb_audio_track.blockSignals(True)
            self.cmb_audio_track.setCurrentIndex(idx)
            self.cmb_audio_track.blockSignals(False)

    def _on_track_chosen(self, idx: int) -> None:
        if idx < 0:
            return
        track_index = self.cmb_audio_track.itemData(idx)
        if track_index is not None and track_index != self.player.activeAudioTrack():
            self.player.setActiveAudioTrack(track_index)

    def _refresh_audio_devices(self) -> None:
        combo = self.cmb_audio_device
        combo.blockSignals(True)
        combo.clear()
        current = self.audio_output.device()
        current_id = bytes(current.id()) if current is not None else None
        select = 0
        for i, dev in enumerate(QMediaDevices.audioOutputs()):
            label = dev.description()
            if dev.isDefault():
                label += "（默认）"
            combo.addItem(label, dev)
            if dev.isDefault() or bytes(dev.id()) == current_id:
                select = i
        if combo.count():
            combo.setCurrentIndex(select)
        combo.blockSignals(False)

    def _on_device_chosen(self, idx: int) -> None:
        if idx < 0:
            return
        dev = self.cmb_audio_device.itemData(idx)
        if not isinstance(dev, QAudioDevice):
            return
        current = self.audio_output.device()
        if current is None or bytes(dev.id()) != bytes(current.id()):
            self.audio_output.setDevice(dev)

    def _toggle_mute(self) -> None:
        self.audio_output.setMuted(not self.audio_output.isMuted())

    def _on_muted_changed(self, muted: bool) -> None:
        self.btn_mute.setText("取消静音" if muted else "静音")
        self.btn_mute.setToolTip("取消静音" if muted else "静音预览")

    def _on_volume_slider(self, val: int) -> None:
        target = val / 100.0
        if abs(self.audio_output.volume() - target) > 0.005:
            self.audio_output.setVolume(target)

    def _on_volume_changed(self, vol: float) -> None:
        val = int(round(vol * 100))
        if self.sld_volume.value() != val:
            self.sld_volume.blockSignals(True)
            self.sld_volume.setValue(val)
            self.sld_volume.blockSignals(False)

    def _on_marks_edited(self) -> None:
        """用户手动编辑了入点/出点：同步时间轴，此后不再被自动重置覆盖。"""
        self._marks_user_set = True
        self._sync_timeline_from_marks()
        self._refresh_summary()

    def _set_mark_in(self, ms: Optional[int] = None) -> None:
        if ms is None:
            if self.player.duration() <= 0:
                return
            ms = self.player.position()
        self._marks_user_set = True
        self.te_in.setTime(ms_to_qtime(ms))
        self._sync_timeline_from_marks()
        self._refresh_summary()

    def _set_mark_out(self, ms: Optional[int] = None) -> None:
        if ms is None:
            if self.player.duration() <= 0:
                return
            ms = self.player.position()
        self._marks_user_set = True
        self.te_out.setTime(ms_to_qtime(ms))
        self._sync_timeline_from_marks()
        self._refresh_summary()

    # ------------------------------------------------------------------
    # 片段：添加 / 编辑 / 删除 / 排序
    # ------------------------------------------------------------------

    def _add_clip(self) -> None:
        path = self.cmb_source.currentData()
        if not path:
            QMessageBox.warning(self, "未选择源", "请先导入并选择一个源视频。")
            return
        if path in self._source_errors:
            QMessageBox.warning(self, "源不可用", f"该源视频探测失败：\n{self._source_errors[path]}")
            return
        media = self._sources.get(path)
        if media is None:
            QMessageBox.warning(self, "正在探测", "该源视频仍在探测中，请稍候。")
            return
        start = qtime_to_ms(self.te_in.time())
        end = qtime_to_ms(self.te_out.time())
        if start >= end:
            QMessageBox.warning(self, "时间范围错误", "入点必须早于出点。")
            return
        if end > media.duration_ms:
            QMessageBox.warning(
                self, "超出源时长",
                f"出点 {format_ms_to_time(end)} 超过源视频时长 {media.duration_text}。",
            )
            return

        clip = ClipItem(
            source_path=path,
            source_name=os.path.basename(path),
            start_ms=start,
            end_ms=end,
            media=media,
        )
        self._clips.append(clip)
        self._insert_row(len(self._clips) - 1, clip)
        self._refresh_sequence()
        self._refresh_summary()

        # 连续打点便利：添加后入点自动跳到当前出点
        self.te_in.setTime(ms_to_qtime(end))
        self._marks_user_set = True
        self._sync_timeline_from_marks()

    def _insert_row(self, row: int, clip: ClipItem) -> None:
        self.table.insertRow(row)
        seq = QTableWidgetItem()
        seq.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 0, seq)
        self.table.setItem(row, 1, QTableWidgetItem(clip.source_name))
        self._set_time_item(row, 2, clip.start_ms)
        self._set_time_item(row, 3, clip.end_ms)
        dur = QTableWidgetItem(clip.duration_text)
        dur.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, 4, dur)
        summary = QTableWidgetItem(clip.media.summary if clip.media else "")
        self.table.setItem(row, 5, summary)

    def _set_time_item(self, row: int, col: int, ms: int) -> None:
        item = QTableWidgetItem(format_ms_to_time(ms))
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, col, item)

    def _refresh_sequence(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            item.setText(str(row + 1))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

    def _on_cell_double_clicked(self, row: int, col: int) -> None:
        if col not in (2, 3):
            return
        clip = self._clips[row]
        is_in = col == 2
        current_ms = clip.start_ms if is_in else clip.end_ms
        max_ms = clip.media.duration_ms if clip.media else 24 * 3600_000
        dlg = TimeEditDialog(self, f"编辑{'入点' if is_in else '出点'}", current_ms, max_ms)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new_ms = dlg.value_ms()
        if is_in:
            if new_ms >= clip.end_ms:
                QMessageBox.warning(self, "时间范围错误", "入点必须早于出点。")
                return
            clip.start_ms = new_ms
        else:
            if new_ms <= clip.start_ms:
                QMessageBox.warning(self, "时间范围错误", "出点必须晚于入点。")
                return
            if clip.media and new_ms > clip.media.duration_ms:
                QMessageBox.warning(
                    self, "超出源时长",
                    f"出点不能超过源视频时长 {clip.media.duration_text}。",
                )
                return
            clip.end_ms = new_ms
        self._set_time_item(row, 2, clip.start_ms)
        self._set_time_item(row, 3, clip.end_ms)
        self.table.item(row, 4).setText(clip.duration_text)
        self._refresh_summary()

    def _delete_selected(self) -> None:
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()},
                      reverse=True)
        if not rows:
            QMessageBox.information(self, "未选择", "请先选中要删除的片段（可多选）。")
            return
        for row in rows:
            del self._clips[row]
        self._rebuild_table()
        self._refresh_summary()

    def _move_selected(self, delta: int) -> None:
        rows = self.table.selectionModel().selectedRows()
        if len(rows) != 1:
            QMessageBox.information(self, "未选择", "请选中一个片段后再移动。")
            return
        row = rows[0].row()
        new_row = row + delta
        if not (0 <= new_row < len(self._clips)):
            return
        self._clips[row], self._clips[new_row] = self._clips[new_row], self._clips[row]
        # 表格按 _clips 全量重绘：避免"内部顺序已变、表格没动"的错位
        # （QTableWidget.insertRow 会改变后续行下标，逐格搬移极易漏同步）
        self._rebuild_table()
        self.table.selectRow(new_row)
        self._refresh_summary()

    def _rebuild_table(self) -> None:
        """按 self._clips 重建整个表格（单一数据源，避免双份状态不同步）。"""
        self.table.setRowCount(0)
        for i, clip in enumerate(self._clips):
            self._insert_row(i, clip)
        self._refresh_sequence()

    # ------------------------------------------------------------------
    # 整片拼接列表：表格展示 / 探测回填 / 排序与拖拽重排
    # ------------------------------------------------------------------

    def _set_whole_row(self, row: int, clip: ClipItem) -> None:
        seq = QTableWidgetItem(str(row + 1))
        seq.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        name = QTableWidgetItem(clip.source_name)
        name.setToolTip(clip.source_path)
        try:
            size = os.path.getsize(clip.source_path)
            size_text = format_file_size(size)
            size_tip = f"{size:,} 字节"
        except OSError:
            size_text = "—"
            size_tip = "文件不存在或无法读取"
        size_item = QTableWidgetItem(size_text)
        size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        size_item.setToolTip(size_tip)
        self.whole_table.setItem(row, 0, seq)
        self.whole_table.setItem(row, 1, name)
        self.whole_table.setItem(row, 2, size_item)

    def _rebuild_whole_table(self) -> None:
        """按 self._whole_clips 重建整片拼接表格（列表顺序即拼接顺序）。"""
        self.whole_table.setRowCount(0)
        for i, clip in enumerate(self._whole_clips):
            self.whole_table.insertRow(i)
            self._set_whole_row(i, clip)

    def _on_whole_files_dropped(self, raw_paths: List[str]) -> None:
        paths, skipped = self._split_video_paths(raw_paths)
        if not paths:
            self.statusBar().showMessage("未发现可导入的视频文件", 4000)
            return
        self.add_whole_videos(paths)
        ignored = f"，忽略 {skipped} 个非视频文件" if skipped else ""
        self.statusBar().showMessage(
            f"已把 {len(paths)} 个视频加入整片拼接列表" + ignored, 5000
        )

    def _select_whole_rows(self, rows: List[int]) -> None:
        model = self.whole_table.selectionModel()
        valid = [r for r in rows if 0 <= r < self.whole_table.rowCount()]
        model.clearSelection()
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        for r in valid:
            model.select(self.whole_table.model().index(r, 0), flags)
        if valid:
            self.whole_table.scrollToItem(self.whole_table.item(max(valid), 0))

    def _on_whole_reorder(self, rows: List[int], insert_at: int) -> None:
        """拖拽重排：把选中的行整块移动到 insert_at 位置，再重建表格。"""
        valid = sorted({r for r in rows if 0 <= r < len(self._whole_clips)})
        if not valid:
            return
        selected = set(valid)
        moved = [self._whole_clips[r] for r in valid]
        remaining = [c for i, c in enumerate(self._whole_clips) if i not in selected]
        target = insert_at - sum(1 for r in valid if r < insert_at)
        target = max(0, min(len(remaining), target))
        new_order = remaining[:target] + moved + remaining[target:]
        if new_order == self._whole_clips:
            self._select_whole_rows(list(range(target, target + len(moved))))
            return
        self._whole_clips = new_order
        self._whole_custom_order = True
        self._rebuild_whole_table()
        self._select_whole_rows(list(range(target, target + len(moved))))
        self._refresh_summary()

    def _whole_move_selected(self, delta: int) -> None:
        """整片拼接列表：选中行整体上移/下移一位。"""
        rows = sorted({idx.row() for idx in
                       self.whole_table.selectionModel().selectedRows()})
        if not rows:
            QMessageBox.information(self, "未选择", "请先选中要移动的视频（可多选）。")
            return
        n = len(self._whole_clips)
        if not n:
            return
        if delta < 0:
            if rows[0] == 0:
                return
            for r in rows:
                self._whole_clips[r - 1], self._whole_clips[r] = (
                    self._whole_clips[r], self._whole_clips[r - 1])
            new_rows = [r - 1 for r in rows]
        else:
            if rows[-1] >= n - 1:
                return
            for r in reversed(rows):
                self._whole_clips[r + 1], self._whole_clips[r] = (
                    self._whole_clips[r], self._whole_clips[r + 1])
            new_rows = [r + 1 for r in rows]
        self._whole_custom_order = True
        self._rebuild_whole_table()
        self._select_whole_rows(new_rows)
        self._refresh_summary()

    def _whole_delete_selected(self) -> None:
        rows = sorted({idx.row() for idx in
                       self.whole_table.selectionModel().selectedRows()}, reverse=True)
        if not rows:
            QMessageBox.information(self, "未选择", "请先选中要删除的视频（可多选）。")
            return
        for row in rows:
            if 0 <= row < len(self._whole_clips):
                self._whole_clips.pop(row)
        if not self._whole_clips:
            self._whole_custom_order = False
        self._rebuild_whole_table()
        self._refresh_summary()

    def _whole_clear_list(self) -> None:
        n = len(self._whole_clips)
        if not n:
            return
        answer = QMessageBox.question(
            self, "清空列表",
            f"确定清空整片拼接列表中的 {n} 个视频吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._whole_clips.clear()
        self._whole_custom_order = False
        self._rebuild_whole_table()
        self._refresh_summary()

    def _whole_sort_by_name(self) -> None:
        """按文件名自然排序（放弃手动顺序），重置为默认排序模式。"""
        if len(self._whole_clips) > 1:
            self._whole_clips.sort(key=whole_clip_sort_key)
        self._whole_custom_order = False
        self._rebuild_whole_table()
        self._refresh_summary()
        self.statusBar().showMessage("已按文件名自然排序（1、2、…、10）", 4000)

    def _refresh_summary(self) -> None:
        total = sum(c.duration_ms for c in self._clips)
        self.lbl_total.setText(f"片段 {len(self._clips)} 个 · 总时长 {format_ms_to_time(total)}")
        n = len(self._whole_clips)
        if n == 0:
            self.lbl_whole_total.setText("视频 0 个")
        else:
            self.lbl_whole_total.setText(
                f"视频 {n} 个 · 共 {format_file_size(self._whole_total_size())}")
        self._update_single_hint()
        self._update_export_buttons()

    def _single_ready(self) -> bool:
        """单片截取是否具备导出条件：源可用、探测完成、入点早于出点且在源时长内。"""
        path = self.cmb_source.currentData()
        if not path or path in self._source_errors:
            return False
        media = self._sources.get(path)
        if media is None:
            return False
        start = qtime_to_ms(self.te_in.time())
        end = qtime_to_ms(self.te_out.time())
        return 0 <= start < end <= media.duration_ms

    def _update_single_hint(self) -> None:
        """单片截取页的截取范围/时长/模式提示。"""
        if self._mode != MODE_SINGLE:
            return
        path = self.cmb_source.currentData()
        if not path:
            self.lbl_single_hint.setText(
                "拖动时间轴上的「入」「出」手柄设置截取范围；点击或拖动轨道定位播放位置。"
            )
            return
        media = self._sources.get(path)
        if media is None:
            self.lbl_single_hint.setText("正在探测媒体信息，完成后即可在时间轴上截取…")
            return
        start = qtime_to_ms(self.te_in.time())
        end = qtime_to_ms(self.te_out.time())
        if start >= end:
            self.lbl_single_hint.setText(
                "入点必须早于出点：请拖动时间轴手柄或修改下方入点/出点时间码。"
            )
            return
        mode_text = (
            "快速模式（流复制，不重新编码）"
            if self.cmb_mode.currentData() == ExportMode.FAST
            else "兼容模式（重编码，边界精确）"
        )
        self.lbl_single_hint.setText(
            f"截取范围 {format_ms_to_time(start)} → {format_ms_to_time(end)}"
            f"　·　时长 {format_ms_to_time(end - start)}　·　{mode_text}"
            "　·　拖动「入」「出」手柄可继续微调"
        )

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------

    def _update_export_buttons(self) -> None:
        exporting = self._exporting
        for w in (self.btn_add_video, self.btn_delete, self.btn_up, self.btn_down,
                  self.btn_remove_source, self.btn_browse, self.edit_dir,
                  self.edit_name, self.cmb_mode, self.cmb_source,
                  self.te_in, self.te_out, self.btn_mark_in, self.btn_mark_out,
                  self.btn_add_clip, self.video_view, self.scrub,
                  self.btn_frame_back, self.btn_sec_back, self.btn_sec_fwd,
                  self.btn_frame_fwd, self.btn_play, self.timeline,
                  self.mode_bar, self.whole_table, self.btn_whole_add,
                  self.btn_whole_delete, self.btn_whole_up, self.btn_whole_down,
                  self.btn_whole_sort, self.btn_whole_clear):
            w.setEnabled(not exporting)
        if self._mode == MODE_SINGLE:
            can_export = self._single_ready()
        else:
            can_export = bool(self._active_clips())
        self.btn_export.setEnabled(can_export and not exporting)
        self.btn_cancel.setEnabled(exporting)

    def _start_export(self) -> None:
        if self._exporting:
            return
        if self._mode == MODE_WHOLE:
            self._start_whole_export()
            return
        if self._mode == MODE_SINGLE:
            self._start_single_export()
            return
        clips = self._clips
        if not clips:
            QMessageBox.warning(self, "空项目", "请先添加至少一个片段。")
            return
        directory = self.edit_dir.text().strip()
        filename = self.edit_name.text().strip()
        if not directory or not os.path.isdir(directory):
            QMessageBox.warning(self, "输出目录无效", "请选择有效的输出目录。")
            return
        if not filename:
            QMessageBox.warning(self, "文件名无效", "请填写输出文件名。")
            return
        if os.path.splitext(filename)[1].lower() not in (
                ".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm", ".flv"):
            QMessageBox.warning(
                self, "文件名无效",
                "文件名需包含受支持的扩展名（.mp4 / .mkv / .mov / .avi / .ts / .webm / .flv）。",
            )
            return

        mode = self.cmb_mode.currentData()

        if mode == ExportMode.FAST:
            ok, reasons = validate_fast_mode(clips)
            if not ok:
                answer = QMessageBox.question(
                    self, "快速模式不可行",
                    "当前片段不满足快速模式（流复制拼接）的条件：\n\n"
                    + "\n".join(f"• {r}" for r in reasons)
                    + "\n\n建议切换到兼容模式（统一重编码后拼接）。是否切换？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if answer == QMessageBox.StandardButton.Yes:
                    self.cmb_mode.setCurrentIndex(
                        self.cmb_mode.findData(ExportMode.COMPAT))
                    mode = ExportMode.COMPAT
                else:
                    return

        output_path = os.path.join(directory, filename)
        overwrite = False
        if os.path.exists(output_path):
            answer = QMessageBox.question(
                self, "输出文件已存在",
                f"输出文件已存在：\n{output_path}\n\n是否覆盖？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            overwrite = True

        project = Project(
            clips=list(clips),
            output=OutputSettings(directory=directory, filename=filename, mode=mode),
        )
        self._begin_project_export(project, overwrite, "===== 开始导出 =====")

    def _begin_project_export(self, project: Project, overwrite: bool,
                              title: str) -> None:
        """统一启动「片段列表 → Project」的导出任务（片段剪辑与单片截取共用）。"""
        self._exporting = True
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.lbl_progress.setText("0%")
        self.log_view.clear()
        self.log_section.set_expanded(True)  # 导出时确保日志可见
        self.log_view.appendPlainText(title)
        self.btn_open_folder.setEnabled(False)
        self._update_export_buttons()
        self.statusBar().showMessage("正在导出…")

        worker = ExportWorker(project, overwrite=overwrite, parent=self)
        worker.progress.connect(self._on_export_progress)
        worker.log.connect(self._on_export_log)
        worker.finished_export.connect(self._on_export_finished)
        self._export_worker = worker
        worker.start()

    def _start_single_export(self) -> None:
        """单片截取导出：当前源 + 当前入点/出点直接作为一个片段导出，无需添加片段。"""
        path = self.cmb_source.currentData()
        if not path:
            QMessageBox.warning(self, "未选择源", "请先导入要截取的视频。")
            return
        if path in self._source_errors:
            QMessageBox.warning(
                self, "源不可用", f"该源视频探测失败：\n{self._source_errors[path]}"
            )
            return
        media = self._sources.get(path)
        if media is None:
            QMessageBox.warning(self, "正在探测", "该源视频仍在探测中，请稍候。")
            return
        start = qtime_to_ms(self.te_in.time())
        end = qtime_to_ms(self.te_out.time())
        if start >= end:
            QMessageBox.warning(self, "时间范围错误", "入点必须早于出点。")
            return
        if end > media.duration_ms:
            QMessageBox.warning(
                self, "超出源时长",
                f"出点 {format_ms_to_time(end)} 超过源视频时长 {media.duration_text}。",
            )
            return

        directory = self.edit_dir.text().strip()
        filename = self.edit_name.text().strip()
        if not directory or not os.path.isdir(directory):
            QMessageBox.warning(self, "输出目录无效", "请选择有效的输出目录。")
            return
        if not filename:
            QMessageBox.warning(self, "文件名无效", "请填写输出文件名。")
            return
        if os.path.splitext(filename)[1].lower() not in (
                ".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm", ".flv"):
            QMessageBox.warning(
                self, "文件名无效",
                "文件名需包含受支持的扩展名（.mp4 / .mkv / .mov / .avi / .ts / .webm / .flv）。",
            )
            return

        clip = ClipItem(
            source_path=path,
            source_name=os.path.basename(path),
            start_ms=start,
            end_ms=end,
            media=media,
        )
        mode = self.cmb_mode.currentData()
        if mode == ExportMode.FAST:
            ok, reasons = validate_fast_mode([clip])
            if not ok:
                answer = QMessageBox.question(
                    self, "快速模式不可行",
                    "当前片段不满足快速模式（流复制）的条件：\n\n"
                    + "\n".join(f"• {r}" for r in reasons)
                    + "\n\n建议切换到兼容模式（重编码）。是否切换？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if answer == QMessageBox.StandardButton.Yes:
                    self.cmb_mode.setCurrentIndex(
                        self.cmb_mode.findData(ExportMode.COMPAT))
                    mode = ExportMode.COMPAT
                else:
                    return

        output_path = os.path.join(directory, filename)
        overwrite = False
        if os.path.exists(output_path):
            answer = QMessageBox.question(
                self, "输出文件已存在",
                f"输出文件已存在：\n{output_path}\n\n是否覆盖？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            overwrite = True

        project = Project(
            clips=[clip],
            output=OutputSettings(directory=directory, filename=filename, mode=mode),
        )
        self._begin_project_export(project, overwrite, "===== 开始单片截取 =====")

    def _start_whole_export(self) -> None:
        """整片拼接导出：不探测、不重编码，直接 concat 清单 + 流复制一次拼完。"""
        paths = self._whole_paths()
        if not paths:
            QMessageBox.warning(self, "空项目", "请先添加至少一个视频。")
            return
        directory = self.edit_dir.text().strip()
        filename = self.edit_name.text().strip()
        if not directory or not os.path.isdir(directory):
            QMessageBox.warning(self, "输出目录无效", "请选择有效的输出目录。")
            return
        if not filename:
            QMessageBox.warning(self, "文件名无效", "请填写输出文件名。")
            return
        if os.path.splitext(filename)[1].lower() not in (
                ".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm", ".flv"):
            QMessageBox.warning(
                self, "文件名无效",
                "文件名需包含受支持的扩展名（.mp4 / .mkv / .mov / .avi / .ts / .webm / .flv）。",
            )
            return
        output_path = os.path.join(directory, filename)
        overwrite = False
        if os.path.exists(output_path):
            answer = QMessageBox.question(
                self, "输出文件已存在",
                f"输出文件已存在：\n{output_path}\n\n是否覆盖？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            overwrite = True

        self._exporting = True
        self.progress.setRange(0, 0)  # 直接拼接没有总时长可算，显示忙碌动画
        self.lbl_progress.setText("直接拼接中…")
        self.log_view.clear()
        self.log_section.set_expanded(True)
        self.log_view.appendPlainText("===== 开始整片直接拼接 =====")
        self.btn_open_folder.setEnabled(False)
        self._update_export_buttons()
        self.statusBar().showMessage("正在直接拼接…")

        worker = ExportWorker(
            overwrite=overwrite, parent=self,
            direct_paths=paths, output_path=output_path,
        )
        worker.progress.connect(self._on_export_progress)
        worker.log.connect(self._on_export_log)
        worker.finished_export.connect(self._on_export_finished)
        self._export_worker = worker
        worker.start()

    def _on_export_progress(self, percent: float, stage: str) -> None:
        if self.progress.maximum() == 0:
            # 整片直接拼接：进度条为忙碌动画，不按百分比覆盖
            self.lbl_progress.setText(f"直接拼接中… · {stage}")
            return
        value = int(round(percent))
        self.progress.setValue(value)
        self.lbl_progress.setText(f"{value}% · {stage}")
        self.statusBar().showMessage(f"正在导出：{stage}（{value}%）")

    def _on_export_log(self, text: str) -> None:
        self.log_view.appendPlainText(text)

    def _on_export_finished(self, status: str, message: str, output_path: str) -> None:
        self._exporting = False
        self.progress.setRange(0, 100)  # 整片直接拼接用忙碌模式，收尾恢复百分比
        self._update_export_buttons()

        if status == STATUS_SUCCESS:
            self.progress.setValue(100)
            self.lbl_progress.setText("100% · 完成")
            self.btn_open_folder.setEnabled(True)
            self.statusBar().showMessage("导出成功")
            QMessageBox.information(self, "导出成功", message)
        elif status == STATUS_CANCELLED:
            self.progress.setValue(0)
            self.lbl_progress.setText("0%")
            self.statusBar().showMessage("导出已取消")
            QMessageBox.information(self, "已取消", "导出已取消，临时文件已清理。")
        else:
            self.progress.setValue(0)
            self.lbl_progress.setText("0%")
            self.statusBar().showMessage("导出失败")
            QMessageBox.critical(self, "导出失败", message)

        self.log_view.appendPlainText(f"===== {message} =====")
        self._export_worker = None

    def _cancel_export(self) -> None:
        if self._export_worker is not None:
            self.statusBar().showMessage("正在取消…")
            self.log_view.appendPlainText("[用户] 请求取消导出…")
            self._export_worker.cancel()

    def _open_output_folder(self) -> None:
        directory = self.edit_dir.text().strip()
        if directory and os.path.isdir(directory):
            os.startfile(directory)  # type: ignore[attr-defined]  # Windows

    # ------------------------------------------------------------------
    # 帮助 / 关闭
    # ------------------------------------------------------------------

    def _show_help(self) -> None:
        QMessageBox.information(
            self, "使用说明",
            "1. 点击「添加视频…」或直接把视频拖入窗口；\n"
            "2. 在左侧选择源视频，用预览播放器定位到目标位置：\n"
            "   可播放/暂停、拖动进度条、按「◀1秒 / 1秒▶」粗调、「◀帧 / 帧▶」精调；\n"
            "   点击「设为入点」「设为出点」完成打点，也可直接在时间控件里用"
            "键盘或滚轮修改（时:分:秒.毫秒）；\n"
            "3. 点击「＋ 添加片段」，同一源可添加多个不连续区间；"
            "添加后入点会自动跳到当前出点，方便连续打点；\n"
            "4. 双击片段行中的入点/出点可修改；用「删除/上移/下移」整理顺序；\n"
            "5. 选择输出目录与文件名，选择模式后点击「开始导出」；\n"
            "6. 导出中可随时「取消」，临时文件会被清理。\n"
            "7. 输出设置默认跟随当前源：切换源视频、移除当前源后或导入下一个视频时，\n"
            "   未手动修改过的目录与文件名会自动换成新源对应的值；「移除当前源」会把\n"
            "   输出设置恢复为自动跟随（没有剩余源时清空）。\n\n"
            "单片截取（剪辑页顶部切到「单片截取」）：\n"
            "• 导入/拖入一个视频（多条时在「源视频」下拉切换，拖入的新视频会自动选中）；\n"
            "• 直接在播放时间轴上拖动橙色「入」/深色「出」手柄设置截取范围，\n"
            "  点击或拖动轨道可定位播放位置；也可用 ◀1秒/1秒▶ 步进按钮（按住 Shift 变 10 秒）\n"
            "  或逐帧按钮定位后点「设为入点/出点」，或直接修改下方毫秒时间码；\n"
            "• 不需要「添加片段」：设好范围后直接点「开始导出」。默认快速模式（流复制，\n"
            "  不重新编码），输出目录默认是源视频所在目录，文件名默认加「_截取」后缀\n"
            "  （重名时自动追加 _2、_3）；也可自行修改目录、文件名或切到兼容模式。\n\n"
            "整片拼接（剪辑页顶部切到「整片拼接」）：\n"
            "• 点「批量添加视频…」一次选中多个视频，或把一批视频直接拖入窗口；\n"
            "• 每个视频整段作为一个片段加入列表，默认按文件名自然排序"
            "（1、2、…、10），无需预览打点或逐条添加；\n"
            "• 列表序号即拼接顺序：可拖动行、用「上移/下移」调整，"
            "「按文件名排序」可恢复自然排序；「删除选中 / 清空列表」可移除不需要的视频；\n"
            "• 不逐个探测视频、也无需选模式：点「开始导出」后直接按列表顺序一次流复制拼接"
            "（等价于 ffmpeg -f concat -safe 0 -i 清单 -c copy 输出），加入列表即可立即导出；\n"
            "• 若拼接失败（提示 ffmpeg 退出码非 0），通常是个别视频编码/分辨率/音轨参数不一致，"
            "可展开日志查看报错，或改用「片段剪辑」的兼容模式重编码。\n\n"
            "预览画面：\n"
            "• 拖动画面下方的分隔条可调整预览区大小；\n"
            "• 按 Ctrl+`（或点画面右上角 ⤢、双击画面）放大预览，Esc 退出；\n"
            "• 左右面板之间的分隔条可拖动，调整源面板与片段列表的宽度比例。\n\n"
            "快捷键：Ctrl+O 添加视频　Ctrl+` 放大预览　Esc 退出放大\n"
            "预览步进：◀帧/帧▶ 逐帧，◀1秒/1秒▶ 按秒；"
            "按住 Shift 再点秒按钮，步长变为 10 秒（长视频里定位更快）\n\n"
            + font_status_text() + "\n\n"
            "模式说明：\n"
            "• 快速模式：流复制（-c copy），速度快、不损失画质，"
            "但裁剪点受关键帧限制，不保证任意毫秒都精确，输出时长与设定值可能有偏差"
            "（属正常现象，程序只提示不报错）；\n"
            "• 兼容模式：统一分辨率/帧率/像素格式/音频参数后重编码，"
            "时间边界精确，但速度较慢。",
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.player.stop()
        if self._exporting and self._export_worker is not None:
            answer = QMessageBox.question(
                self, "导出进行中",
                "导出正在进行，确定要取消并退出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._export_worker.cancel()
            self._export_worker.wait(5000)
        # 压片页可能正在转码：先停任务再保存配置
        try:
            if self.compress_page.is_busy():
                answer = QMessageBox.question(
                    self, "压片进行中",
                    "压缩任务正在进行，确定要停止并退出吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
                self.compress_page.stop_all()
            self.compress_page.shutdown()
        except Exception:  # noqa: BLE001
            pass
        # 应用级事件过滤器随窗口一起摘掉，避免残留对象继续收事件
        try:
            self.shift_watch.detach()
        except Exception:  # noqa: BLE001
            pass
        event.accept()
