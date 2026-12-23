"""界面主题与可复用控件（Claude 风格：暖纸色底 + 陶土橙强调 + 衬线标题）。

主题与逻辑分离：颜色只在这里定义一次，样式表由调色板渲染生成，
界面代码不再内联上百行 QSS。
"""

from __future__ import annotations

import os
from string import Template

from PySide6.QtCore import QEvent, QObject, QPointF, QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QWheelEvent
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSplitter,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

# ---------------------------------------------------------------------------
# 字体：优先使用带 wght 轴的可变字体，实现"无极字重"
# ---------------------------------------------------------------------------

# 带 wght 轴的可变字体候选（按优先级）。装了哪个用哪个；都没装则回退到
# 静态多字重字体（字重会吸附到 400/700，避免仿粗体）。
VARIABLE_SANS = (
    "Source Han Sans VF",     # 思源黑体可变版（Adobe，含中文）
    "Source Han Sans SC VF",
    "Source Han Sans HW VF",
    "Noto Sans VF",
    "HarmonyOS Sans SC VF",
    "MiSans VF",
    "Segoe UI Variable",      # Win11 自带（西文，中文仍需上面的候选兜底）
    "Inter",                  # 西文可变字体
    "Roboto Flex",
)
VARIABLE_SERIF = (
    "Source Han Serif VF",    # 思源宋体可变版
    "Source Han Serif SC VF",
)

STATIC_SANS = ("Microsoft YaHei UI", "Microsoft YaHei", "DengXian", "sans-serif")
STATIC_SERIF = ("Georgia", "Times New Roman", "Source Han Serif SC",
                "Songti SC", "SimSun", "serif")

WEIGHT_AXIS = "wght"          # OpenType 字重轴


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# 字重（可变字体下可以是 100-900 之间任意整数；静态字体下会吸附）
WEIGHT_BODY = _env_int("VIDCLIP_UI_WEIGHT_BODY", 400)
WEIGHT_STRONG = _env_int("VIDCLIP_UI_WEIGHT_STRONG", 600)   # 卡片标题/徽标/主按钮
WEIGHT_TITLE = _env_int("VIDCLIP_UI_WEIGHT_TITLE", 700)     # 大标题


def snap_weight(weight: int, variable: bool) -> int:
    """把字重取值落到安全值上。

    可变字体：直接使用（100-900 任意整数）；
    静态字体：微软雅黑只有 400/700 两个字面、宋体连 700 都没有，
    中间值会被 Qt 做成笔画粗细不一的仿粗体，因此吸附到 400 或 700。
    """
    weight = int(weight)
    if variable:
        return max(100, min(900, weight))
    return 400 if weight < 550 else 700


def _installed_families() -> set:
    try:
        return set(QFontDatabase.families())
    except Exception:  # noqa: BLE001
        return set()


def _quote(family: str) -> str:
    return f"'{family}'" if " " in family else family


def _pick_stack(variable_candidates, static_fallback) -> str:
    """挑选字体栈：已安装的可变字体排在最前，后面接静态回退。"""
    installed = _installed_families()
    chosen = [f for f in variable_candidates if f in installed]
    return ", ".join([_quote(f) for f in chosen] +
                     [_quote(f) for f in static_fallback])


def _font_responds_to_weight(family: str) -> bool:
    """判断某字体是否真的响应 wght 轴：比较不同轴值下的文本宽度。"""
    try:
        if QApplication.instance() is None:
            return False
        probe = "字重 ABC 123"
        widths = []
        for value in (200.0, 900.0):
            font = QFont(family, 13)
            font.setVariableAxis(QFont.Tag(WEIGHT_AXIS), value)
            widths.append(QFontMetricsF(font).horizontalAdvance(probe))
        return abs(widths[0] - widths[1]) > 0.5
    except Exception:  # noqa: BLE001
        return False


_font_cache: dict = {}


def resolve_font() -> tuple:
    """返回 (sans 字体栈, serif 字体栈, 是否支持无极字重)。结果缓存。"""
    if "sans" in _font_cache:
        return (_font_cache["sans"], _font_cache["serif"],
                _font_cache["variable"])

    installed = _installed_families()
    sans_var = next((f for f in VARIABLE_SANS if f in installed), "")
    serif_var = next((f for f in VARIABLE_SERIF if f in installed), "")

    # 西文可变字体（Segoe UI Variable / Inter）不含汉字，只有中文可变字体
    # 或"中文也走可变字体"时才算真正可用；这里以实际测量为准
    variable = bool(sans_var) and _font_responds_to_weight(sans_var)

    sans = _pick_stack(VARIABLE_SANS, STATIC_SANS)
    serif = _pick_stack(VARIABLE_SERIF, STATIC_SERIF)
    _font_cache.update(sans=sans, serif=serif, variable=variable,
                       sans_family=sans_var or STATIC_SANS[0])
    return sans, serif, variable


def font_status_text() -> str:
    """当前界面字体与字重能力，用于日志/帮助信息。"""
    sans, _serif, variable = resolve_font()
    family = _font_cache.get("sans_family", STATIC_SANS[0])
    if variable:
        return (f"界面字体：{family}（可变字体，字重支持 100-900 无级调节；"
                f"当前正文 {WEIGHT_BODY} / 强调 {WEIGHT_STRONG} / 标题 {WEIGHT_TITLE}）")
    return (f"界面字体：{family}（未检测到可变字体，字重已吸附到 "
            f"{snap_weight(WEIGHT_BODY, False)}/{snap_weight(WEIGHT_STRONG, False)}，"
            "避免出现仿粗体；安装思源黑体 VF 等可变字体后可无级调节）")


def variable_weight_available() -> bool:
    return resolve_font()[2]


def build_ui_font(size: int = 13, weight: int | None = None) -> QFont:
    """构造带 wght 轴设置的界面字体（供非 QSS 场景使用）。"""
    sans, _serif, variable = resolve_font()
    family = _font_cache.get("sans_family", STATIC_SANS[0])
    font = QFont(family, size)
    if weight is None:
        weight = WEIGHT_BODY
    font.setWeight(QFont.Weight(int(snap_weight(weight, variable))))
    if variable:
        try:
            font.setVariableAxis(QFont.Tag(WEIGHT_AXIS),
                                 float(snap_weight(weight, variable)))
        except Exception:  # noqa: BLE001
            pass
    # 可变字体不含的字形（如中文）交给栈里的回退字体
    font.setFamilies([f.strip("'") for f in sans.split(",")])
    return font


# ---------------------------------------------------------------------------
# 调色板（Claude / Anthropic 风格的暖色调）
# ---------------------------------------------------------------------------

PALETTE = {
    # 底色与面
    "bg": "#F0EEE6",            # 应用底色：暖纸色
    "surface": "#FFFFFF",       # 卡片面
    "surface_alt": "#FBFAF6",   # 卡片内浅底（交替行 / hover）
    "header_bg": "#F5F3EC",     # 表头
    "track": "#E8E5DA",         # 进度条 / 滑块轨道
    "grid": "#EFEDE4",          # 表格网格线
    # 描边
    "border": "#E5E2D7",
    "border_strong": "#D7D3C4",
    "accent_line": "#C9A992",   # hover 时的描边
    # 文字
    "title": "#26251F",
    "text": "#33322B",
    "text_muted": "#6B6862",
    "text_faint": "#918D7F",
    # 强调色（陶土橙 / book cloth）
    "accent": "#C05F3C",
    "accent_hover": "#AC5232",
    "accent_press": "#95462A",
    "accent_deep": "#8E4227",   # 强调色系上的深色文字
    "accent_soft": "#F8E9DF",   # 选中底
    "accent_soft2": "#EFD6C7",  # 徽标 / 选中加深
    "accent_bright": "#D97757",  # 进度条 / 滑块填充
    "accent_disabled": "#E4C4B4",
    # 视频画面
    "video_bg": "#191817",
    "video_bar": "#211F1C",
    "video_text": "#D2CBBE",
}


# ---------------------------------------------------------------------------
# 样式表
# ---------------------------------------------------------------------------

_QSS = Template(
    """
    QWidget {
        background: $bg; color: $text;
        font-family: $font_sans;
        font-size: 13px; font-weight: $w_body;
    }
    QMainWindow { background: $bg; }
    /* 标签一律透明：否则全局 QWidget 的纸色背景会在白色卡片上留下补丁 */
    QLabel { background: transparent; }
    /* 滚动容器的内容部件透明，让它融入所在卡片（否则透出/垫出杂色块） */
    QScrollArea { background: transparent; border: none; }
    QScrollArea > QWidget { background: transparent; }
    QScrollArea > QWidget > QWidget { background: transparent; }
    /* 分隔条及其子面板透明，否则纸色会盖住白色卡片 */
    QSplitter { background: transparent; }
    QSplitter > QWidget { background: transparent; }
    /* 卡片内部分隔条的凹槽与卡片同色，只有悬停时提示可拖动 */
    QSplitter#previewSplitter::handle:vertical { background: $surface; }
    QSplitter#previewSplitter::handle:vertical:hover { background: $accent_soft2; }
    QSlider { background: transparent; }
    /* 卡片内的结构容器（预览舞台 / 折叠分区）不垫色 */
    QWidget#previewStage, QWidget#collapsibleSection,
    QWidget#sectionHeader, QWidget#audioPanel { background: transparent; }

    /* ---- 标题区 ---- */
    QLabel#appTitle {
        font-family: $font_serif;
        /* 宋体没有粗体面，加粗会变成笔画粗细不一的仿粗体；
           可变字体下使用 wght 轴，静态字体下由 snap_weight 吸附到安全值 */
        font-size: 25px; font-weight: $w_title; color: $title; background: transparent;
    }
    QLabel#appSubtitle {
        color: $text_muted; background: transparent; font-size: 12.5px;
    }
    QFrame#headerRule { background: $border; border: none; max-height: 1px; }
    QLabel#badge {
        background: $accent_soft2; color: $accent_deep; border-radius: 11px;
        padding: 5px 13px; font-weight: $w_strong; font-size: 12.5px;
    }
    QLabel#muted { color: $text_muted; background: transparent; }
    QLabel#faint { color: $text_faint; background: transparent; font-style: italic; }
    QLabel#timecode {
        color: $text; background: transparent;
        font-family: 'Cascadia Mono', Consolas, 'Courier New', monospace;
        font-size: 12px;
    }
    QLabel#progressText { color: $text_muted; background: transparent; }

    /* ---- 卡片：标题放在卡片内部，不再骑在边框线上 ---- */
    QGroupBox {
        background: $surface; border: 1px solid $border; border-radius: 14px;
        margin-top: 6px; padding: 35px 12px 11px 12px;
        font-weight: $w_strong; color: $title;
    }
    QGroupBox::title {
        subcontrol-origin: padding; subcontrol-position: top left;
        left: 14px; top: 8px; padding: 0;
        background: transparent; color: $title;
    }

    /* ---- 按钮 ---- */
    QPushButton {
        background: $surface; border: 1px solid $border_strong; border-radius: 9px;
        padding: 7px 15px; color: $text;
    }
    QPushButton:hover { background: $surface_alt; border-color: $accent_line; }
    QPushButton:pressed { background: $accent_soft; }
    QPushButton:disabled {
        color: $text_faint; background: $surface_alt; border-color: $border;
    }
    QPushButton#primary {
        background: $accent; color: #FFFFFF; border: 1px solid $accent;
        font-weight: $w_strong;
    }
    QPushButton#primary:hover { background: $accent_hover; border-color: $accent_hover; }
    QPushButton#primary:pressed { background: $accent_press; border-color: $accent_press; }
    QPushButton#primary:disabled {
        background: $accent_disabled; border-color: $accent_disabled; color: #FCF3ED;
    }

    /* ---- 输入 ---- */
    QLineEdit, QComboBox, QTimeEdit, QPlainTextEdit {
        background: $surface; border: 1px solid $border_strong; border-radius: 9px;
        padding: 6px 10px; color: $text;
        selection-background-color: $accent_soft2; selection-color: $text;
    }
    QLineEdit:focus, QComboBox:focus, QTimeEdit:focus, QPlainTextEdit:focus {
        border: 1px solid $accent;
    }
    QLineEdit:disabled, QComboBox:disabled, QTimeEdit:disabled {
        background: $surface_alt; color: $text_faint;
    }
    QComboBox::drop-down { border: none; width: 22px; }
    QComboBox QAbstractItemView {
        background: $surface; border: 1px solid $border_strong; border-radius: 9px;
        padding: 4px; selection-background-color: $accent_soft; selection-color: $text;
    }

    /* ---- 表格 ---- */
    QTableWidget {
        background: $surface; border: 1px solid $border; border-radius: 12px;
        gridline-color: $grid; color: $text;
        alternate-background-color: $surface_alt;
        selection-background-color: $accent_soft; selection-color: $text;
    }
    QHeaderView::section {
        background: $header_bg; color: $text_muted; border: none;
        border-bottom: 1px solid $border; padding: 9px 8px; font-weight: $w_strong;
    }
    QTableWidget::item { padding: 6px 8px; }
    QTableWidget::item:selected { background: $accent_soft; color: $accent_deep; }

    /* ---- 进度与滑块 ---- */
    QProgressBar {
        border: 1px solid $border; border-radius: 7px; background: $track;
        min-height: 8px; max-height: 8px;
    }
    QProgressBar::chunk { background: $accent_bright; border-radius: 6px; }
    QSlider::groove:horizontal { height: 5px; background: $track; border-radius: 3px; }
    QSlider::sub-page:horizontal { background: $accent_bright; border-radius: 3px; }
    QSlider::handle:horizontal {
        width: 14px; height: 14px; margin: -5px 0; background: #FFFFFF;
        border: 2px solid $accent; border-radius: 8px;
    }
    QSlider::handle:horizontal:hover { background: $accent_soft; }

    /* ---- 视频画面 ---- */
    QVideoWidget { background: $video_bg; }
    QFrame#previewSurface {
        background: $video_bg; border: 1px solid $border; border-radius: 12px;
    }
    QPushButton#zoomHandle {
        background: rgba(32, 31, 28, 0.55); border: 1px solid rgba(255,255,255,0.18);
        border-radius: 15px; color: #F0EAE0; font-size: 14px; padding: 0;
    }
    QPushButton#zoomHandle:hover { background: rgba(192, 95, 60, 0.85); }
    QWidget#zoomPage { background: $video_bg; }
    QWidget#zoomBar { background: $video_bar; }
    QFrame#zoomFrame { background: $video_bg; }
    QLabel#zoomHint { color: $video_text; background: transparent; font-size: 12.5px; }

    /* ---- 分隔条 ---- */
    QSplitter::handle { background: $bg; }
    QSplitter::handle:hover { background: $accent_soft2; }
    QSplitter::handle:horizontal { width: 9px; }
    QSplitter::handle:vertical { height: 9px; }

    /* ---- 可折叠分区 ---- */
    QLabel#sectionTitle {
        color: $text_muted; background: transparent; font-weight: $w_strong;
    }
    QToolButton#collapseBtn {
        background: transparent; border: none; padding: 0; color: $text_muted;
    }
    QToolButton#collapseBtn:hover { background: $accent_soft; border-radius: 6px; }

    /* ---- 菜单 / 状态栏 / 提示 ---- */
    QMenuBar { background: transparent; }
    QMenuBar::item { padding: 5px 12px; border-radius: 7px; }
    QMenuBar::item:selected { background: $accent_soft; }
    QMenu {
        background: $surface; border: 1px solid $border_strong;
        border-radius: 10px; padding: 4px;
    }
    QMenu::item { padding: 7px 24px; border-radius: 7px; }
    QMenu::item:selected { background: $accent_soft; color: $accent_deep; }
    QStatusBar { background: $bg; color: $text_muted; border-top: 1px solid $border; }
    QToolTip {
        background: $title; color: $bg; border: none; padding: 5px 9px; border-radius: 6px;
    }
    QScrollArea { background: transparent; border: none; }

    /* ---- 滚动条 ---- */
    QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
    QScrollBar::handle:vertical {
        background: $border_strong; border-radius: 5px; min-height: 30px;
    }
    QScrollBar::handle:vertical:hover { background: #BFBAA9; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
    QScrollBar::handle:horizontal {
        background: $border_strong; border-radius: 5px; min-width: 30px;
    }
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }

    /* ---- 顶部导航（功能页切换） ---- */
    QPushButton#navItem {
        background: transparent; border: none; border-radius: 9px;
        padding: 7px 18px; color: $text_muted;
    }
    QPushButton#navItem:hover { background: $accent_soft; color: $text; }
    QPushButton#navItem:checked {
        background: $accent; color: #FFFFFF; font-weight: $w_strong;
    }

    /* ---- 压片页 ---- */
    /* 压片页卡片较多，用更紧凑的内边距，避免把页面撑得过长 */
    QWidget#compressorPage QGroupBox {
        margin-top: 4px; padding: 30px 12px 10px 12px;
    }
    QLabel#mediaInfo, QLabel#mediaInfoOk, QLabel#mediaInfoError {
        border-radius: 8px; padding: 7px 9px;
        font-family: 'Cascadia Mono', Consolas, 'Courier New', monospace;
        font-size: 12px;
    }
    QLabel#mediaInfo {
        background: $surface_alt; border: 1px solid $border_strong; color: $text_muted;
    }
    QLabel#mediaInfoOk {
        background: #F1F7EF; border: 1px solid #C6DEC2; color: #3C6B39;
    }
    QLabel#mediaInfoError {
        background: #FBEFEC; border: 1px solid #E6C3BC; color: #9A3B2E;
    }
    QPlainTextEdit#cmdPreview {
        background: $surface_alt; border: 1px solid $border; color: $text;
        font-family: 'Cascadia Mono', Consolas, 'Courier New', monospace;
        font-size: 12px;
    }
    QPlainTextEdit#compressLog {
        font-family: 'Cascadia Mono', Consolas, 'Courier New', monospace;
        font-size: 12px;
    }
    QLabel#stateIdle { color: $text_muted; }
    QLabel#stateRun { color: #2F6FB3; font-weight: $w_strong; }
    QLabel#stateOk { color: #2E7D4F; font-weight: $w_strong; }
    QLabel#stateFail { color: #B23B2C; font-weight: $w_strong; }

    QDialog { background: $bg; }
    """
)


def app_stylesheet() -> str:
    """按调色板 + 字体栈 + 字重渲染出完整应用样式表。"""
    sans, serif, variable = resolve_font()
    values = dict(PALETTE)
    values.update(
        font_sans=sans,
        font_serif=serif,
        w_body=snap_weight(WEIGHT_BODY, variable),
        w_strong=snap_weight(WEIGHT_STRONG, variable),
        w_title=snap_weight(WEIGHT_TITLE, variable),
    )
    return _QSS.substitute(values)


# ---------------------------------------------------------------------------
# 可复用控件
# ---------------------------------------------------------------------------


class PolicySplitter(QSplitter):
    """按固定策略分配两个子项高度/宽度的分隔条（双项）。

    QSplitter 自身在尺寸变化时的增量分配会把空间全部给到一侧，
    这里在自身 resize 完成后重新按策略分配：
    第二个子项最多占 ``second_max_ratio``，其余给第一个子项；
    用户手动拖动分隔条后（``user_adjusted``）不再干预。
    """

    def __init__(self, *args, second_max_ratio: float = 0.58, **kwargs):
        super().__init__(*args, **kwargs)
        self.second_max_ratio = second_max_ratio
        self.user_adjusted = False

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.apply_policy()

    def apply_policy(self) -> None:
        if self.count() != 2 or self.user_adjusted:
            return
        total = self.height() - self.handleWidth() if self.orientation() == \
            Qt.Orientation.Vertical else self.width() - self.handleWidth()
        if total <= 10:
            return
        second_need = self.widget(1).sizeHint().height()
        second = min(second_need, int(total * self.second_max_ratio))
        first = total - second
        if first <= 0 or second <= 0:
            return
        current = self.sizes()
        if len(current) == 2 and abs(current[0] - first) <= 1:
            return
        self.setSizes([first, second])


class WheelScrollFilter(QObject):
    """应用级滚轮分流：普通滚轮滚动外层滚动区，不误改指针下的选择控件/标签栏。

    覆盖下拉框（QComboBox）、数字/时间输入框（QAbstractSpinBox，含 QSpinBox /
    QDoubleSpinBox / QTimeEdit）、滑块（QSlider）与标签栏（QTabBar，Qt 默认允许
    滚轮在标签栏上直接切换「基础 / 高级 / 原始参数」等页签）。这些控件默认会
    接受滚轮改值/切换，鼠标在页面上滚动时一旦停在它们上面就会意外改变界面状态。

    约定：
    * 普通滚轮：把原始滚轮事件转发给最近的可滚动外层 ``QAbstractScrollArea``
      视口（直接改 scrollbar value 也能动，但会丢失触控板惯性/单步像素等细节，
      所以重发原事件），控件值与当前页签保持不变；不在滚动区内时直接吞掉，避免误改。
    * Ctrl + 滚轮：不拦截，保留控件自身微调与标签栏滚轮切换（想专门滚轮操作时保留出口）。
    * 下拉列表已展开：不拦截列表/弹窗上的滚轮，仍可正常滚动候选列表。
    """

    _CONTROL_TYPES = (QComboBox, QAbstractSpinBox, QSlider, QTabBar)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() != QEvent.Type.Wheel:
            return False
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False
        target = self._control_for(obj)
        if target is None:
            return False
        if isinstance(target, QComboBox) and target.view().isVisible():
            return False

        delta = event.angleDelta()
        if delta.x() == 0 and delta.y() == 0 and not event.pixelDelta().isNull():
            delta = event.pixelDelta()  # 触控板高精度滚动有时只给 pixelDelta
        area = self._scroll_area_for(target, delta)
        if area is not None:
            self._forward_to_viewport(area, event)
        # 无外层滚动区时也吞掉滚轮，宁可不动也不让参数乱跳
        event.accept()
        return True

    @classmethod
    def _control_for(cls, obj) -> QWidget | None:
        """兼容可编辑下拉框/数字框内部 QLineEdit 接收事件的情况。"""
        if not isinstance(obj, QWidget):
            return None
        if isinstance(obj, cls._CONTROL_TYPES):
            return obj
        parent = obj.parentWidget()
        if isinstance(parent, cls._CONTROL_TYPES):
            return parent
        return None

    @staticmethod
    def _bar_can_scroll(bar, delta: int) -> bool:
        if bar.minimum() == bar.maximum():
            return False
        if delta < 0:
            return bar.value() < bar.maximum()
        if delta > 0:
            return bar.value() > bar.minimum()
        return False

    @classmethod
    def _scroll_area_for(cls, widget: QWidget, delta):
        """从控件向外找能响应本次滚动的滚动区（内层到边界时可继续交给外层）。"""
        fallback = None
        p = widget.parentWidget()
        while p is not None:
            if isinstance(p, QAbstractScrollArea):
                if cls._bar_can_scroll(p.verticalScrollBar(), delta.y()) or \
                        cls._bar_can_scroll(p.horizontalScrollBar(), delta.x()):
                    return p
                if fallback is None:
                    fallback = p
            p = p.parentWidget()
        return fallback

    @staticmethod
    def _forward_to_viewport(area: QAbstractScrollArea, event) -> None:
        viewport = area.viewport()
        global_pos = event.globalPosition()
        local_pos = QPointF(viewport.mapFromGlobal(global_pos.toPoint()))
        forward = QWheelEvent(
            local_pos, global_pos,
            event.pixelDelta(), event.angleDelta(),
            event.buttons(), event.modifiers(), event.phase(),
            event.inverted(), event.source(),
        )
        QApplication.sendEvent(viewport, forward)


def install_wheel_scroll_filter(app=None) -> WheelScrollFilter | None:
    """在 QApplication 上幂等安装滚轮分流器（重复调用返回同一实例）。"""
    app = app or QApplication.instance()
    if app is None:
        return None
    existing = getattr(app, "_wheel_scroll_filter", None)
    if existing is not None:
        return existing
    filt = WheelScrollFilter(app)
    app.installEventFilter(filt)
    setattr(app, "_wheel_scroll_filter", filt)
    return filt


class ShiftWatcher(QObject):
    """感知 Shift 是否按住（装在 QApplication 上的事件过滤器）。

    为什么不用控件级按键事件：焦点可能落在时间控件、片段列表、音量滑块上，
    Shift 按下的事件只发给焦点控件，未必冒泡到主窗口；装在应用上则与焦点无关。

    窗口失活或应用切到后台时会复位：这两种情况收不到 KeyRelease，
    状态会一直卡在"按住"，按钮标签就永远显示放大后的步长。
    """

    changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._down = False

    def is_down(self) -> bool:
        return self._down

    def set_down(self, down: bool) -> None:
        down = bool(down)
        if down == self._down:
            return
        self._down = down
        self.changed.emit(down)

    def attach(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def detach(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        kind = event.type()
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Shift:
            self.set_down(True)
        elif kind == QEvent.Type.KeyRelease and event.key() == Qt.Key.Key_Shift:
            self.set_down(False)
        elif kind in (QEvent.Type.WindowDeactivate, QEvent.Type.ApplicationDeactivate):
            self.set_down(False)
        return False


class NavBar(QWidget):
    """顶部分段导航：在主窗口里切换功能页（剪辑 / 压缩）。

    选中项用强调色实心块，其余为幽灵按钮，Claude 风格的分段控件观感。
    """

    currentChanged = Signal(int)

    def __init__(self, items, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.buttons: list[QPushButton] = []
        for index, (text, tip) in enumerate(items):
            btn = QPushButton(text)
            btn.setObjectName("navItem")
            btn.setCheckable(True)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, i=index: self.select(i))
            lay.addWidget(btn)
            self.buttons.append(btn)
        lay.addStretch(1)
        self._index = -1
        self.select(0)

    def select(self, index: int) -> None:
        if index == self._index:
            return
        self._index = index
        for i, btn in enumerate(self.buttons):
            btn.setChecked(i == index)
        self.currentChanged.emit(index)

    def current_index(self) -> int:
        return self._index


class VideoSurface(QVideoWidget):
    """预览画面：额外支持双击（用于放大/还原）。"""

    double_clicked = Signal()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.double_clicked.emit()
        super().mouseDoubleClickEvent(event)


class AspectFrame(QFrame):
    """按宿主（PreviewSurface）当前高度与源宽高比报告 sizeHint 的画面框。

    配合 QHBoxLayout 的 AlignHCenter 使用：宽度始终等于「高度 × 宽高比」，
    使黑底正好贴合画面，两侧留出底色。
    """

    def __init__(self, aspect_provider, parent=None):
        super().__init__(parent)
        self._aspect_provider = aspect_provider

    def sizeHint(self):  # noqa: N802
        parent = self.parentWidget()
        height = parent.height() if parent is not None and parent.height() > 0 else 180
        width = max(80, int(round(height * self._aspect_provider())))
        return QSize(width, height)

    def minimumSizeHint(self):  # noqa: N802
        return QSize(80, 88)


class PreviewSurface(QWidget):
    """预览画面：按源宽高比居中的黑底圆角画面 + 右上角「放大」按钮。

    画面高度由外部（垂直分隔条 / 窗口）决定，宽度按「高度 × 宽高比」取，
    两侧留出底色 —— 这样 16:9 的画面不会被拉成一条又宽又扁的黑条。
    空间不足以按宽高比展开时，退化成与容器同宽（画面上下留黑边）。
    """

    zoom_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("previewStage")
        self._aspect = 16.0 / 9.0

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.frame = AspectFrame(lambda: self._aspect)
        self.frame.setObjectName("previewSurface")
        frame_lay = QVBoxLayout(self.frame)
        frame_lay.setContentsMargins(6, 6, 6, 6)
        frame_lay.setSpacing(0)

        self.video = VideoSurface()
        self.video.setMinimumHeight(76)
        self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.video.double_clicked.connect(self.zoom_requested.emit)
        frame_lay.addWidget(self.video)

        self.btn_zoom = QPushButton("⤢")
        self.btn_zoom.setObjectName("zoomHandle")
        self.btn_zoom.setFixedSize(30, 30)
        self.btn_zoom.setToolTip("放大预览（Ctrl+`）")
        self.btn_zoom.setParent(self.frame)
        self.btn_zoom.clicked.connect(self.zoom_requested.emit)
        self.btn_zoom.raise_()

        outer.addWidget(self.frame)
        outer.setAlignment(self.frame, Qt.AlignmentFlag.AlignHCenter)

    def set_aspect(self, width: int, height: int) -> None:
        """设置源画面宽高比（未知时按 16:9）。"""
        self._aspect = width / height if (width > 0 and height > 0) else 16.0 / 9.0
        self.frame.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # 画面框的 sizeHint 依赖自身高度，容器变化后需要失效重算
        self.frame.updateGeometry()
        margin = 14
        self.btn_zoom.move(
            max(0, self.frame.width() - self.btn_zoom.width() - margin), margin
        )
        self.btn_zoom.raise_()

    def sizeHint(self):  # noqa: N802
        return self.frame.sizeHint()


class PreviewZoomPage(QWidget):
    """放大预览页：画面铺满窗口，顶部一条提示栏。

    与主工作区并列放在 QStackedWidget 中，按 Ctrl+` 切换。
    """

    exit_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("zoomPage")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QWidget()
        bar.setObjectName("zoomBar")
        bar_lay = QHBoxLayout(bar)
        bar_lay.setContentsMargins(16, 9, 16, 9)
        bar_lay.setSpacing(12)

        self.lbl_hint = QLabel("放大预览　·　Ctrl+` 或 Esc 退出　·　双击画面也可退出")
        self.lbl_hint.setObjectName("zoomHint")
        self.btn_exit = QPushButton("退出放大")
        bar_lay.addWidget(self.lbl_hint)
        bar_lay.addStretch(1)
        bar_lay.addWidget(self.btn_exit)
        lay.addWidget(bar)

        # 画面放进深色容器：QVideoWidget 在未渲染时不主动绘制背景
        holder = QFrame()
        holder.setObjectName("zoomFrame")
        holder_lay = QVBoxLayout(holder)
        holder_lay.setContentsMargins(0, 0, 0, 0)
        holder_lay.setSpacing(0)
        self.video = VideoSurface()
        self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.video.double_clicked.connect(self.exit_requested.emit)
        holder_lay.addWidget(self.video)
        lay.addWidget(holder, 1)

        self.btn_exit.clicked.connect(self.exit_requested.emit)

    def set_source_name(self, name: str) -> None:
        """提示栏显示当前预览的源文件名。"""
        base = "放大预览" + (f"　·　{name}" if name else "")
        self.lbl_hint.setText(
            f"{base}　·　Ctrl+` 或 Esc 退出　·　双击画面也可退出"
        )


class CollapsibleSection(QWidget):
    """可折叠分区：标题行（箭头 + 文字）+ 内容。

    用于日志这类次要区域，收起后可显著降低窗口所需的最小高度。
    """

    toggled = Signal(bool)

    def __init__(self, title: str, content: QWidget, collapsed: bool = False,
                 parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self.setObjectName("collapsibleSection")
        head = QWidget()
        head.setObjectName("sectionHeader")
        head_lay = QHBoxLayout(head)
        head_lay.setContentsMargins(0, 0, 0, 0)
        head_lay.setSpacing(4)
        self.btn_toggle = QToolButton()
        self.btn_toggle.setObjectName("collapseBtn")
        self.btn_toggle.setCheckable(True)
        self.btn_toggle.setChecked(not collapsed)
        self.btn_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.btn_toggle.setFixedSize(22, 22)
        self.btn_toggle.setToolTip("展开/收起")
        label = QLabel(title)
        label.setObjectName("sectionTitle")
        head_lay.addWidget(self.btn_toggle)
        head_lay.addWidget(label)
        head_lay.addStretch(1)
        self.head = head
        self.label = label
        lay.addWidget(head)
        lay.addWidget(content)

        self.content = content
        self.btn_toggle.toggled.connect(self._apply)
        self._apply(self.btn_toggle.isChecked())

    def _apply(self, expanded: bool) -> None:
        self.content.setVisible(expanded)
        self.btn_toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        # 让上层布局重新分配高度（否则折叠后空间不会还给相邻区域）
        self.updateGeometry()
        self.toggled.emit(expanded)

    def set_expanded(self, expanded: bool) -> None:
        self.btn_toggle.setChecked(expanded)

    def is_expanded(self) -> bool:
        return self.btn_toggle.isChecked()
