# -*- coding: utf-8 -*-
"""后台任务：ffprobe 探测线程与 ffmpeg 转码工作器（QProcess + progress 协议）。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QThread, Signal

from .media import probe_media
from .util import parse_speed

class ProbeThread(QThread):
    """后台 ffprobe，避免拖放大文件时卡 UI。"""
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, path: str):
        super().__init__()
        self.path = path

    def run(self):
        try:
            self.done.emit(probe_media(self.path))
        except Exception as e:
            self.failed.emit(str(e))


class TranscodeWorker(QObject):
    """用 QProcess 跑 ffmpeg，解析 -progress 机器可读输出。"""
    progress = Signal(dict)
    log = Signal(str)
    finished_ok = Signal(int)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self):
        super().__init__()
        self.process: QProcess | None = None
        self.output_path = ""
        self._stdout_buf = ""
        self._cur: dict = {}
        self._cancelled = False

    def is_running(self) -> bool:
        return bool(self.process and
                    self.process.state() != QProcess.NotRunning)

    def start(self, argv: list[str], output_path: str):
        self.output_path = output_path
        self._cancelled = False
        self._stdout_buf = ""
        self._cur = {}
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.SeparateChannels)
        self.process.readyReadStandardOutput.connect(self._on_stdout)
        self.process.readyReadStandardError.connect(self._on_stderr)
        self.process.finished.connect(self._on_finished)
        self.process.start(argv[0], argv[1:])

    def cancel(self):
        if self.is_running():
            self._cancelled = True
            self.process.kill()

    def _on_stdout(self):
        assert self.process
        data = bytes(self.process.readAllStandardOutput()).decode(
            "utf-8", errors="replace")
        self._stdout_buf += data
        *lines, self._stdout_buf = self._stdout_buf.split("\n")
        for line in lines:
            line = line.strip()
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            self._cur[key.strip()] = val.strip()
            if key.strip() == "progress":
                self._emit_progress(val.strip() == "end")

    def _emit_progress(self, ended: bool):
        c = self._cur

        def intv(k):
            try:
                return int(c.get(k, 0) or 0)
            except ValueError:
                return 0

        info = {
            "ended": ended,
            "frame": intv("frame"),
            "fps": c.get("fps", "0"),
            "bitrate": c.get("bitrate", ""),
            "speed": c.get("speed", ""),
            "speed_x": parse_speed(c.get("speed", "")),
            "out_time": intv("out_time_us") / 1_000_000.0,
            "total_size": intv("total_size"),
        }
        self.progress.emit(info)

    def _on_stderr(self):
        assert self.process
        text = bytes(self.process.readAllStandardError()).decode(
            "utf-8", errors="replace")
        for line in text.rstrip().splitlines():
            if line.strip():
                self.log.emit(line.rstrip())

    def _on_finished(self, exit_code, _status):
        if self._cancelled:
            self.cancelled.emit()
            return
        if exit_code == 0:
            size = 0
            try:
                size = Path(self.output_path).stat().st_size
            except OSError:
                pass
            self.finished_ok.emit(size)
        else:
            self.failed.emit(f"ffmpeg 退出码 {exit_code}，详见日志")
