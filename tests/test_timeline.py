"""时间轴范围选择控件（RangeTimeline）单元测试：状态钳制、手柄拖动、轨道定位。"""

from __future__ import annotations

import pytest

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from timeline import RangeTimeline


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def timeline(qapp):
    w = RangeTimeline()
    w.resize(600, RangeTimeline.HEIGHT)
    w.show()
    qapp.processEvents()
    w.set_duration(10_000)
    w.set_range(0, 10_000)
    qapp.processEvents()
    yield w
    w.close()


def _send(widget, kind, x, button=Qt.MouseButton.LeftButton,
          buttons=Qt.MouseButton.LeftButton):
    local = QPointF(x, widget.height() / 2)
    global_pos = QPointF(widget.mapToGlobal(QPoint(int(x), widget.height() // 2)))
    ev = QMouseEvent(
        kind, local, global_pos, button, buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, ev)


def _press(widget, x, qapp):
    _send(widget, QEvent.Type.MouseButtonPress, x)
    qapp.processEvents()


def _move(widget, x, qapp):
    _send(widget, QEvent.Type.MouseMove, x,
          button=Qt.MouseButton.NoButton, buttons=Qt.MouseButton.LeftButton)
    qapp.processEvents()


def _release(widget, x, qapp):
    _send(widget, QEvent.Type.MouseButtonRelease, x,
          buttons=Qt.MouseButton.NoButton)
    qapp.processEvents()


def _x_of(widget, ms):
    return widget._ms_to_x(ms)


class TestState:
    def test_initial_is_empty(self, qapp):
        w = RangeTimeline()
        assert w.duration_ms() == 0
        assert w.start_ms() == 0
        assert w.end_ms() == 0
        assert w.position_ms() == 0

    def test_set_and_clamp(self, timeline):
        timeline.set_range(2000, 8000)
        timeline.set_position(1500)
        assert (timeline.start_ms(), timeline.end_ms()) == (2000, 8000)
        assert timeline.position_ms() == 1500

        # 超出时长钳制到 duration
        timeline.set_range(-100, 99_999)
        assert (timeline.start_ms(), timeline.end_ms()) == (0, 10_000)
        timeline.set_position(50_000)
        assert timeline.position_ms() == 10_000

    def test_invalid_range_collapses_to_start(self, timeline):
        timeline.set_range(6000, 3000)
        assert timeline.start_ms() == 6000
        assert timeline.end_ms() == 6000

    def test_shorter_duration_clamps_existing_values(self, timeline):
        timeline.set_range(4000, 9000)
        timeline.set_position(7500)
        timeline.set_duration(5000)
        assert timeline.duration_ms() == 5000
        assert timeline.start_ms() == 4000
        assert timeline.end_ms() == 5000
        assert timeline.position_ms() == 5000

    def test_same_value_does_not_emit_or_fail(self, timeline):
        timeline.set_range(1000, 2000)
        timeline.set_position(1200)
        assert timeline.position_ms() == 1200


class TestDragHandles:
    def test_drag_in_handle_emits_range_changed(self, timeline, qapp):
        timeline.set_range(0, 10_000)
        changes, drags, seeks = [], [], []
        timeline.range_changed.connect(lambda a, b: changes.append((a, b)))
        timeline.drag_started.connect(lambda: drags.append(True))
        timeline.seek_requested.connect(seeks.append)

        _press(timeline, _x_of(timeline, 0), qapp)
        _move(timeline, _x_of(timeline, 3000), qapp)
        _release(timeline, _x_of(timeline, 3000), qapp)

        assert len(drags) == 1
        assert changes[-1] == (3000, 10_000)
        assert timeline.start_ms() == 3000
        assert seeks == []  # 拖手柄不跳播放位置

    def test_drag_out_handle(self, timeline, qapp):
        timeline.set_range(1000, 10_000)
        changes, seeks = [], []
        timeline.range_changed.connect(lambda a, b: changes.append((a, b)))
        timeline.seek_requested.connect(seeks.append)

        _press(timeline, _x_of(timeline, 10_000), qapp)
        _move(timeline, _x_of(timeline, 6500), qapp)
        _release(timeline, _x_of(timeline, 6500), qapp)

        assert changes[-1] == (1000, 6500)
        assert timeline.end_ms() == 6500
        assert seeks == []

    def test_in_cannot_cross_out(self, timeline, qapp):
        timeline.set_range(2000, 5000)
        _press(timeline, _x_of(timeline, 2000), qapp)
        _move(timeline, _x_of(timeline, 9000), qapp)
        _release(timeline, _x_of(timeline, 9000), qapp)
        assert timeline.start_ms() == 5000 - 1
        assert timeline.end_ms() == 5000

    def test_out_cannot_cross_in(self, timeline, qapp):
        timeline.set_range(2000, 5000)
        _press(timeline, _x_of(timeline, 5000), qapp)
        _move(timeline, _x_of(timeline, 100), qapp)
        _release(timeline, _x_of(timeline, 100), qapp)
        assert timeline.start_ms() == 2000
        assert timeline.end_ms() == 2001

    def test_drag_clamped_at_edges(self, timeline, qapp):
        timeline.set_range(2000, 8000)
        # 往里拖出点：左端不出界
        _press(timeline, _x_of(timeline, 8000), qapp)
        _move(timeline, -500, qapp)
        _release(timeline, -500, qapp)
        assert timeline.end_ms() == 2001
        # 再往右拖到超出右边界：钳制到 duration
        _press(timeline, _x_of(timeline, 2001), qapp)
        _move(timeline, timeline.width() + 500, qapp)
        _release(timeline, timeline.width() + 500, qapp)
        assert timeline.end_ms() == 10_000


class TestSeekTrack:
    def test_click_and_drag_track_seeks(self, timeline, qapp):
        seeks = []
        timeline.seek_requested.connect(seeks.append)
        timeline.set_range(1000, 9000)

        _press(timeline, _x_of(timeline, 4000), qapp)
        _move(timeline, _x_of(timeline, 6000), qapp)
        _release(timeline, _x_of(timeline, 6000), qapp)

        assert seeks[0] == pytest.approx(4000, abs=20)
        assert seeks[-1] == pytest.approx(6000, abs=20)
        assert timeline.position_ms() == pytest.approx(6000, abs=20)

    def test_click_outside_clamps(self, timeline, qapp):
        seeks = []
        timeline.seek_requested.connect(seeks.append)
        timeline.set_range(1000, 9000)
        _press(timeline, -200, qapp)
        _release(timeline, -200, qapp)
        _press(timeline, timeline.width() + 200, qapp)
        _release(timeline, timeline.width() + 200, qapp)
        assert seeks == [0, 10_000]

    def test_no_duration_ignores_mouse(self, qapp):
        w = RangeTimeline()
        w.resize(600, RangeTimeline.HEIGHT)
        w.show()
        qapp.processEvents()
        seeks, changes, drags = [], [], []
        w.seek_requested.connect(seeks.append)
        w.range_changed.connect(lambda a, b: changes.append((a, b)))
        w.drag_started.connect(lambda: drags.append(True))
        _press(w, 300, qapp)
        _move(w, 400, qapp)
        _release(w, 400, qapp)
        assert seeks == [] and changes == [] and drags == []
        w.close()

    def test_paint_does_not_fail(self, timeline, qapp):
        assert not timeline.grab().isNull()
        timeline.set_duration(0)
        timeline.update()
        qapp.processEvents()
        assert not timeline.grab().isNull()