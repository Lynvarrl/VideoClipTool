# -*- coding: utf-8 -*-
"""滚轮交互测试：普通滚轮滚页面、不误改选择控件；Ctrl+滚轮仍可微调。"""

from __future__ import annotations

import pytest

from PySide6.QtCore import QPoint, QPointF, Qt, QTime
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabWidget,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _wheel_filter(qapp):
    from ui_kit import install_wheel_scroll_filter

    filt = install_wheel_scroll_filter(qapp)
    assert filt is not None
    # 幂等检查
    assert install_wheel_scroll_filter(qapp) is filt


@pytest.fixture(autouse=True)
def _isolated_compressor_data(monkeypatch, tmp_path):
    """CompressorPage 读取配置时落到临时目录，不碰真实 data/。"""
    from compressor import paths as cpaths

    monkeypatch.setattr(cpaths, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        cpaths, "last_config_path", lambda: tmp_path / "last_config.json")
    monkeypatch.setattr(
        cpaths, "preset_path", lambda: tmp_path / "presets.json")


def _send_wheel(qapp, receiver: QWidget, delta_y: int = -120,
                modifiers=Qt.KeyboardModifier.NoModifier):
    local = QPoint(max(1, receiver.width() // 2),
                   max(1, receiver.height() // 2))
    gpos = receiver.mapToGlobal(local)
    ev = QWheelEvent(
        QPointF(local), QPointF(gpos), QPoint(0, 0), QPoint(0, delta_y),
        Qt.MouseButton.NoButton, modifiers,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(receiver, ev)
    qapp.processEvents()


def _spacer(height: int = 40) -> QWidget:
    w = QWidget()
    w.setMinimumHeight(height)
    return w


@pytest.fixture()
def harness(qapp):
    """带一个可滚动外层 QScrollArea 的小窗口，控件放在中间、上下都有余量。"""
    win = QWidget()
    win.resize(440, 260)
    outer = QVBoxLayout(win)
    outer.setContentsMargins(0, 0, 0, 0)
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    body = QWidget()
    lay = QVBoxLayout(body)
    for _ in range(10):
        lay.addWidget(_spacer())

    cmb = QComboBox()
    cmb.addItems(["选项 A", "选项 B", "选项 C", "选项 D"])
    cmb.setCurrentIndex(1)
    lay.addWidget(cmb)

    spn = QSpinBox()
    spn.setRange(0, 100)
    spn.setValue(20)
    lay.addWidget(spn)

    dspn = QDoubleSpinBox()
    dspn.setRange(0, 100)
    dspn.setValue(5.5)
    lay.addWidget(dspn)

    ted = QTimeEdit(QTime(1, 2, 3))
    lay.addWidget(ted)

    sld = QSlider(Qt.Horizontal)
    sld.setRange(0, 50)
    sld.setValue(20)
    lay.addWidget(sld)

    cmb_ed = QComboBox()
    cmb_ed.setEditable(True)
    cmb_ed.addItems(["preset1", "preset2", "preset3"])
    cmb_ed.setCurrentIndex(1)
    lay.addWidget(cmb_ed)

    for _ in range(12):
        lay.addWidget(_spacer())
    sa.setWidget(body)
    outer.addWidget(sa)
    win.show()
    qapp.processEvents()

    bar = sa.verticalScrollBar()
    assert bar.maximum() > bar.minimum()

    yield win, sa, bar, {
        "cmb": cmb, "spn": spn, "dspn": dspn, "ted": ted,
        "sld": sld, "cmb_ed": cmb_ed,
    }
    win.close()
    win.deleteLater()
    qapp.processEvents()


class TestWheelPassthrough:
    def test_combo_wheel_scrolls_page_not_selection(self, qapp, harness):
        _, _, bar, w = harness
        cmb = w["cmb"]
        bar.setValue(0)
        _send_wheel(qapp, cmb, delta_y=-120)
        assert cmb.currentIndex() == 1
        assert bar.value() > 0

    def test_spin_double_spin_time_wheel_scroll_page(self, qapp, harness):
        _, _, bar, w = harness
        for key in ("spn", "dspn", "ted"):
            ctl = w[key]
            # 鼠标实际悬停多半落在内部 QLineEdit 上，外壳与内部输入框都要测
            receivers = [ctl]
            if ctl.lineEdit() is not None:
                receivers.append(ctl.lineEdit())
            for receiver in receivers:
                before_val = ctl.time() if isinstance(ctl, QTimeEdit) else ctl.value()
                bar.setValue(0)
                _send_wheel(qapp, receiver, delta_y=-120)
                after_val = (ctl.time() if isinstance(ctl, QTimeEdit)
                             else ctl.value())
                assert after_val == before_val, key
                assert bar.value() > 0, key

    def test_slider_wheel_scrolls_page(self, qapp, harness):
        _, _, bar, w = harness
        sld = w["sld"]
        bar.setValue(0)
        _send_wheel(qapp, sld, delta_y=-120)
        assert sld.value() == 20
        assert bar.value() > 0

    def test_editable_combo_internal_line_edit_passthrough(
            self, qapp, harness):
        _, _, bar, w = harness
        cmb = w["cmb_ed"]
        le = cmb.lineEdit()
        assert le is not None and le.parentWidget() is cmb
        before_text, before_idx = le.text(), cmb.currentIndex()
        bar.setValue(0)
        _send_wheel(qapp, le, delta_y=-120)
        assert le.text() == before_text
        assert cmb.currentIndex() == before_idx
        assert bar.value() > 0

    def test_ctrl_wheel_still_adjusts_control(self, qapp, harness):
        _, _, bar, w = harness
        cmb = w["cmb"]
        bar.setValue(0)
        _send_wheel(
            qapp, cmb, delta_y=-120,
            modifiers=Qt.KeyboardModifier.ControlModifier)
        assert cmb.currentIndex() == 2
        assert bar.value() == 0

    def test_open_combo_popup_list_still_scrolls(self, qapp):
        win = QWidget()
        win.resize(300, 200)
        lay = QVBoxLayout(win)
        cmb = QComboBox()
        cmb.addItems([f"候选 {i}" for i in range(80)])
        lay.addWidget(cmb)
        win.show()
        qapp.processEvents()
        try:
            cmb.showPopup()
            qapp.processEvents()
            view = cmb.view()
            assert view.isVisible()
            vbar = view.verticalScrollBar()
            assert vbar.maximum() > 0
            _send_wheel(qapp, view.viewport(), delta_y=-120)
            assert vbar.value() > 0
        finally:
            cmb.hidePopup()
            win.close()
            win.deleteLater()
            qapp.processEvents()

    def test_without_scroll_parent_value_not_changed(self, qapp):
        win = QWidget()
        lay = QVBoxLayout(win)
        cmb = QComboBox()
        cmb.addItems(["A", "B", "C"])
        cmb.setCurrentIndex(1)
        lay.addWidget(cmb)
        win.resize(240, 80)
        win.show()
        qapp.processEvents()
        try:
            _send_wheel(qapp, cmb, delta_y=-120)
            assert cmb.currentIndex() == 1
        finally:
            win.close()
            win.deleteLater()
            qapp.processEvents()

    def test_inner_scroll_at_boundary_forwards_to_outer(self, qapp):
        win = QWidget()
        win.resize(420, 240)
        outer_lay = QVBoxLayout(win)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_sa = QScrollArea()
        outer_sa.setWidgetResizable(True)
        body = QWidget()
        body_lay = QVBoxLayout(body)
        for _ in range(6):
            body_lay.addWidget(_spacer(50))

        inner_sa = QScrollArea()
        inner_sa.setWidgetResizable(True)
        inner_sa.setMinimumHeight(70)
        inner_sa.setMaximumHeight(70)
        inner_body = QWidget()
        ib_lay = QVBoxLayout(inner_body)
        cmb = QComboBox()
        cmb.addItems(["A", "B", "C"])
        ib_lay.addWidget(cmb)
        ib_lay.addWidget(_spacer(120))
        inner_sa.setWidget(inner_body)
        body_lay.addWidget(inner_sa)
        for _ in range(8):
            body_lay.addWidget(_spacer(50))
        outer_sa.setWidget(body)
        outer_lay.addWidget(outer_sa)
        win.show()
        qapp.processEvents()

        outer_bar = outer_sa.verticalScrollBar()
        inner_bar = inner_sa.verticalScrollBar()
        assert outer_bar.maximum() > 0
        try:
            inner_bar.setValue(inner_bar.minimum())  # 内层已到顶部
            outer_bar.setValue(outer_bar.maximum() // 2)
            before_outer = outer_bar.value()
            # 向上滚（delta > 0）：内层顶不动，应交给外层向上滚（值减小）
            _send_wheel(qapp, cmb, delta_y=120)
            assert inner_bar.value() == inner_bar.minimum()
            assert outer_bar.value() < before_outer
        finally:
            win.close()
            win.deleteLater()
            qapp.processEvents()

    def test_tab_bar_wheel_scrolls_page_not_switch_tab(self, qapp):
        win = QWidget()
        win.resize(440, 240)
        outer = QVBoxLayout(win)
        outer.setContentsMargins(0, 0, 0, 0)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        for _ in range(4):
            lay.addWidget(_spacer(45))
        tabs = QTabWidget()
        for name in ("基础", "高级", "原始参数"):
            page = QWidget()
            pl = QVBoxLayout(page)
            pl.addWidget(_spacer(160))
            tabs.addTab(page, name)
        lay.addWidget(tabs)
        for _ in range(8):
            lay.addWidget(_spacer(45))
        sa.setWidget(body)
        outer.addWidget(sa)
        win.show()
        qapp.processEvents()

        bar = sa.verticalScrollBar()
        assert bar.maximum() > 0
        try:
            tb = tabs.tabBar()
            for idx in range(tabs.count()):
                tabs.setCurrentIndex(idx)
                bar.setValue(0)
                _send_wheel(qapp, tb, delta_y=-120)
                assert tabs.currentIndex() == idx
                assert bar.value() > 0

                bar.setValue(bar.maximum())
                _send_wheel(qapp, tb, delta_y=120)
                assert tabs.currentIndex() == idx
                assert bar.value() < bar.maximum()
        finally:
            win.close()
            win.deleteLater()
            qapp.processEvents()

    def test_ctrl_wheel_on_tab_bar_still_switches_tab(self, qapp):
        win = QWidget()
        lay = QVBoxLayout(win)
        tabs = QTabWidget()
        for name in ("基础", "高级", "原始参数"):
            tabs.addTab(QWidget(), name)
        lay.addWidget(tabs)
        win.resize(420, 160)
        win.show()
        qapp.processEvents()
        try:
            tabs.setCurrentIndex(0)
            _send_wheel(
                qapp, tabs.tabBar(), delta_y=-120,
                modifiers=Qt.KeyboardModifier.ControlModifier)
            assert tabs.currentIndex() == 1
        finally:
            win.close()
            win.deleteLater()
            qapp.processEvents()

    def test_plain_label_wheel_unaffected(self, qapp, harness):
        from ui_kit import install_wheel_scroll_filter

        _, sa, bar, _ = harness
        filt = install_wheel_scroll_filter(qapp)
        # 非选择控件不在拦截范围（返回 False，Qt 原生冒泡照常）
        assert filt._control_for(sa.widget()) is None
        assert filt._control_for(sa.viewport()) is None
        bar.setValue(0)
        _send_wheel(qapp, sa.viewport(), delta_y=-120)
        assert bar.value() > 0


class TestRealPagesWheelIntegration:
    def test_compressor_page_combos_and_spins(self, qapp):
        from compressor.page import CompressorPage

        page = CompressorPage()
        page.resize(560, 380)
        page.show()
        qapp.processEvents()
        try:
            sa = page.findChild(QScrollArea)
            assert sa is not None
            bar = sa.verticalScrollBar()
            assert bar.maximum() > 0

            cmb = page.cmb_family
            before_cmb = cmb.currentIndex()
            bar.setValue(0)
            _send_wheel(qapp, cmb, delta_y=-120)
            assert cmb.currentIndex() == before_cmb
            assert bar.value() > 0

            page.tabs.setCurrentIndex(1)  # 高级参数页
            qapp.processEvents()
            spn = page.spn_gop
            before_spn = spn.value()
            bar.setValue(0)
            _send_wheel(qapp, spn, delta_y=-120)
            assert spn.value() == before_spn
            assert bar.value() > 0

            # 回归用户反馈：指针停在「基础 / 高级 / 原始参数」标签栏上滚轮不得切页
            tabs = page.tabs
            tb = tabs.tabBar()
            for idx in range(tabs.count()):
                tabs.setCurrentIndex(idx)
                bar.setValue(0)
                _send_wheel(qapp, tb, delta_y=-120)
                assert tabs.currentIndex() == idx
                assert bar.value() > 0

                bar.setValue(bar.maximum())
                _send_wheel(qapp, tb, delta_y=120)
                assert tabs.currentIndex() == idx
                assert bar.value() < bar.maximum()
        finally:
            page.shutdown()
            page.close()
            page.deleteLater()
            qapp.processEvents()

    def test_main_window_time_edit_and_source_combo(self, qapp):
        from main_window import MainWindow

        win = MainWindow()
        win.resize(960, 520)
        win.show()
        qapp.processEvents()
        try:
            te = win.te_in
            te.setTime(QTime(0, 1, 2, 300))
            before_t = te.time()
            _send_wheel(qapp, te, delta_y=-120)
            assert te.time() == before_t

            win.cmb_source.addItems(["源 1", "源 2", "源 3"])
            win.cmb_source.setCurrentIndex(1)
            _send_wheel(qapp, win.cmb_source, delta_y=-120)
            assert win.cmb_source.currentIndex() == 1
        finally:
            win.close()
            win.deleteLater()
            qapp.processEvents()
