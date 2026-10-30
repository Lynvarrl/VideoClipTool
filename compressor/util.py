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
