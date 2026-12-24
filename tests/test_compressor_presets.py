"""压片配置与预设测试（配置序列化、路径注入、旧目录迁移）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from compressor import BUILTIN_PRESETS, EncodeConfig, load_presets, save_presets
from compressor import paths as cpaths


@pytest.fixture()
def data_dir(tmp_path):
    """把压片配置目录指向临时目录，测试结束后恢复此前的目录。"""
    previous = cpaths.data_dir()
    cpaths.set_data_dir(tmp_path)
    yield tmp_path
    cpaths.set_data_dir(previous)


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
        previous = cpaths.data_dir()
        target = tmp_path / "nested" / "cfg"
        try:
            cpaths.set_data_dir(target)
            assert target.is_dir()
        finally:
            cpaths.set_data_dir(previous)

    def test_migrate_only_copies_missing_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cpaths, "LEGACY_DIR", tmp_path / "legacy")
        cpaths.LEGACY_DIR.mkdir(parents=True)
        (cpaths.LEGACY_DIR / "presets.json").write_text('{"X": {}}', encoding="utf-8")
        previous = cpaths.data_dir()
        target = tmp_path / "data"
        try:
            cpaths.set_data_dir(target)
            moved = cpaths.migrate_legacy_files()
            assert moved == ["presets.json"]
            assert (target / "presets.json").read_text(encoding="utf-8") == '{"X": {}}'
            # 原件保留，且重复调用不会再复制
            assert (cpaths.LEGACY_DIR / "presets.json").is_file()
            assert cpaths.migrate_legacy_files() == []
        finally:
            cpaths.set_data_dir(previous)

    def test_migrate_from_env_dir_and_custom_arg(self, tmp_path, monkeypatch):
        env_legacy = tmp_path / "env_legacy"
        arg_legacy = tmp_path / "arg_legacy"
        env_legacy.mkdir()
        arg_legacy.mkdir()
        (env_legacy / "presets.json").write_text('{"ENV": {}}', encoding="utf-8")
        (arg_legacy / "presets.json").write_text('{"ARG": {}}', encoding="utf-8")

        monkeypatch.setattr(cpaths, "LEGACY_DIR", None)
        monkeypatch.setenv(cpaths.LEGACY_DIR_ENV, str(env_legacy))

        target_env = tmp_path / "data_env"
        cpaths.set_data_dir(target_env)
        assert cpaths.migrate_legacy_files() == ["presets.json"]
        assert json.loads((target_env / "presets.json").read_text(encoding="utf-8")) == {"ENV": {}}

        target_arg = tmp_path / "data_arg"
        cpaths.set_data_dir(target_arg)
        assert cpaths.migrate_legacy_files(legacy_dir=arg_legacy) == ["presets.json"]
        assert json.loads((target_arg / "presets.json").read_text(encoding="utf-8")) == {"ARG": {}}

    def test_default_candidates_have_no_machine_specific_drive(self, monkeypatch):
        monkeypatch.setattr(cpaths, "LEGACY_DIR", None)
        monkeypatch.delenv(cpaths.LEGACY_DIR_ENV, raising=False)
        candidates = cpaths.legacy_dir_candidates()
        project_root = Path(cpaths.__file__).resolve().parent.parent
        assert candidates == [project_root.parent / "FFmpeg压片工具"]
