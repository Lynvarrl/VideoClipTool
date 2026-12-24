"""压片页面与集成测试：页面构建、导航切换、退出停止、搬迁等价性。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from PySide6.QtWidgets import QApplication

from compressor import paths as compressor_paths


def _find_legacy_file() -> Path | None:
    """按环境变量/同级目录约定查找旧独立压片工具（找不到则跳过等价性测试）。"""
    for directory in compressor_paths.legacy_dir_candidates():
        candidate = directory / "ffmpeg_compressor.py"
        if candidate.is_file():
            return candidate
    return None


# 旧的独立压片工具（存在时才做等价性对比）
LEGACY_FILE = _find_legacy_file()


@pytest.fixture(scope="module")
def legacy():
    """加载旧的独立压片工具模块（需注册到 sys.modules，dataclass 才能解析）。"""
    import importlib.util
    import sys

    if LEGACY_FILE is None:
        pytest.skip("未配置 VIDEOCLIP_LEGACY_DIR，跳过搬迁等价性对比")
    spec = importlib.util.spec_from_file_location("legacy_compressor", LEGACY_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["legacy_compressor"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _no_modal(qapp, monkeypatch):
    """offscreen 下模态对话框会永久阻塞，全部替换为不阻塞实现。"""
    from PySide6.QtWidgets import QMessageBox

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
    yield


@pytest.fixture()
def window(qapp):
    from main_window import MainWindow

    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    win.close()


class TestMainPages:
    def test_three_pages_exist(self, window):
        assert window.stack.count() == 3
        assert window.page_clip == 0
        assert window.page_compress == 1
        assert window.page_zoom == 2

    def test_nav_switches_page(self, window, qapp):
        assert window.stack.currentIndex() == window.page_clip
        window.navbar.buttons[1].click()
        qapp.processEvents()
        assert window.stack.currentIndex() == window.page_compress
        window.navbar.buttons[0].click()
        qapp.processEvents()
        assert window.stack.currentIndex() == window.page_clip

    def test_zoom_returns_to_nav_page(self, window, qapp):
        window.navbar.buttons[1].click()
        qapp.processEvents()
        window._toggle_preview_zoom()
        qapp.processEvents()
        assert window._is_preview_zoomed()
        window._exit_preview_zoom()
        qapp.processEvents()
        # 退出放大后回到导航所在页（压缩页），而不是硬编码回剪辑页
        assert window.stack.currentIndex() == window.page_compress

    def test_compress_page_uses_app_theme(self, window):
        assert window.compress_page.objectName() == "compressorPage"
        from ui_kit import app_stylesheet

        assert window.styleSheet() == app_stylesheet()


class TestCompressPage:
    def test_page_builds(self, window):
        page = window.compress_page
        assert page.registry is not None
        assert page.presets
        assert page.txt_cmd is not None and page.txt_log is not None

    def test_no_hardcoded_styles_left(self, window):
        """回归：页面不应再有硬编码颜色（主题由 ui_kit 统一）。"""
        src = Path("compressor/page.py").read_text(encoding="utf-8")
        assert "color:#" not in src
        assert "background:#" not in src

    def test_is_busy_false_when_idle(self, window):
        assert window.compress_page.is_busy() is False

    def test_stop_all_and_shutdown_are_safe(self, window, tmp_path, monkeypatch):
        from compressor import paths as cpaths

        previous = cpaths.data_dir()
        cpaths.set_data_dir(tmp_path)
        try:
            window.compress_page.stop_all()
            window.compress_page.shutdown()
        finally:
            cpaths.set_data_dir(previous)

    def test_command_preview_reflects_config(self, window, qapp, tmp_path):
        """改配置后命令预览应同步更新（防回归：信号漏接）。"""
        page = window.compress_page
        page.ed_input.setText(str(tmp_path / "in.mp4"))
        page.ed_output.setText(str(tmp_path / "out.mp4"))
        page._building = False
        page.refresh_command()
        qapp.processEvents()
        text = page.txt_cmd.toPlainText()
        assert "ffmpeg" in text.lower()
        assert "out.mp4" in text


class TestOutputNaming:
    """输出命名：默认带编码规格标签，模板占位符可自定义。"""

    def test_batch_default_template_has_spec(self, window, tmp_path):
        from compressor import EncodeConfig

        page = window.compress_page
        assert page.ed_naming.text() == "{name}_{spec}"
        cfg = EncodeConfig(family="H.265 / HEVC", video_codec="libx265",
                           quality=28, resolution_mode="720p")
        out = page._queue_output_path(cfg, str(tmp_path / "片.mp4"), set())
        assert Path(out).name == "片_libx265_crf28_720p.mp4"

    def test_batch_custom_template_placeholders(self, window, tmp_path):
        from compressor import EncodeConfig

        page = window.compress_page
        page.ed_naming.setText("{name}_{codec}_{rc}_{preset}_{audio}")
        cfg = EncodeConfig(video_codec="libx264", quality=23, preset="slow",
                           audio_codec="copy")
        out = page._queue_output_path(cfg, str(tmp_path / "a.mp4"), set())
        assert Path(out).name == "a_libx264_crf23_slow_acopy.mp4"

    def test_single_file_auto_name_follows_config(self, window, tmp_path):
        from compressor import EncodeConfig

        page = window.compress_page
        src = tmp_path / "clip.mp4"
        src.write_bytes(b"")
        page.output_manually_set = False
        page.ed_input.setText(str(src))
        page.ed_output.setText("")
        page.apply_config(EncodeConfig(family="H.265 / HEVC",
                                       video_codec="libx265", quality=28))
        page._auto_output_ext()
        assert Path(page.ed_output.text()).name == "clip_libx265_crf28.mp4"

    def test_single_file_manual_name_not_overwritten(self, window, tmp_path):
        page = window.compress_page
        page.output_manually_set = True
        page.ed_output.setText(str(tmp_path / "mine.mp4"))
        page._auto_output_ext()
        assert page.ed_output.text() == str(tmp_path / "mine.mp4")


@pytest.mark.skipif(LEGACY_FILE is None,
                    reason="未找到旧版 ffmpeg_compressor.py（可设 VIDEOCLIP_LEGACY_DIR），跳过搬迁等价性对比")
class TestMigrationEquivalence:
    """搬迁是否等价：新旧实现生成的命令必须逐字节一致。"""

    def test_commands_match(self, legacy):
        from compressor import EncodeConfig
        from compressor.builder import CommandBuilder

        cases = {
            "x264": {"video_codec": "libx264", "quality": 23, "preset": "medium"},
            "x265": {"video_codec": "libx265", "quality": 28, "preset": "slow"},
            "copy": {"video_codec": "copy"},
            "bitrate": {"rate_mode": "bitrate", "video_bitrate": "4M"},
            "720p": {"resolution_mode": "720p"},
            "noaudio": {"audio_codec": "none"},
        }
        for name, data in cases.items():
            old_cfg = legacy.EncodeConfig.from_dict(dict(data))
            new_cfg = EncodeConfig.from_dict(dict(data))
            assert legacy.CommandBuilder.build(old_cfg, "in.mp4", "out.mp4") == \
                CommandBuilder.build(new_cfg, "in.mp4", "out.mp4"), name

    def test_dialects_match(self, legacy):
        from compressor.dialects import ALL_DIALECTS, FAMILIES

        assert sorted(legacy.ALL_DIALECTS) == sorted(ALL_DIALECTS)
        assert sorted(legacy.FAMILIES) == sorted(FAMILIES)
        for name in legacy.ALL_DIALECTS:
            old_q = legacy.ALL_DIALECTS[name].quality
            new_q = ALL_DIALECTS[name].quality
            # 流复制等没有质量参数（quality 为 None）
            assert (old_q is None) == (new_q is None), name
            if old_q is not None:
                assert (old_q.opt, old_q.lo, old_q.hi, old_q.default,
                        old_q.qp3, old_q.need_zero_bitrate) == \
                    (new_q.opt, new_q.lo, new_q.hi, new_q.default,
                     new_q.qp3, new_q.need_zero_bitrate), name

    def test_builtin_presets_match(self, legacy):
        from compressor import BUILTIN_PRESETS

        assert sorted(legacy.BUILTIN_PRESETS) == sorted(BUILTIN_PRESETS)
        for key in legacy.BUILTIN_PRESETS:
            assert legacy.BUILTIN_PRESETS[key] == BUILTIN_PRESETS[key]
