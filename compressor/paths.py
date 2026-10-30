# -*- coding: utf-8 -*-
"""压片模块的配置文件目录。

路径可注入：独立运行时落在 <项目>/data，集成进主程序后由主程序指定。
首次运行会从旧的独立压片工具目录复制预设（不删原件）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

_DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data"

# 集成前的独立压片工具目录，用于首次迁移预设/上次配置
LEGACY_DIR = Path("E:/Images/FFmpeg压片工具")

_data_dir = None


def set_data_dir(path) -> None:
    """指定配置目录（由宿主调用）。"""
    global _data_dir
    _data_dir = Path(path)
    _data_dir.mkdir(parents=True, exist_ok=True)


def data_dir() -> Path:
    if _data_dir is None:
        set_data_dir(_DEFAULT_DIR)
    return _data_dir


def preset_path() -> Path:
    return data_dir() / "presets.json"


def last_config_path() -> Path:
    return data_dir() / "last_config.json"


def migrate_legacy_files() -> list[str]:
    """从旧目录复制 presets.json / last_config.json，返回实际复制的文件名。"""
    moved: list[str] = []
    for name in ("presets.json", "last_config.json"):
        src = LEGACY_DIR / name
        dst = data_dir() / name
        if src.is_file() and not dst.exists():
            try:
                shutil.copy2(src, dst)
            except OSError:
                continue
            moved.append(name)
    return moved
