"""预览区秒步进：按住 Shift 时 1 秒按钮变 10 秒（文字与步长同步）。"""

from __future__ import annotations

import pytest

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from main_window import STEP_SEC_FAST_MS, STEP_SEC_MS


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def window(qapp):
    from main_window import MainWindow

    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    win.close()


class FakePlayer:
    """只实现 _step 用到的四个接口，位置可断言。"""

    def __init__(self, duration=60_000, position=20_000):
        self.duration_ms = duration
        self.position_ms = position
        self.paused = False

    def duration(self):
        return self.duration_ms

    def position(self):
        return self.position_ms

    def setPosition(self, ms):  # noqa: N802 - 与 Qt API 同名
        self.position_ms = ms

    def pause(self):
        self.paused = True

    def stop(self):  # 关闭窗口 closeEvent 会调用 player.stop()
        self.paused = True


@pytest.fixture()
def player(window, monkeypatch):
    fake = FakePlayer()
    monkeypatch.setattr(window, "player", fake)
    return fake


def _press_shift(widget, qapp):
    QApplication.sendEvent(
        widget,
        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Shift,
                  Qt.KeyboardModifier.ShiftModifier),
    )
    qapp.processEvents()


def _release_shift(widget, qapp):
    QApplication.sendEvent(
        widget,
        QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Shift,
                  Qt.KeyboardModifier.NoModifier),
    )
    qapp.processEvents()


class TestStepLabels:
    def test_default_is_one_second(self, window):
        assert window.btn_sec_back.text() == "◀1秒"
        assert window.btn_sec_fwd.text() == "1秒▶"
        assert window._sec_step() == STEP_SEC_MS == 1000

    def test_shift_switches_labels_to_ten(self, window):
        window.shift_watch.set_down(True)
        assert window.btn_sec_back.text() == "◀10秒"
        assert window.btn_sec_fwd.text() == "10秒▶"
        assert window._sec_step() == STEP_SEC_FAST_MS == 10_000

    def test_release_restores_labels(self, window):
        window.shift_watch.set_down(True)
        window.shift_watch.set_down(False)
        assert window.btn_sec_fwd.text() == "1秒▶"
        assert window._sec_step() == STEP_SEC_MS

    def test_tooltips_mention_both_steps(self, window):
        assert "1 秒" in window.btn_sec_fwd.toolTip()
        assert "10 秒" in window.btn_sec_fwd.toolTip()
        window.shift_watch.set_down(True)
        assert "10 秒" in window.btn_sec_fwd.toolTip()
        assert "1 秒" in window.btn_sec_fwd.toolTip()

    def test_frame_buttons_untouched(self, window):
        """Shift 只影响秒步进，帧按钮保持原样。"""
        window.shift_watch.set_down(True)
        assert window.btn_frame_back.text() == "◀帧"
        assert window.btn_frame_fwd.text() == "帧▶"

    def test_button_width_stays_put(self, window, qapp):
        """文字在 1秒/10秒 之间切换时宽度不变，否则整行控件会抖。"""
        before = (window.btn_sec_back.width(), window.btn_sec_fwd.width())
        window.shift_watch.set_down(True)
        qapp.processEvents()
        after = (window.btn_sec_back.width(), window.btn_sec_fwd.width())
        assert after == before
        assert window.btn_sec_back.width() == window.btn_sec_fwd.width()


class TestShiftTracking:
    def test_shift_tracked_regardless_of_focus(self, window, qapp):
        """焦点在时间控件上时按 Shift 也要生效（应用级事件过滤器）。"""
        _press_shift(window.te_in, qapp)
        assert window.shift_watch.is_down()
        assert window.btn_sec_fwd.text() == "10秒▶"
        _release_shift(window.te_in, qapp)
        assert not window.shift_watch.is_down()
        assert window.btn_sec_fwd.text() == "1秒▶"

    def test_shift_tracked_on_other_widgets(self, window, qapp):
        """焦点在列表/滑块上也一样。"""
        _press_shift(window.table, qapp)
        assert window.shift_watch.is_down()
        _release_shift(window.table, qapp)
        assert not window.shift_watch.is_down()

    def test_window_deactivate_resets(self, window, qapp):
        """Alt+Tab 收不到 KeyRelease，失活时必须复位，否则标签卡在 10 秒。"""
        _press_shift(window, qapp)
        assert window.shift_watch.is_down()
        QApplication.sendEvent(window, QEvent(QEvent.Type.WindowDeactivate))
        qapp.processEvents()
        assert not window.shift_watch.is_down()
        assert window.btn_sec_fwd.text() == "1秒▶"

    def test_autorepeat_keeps_state(self, window, qapp):
        """按住不放会重复发 KeyPress，状态不应抖动。"""
        for _ in range(3):
            _press_shift(window, qapp)
        assert window.shift_watch.is_down()
        assert window.btn_sec_fwd.text() == "10秒▶"


class TestStepAmount:
    def test_click_steps_one_second_without_shift(self, window, player):
        start = player.position_ms
        window.btn_sec_fwd.click()
        assert player.position_ms == start + 1000
        window.btn_sec_back.click()
        assert player.position_ms == start

    def test_click_steps_ten_seconds_with_shift(self, window, player):
        window.shift_watch.set_down(True)
        start = player.position_ms
        window.btn_sec_fwd.click()
        assert player.position_ms == start + 10_000
        window.btn_sec_back.click()
        assert player.position_ms == start

    def test_step_pauses_playback(self, window, player):
        window.btn_sec_fwd.click()
        assert player.paused is True

    def test_clamped_at_head(self, window, player):
        player.position_ms = 4_000
        window.shift_watch.set_down(True)
        window.btn_sec_back.click()
        assert player.position_ms == 0

    def test_clamped_at_tail(self, window, player):
        player.position_ms = 55_000
        window.shift_watch.set_down(True)
        window.btn_sec_fwd.click()
        assert player.position_ms == player.duration_ms

    def test_frame_step_uses_fps(self, window, player, monkeypatch):
        """帧步进按源帧率换算（25fps -> 40ms），不受 Shift 影响。"""
        from models import MediaInfo

        media = MediaInfo(
            path="D:/x.mp4", duration_ms=60_000, width=1920, height=1080,
            video_codec="h264", pix_fmt="yuv420p", fps=25.0,
            has_audio=False, audio_codec="", audio_sample_rate=0,
            audio_channels=0,
        )
        monkeypatch.setattr(window, "_current_media", lambda: media)
        window.shift_watch.set_down(True)
        start = player.position_ms
        window.btn_frame_fwd.click()
        assert player.position_ms == start + 40
