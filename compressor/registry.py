# -*- coding: utf-8 -*-
"""编码器能力探测：运行 ffmpeg -encoders / -h encoder=... 获取本机真实能力。"""

from __future__ import annotations

import re
import subprocess

from .dialects import AUDIO_ENCODER_CANDIDATES, FAMILIES, Dialect
from .tools import CREATE_NO_WINDOW, FFMPEG

class CodecRegistry:
    """运行 ffmpeg -encoders / -h encoder=... 获取本机真实能力。"""

    def __init__(self):
        self.available: set[str] = set()
        self._help_cache: dict[str, tuple[set[str], list[str]]] = {}

    def discover(self):
        try:
            out = subprocess.run(
                [FFMPEG, "-hide_banner", "-encoders"],
                capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
                encoding="utf-8", errors="replace", timeout=15)
            # 行形如 " V....D libx264  ..."，6 个标志位在 ffmpeg 7.x
            # 可能含 V/A/S、.、X、D 等，故只限定首字符为 V/A/S。
            for line in out.stdout.splitlines():
                m = re.match(r"\s+[VAS]\S{5}\s+([0-9A-Za-z_][\w\-]*)",
                             line)
                if m:
                    self.available.add(m.group(1))
        except FileNotFoundError:
            self.available = set()

    def encoders_for_family(self, family: str) -> list[Dialect]:
        return [d for d in FAMILIES[family]["encoders"]
                if d.name == "copy" or d.name in self.available]

    def audio_encoders(self) -> list[str]:
        found = [a for a in AUDIO_ENCODER_CANDIDATES if a in self.available]
        return found or ["aac"]

    def help_for(self, name: str) -> tuple[set[str], list[str]]:
        """返回 (私有选项名集合, 支持的像素格式列表)，带缓存。"""
        if name in self._help_cache:
            return self._help_cache[name]
        options: set[str] = set()
        pix_fmts: list[str] = []
        try:
            out = subprocess.run(
                [FFMPEG, "-hide_banner", "-h", f"encoder={name}"],
                capture_output=True, text=True, creationflags=CREATE_NO_WINDOW,
                encoding="utf-8", errors="replace", timeout=15)
            text = out.stdout
            m = re.search(r"Supported pixel formats:\s*(.+)", text)
            if m:
                pix_fmts = m.group(1).split()
            for line in text.splitlines():
                mm = re.match(r"\s{2,}-([\w\-:]+)\s+<", line)
                if mm:
                    options.add(mm.group(1))
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        self._help_cache[name] = (options, pix_fmts)
        return options, pix_fmts
