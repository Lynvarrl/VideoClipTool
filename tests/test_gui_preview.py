"""界面回归测试：窗口尺寸自适应、预览可调、Ctrl+` 放大预览、可折叠日志。"""

from __future__ import annotations

import pytest

from models import MediaInfo


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def window(qapp):
    from main_window import MainWindow

    win = MainWindow()
    win.show()  # 触发布局，尺寸相关的断言才有意义
    qapp.processEvents()
    yield win
    win.close()


def _register_source(win, path="D:/预览 视频.mp4", duration=30_000,
                     width=1280, height=720):
    media = MediaInfo(
        path=path, duration_ms=duration, width=width, height=height,
        video_codec="h264", pix_fmt="yuv420p", fps=30.0,
        has_audio=True, audio_codec="aac", audio_sample_rate=44100,
        audio_channels=2,
    )
    win._sources[path] = media
    win.cmb_source.addItem(f"{path}（{media.summary}）", path)
    win.cmb_source.setCurrentIndex(win.cmb_source.findData(path))
    return media


class TestWindowGeometry:
    def test_window_fits_available_screen(self, window, qapp):
        """初始尺寸不得超出屏幕可用区域（高度溢出是曾经的缺陷）。"""
        screen = qapp.primaryScreen().availableGeometry()
        assert window.height() <= screen.height()
        assert window.width() <= screen.width()

    def test_window_can_shrink_below_natural_minimum(self, window, qapp):
        """显式下限应小于布局自然最小高度，让可收缩范围更大。"""
        natural = window.minimumSizeHint()
        minimum = window.minimumSize()
        assert minimum.height() < natural.height()
        window.resize(760, minimum.height())
        qapp.processEvents()
        assert window.height() == minimum.height()

    def test_minimum_size_is_reasonable(self, window):
        assert window.minimumSize().height() <= 640


class TestPreviewResizable:
    def test_preview_splitter_exists_and_sized(self, window, qapp):
        sizes = window.split_preview.sizes()
        assert len(sizes) == 2
        assert sizes[0] > 0 and sizes[1] > 0

    def test_preview_gets_height_after_balance(self, window, qapp):
        """自动分配后画面区应拿到比最小值更多的高度。"""
        window.resize(1040, 900)
        qapp.processEvents()
        assert window.split_preview.sizes()[0] >= window.video_view.minimumHeight() + 16

    def test_user_drag_disables_auto_balance(self, window, qapp):
        """用户手动拖过分隔条后，策略分配不再覆盖用户的选择。"""
        window.split_preview.splitterMoved.emit(200, 1)
        assert window.split_preview.user_adjusted
        before = window.split_preview.sizes()
        window.split_preview.apply_policy()
        qapp.processEvents()
        assert window.split_preview.sizes() == before

    def test_preview_matches_source_aspect(self, window, qapp):
        """画面框宽高比跟随源视频，避免被拉成又宽又扁的黑条。"""
        _register_source(window, width=1280, height=720)
        qapp.processEvents()
        frame = window.preview_surface.frame
        limit = window.preview_surface.width() - 2
        expected = min(int(round(frame.height() * 16 / 9)), limit)
        assert abs(frame.width() - expected) <= 2


class TestPreviewZoom:
    def test_toggle_switches_page(self, window, qapp):
        assert not window._is_preview_zoomed()
        window._toggle_preview_zoom()
        qapp.processEvents()
        assert window._is_preview_zoomed()
        assert window.stack.currentIndex() == window.page_zoom
        window._toggle_preview_zoom()
        qapp.processEvents()
        assert not window._is_preview_zoomed()
        assert window.stack.currentIndex() == window.page_clip

    def test_exit_is_idempotent(self, window):
        window._exit_preview_zoom()
        assert not window._is_preview_zoomed()
        window._toggle_preview_zoom()
        window._exit_preview_zoom()
        window._exit_preview_zoom()
        assert not window._is_preview_zoomed()

    def test_video_output_switches_between_widgets(self, window, qapp):
        window._toggle_preview_zoom()
        qapp.processEvents()
        assert window.player.videoOutput() is window.zoom_page.video
        window._exit_preview_zoom()
        qapp.processEvents()
        assert window.player.videoOutput() is window.video_view

    def test_zoom_action_shortcut_is_ctrl_backtick(self, window):
        assert window.act_zoom.shortcut().toString().replace(" ", "") == "Ctrl+`"

    def test_zoom_button_and_double_click_are_wired(self, window):
        """右上角按钮与双击画面都通向同一个放大入口。"""
        from PySide6.QtCore import SIGNAL

        assert window.preview_surface.btn_zoom.receivers(SIGNAL("clicked()")) >= 1
        window.preview_surface.btn_zoom.click()
        assert window._is_preview_zoomed()
        window.preview_surface.video.double_clicked.emit()
        assert not window._is_preview_zoomed()

    def test_exit_button_leaves_zoom(self, window):
        window._toggle_preview_zoom()
        window.zoom_page.btn_exit.click()
        assert not window._is_preview_zoomed()


class TestCollapsibleSections:
    def test_log_section_toggles_visibility(self, window, qapp):
        window.log_section.set_expanded(True)
        qapp.processEvents()
        assert window.log_view.isVisibleTo(window)
        window.log_section.set_expanded(False)
        qapp.processEvents()
        assert not window.log_view.isVisibleTo(window)

    def test_menu_action_follows_log_section(self, window):
        window.log_section.set_expanded(False)
        assert not window.act_log.isChecked()
        window.log_section.set_expanded(True)
        assert window.act_log.isChecked()

    def test_audio_section_auto_expands_for_multi_audio(self, window):
        from models import AudioStreamInfo

        media = _register_source(window, path="D:/多 音轨.mp4")
        media.audio_streams = [
            AudioStreamInfo(index=0, codec="aac", sample_rate=44100, channels=2),
            AudioStreamInfo(index=1, codec="aac", sample_rate=44100, channels=2),
        ]
        window._on_source_changed()
        assert window.audio_section.is_expanded()


class TestStyleExtraction:
    def test_stylesheet_comes_from_ui_kit(self, window):
        from ui_kit import app_stylesheet

        assert window.styleSheet() == app_stylesheet()

    def test_palette_colors_present(self):
        from ui_kit import PALETTE, app_stylesheet

        css = app_stylesheet()
        for key, value in PALETTE.items():
            assert value in css, f"调色板 {key} 未出现在样式表中"
