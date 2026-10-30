"""字体层测试：字重吸附（避免仿粗体）、字体栈选择、样式表注入。"""

from __future__ import annotations

import pytest

from PySide6.QtWidgets import QApplication

import ui_kit


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class TestSnapWeight:
    """没有可变字体时，中间字重会被 Qt 做成仿粗体，必须吸附。"""

    def test_static_font_snaps_to_real_faces(self):
        assert ui_kit.snap_weight(500, False) == 400
        assert ui_kit.snap_weight(549, False) == 400
        assert ui_kit.snap_weight(550, False) == 700
        assert ui_kit.snap_weight(600, False) == 700
        assert ui_kit.snap_weight(900, False) == 700

    def test_variable_font_keeps_any_value(self):
        for w in (100, 380, 450, 512, 600, 733, 900):
            assert ui_kit.snap_weight(w, True) == w

    def test_variable_font_clamps_out_of_range(self):
        assert ui_kit.snap_weight(0, True) == 100
        assert ui_kit.snap_weight(50, True) == 100
        assert ui_kit.snap_weight(1200, True) == 900

    def test_default_strong_weight_is_safe_on_static_font(self):
        """默认强调字重在未装可变字体时不得落在仿粗体区间。"""
        assert ui_kit.snap_weight(ui_kit.WEIGHT_STRONG, False) in (400, 700)


class TestFontStack:
    def test_stack_falls_back_to_static_fonts(self, qapp):
        sans, serif, _variable = ui_kit.resolve_font()
        assert "Microsoft YaHei" in sans
        assert "SimSun" in serif or "serif" in serif

    def test_installed_variable_font_goes_first(self, qapp, monkeypatch):
        monkeypatch.setattr(
            ui_kit, "_installed_families",
            lambda: {"Source Han Sans VF", "Microsoft YaHei"},
        )
        ui_kit._font_cache.clear()
        sans, _serif, _variable = ui_kit.resolve_font()
        assert sans.startswith("'Source Han Sans VF'")

    def test_quote_helper(self):
        assert ui_kit._quote("Microsoft YaHei UI") == "'Microsoft YaHei UI'"
        assert ui_kit._quote("Georgia") == "Georgia"


class TestStylesheetInjection:
    def test_weights_injected(self, qapp):
        css = ui_kit.app_stylesheet()
        assert "font-weight: %d" % ui_kit.snap_weight(
            ui_kit.WEIGHT_BODY, ui_kit.variable_weight_available()) in css
        assert "$w_strong" not in css
        assert "$font_sans" not in css

    def test_no_faux_bold_weight_without_variable_font(self, qapp):
        """未装可变字体时，样式表里不能出现 500/600 这类中间字重。"""
        if ui_kit.variable_weight_available():
            pytest.skip("已装可变字体，允许任意字重")
        css = ui_kit.app_stylesheet()
        assert "font-weight: 600" not in css
        assert "font-weight: 500" not in css


class TestFontStatusText:
    def test_mentions_variable_capability(self, qapp):
        text = ui_kit.font_status_text()
        assert "界面字体" in text
        assert ("无级调节" in text) or ("仿粗体" in text)
