# -*- coding: utf-8 -*-
"""压片模块的配置文件目录。

路径可注入：独立运行时落在 <项目>/data，集成进主程序后由主程序指定。
旧版独立压片工具目录不写死盘符，按环境变量或同级目录查找（不删原件）。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

_DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data"

# 旧独立压片工具迁移目录：可通过环境变量 VIDEOCLIP_LEGACY_DIR 指定
LEGACY_DIR_ENV = "VIDEOCLIP_LEGACY_DIR"
_LEGACY_DIR_NAME = "FFmpeg压片工具"

# 可选的全局覆盖（主要供测试或宿主注入）；默认 None，不绑定具体电脑路径
LEGACY_DIR: Path | None = None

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


def legacy_dir_candidates() -> list[Path]:
    """返回旧压片工具查找目录（按优先级选定单一来源，不硬编码盘符）。

    优先级：LEGACY_DIR 显式注入 → VIDEOCLIP_LEGACY_DIR 环境变量 → 项目同级的 FFmpeg压片工具。
    显式指定来源后不再回退读取其他位置，避免测试或宿主注入时误读真实旧目录。
    """
    if LEGACY_DIR is not None:
        return [Path(LEGACY_DIR)]
    env_dir = os.environ.get(LEGACY_DIR_ENV, "").strip()
    if env_dir:
        return [Path(os.path.expandvars(env_dir)).expanduser()]
    project_root = Path(__file__).resolve().parent.parent
    return [project_root.parent / _LEGACY_DIR_NAME]


def preset_path() -> Path:
    return data_dir() / "presets.json"


def last_config_path() -> Path:
    return data_dir() / "last_config.json"


def migrate_legacy_files(legacy_dir=None) -> list[str]:
    """从候选旧目录复制 presets.json / last_config.json，返回实际复制的文件名。

    只复制目标目录中尚不存在的文件，不删除或修改旧目录原件。
    """
    candidates = (
        [Path(legacy_dir).expanduser()]
        if legacy_dir is not None
        else legacy_dir_candidates()
    )
    moved: list[str] = []
    for name in ("presets.json", "last_config.json"):
        dst = data_dir() / name
        if dst.exists():
            continue
        for base in candidates:
            src = base / name
            if not src.is_file():
                continue
            try:
                shutil.copy2(src, dst)
            except OSError:
                continue
            moved.append(name)
            break
    return moved
