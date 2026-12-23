# -*- coding: utf-8 -*-
"""格式化与解析小工具。"""

from __future__ import annotations

import re

def fmt_clock(sec: float) -> str:
    sec = int(sec + 0.5)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_size(n: int | float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.2f} TB"


def parse_speed(s: str) -> float:
    m = re.search(r"([\d.]+)\s*x", s or "")
    return float(m.group(1)) if m else 0.0


def parse_bitrate(s: str) -> float:
    """解析 ffmpeg `-progress` 中的 bitrate（如 `1234.5kbits/s`、`1.6Mbits/s`）。

    返回 kbps；`N/A`、空值或无法解析时返回 0.0。
    """
    m = re.search(r"([\d.]+)\s*([kKmMgG]?)bits/s", s or "")
    if not m:
        return 0.0
    try:
        val = float(m.group(1))
    except ValueError:
        return 0.0
    unit = m.group(2)
    if unit in ("m", "M"):
        return val * 1000.0
    if unit in ("g", "G"):
        return val * 1_000_000.0
    if unit == "":
        return val / 1000.0
    return val


def fmt_bitrate(kbps: float) -> str:
    """把 kbps 数值格式化为可读文本；<= 0 视为暂无数据。"""
    if kbps <= 0:
        return "—"
    if kbps >= 1000:
        return f"{kbps / 1000:.2f} Mbps"
    return f"{kbps:.0f} kbps"
