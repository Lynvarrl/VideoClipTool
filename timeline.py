"""时间轴范围选择控件：在轨道上直接拖动入点 / 出点手柄，点击或拖动轨道定位播放位置。

用于「单片截取」页：免去反复点「设为入点 / 设为出点」的步骤，直接在时间轴上
拖出要保留的区间。控件只负责显示与交互，真实打点/跳转由外部信号处理。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from ui_kit import PALETTE


class RangeTimeline(QWidget):
    """毫秒精度的时间轴：两个可拖动的手柄（入点 / 出点）+ 可拖动播放头。

    信号：
      drag_started()                —— 开始任何鼠标拖动（外部可暂停播放）
      seek_requested(ms)            —— 点击/拖动轨道请求跳转
      range_changed(start_ms, end_ms) —— 拖动入点/出点手柄后新的区间
    """

    seek_requested = Signal(int)
    range_changed = Signal(int, int)
    drag_started = Signal()

    # 布局几何（像素）：上方留出「入 / 出」标签，下方是轨道与手柄
    HEIGHT = 60
    PAD_X = 14
    TRACK_Y = 34
    TRACK_H = 10
    HIT_TOL = 11  # 手柄命中容差（像素）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._duration = 0
        self._start = 0
        self._end = 0
        self._position = 0
        self._drag: str | None = None  # "in" / "out" / "playhead"
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip(
            "拖动「入」「出」手柄调整截取范围；点击或拖动轨道定位播放位置"
        )

    # ------------------------------------------------------------------
    # 状态读写
    # ------------------------------------------------------------------

    def duration_ms(self) -> int:
        return self._duration

    def start_ms(self) -> int:
        return self._start

    def end_ms(self) -> int:
        return self._end

    def position_ms(self) -> int:
        return self._position

    def set_duration(self, ms: int) -> None:
        ms = max(0, int(ms))
        if ms == self._duration:
            return
        self._duration = ms
        self._start = min(self._start, ms)
        self._end = min(self._end, ms)
        if self._end < self._start:
            self._end = self._start
        self._position = min(self._position, ms)
        self.update()

    def set_range(self, start_ms: int, end_ms: int) -> None:
        start = max(0, min(int(start_ms), self._duration))
        end = max(0, min(int(end_ms), self._duration))
        if end < start:
            end = start
        if start == self._start and end == self._end:
            return
        self._start = start
        self._end = end
        self.update()

    def set_position(self, ms: int) -> None:
        ms = max(0, min(int(ms), self._duration))
        if ms == self._position:
            return
        self._position = ms
        self.update()

    # ------------------------------------------------------------------
    # 坐标换算
    # ------------------------------------------------------------------

    def _track_rect(self) -> QRectF:
        width = max(1.0, self.width() - 2 * self.PAD_X)
        return QRectF(self.PAD_X, self.TRACK_Y, width, self.TRACK_H)

    def _ms_to_x(self, ms: int) -> float:
        track = self._track_rect()
        if self._duration <= 0:
            return track.left()
        ratio = max(0.0, min(1.0, ms / self._duration))
        return track.left() + ratio * track.width()

    def _x_to_ms(self, x: float) -> int:
        track = self._track_rect()
        if self._duration <= 0:
            return 0
        ratio = max(0.0, min(1.0, (x - track.left()) / track.width()))
        return int(round(ratio * self._duration))

    # ------------------------------------------------------------------
    # 鼠标交互
    # ------------------------------------------------------------------

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (self._duration <= 0
                or event.button() != Qt.MouseButton.LeftButton):
            return super().mousePressEvent(event)
        x = event.position().x()
        in_x = self._ms_to_x(self._start)
        out_x = self._ms_to_x(self._end)
        d_in = abs(x - in_x)
        d_out = abs(x - out_x)
        if min(d_in, d_out) <= self.HIT_TOL:
            self._drag = "in" if d_in <= d_out else "out"
        else:
            self._drag = "playhead"
        self.drag_started.emit()
        if self._drag == "playhead":
            self._seek_to_x(x)
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        x = event.position().x()
        if self._drag is None:
            self._update_cursor(x)
            return
        if self._drag == "playhead":
            self._seek_to_x(x)
            event.accept()
            return
        ms = self._x_to_ms(x)
        if self._drag == "in":
            new_start = max(0, min(ms, self._end - 1))
            if new_start != self._start:
                self._start = new_start
                self.update()
                self.range_changed.emit(self._start, self._end)
        else:  # "out"
            new_end = min(self._duration, max(ms, self._start + 1))
            if new_end != self._end:
                self._end = new_end
                self.update()
                self.range_changed.emit(self._start, self._end)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._drag is None:
            self.unsetCursor()
        super().leaveEvent(event)

    def _seek_to_x(self, x: float) -> None:
        ms = self._x_to_ms(x)
        self._position = ms
        self.update()
        self.seek_requested.emit(ms)

    def _update_cursor(self, x: float) -> None:
        if self._duration <= 0:
            self.unsetCursor()
            return
        near = min(
            abs(x - self._ms_to_x(self._start)),
            abs(x - self._ms_to_x(self._end)),
        ) <= self.HIT_TOL
        self.setCursor(
            Qt.CursorShape.SizeHorCursor if near
            else Qt.CursorShape.PointingHandCursor
        )

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.isEnabled():
            p.setOpacity(0.45)

        track = self._track_rect()
        radius = track.height() / 2

        # 轨道底色
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(PALETTE["track"]))
        p.drawRoundedRect(track, radius, radius)

        if self._duration <= 0:
            p.setPen(QColor(PALETTE["text_faint"]))
            font = QFont(self.font())
            font.setPixelSize(11)
            p.setFont(font)
            p.drawText(QRectF(0, 0, self.width(), self.height()),
                       Qt.AlignmentFlag.AlignCenter,
                       "导入视频后可在此拖动入点 / 出点")
            p.end()
            return

        in_x = self._ms_to_x(self._start)
        out_x = self._ms_to_x(self._end)
        pos_x = self._ms_to_x(self._position)

        # 选中的截取区间
        if out_x > in_x:
            sel = QRectF(in_x, track.top(), out_x - in_x, track.height())
            p.setBrush(QColor(PALETTE["accent_soft2"]))
            p.drawRoundedRect(sel, radius, radius)

        # 播放头：深色竖线 + 轨道上的白色圆点
        p.setPen(QPen(QColor(PALETTE["title"]), 2))
        p.drawLine(QPointF(pos_x, 20), QPointF(pos_x, track.bottom() + 8))
        p.setPen(QPen(QColor(PALETTE["title"]), 1.5))
        p.setBrush(QColor(PALETTE["surface"]))
        p.drawEllipse(QPointF(pos_x, track.center().y()), 4.2, 4.2)

        # 入点 / 出点手柄（带「入」「出」标签）
        badge_w, badge_h = 26, 18
        font = QFont(self.font())
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.DemiBold)
        for x, color, label in (
            (in_x, PALETTE["accent"], "入"),
            (out_x, PALETTE["accent_deep"], "出"),
        ):
            p.setPen(QPen(QColor(color), 5, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(x, 22), QPointF(x, track.bottom() + 10))

            bx = min(max(x - badge_w / 2, 0.0), max(0.0, self.width() - badge_w))
            badge = QRectF(bx, 3, badge_w, badge_h)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color))
            p.drawRoundedRect(badge, 6, 6)
            p.setPen(QColor("#FFFFFF"))
            p.setFont(font)
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)

        p.end()