# -*- coding: utf-8 -*-
"""压片收尾健壮性回归：防「长视频编完后卡在 99% 不结束」。

覆盖：
* ffmpeg 已输出 `progress=end` 时进度条显示层兜底 100；
* worker 收尾信号幂等（finished / errorOccurred / cancel 叠加只发一次）；
* errorOccurred 映射成可读的 failed；
* 看门狗在进程已退出但无收尾信号时主动收尾；
* 批量分支当前项结束时进度条置 100；
* 收尾路径中 `_sync_controls` 抛异常仍能完成收尾；
* 运行日志写入与轮转。
"""

from __future__ import annotations

import time

import pytest

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication, QMessageBox


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _no_modal(qapp, monkeypatch):
    """offscreen 下模态对话框会永久阻塞，全部替换为不阻塞实现。"""
    monkeypatch.setattr(
        QMessageBox, "warning",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(
        QMessageBox, "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(
        QMessageBox, "critical",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path):
    """运行日志与预设都落到临时目录，不碰真实 data/。"""
    from compressor import paths as cpaths

    previous = cpaths.data_dir()
    cpaths.set_data_dir(tmp_path)
    yield
    cpaths.set_data_dir(previous)


@pytest.fixture()
def page(qapp):
    from compressor.page import CompressorPage

    p = CompressorPage()
    yield p
    try:
        p._disarm_watchdog()
        p.deleteLater()
    except Exception:  # noqa: BLE001
        pass
    qapp.processEvents()


class _FakeProc:
    """只模拟看门狗需要的 QProcess 状态查询。"""

    def __init__(self, state=QProcess.NotRunning, code: int = 0,
                 status=QProcess.ExitStatus.NormalExit):
        self._state = state
        self._code = code
        self._status = status

    def state(self):
        return self._state

    def exitCode(self) -> int:
        return self._code

    def exitStatus(self):
        return self._status

    def kill(self):
        self._state = QProcess.NotRunning


def _progress_info(out_time: float, ended: bool = False) -> dict:
    return {
        "ended": ended,
        "frame": 1,
        "fps": "30",
        "bitrate": "4000kbits/s",
        "speed": "1x",
        "speed_x": 1.0,
        "out_time": out_time,
        "total_size": 1000,
    }


def _wait_until(qapp, cond, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


class TestEndedProgress:
    def test_ended_progress_pushes_bar_to_100(self, page):
        from compressor.media import MediaInfo

        page.media = MediaInfo(duration=100.0, size=10000)
        page.on_progress(_progress_info(50.0, ended=False))
        assert page.progress.value() == 50
        assert "50" in page.metric_widgets["progress"][1].text()
        # ffmpeg 输出 progress=end：即使 out_time 未到满时长，进度条也置 100
        page.on_progress(_progress_info(99.5, ended=True))
        assert page.progress.value() == 100
        assert page.metric_widgets["progress"][1].text() == "进度：100%"

    def test_ended_does_not_finish_task_itself(self, page):
        """ended 只是显示兜底，不得越权改运行态或状态文字。"""
        page._running = True
        page.lbl_state.setText("编码中…")
        page.on_progress(_progress_info(10.0, ended=True))
        assert page.progress.value() == 100
        assert page._running is True
        assert page.lbl_state.text() == "编码中…"
        page._running = False


class TestWorkerFinalize:
    def test_terminal_signals_idempotent(self, qapp, tmp_path):
        from compressor.worker import TranscodeWorker

        w = TranscodeWorker()
        w.output_path = str(tmp_path / "not-created.mp4")
        ok, failed, cancelled = [], [], []
        w.finished_ok.connect(ok.append)
        w.failed.connect(failed.append)
        w.cancelled.connect(lambda: cancelled.append(True))

        w._on_finished(0, QProcess.ExitStatus.NormalExit)
        w._on_finished(0, QProcess.ExitStatus.NormalExit)
        w._on_error_occurred(QProcess.ProcessError.Crashed)
        w.cancel()
        w.check_finished()

        assert ok == [0]
        assert failed == []
        assert cancelled == []
        assert w.is_finished() is True
        assert w.last_outcome()[0] == "ok"

    @pytest.mark.parametrize("err, keyword", [
        (QProcess.ProcessError.FailedToStart, "无法启动"),
        (QProcess.ProcessError.Crashed, "崩溃"),
        (QProcess.ProcessError.Timedout, "超时"),
        (QProcess.ProcessError.WriteError, "写入"),
        (QProcess.ProcessError.ReadError, "读取"),
    ])
    def test_errorOccurred_maps_to_failed(self, qapp, err, keyword):
        from compressor.worker import TranscodeWorker

        w = TranscodeWorker()
        failed, ok, cancelled = [], [], []
        w.failed.connect(failed.append)
        w.finished_ok.connect(ok.append)
        w.cancelled.connect(lambda: cancelled.append(True))
        w.process = _FakeProc(
            code=1, status=QProcess.ExitStatus.CrashExit)

        w._on_error_occurred(err)
        # 重复 errorOccurred / 后到的 finished 都不应再发信号
        w._on_error_occurred(err)
        w._on_finished(1, QProcess.ExitStatus.CrashExit)

        assert len(failed) == 1, failed
        assert keyword in failed[0]
        assert ok == [] and cancelled == []
        assert w.last_outcome()[0] == "failed"

    def test_cancel_when_process_already_exited(self, qapp):
        from compressor.worker import TranscodeWorker

        w = TranscodeWorker()
        ok, failed, cancelled = [], [], []
        w.finished_ok.connect(ok.append)
        w.failed.connect(failed.append)
        w.cancelled.connect(lambda: cancelled.append(True))
        w.process = _FakeProc(state=QProcess.NotRunning)

        w.cancel()
        w.cancel()

        assert cancelled == [True]
        assert ok == [] and failed == []

    def test_missing_program_reports_failed_via_errorOccurred(
            self, qapp, tmp_path):
        from compressor.worker import TranscodeWorker

        w = TranscodeWorker()
        failed = []
        w.failed.connect(failed.append)
        # 不存在的可执行文件 → QProcess 发 FailedToStart（不会发 finished）
        w.start([str(tmp_path / "no-such-ffmpeg.exe")],
                str(tmp_path / "out.mp4"))
        assert _wait_until(qapp, lambda: bool(failed)), "未发出 failed"
        assert "无法启动" in failed[0] or "FailedToStart" in failed[0]
        assert w.is_finished() is True
        assert w.last_outcome()[0] == "failed"

    @pytest.mark.parametrize("size", [
        2_147_483_647,   # int32 上限：约 2.0 GiB，边界值不溢出
        2_147_483_648,   # 刚超过 int32 上限
        10_780_722_443,  # 实际案例：10.04 GiB，Signal(int) 下会变成 -2104179445
    ])
    def test_finished_ok_signal_preserves_large_file_size(
            self, qapp, size):
        """大于 2 GiB 的输出文件字节数经 Qt 信号传递后不得变成负数。"""
        from compressor.worker import TranscodeWorker

        w = TranscodeWorker()
        ok = []
        w.finished_ok.connect(ok.append)
        w._finalize("ok", size)

        assert ok == [size]
        assert w.last_outcome() == ("ok", size)


class TestWatchdog:
    @pytest.mark.parametrize("exit_code, expect_text, kind", [
        (0, "编码完成", "ok"),
        (2, "编码失败", "failed"),
    ])
    def test_watchdog_finalizes_exited_process(
            self, page, qapp, tmp_path, exit_code, expect_text, kind):
        out = tmp_path / "done.mp4"
        out.write_bytes(b"x" * 128)
        page.worker.output_path = str(out)
        # 进程已退出但收尾信号丢失：worker 未 finalize
        page.worker.process = _FakeProc(
            state=QProcess.NotRunning, code=exit_code,
            status=QProcess.ExitStatus.NormalExit)
        assert page.worker.is_finished() is False
        page.progress.setValue(99)
        page.lbl_state.setText("编码中…")
        page._watchdog.setInterval(50)
        page._set_running(True)
        page._arm_watchdog()

        assert _wait_until(qapp, lambda: not page._running), "看门狗未触发收尾"
        assert page.worker.is_finished() is True
        assert page.worker.last_outcome()[0] == kind
        if kind == "ok":
            assert page.progress.value() == 100
        assert expect_text in page.lbl_state.text()
        assert page._watch_task is False
        assert not page._watchdog.isActive()

    def test_watchdog_noop_while_process_running(self, page, qapp):
        page.worker.process = _FakeProc(
            state=QProcess.Running, code=0)
        page._watchdog.setInterval(50)
        page._set_running(True)
        page._arm_watchdog()
        qapp.processEvents()
        time.sleep(0.15)
        qapp.processEvents()
        assert page._running is True
        assert page.worker.is_finished() is False
        page._disarm_watchdog()
        page._set_running(False)


class TestPageFinishPaths:
    def test_batch_branch_sets_progress_100(self, page, qapp, tmp_path):
        from compressor.media import MediaInfo
        from compressor.queue import QueueItem

        item = QueueItem(
            input=str(tmp_path / "a.mp4"),
            output=str(tmp_path / "a_out.mp4"), status="running",
            in_size=1000, media=MediaInfo(duration=10.0, size=1000))
        page.queue_items = [item]
        page.current_item = item
        page.batch_active = True
        page.batch_stop = False
        page.batch_cfg = None
        page.batch_n_done = 0
        page.batch_n_failed = 0
        page.batch_total_in = 0
        page.batch_total_out = 0
        page.batch_timer.start()
        page._set_running(True)
        page.progress.setValue(99)

        page.on_finished_ok(300)
        qapp.processEvents()

        assert page.progress.value() == 100
        assert page.metric_widgets["progress"][1].text() == "进度：100%"
        assert item.status == "done"
        assert page.batch_active is False
        assert page.lbl_state.text() == "批量完成"

    def test_batch_totals_not_overflowing_for_multi_gib_outputs(
            self, page, qapp, monkeypatch, tmp_path):
        """回归截图案例：3 个 >7 GB 的成品累计后总输出不得为负、压缩率不得虚高。"""
        from compressor.media import MediaInfo
        from compressor.queue import QueueItem

        in_sizes = [12_094_001_989, 12_058_659_970, 11_706_191_744]
        out_sizes = [11_637_246_203, 7_610_216_688, 10_780_722_443]
        items = [
            QueueItem(
                input=str(tmp_path / f"in{i}.mkv"),
                output=str(tmp_path / f"out{i}.mkv"), status="running",
                in_size=in_size,
                media=MediaInfo(duration=100.0, size=in_size))
            for i, in_size in enumerate(in_sizes)
        ]
        page.queue_items = items
        page.batch_active = True
        page.batch_stop = False
        page.batch_n_done = 0
        page.batch_n_failed = 0
        page.batch_total_in = 0
        page.batch_total_out = 0
        page.batch_timer.start()
        page._set_running(True)
        # 本测试手动逐项投喂，不让 _batch_after_item 启动真实探测线程
        monkeypatch.setattr(page, "_batch_after_item", lambda: None)

        for it, out_size in zip(items, out_sizes):
            page.current_item = it
            page.worker._finalized = False  # 复用同一 worker 跑下一项
            page.worker._finalize("ok", out_size)

        assert [it.out_size for it in items] == out_sizes
        assert page.batch_total_in == sum(in_sizes)
        assert page.batch_total_out == sum(out_sizes)

        popups = []
        monkeypatch.setattr(
            QMessageBox, "information",
            staticmethod(lambda *a, **k: popups.append(a[2]) or
                         QMessageBox.StandardButton.Ok))
        page._batch_finish("completed")

        assert len(popups) == 1
        # 30,028,185,334 B = 27.97 GiB；相对 33.40 GiB 输入压缩率 16.3%
        assert "总输出：27.97 GB" in popups[0]
        assert "总压缩率：16.3%" in popups[0]
        assert "-4331553034" not in popups[0]

    def test_finish_ok_survives_sync_controls_exception(
            self, page, qapp, monkeypatch):
        page._set_running(True)
        page.elapsed.start()
        page.progress.setValue(99)

        def boom():
            raise RuntimeError("sync boom")

        monkeypatch.setattr(page, "_sync_controls", boom)
        page.on_finished_ok(1234)
        qapp.processEvents()

        assert page.progress.value() == 100
        assert page._running is False
        assert "编码完成" in page.lbl_state.text()
        text = page.txt_log.toPlainText()
        assert "界面异常" in text and "sync boom" in text

    def test_failed_slot_updates_state_before_stopping(
            self, page, qapp, monkeypatch):
        page._set_running(True)

        def boom():
            raise RuntimeError("stop boom")

        monkeypatch.setattr(page, "_sync_controls", boom)
        page.on_failed("ffmpeg 退出码 1，详见日志")
        qapp.processEvents()

        assert page._running is False
        assert "编码失败" in page.lbl_state.text()
        assert "ffmpeg 退出码 1" in page.txt_log.toPlainText()
        assert "界面异常" in page.txt_log.toPlainText()


class TestBitrateMetric:
    """任务状态区的当前比特率显示。"""

    @pytest.mark.parametrize("raw,expect", [
        ("4000kbits/s", 4000.0),
        (" 850.5kbits/s", 850.5),
        ("1.5Mbits/s", 1500.0),
        ("800bits/s", 0.8),
        ("N/A", 0.0),
        ("", 0.0),
        (None, 0.0),
    ])
    def test_parse_bitrate(self, raw, expect):
        from compressor.util import parse_bitrate

        assert parse_bitrate(raw) == pytest.approx(expect)

    def test_fmt_bitrate(self):
        from compressor.util import fmt_bitrate

        assert fmt_bitrate(4000.0) == "4.00 Mbps"
        assert fmt_bitrate(850.0) == "850 kbps"
        assert fmt_bitrate(0.0) == "—"
        assert fmt_bitrate(-1.0) == "—"

    def test_status_box_has_bitrate_cell(self, page):
        assert page.metric_widgets["bitrate"][1].text() == "比特率：—"

    def test_progress_updates_bitrate(self, page):
        page.on_progress(_progress_info(10.0))
        assert page.metric_widgets["bitrate"][1].text() == "比特率：4.00 Mbps"
        info = _progress_info(12.0)
        info["bitrate"] = "1.5Mbits/s"
        page.on_progress(info)
        assert page.metric_widgets["bitrate"][1].text() == "比特率：1.50 Mbps"
        info["bitrate"] = "N/A"
        page.on_progress(info)
        assert page.metric_widgets["bitrate"][1].text() == "比特率：—"

    def test_finished_shows_final_average_bitrate(self, page):
        from compressor.media import MediaInfo

        page.media = MediaInfo(duration=100.0, size=10000)
        page.on_progress(_progress_info(50.0))
        page.on_finished_ok(16_000_000)  # 16 MB / 100 s ≈ 1.28 Mbps
        assert page.metric_widgets["bitrate"][1].text() == "比特率：1.28 Mbps"


class TestRunLog:
    def test_runlog_writes_and_rotates(self, qapp, monkeypatch):
        from compressor import runlog

        runlog.log("t", "hello-world")
        p = runlog.log_file_path()
        assert p.exists()
        assert "hello-world" in p.read_text(encoding="utf-8")

        monkeypatch.setattr(runlog, "MAX_BYTES", 200)
        for i in range(20):
            runlog.log("t", f"line-{i}-" + "x" * 40)
        old = p.with_name(p.name + ".1")
        assert old.exists(), "超限应轮转出 .1 旧档"
        assert p.stat().st_size <= 260

        runlog.log("t", "after-rotation")
        assert "after-rotation" in p.read_text(encoding="utf-8")
