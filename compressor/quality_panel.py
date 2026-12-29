# -*- coding: utf-8 -*-
"""画质分析面板：与压缩任务独立的「与原视频对比」入口。

* 压缩完成后可单独启动 / 取消 / 重新执行（重新执行 = 续跑，复用上次分析目录）；
* 预检不通过时**不显示任何分数**，只列原因；
* 原始逐帧数据留在结果目录，界面只展示汇总；
* 长视频默认走窗口抽样，开始前先给出预计耗时；全量模式需要二次确认。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from PySide6.QtCore import (QObject, QRunnable, QThreadPool, QTimer, Signal)
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGridLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QProgressBar,
                               QPushButton, QSpinBox, QVBoxLayout)

from . import quality, runlog
from . import quality_sampling as qs
from .paths import data_dir
from .quality_worker import QualityWorker

_VIDEO_FILTER = ("视频文件 (*.mp4 *.mkv *.mov *.avi *.flv *.webm *.ts *.wmv "
                 "*.m4v *.mpg);;所有文件 (*.*)")

_HINT = ("压缩完成后可单独运行；严格模式下两侧分辨率、像素格式、帧率与时间轴"
         "必须一致。不满足比较条件时不给分，只说明原因。"
         "原片帧率是成片整数倍且更高（如 60→30）时可改用「帧率对齐评价」，"
         "自动分析会自动切换并在报告里标注。")

_MODE_ITEMS = [("自动（长视频自动抽样）", "auto"),
               ("抽样（只评若干窗口）", "sampled"),
               ("全量（逐帧，耗时很长）", "full")]


class _PreviewSignals(QObject):
    done = Signal(object)


class _PreviewJob(QRunnable):
    """后台跑 `quality.plan_preview`（只读容器头，但仍是子进程，不阻塞界面）。"""

    def __init__(self, kwargs: dict, signals: _PreviewSignals):
        super().__init__()
        self._kwargs = kwargs
        self._signals = signals

    def run(self):
        try:
            data = quality.plan_preview(**self._kwargs)
        except Exception as e:  # noqa: BLE001
            data = {"ok": False, "error": str(e)}
        self._signals.done.emit(data)


class QualityPanel(QGroupBox):
    """画质分析（严格 / 缩放 / 帧率对齐 + 长视频窗口抽样）。"""

    def __init__(self, parent=None):
        super().__init__("画质分析（与原视频对比）", parent)
        self.worker = QualityWorker(self)
        self.worker.stage.connect(self._on_stage)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_ok.connect(self._on_finished_ok)
        self.worker.failed.connect(self._on_failed)
        self.worker.cancelled.connect(self._on_cancelled)
        self._last_args: tuple[str, str] | None = None
        self._last_workdir: Path | None = None
        # 本次运行锁定的输入对；运行期间界面/压缩完成回写都不能改变它
        self._run_pair: tuple[str, str] | None = None
        self._manual_ref = False
        self._manual_dist = False
        self._preview: dict | None = None
        self._preview_signals = _PreviewSignals()
        self._preview_signals.done.connect(self._on_preview)
        self._preview_job_key = ""
        self._preview_running = False
        self._est_timer = QTimer(self)
        self._est_timer.setSingleShot(True)
        self._est_timer.setInterval(400)
        self._est_timer.timeout.connect(self._refresh_estimate)
        self._build_ui()
        self._sync_buttons()

    # -------------------------------------------------- UI
    def _build_ui(self):
        v = QVBoxLayout(self)
        hint = QLabel(_HINT)
        hint.setWordWrap(True)
        v.addWidget(hint)

        g = QGridLayout()
        g.addWidget(QLabel("原始视频（参考）："), 0, 0)
        self.ed_ref = QLineEdit()
        self.ed_ref.setPlaceholderText("压缩前的原始文件")
        self.ed_ref.textEdited.connect(lambda *_: setattr(self, "_manual_ref", True))
        self.ed_ref.textChanged.connect(self._on_inputs_changed)
        g.addWidget(self.ed_ref, 0, 1)
        self.btn_browse_ref = QPushButton("浏览…")
        self.btn_browse_ref.clicked.connect(self._pick_ref)
        g.addWidget(self.btn_browse_ref, 0, 2)

        g.addWidget(QLabel("压缩后视频（成片）："), 1, 0)
        self.ed_dist = QLineEdit()
        self.ed_dist.setPlaceholderText("压缩后的输出文件")
        self.ed_dist.textEdited.connect(lambda *_: setattr(self, "_manual_dist", True))
        self.ed_dist.textChanged.connect(self._on_inputs_changed)
        g.addWidget(self.ed_dist, 1, 1)
        self.btn_browse_dist = QPushButton("浏览…")
        self.btn_browse_dist.clicked.connect(self._pick_dist)
        g.addWidget(self.btn_browse_dist, 1, 2)

        g.addWidget(QLabel("评价范围："), 2, 0)
        self.cmb_mode = QComboBox()
        for label, _key in _MODE_ITEMS:
            self.cmb_mode.addItem(label)
        self.cmb_mode.setToolTip("自动：时长 ≥20 分钟或体积 ≥2GB 时走窗口抽样")
        self.cmb_mode.currentIndexChanged.connect(self._on_params_changed)
        g.addWidget(self.cmb_mode, 2, 1)

        win = QHBoxLayout()
        win.addWidget(QLabel("窗口数"))
        self.sp_count = QSpinBox()
        self.sp_count.setRange(1, 20)
        self.sp_count.setValue(qs.DEFAULT_WINDOW_COUNT)
        self.sp_count.valueChanged.connect(self._on_params_changed)
        win.addWidget(self.sp_count)
        win.addWidget(QLabel("每个窗口"))
        self.sp_dur = QSpinBox()
        self.sp_dur.setRange(int(qs.MIN_WINDOW_DUR), 3600)
        self.sp_dur.setValue(int(qs.DEFAULT_WINDOW_DUR))
        self.sp_dur.setSuffix(" 秒")
        self.sp_dur.valueChanged.connect(self._on_params_changed)
        win.addWidget(self.sp_dur)
        win.addStretch(1)
        g.addLayout(win, 2, 2)

        g.addWidget(QLabel("评价模式："), 3, 0)
        self.cmb_compare = QComboBox()
        for key in quality.COMPARE_MODES:
            self.cmb_compare.addItem(quality.COMPARE_LABELS[key], key)
        self.cmb_compare.setToolTip(
            "严格模式要求两侧分辨率一致；分辨率不同时可改用缩放评价，"
            "但分数不可与严格模式混用。\n"
            "帧率对齐评价：原片帧率是成片整数倍且更高时，把参考按绝对时间"
            "抽帧到成片帧率再比较；分数只反映编码损失，不含降帧率本身的损失")
        self.cmb_compare.currentIndexChanged.connect(self._on_params_changed)
        g.addWidget(self.cmb_compare, 3, 1, 1, 2)

        opts = QHBoxLayout()
        self.chk_auto = QCheckBox("压缩完成后自动分析")
        self.chk_auto.setToolTip("压缩任务结束后自动启动一次画质分析（独立任务，可取消）")
        opts.addWidget(self.chk_auto)
        self.chk_beside = QCheckBox("报告另存到成片旁边")
        self.chk_beside.setChecked(True)
        self.chk_beside.setToolTip("在成片同目录写一份 <成片名>.quality.txt")
        opts.addWidget(self.chk_beside)
        opts.addStretch(1)
        g.addLayout(opts, 4, 0, 1, 3)

        self.lbl_estimate = QLabel("预计耗时：选择两个文件后显示")
        self.lbl_estimate.setWordWrap(True)
        g.addWidget(self.lbl_estimate, 5, 0, 1, 3)
        g.setColumnStretch(1, 1)
        v.addLayout(g)

        row = QHBoxLayout()
        self.btn_start = QPushButton("开始分析")
        self.btn_start.clicked.connect(self.start_analysis)
        row.addWidget(self.btn_start)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.cancel_analysis)
        row.addWidget(self.btn_cancel)
        self.btn_rerun = QPushButton("重新执行（续跑）")
        self.btn_rerun.setToolTip("复用上次分析目录，已完成的窗口直接跳过")
        self.btn_rerun.clicked.connect(self.rerun)
        row.addWidget(self.btn_rerun)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        row.addWidget(self.progress, 1)
        self.lbl_state = QLabel("就绪")
        self.lbl_state.setFixedWidth(150)
        row.addWidget(self.lbl_state)
        v.addLayout(row)

        self.txt_report = QPlainTextEdit()
        self.txt_report.setReadOnly(True)
        self.txt_report.setObjectName("qualityReport")
        self.txt_report.setMinimumHeight(220)
        self.txt_report.setPlainText("尚未分析。")
        v.addWidget(self.txt_report)

    def protected_widgets(self) -> set:
        """这些控件由本面板自己管理启停，宿主页面的运行态切换不要动它们。"""
        return {self.ed_ref, self.ed_dist, self.btn_browse_ref,
                self.btn_browse_dist, self.btn_start, self.btn_cancel,
                self.btn_rerun, self.progress, self.lbl_state,
                self.txt_report, self.cmb_mode, self.sp_count, self.sp_dur,
                self.lbl_estimate, self.cmb_compare, self.chk_auto,
                self.chk_beside}

    # -------------------------------------------------- 路径与预估
    def set_paths(self, ref: str, dist: str) -> None:
        """由宿主页同步「输入/输出」路径；用户手动改过的输入框不覆盖。

        分析进行中不接收同步：此时面板锁定的就是本次分析的输入对，压缩完成
        回写的新路径不能顶掉它（否则报告会按新成片的名字落盘）。
        """
        if self.worker.is_running():
            return
        if ref and not self._manual_ref:
            self.ed_ref.setText(str(ref))
        if dist and not self._manual_dist:
            self.ed_dist.setText(str(dist))
        self._on_inputs_changed()

    def _pick_ref(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择原始视频", "",
                                              _VIDEO_FILTER)
        if path:
            self._manual_ref = True
            self.ed_ref.setText(path)

    def _pick_dist(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择压缩后视频", "",
                                              _VIDEO_FILTER)
        if path:
            self._manual_dist = True
            self.ed_dist.setText(path)

    def _mode_key(self) -> str:
        idx = max(0, min(self.cmb_mode.currentIndex(), len(_MODE_ITEMS) - 1))
        return _MODE_ITEMS[idx][1]

    def _compare_key(self) -> str:
        key = self.cmb_compare.currentData()
        return key if key in quality.COMPARE_MODES else quality.COMPARE_STRICT

    def _on_inputs_changed(self, *_):
        self._preview = None
        self.lbl_estimate.setText("预计耗时：选择两个文件后显示")
        self._est_timer.start()
        self._sync_buttons()

    def _on_params_changed(self, *_):
        self._preview = None
        self._est_timer.start()

    def _refresh_estimate(self, sync: bool = False) -> dict | None:
        """给出预估（会走抽样还是全量、评多少秒、大概多久）。

        默认**异步**（后台线程跑 ffprobe，不阻塞界面）；
        `sync=True` 用于「开始分析」这种必须立刻拿到结论的场合。
        """
        ref = self.ed_ref.text().strip()
        dist = self.ed_dist.text().strip()
        if not ref or not dist or not Path(ref).is_file() or not Path(dist).is_file():
            return None
        if self._preview is not None:
            return self._preview

        kwargs = {"dist_path": dist, "ref_path": ref, "mode": self._mode_key(),
                  "compare": self._compare_key(),
                  "window_count": self.sp_count.value(),
                  "window_dur": float(self.sp_dur.value())}
        if sync:
            data = quality.plan_preview(**kwargs)
            self._apply_preview(data)
            return data

        key = repr(sorted(kwargs.items()))
        if self._preview_running and key == self._preview_job_key:
            return None
        self._preview_job_key = key
        self._preview_running = True
        self.lbl_estimate.setText("预计耗时：正在估算…")
        QThreadPool.globalInstance().start(
            _PreviewJob(kwargs, self._preview_signals))
        return None

    def _on_preview(self, data: dict) -> None:
        self._preview_running = False
        if self.worker.is_running():
            return                      # 运行中显示的是剩余时间，别覆盖
        self._apply_preview(data)

    def _apply_preview(self, preview: dict) -> None:
        self._preview = preview
        if not preview.get("ok"):
            self.lbl_estimate.setText(
                f"预计耗时：无法预估（{preview.get('error', '未知原因')}）")
            return
        est = qs.fmt_duration(preview["estimate_s"])
        if preview["sampled"]:
            text = (f"预计耗时：约 {est}（{preview['reason']}；"
                    f"抽 {preview['windows']} 个窗口 × "
                    f"{preview['window_dur']:.0f} 秒，覆盖 "
                    f"{preview['coverage'] * 100:.1f}% 时长）")
        else:
            text = (f"预计耗时：约 {est}（{preview['reason']}；"
                    f"全片 {preview['duration'] / 60:.1f} 分钟逐帧评分）")
        self.lbl_estimate.setText(text + self._fps_hint_text(preview))

    def _fps_hint_text(self, preview: dict) -> str:
        """帧率不一致时在预估里给出提示（只提示，不改用户选的模式）。"""
        hint = preview.get("fps_hint") or {}
        if not hint.get("mismatch"):
            return ""
        ref_fps = float(hint.get("ref_fps") or 0.0)
        dist_fps = float(hint.get("dist_fps") or 0.0)
        pair = f"{ref_fps:g}→{dist_fps:g} fps"
        if not hint.get("supported"):
            return f"\n帧率不同（{pair}）：当前评价模式会拒绝出分。"
        if self._compare_key() == quality.COMPARE_FRAME_MATCH:
            return (f"\n帧率对齐评价：参考按绝对时间抽帧到 {dist_fps:g} fps"
                    f"（原始 {ref_fps:g} fps，整数倍 {hint.get('k')}）后再比较。")
        return (f"\n检测到原片帧率是成片的整数倍（{pair}）："
                f"可改用「帧率对齐评价」，否则严格模式会拒绝出分。")

    # -------------------------------------------------- 任务
    def is_running(self) -> bool:
        return self.worker.is_running()

    def start_analysis(self) -> None:
        self._start(resume=False)

    def _start(self, resume: bool) -> None:
        if self.worker.is_running():
            return
        ref = self.ed_ref.text().strip()
        dist = self.ed_dist.text().strip()
        if not ref or not dist:
            self.lbl_state.setText("请先选择两个文件")
            return
        for label, path in (("原始视频", ref), ("压缩后视频", dist)):
            if not Path(path).is_file():
                self.lbl_state.setText(f"{label}不存在")
                self.txt_report.setPlainText(f"{label}不存在：\n{path}")
                return

        preview = self._refresh_estimate(sync=True)
        if (preview and preview.get("ok") and not preview["sampled"]
                and not resume):
            est = qs.fmt_duration(preview["estimate_s"])
            ans = QMessageBox.question(
                self, "确认全量分析",
                f"这次将逐帧评价整段视频（{preview['duration'] / 60:.1f} 分钟），"
                f"预计耗时约 {est}。\n\n确定继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                self.lbl_state.setText("已取消（全量未确认）")
                return

        if resume and self._last_workdir is not None:
            workdir = self._last_workdir
        else:
            workdir = self._new_workdir()
        self._last_workdir = Path(workdir)
        self._last_args = (ref, dist)
        self._run_pair = (ref, dist)
        self.progress.setValue(0)
        self.lbl_state.setText("分析中…")
        self.txt_report.setPlainText("正在分析…")
        try:
            self.worker.start(dist, ref, workdir,
                              mode=self._mode_key(),
                              compare=self._compare_key(),
                              window_count=self.sp_count.value(),
                              window_dur=float(self.sp_dur.value()),
                              resume=resume)
        except Exception as e:  # noqa: BLE001
            runlog.log("quality", f"启动失败：{e}")
            self.lbl_state.setText("启动失败")
            self.txt_report.setPlainText(f"启动失败：{e}")
        self._sync_buttons()

    def _new_workdir(self) -> Path:
        """为一次新分析分配独立目录；同一秒内启动两次也不会共用目录。"""
        base = data_dir() / "quality"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        cand = base / stamp
        n = 1
        while cand.exists():
            cand = base / f"{stamp}-{n}"
            n += 1
        return cand

    def cancel_analysis(self) -> None:
        if self.worker.is_running():
            self.lbl_state.setText("正在取消…")
            self.worker.cancel()

    def rerun(self) -> None:
        if self._last_args is None:
            self.start_analysis()
            return
        ref, dist = self._last_args
        self.ed_ref.setText(ref)
        self.ed_dist.setText(dist)
        self._start(resume=True)

    def auto_analyze(self, ref: str, dist: str) -> bool:
        """压缩完成后由宿主页调用：勾选「自动分析」时启动一次独立分析。

        不改动压缩任务状态；已有分析在跑或文件不存在时直接跳过。
        """
        if not self.chk_auto.isChecked():
            return False
        if self.worker.is_running():
            runlog.log("quality", "自动分析跳过：已有分析在运行")
            return False
        if (not ref or not dist or not Path(ref).is_file()
                or not Path(dist).is_file()):
            runlog.log("quality",
                       f"自动分析跳过：文件不存在 ref={ref} dist={dist}")
            return False
        self.ed_ref.setText(str(ref))
        self.ed_dist.setText(str(dist))
        self._preview = None
        self._auto_pick_compare(ref, dist)
        self._start(resume=False)
        return True

    def _auto_pick_compare(self, ref: str, dist: str) -> None:
        """自动分析专用：原片帧率是成片整数倍且更高时，自动改用帧率对齐评价。

        * 只在当前是「严格模式」时自动改；用户已手动选了缩放评价等模式时不替他改；
        * 手动点「开始分析」不会走这里，严格模式仍照常拒绝出分；
        * 只读两个文件的容器头，不解码。
        """
        if self._compare_key() != quality.COMPARE_STRICT:
            return
        try:
            ref_spec = quality.quick_spec(ref)
            dist_spec = quality.quick_spec(dist)
            if ref_spec is None or dist_spec is None:
                return
            fm = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                          ref_spec, dist_spec)
        except Exception as e:  # noqa: BLE001
            runlog.log("quality", f"自动分析：帧率检测失败（{e}）")
            return
        if not (fm and fm.get("ok") and fm.get("needed")):
            return
        idx = self.cmb_compare.findData(quality.COMPARE_FRAME_MATCH)
        if idx < 0:
            return
        self.cmb_compare.setCurrentIndex(idx)
        runlog.log("quality",
                   f"自动分析：检测到 {ref_spec.fps:g}→{dist_spec.fps:g} fps，"
                   f"已自动改用帧率对齐评价")

    def _persist_report(self, result) -> list[str]:
        """把报告落盘：分析目录写 report.txt / report.json，可选另存到成片旁。

        另存位置只认本次结果自带的成片路径（分析启动时锁定），
        不读界面输入框——分析期间上面压完的新视频可能同步过路径。
        """
        written: list[str] = []
        try:
            text = quality.render_report(result)
        except Exception as e:  # noqa: BLE001
            runlog.log("quality", f"渲染报告失败：{e}")
            return written

        workdir = getattr(result, "workdir", "") or ""
        if workdir:
            try:
                wd = Path(workdir)
                wd.mkdir(parents=True, exist_ok=True)
                (wd / "report.txt").write_text(text, encoding="utf-8")
                written.append(str(wd / "report.txt"))
                (wd / "report.json").write_text(
                    json.dumps(quality.result_to_dict(result),
                               ensure_ascii=False, indent=2),
                    encoding="utf-8")
                written.append(str(wd / "report.json"))
            except (OSError, TypeError, ValueError) as e:
                runlog.log("quality", f"写入报告失败：{e}")

        if self.chk_beside.isChecked():
            dist = (getattr(result, "dist_path", "") or "").strip()
            if not dist and self._run_pair is not None:
                dist = self._run_pair[1]
            if dist:
                try:
                    p = Path(dist)
                    target = p.with_name(p.stem + ".quality.txt")
                    target.write_text(text, encoding="utf-8")
                    written.append(str(target))
                except OSError as e:
                    runlog.log("quality", f"另存报告失败：{e}")
        return written

    def shutdown(self) -> None:
        """宿主退出前调用：取消进行中的分析（不影响压缩任务）。"""
        try:
            self.worker.cancel()
        except Exception:  # noqa: BLE001
            pass

    # -------------------------------------------------- 回调
    def _on_stage(self, title: str):
        self.lbl_state.setText(title)

    def _on_progress(self, info: dict):
        try:
            self.progress.setValue(int(float(info.get("pct", 0.0)) * 100))
        except (TypeError, ValueError):
            pass
        eta = info.get("eta_s")
        if eta:
            try:
                self.lbl_estimate.setText(f"剩余约 {qs.fmt_duration(float(eta))}")
            except (TypeError, ValueError):
                pass

    def _on_finished_ok(self, result):
        self.progress.setValue(100 if getattr(result, "ok", False) else 0)
        pre = getattr(result, "precheck", None)
        if getattr(result, "ok", False):
            self.lbl_state.setText("分析完成")
        elif pre is not None and not pre.ok:
            self.lbl_state.setText("不可比，未出分")
        else:
            self.lbl_state.setText("已结束")
        written = self._persist_report(result)
        text = quality.render_report(result)
        if written:
            text += "\n\n报告已写入：\n" + "\n".join(f"  {p}" for p in written)
        self.txt_report.setPlainText(text)
        self._restore_estimate()
        self._sync_buttons()

    def _on_failed(self, err: str):
        self.progress.setValue(0)
        self.lbl_state.setText("分析失败")
        self.txt_report.setPlainText(
            f"分析失败：{err}\n\n"
            "质量分析与压缩任务相互独立，本次失败不影响已完成的压缩结果。")
        self._restore_estimate()
        self._sync_buttons()

    def _on_cancelled(self):
        self.progress.setValue(0)
        self.lbl_state.setText("已取消")
        self._restore_estimate()
        self._sync_buttons()

    def _restore_estimate(self) -> None:
        """运行中标签显示的是剩余时间，结束后恢复成开始前的预估。"""
        if self._preview is not None:
            self._apply_preview(self._preview)

    def _sync_buttons(self, *_):
        running = self.worker.is_running()
        has_paths = bool(self.ed_ref.text().strip()
                         and self.ed_dist.text().strip())
        self.btn_start.setEnabled(not running and has_paths)
        self.btn_cancel.setEnabled(running)
        self.btn_rerun.setEnabled(not running and self._last_args is not None)
        for w in (self.cmb_mode, self.cmb_compare, self.sp_count, self.sp_dur,
                  self.ed_ref, self.ed_dist, self.btn_browse_ref,
                  self.btn_browse_dist, self.chk_auto, self.chk_beside):
            w.setEnabled(not running)
