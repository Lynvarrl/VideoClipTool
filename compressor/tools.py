# -*- coding: utf-8 -*-
"""ffmpeg / ffprobe 可执行文件解析与可用性检查。

集成进主程序后由本模块统一提供命令路径；主程序启动时已做过可用性检测，
这里再提供一次查询，便于压片页面在工具缺失时给出明确提示。
"""

from __future__ import annotations

import shutil
import subprocess

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


def ffmpeg_available() -> bool:
    return shutil.which(FFMPEG) is not None


def ffprobe_available() -> bool:
    return shutil.which(FFPROBE) is not None


def missing_tools() -> list[str]:
    """返回缺失的命令名列表（空列表表示都可用）。"""
    gone = []
    if not ffmpeg_available():
        gone.append("ffmpeg")
    if not ffprobe_available():
        gone.append("ffprobe")
    return gone
