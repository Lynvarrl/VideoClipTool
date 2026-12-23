"""后台任务：媒体探测与导出。

使用 QThread 承载耗时操作，通过信号回传结果，保证 GUI 主线程不被阻塞。
"""

from __future__ import annotations

import threading
import time
from typing import List, Optional

from PySide6.QtCore import QThread, Signal

from ffmpeg_service import ExportResult, export_concat_direct, export_project
from models import MediaInfo, Project
from probe_service import ProbeError, probe_media


class ProbeWorker(QThread):
    """逐个探测导入的视频文件。

    信号：
      probed(path, media_or_None, error_text) —— 每个文件探测完成时发出
    """

    probed = Signal(str, object, str)

    def __init__(self, paths: List[str], parent=None):
        super().__init__(parent)
        self._paths = list(paths)

    def run(self) -> None:  # noqa: D102
        for path in self._paths:
            try:
                info = probe_media(path)
            except ProbeError as exc:
                self.probed.emit(path, None, str(exc))
            except Exception as exc:  # 兜底
                self.probed.emit(path, None, f"探测异常：{exc}")
            else:
                self.probed.emit(path, info, "")


class ExportWorker(QThread):
    """后台执行完整导出流程。

    两种用法：
      - 片段导出：传入 ``project``，走 裁剪 + concat 完整流程；
      - 整片直接拼接：传入 ``direct_paths`` 与 ``output_path``，不探测输入，
        一次 concat demuxer 流复制拼接。

    信号：
      progress(percent: float, stage: str) —— 总进度 0-100
      log(text: str)                         —— 日志行
      finished_export(status, message, output_path)
    """

    progress = Signal(float, str)
    log = Signal(str)
    finished_export = Signal(str, str, str)

    def __init__(self, project: Optional[Project] = None, overwrite: bool = False,
                 parent=None, *, direct_paths: Optional[List[str]] = None,
                 output_path: str = ""):
        super().__init__(parent)
        self._project = project
        self._direct_paths = list(direct_paths) if direct_paths is not None else None
        self._direct_output = output_path
        self._overwrite = overwrite
        self._cancel = threading.Event()

    def cancel(self) -> None:
        """请求取消（线程内会在进程循环中终止 ffmpeg）。"""
        self._cancel.set()

    def run(self) -> None:  # noqa: D102
        project = self._project
        stage_names = {
            "cut": "裁剪片段",
            "concat": "拼接输出",
            "verify": "校验结果",
        }
        if project is not None and len(project.clips) == 1:
            stage_names["cut"] = "截取片段"
            stage_names["concat"] = "写出输出"

        last_emit = {"t": 0.0}

        def on_progress(pct: float) -> None:
            now = time.monotonic()
            if now - last_emit["t"] < 0.15 and pct < 0.999:
                return  # 节流：避免信号风暴
            last_emit["t"] = now
            if pct < 0.70:
                self.progress.emit(pct * 100.0, stage_names["cut"])
            else:
                self.progress.emit(pct * 100.0, stage_names["concat"])

        def on_log(text: str) -> None:
            self.log.emit(text)

        try:
            if self._direct_paths is not None:
                result = export_concat_direct(
                    self._direct_paths,
                    self._direct_output,
                    self._cancel,
                    lambda pct: self.progress.emit(pct * 100.0, "整片直接拼接"),
                    on_log,
                    overwrite=self._overwrite,
                )
            else:
                result = export_project(
                    project,
                    self._cancel,
                    on_progress,
                    on_log,
                    overwrite=self._overwrite,
                )
        except Exception as exc:  # 兜底：service 内已捕获，这里仅防御
            result = ExportResult(
                status="failed", message=f"导出失败：{exc}", output_path=None
            )
        self.finished_export.emit(result.status, result.message, result.output_path or "")
