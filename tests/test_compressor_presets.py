"""压片配置与预设测试（配置序列化、路径注入、旧目录迁移）。"""

from __future__ import annotations

import json

import pytest

from compressor import BUILTIN_PRESETS, EncodeConfig, load_presets, save_presets
from compressor import paths as cpaths


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """把压片配置目录指向临时目录，测试结束后恢复默认。"""
    cpaths.set_data_dir(tmp_path)
    yield tmp_path
    cpaths.set_data_dir(cpaths._DEFAULT_DIR)


class TestEncodeConfig:
    def test_roundtrip(self):
        cfg = EncodeConfig(video_codec="libx265", quality=28, preset="slow",
                           resolution_mode="720p", audio_codec="copy")
        back = EncodeConfig.from_dict(cfg.to_dict())
        assert back == cfg

    def test_unknown_keys_ignored(self):
        cfg = EncodeConfig.from_dict({"video_codec": "libx264", "不存在的字段": 1})
        assert cfg.video_codec == "libx264"

    def test_unknown_family_falls_back_to_codec_family(self):
        cfg = EncodeConfig.from_dict({"family": "不存在的家族",
                                      "video_codec": "libx265"})
        assert cfg.family == "H.265 / HEVC"

    def test_defaults_are_sane(self):
        cfg = EncodeConfig()
        assert cfg.video_codec == "libx264"
        assert cfg.rate_mode == "quality"


class TestPresets:
    def test_builtin_presets_exist(self):
        assert len(BUILTIN_PRESETS) >= 5
        for name, data in BUILTIN_PRESETS.items():
            assert isinstance(name, str) and name
            assert "video_codec" in data

    def test_load_creates_file_when_missing(self, data_dir):
        presets = load_presets()
        assert presets
        assert (data_dir / "presets.json").is_file()

    def test_save_then_load(self, data_dir):
        cfg = EncodeConfig(video_codec="libx264", quality=20, preset="slow")
        save_presets({"我的预设": cfg})
        loaded = load_presets()
        assert loaded["我的预设"].quality == 20
        assert loaded["我的预设"].preset == "slow"

    def test_saved_file_is_utf8_json(self, data_dir):
        save_presets({"中文预设名": EncodeConfig(quality=21)})
        raw = (data_dir / "presets.json").read_text(encoding="utf-8")
        assert "中文预设名" in json.loads(raw)


class TestPaths:
    def test_paths_follow_data_dir(self, data_dir):
        assert cpaths.preset_path() == data_dir / "presets.json"
        assert cpaths.last_config_path() == data_dir / "last_config.json"

    def test_set_data_dir_creates_directory(self, tmp_path):
        target = tmp_path / "nested" / "cfg"
        cpaths.set_data_dir(target)
        assert target.is_dir()
        cpaths.set_data_dir(cpaths._DEFAULT_DIR)

    def test_migrate_only_copies_missing_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cpaths, "LEGACY_DIR", tmp_path / "legacy")
        cpaths.LEGACY_DIR.mkdir(parents=True)
        (cpaths.LEGACY_DIR / "presets.json").write_text('{"X": {}}', encoding="utf-8")
        target = tmp_path / "data"
        cpaths.set_data_dir(target)

        moved = cpaths.migrate_legacy_files()
        assert moved == ["presets.json"]
        assert (target / "presets.json").read_text(encoding="utf-8") == '{"X": {}}'
        # 原件保留，且重复调用不会再复制
        assert (cpaths.LEGACY_DIR / "presets.json").is_file()
        assert cpaths.migrate_legacy_files() == []
        cpaths.set_data_dir(cpaths._DEFAULT_DIR)
