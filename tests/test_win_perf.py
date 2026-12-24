# -*- coding: utf-8 -*-
"""后台/息屏编码降速修复回归：Windows 电源节流（EcoQoS）解除与编码期间防睡眠。

覆盖：
* 非 Windows 平台全部安全空操作；
* 当前进程 / 指定 PID / Popen 子进程可解除电源节流；
* 防睡眠 begin/end 成对调用；
* ``run_ffmpeg`` 启动 ffmpeg 后解除子进程节流、结束后恢复（异常路径也恢复）；
* 压片 worker 在启动时防睡眠、解除 ffmpeg 进程节流，收尾（含重复收尾）只恢复一次。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

import win_perf


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path):
    """压片运行日志落到临时目录，不碰真实 data/。"""
    from compressor import paths as cpaths

    previous = cpaths.data_dir()
    cpaths.set_data_dir(tmp_path)
    yield
    cpaths.set_data_dir(previous)


class TestWinPerfApi:
    def test_non_windows_is_noop(self, monkeypatch):
        monkeypatch.setattr(win_perf, "IS_WINDOWS", False)
        monkeypatch.setattr(win_perf, "_k32", None)
        assert win_perf.disable_power_throttling() is False
        assert win_perf.begin_keep_awake() is False
        assert win_perf.end_keep_awake() is False
        assert win_perf.apply_to_pid(os.getpid()) is False
        assert win_perf.is_execution_throttled() is None
        assert win_perf.apply_to_popen(object()) is False

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
    def test_disable_current_process_throttling(self):
        assert win_perf.disable_power_throttling() is True
        # Win11 22H2+ 可回读 StateMask；Win10 的 GetProcessInformation 不支持该
        # 信息类别（返回 ERROR_INVALID_PARAMETER），所以允许 None
        assert win_perf.is_execution_throttled() in (False, None)

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
    def test_apply_to_pid_self_and_invalid(self):
        assert win_perf.apply_to_pid(os.getpid()) is True
        assert win_perf.apply_to_pid(0) is False
        assert win_perf.apply_to_pid(0x7FFFFFF0) is False
        assert win_perf.apply_to_pid(-1) is False

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
    def test_apply_to_popen_child(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            assert win_perf.apply_to_popen(proc) is True
            assert win_perf.is_execution_throttled(int(proc._handle)) in (False, None)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
    def test_keep_awake_pair(self):
        assert win_perf.begin_keep_awake() is True
        assert win_perf.end_keep_awake() is True

    @pytest.mark.skipif(os.name != "nt", reason="仅 Windows")
    def test_popen_fallback_to_pid(self, monkeypatch):
        """没有 _handle 时退回按 pid 申请句柄。"""
        calls = []
        monkeypatch.setattr(win_perf, "disable_power_throttling",
                            lambda h=None: calls.append(h) or False)
        monkeypatch.setattr(win_perf, "apply_to_pid",
                            lambda pid: calls.append(pid) or True)

        class _P:
            pid = 5678

        assert win_perf.apply_to_popen(_P()) is True
        assert calls[-1] == 5678


class _FakePipe:
    def __init__(self, lines=()):
        self._lines = list(lines)
        self.closed = False

    def readline(self):
        return self._lines.pop(0) if self._lines else b""

    def close(self):
        self.closed = True


class _FakePopen:
    def __init__(self, stdout_lines=()):
        self.pid = 4242
        self._handle = 12345678
        self.stdout = _FakePipe(stdout_lines)
        self.stderr = _FakePipe()
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


class TestRunFfmpegWiring:
    def _patch(self, monkeypatch, fake, events, on_progress=None):
        import ffmpeg_service

        monkeypatch.setattr(win_perf, "apply_to_popen",
                            lambda p: events.append(("apply", p.pid)) or True)
        monkeypatch.setattr(win_perf, "begin_keep_awake",
                            lambda: events.append(("begin",)) or True)
        monkeypatch.setattr(win_perf, "end_keep_awake",
                            lambda: events.append(("end",)) or True)
        monkeypatch.setattr(ffmpeg_service.subprocess, "Popen",
                            lambda *a, **k: fake)
        return lambda: ffmpeg_service.run_ffmpeg(
            ["ffmpeg"], 1000, threading.Event(),
            on_progress or (lambda p: None), lambda s: None)

    def test_applies_to_child_and_keeps_awake(self, monkeypatch):
        events = []
        run = self._patch(monkeypatch, _FakePopen(), events)
        code, cancelled = run()
        assert (code, cancelled) == (0, False)
        assert events == [("apply", 4242), ("begin",), ("end",)]

    def test_releases_awake_on_exception(self, monkeypatch):
        """进度回调抛异常时也必须恢复电源策略。"""
        events = []
        fake = _FakePopen(stdout_lines=[
            b"out_time_us=500000\n",
            b"progress=continue\n",
        ])

        def boom(_pct):
            raise RuntimeError("progress boom")

        run = self._patch(monkeypatch, fake, events, on_progress=boom)
        with pytest.raises(RuntimeError, match="progress boom"):
            run()
        assert events[-1] == ("end",)
        assert events.count(("end",)) == 1


class TestWorkerPowerWiring:
    def test_applies_opt_out_to_ffmpeg_pid_once(self, qapp, monkeypatch):
        from compressor.worker import TranscodeWorker

        calls = []

        class _P:
            pid = 0

            def processId(self):
                return self.pid

        w = TranscodeWorker()
        w.process = _P()
        monkeypatch.setattr(win_perf, "IS_WINDOWS", True)
        monkeypatch.setattr(win_perf, "apply_to_pid",
                            lambda pid: calls.append(pid) or True)

        w._on_started()          # 进程尚未创建：不调用
        assert calls == []
        w.process.pid = 4321
        w._on_started()          # started 后：调用一次
        w._on_started()          # 重复信号不重复调用
        assert calls == [4321]

    def test_start_and_finalize_balance_awake(self, qapp, tmp_path,
                                              monkeypatch):
        from compressor.worker import TranscodeWorker

        events = []
        monkeypatch.setattr(win_perf, "IS_WINDOWS", True)
        monkeypatch.setattr(win_perf, "disable_power_throttling",
                            lambda: events.append("disable") or True)
        monkeypatch.setattr(win_perf, "begin_keep_awake",
                            lambda: events.append("begin") or True)
        monkeypatch.setattr(win_perf, "end_keep_awake",
                            lambda: events.append("end") or True)
        monkeypatch.setattr(win_perf, "apply_to_pid",
                            lambda pid: events.append(("apply", pid)) or True)

        w = TranscodeWorker()
        failed = []
        w.failed.connect(failed.append)
        # 不存在的可执行文件：FailedToStart → 收尾路径
        w.start([str(tmp_path / "no-such-ffmpeg.exe")], str(tmp_path / "out.mp4"))
        deadline = time.time() + 3
        while not failed and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()

        assert failed, "未发出 failed"
        assert events.count("disable") == 1
        assert events.count("begin") == 1
        assert events.count("end") == 1
        assert events.index("begin") < events.index("end")
        # 重复收尾 / 取消已收尾任务：不得再次恢复或再次发起
        w._finalize("failed", "again")
        w.cancel()
        assert events.count("end") == 1
        assert events.count("begin") == 1
        assert w._awake is False
