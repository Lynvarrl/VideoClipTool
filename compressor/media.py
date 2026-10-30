# -*- coding: utf-8 -*-
"""压片用的媒体信息探测（ffprobe）。

与主项目的 probe_service 相互独立：压片需要文件体积、总码率、逐条音轨的
声道布局与码率，字段口径与剪辑侧不同，故不做合并（避免牵动既有逻辑）。
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field

from .tools import CREATE_NO_WINDOW, FFPROBE
from .util import fmt_clock, fmt_size

@dataclass
class AudioStream:
    """一条音频流（多音轨视频中可能有多条）。"""
    index: int = 0                       # 该流在“音频”中的序号 0,1,2...
    codec: str = ""
    channels: int = 0
    channel_layout: str = ""
    sample_rate: int = 0
    bit_rate: int = 0
    language: str = ""
    title: str = ""


@dataclass
class MediaInfo:
    duration: float = 0.0
    size: int = 0
    bit_rate: int = 0
    vcodec: str = ""
    vprofile: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    pix_fmt: str = ""
    audio_streams: list[AudioStream] = field(default_factory=list)
    # 便捷字段（取第一轨，兼容旧代码）
    acodec: str = ""
    achannels: int = 0
    asample_rate: int = 0
    abit_rate: int = 0

    def summary(self) -> str:
        lines = []
        if self.vcodec:
            prof = f" ({self.vprofile})" if self.vprofile else ""
            lines.append(f"视频：{self.vcodec}{prof}  {self.width}×{self.height}"
                         f"  {self.pix_fmt}  {self.fps:.2f} fps")
        n = len(self.audio_streams)
        if n:
            head = f"音频（{n} 条音轨）：" if n > 1 else "音频："
            for a in self.audio_streams:
                layout = (a.channel_layout if a.channel_layout
                          else f"{a.channels} 声道")
                meta = ""
                if a.language:
                    meta += f"  [{a.language}]"
                if a.title:
                    meta += f"  {a.title}"
                lines.append(
                    f"{head}#{a.index}  {a.codec}  {layout}  "
                    f"{a.sample_rate // 1000} kHz"
                    + (f"  {a.bit_rate // 1000} kbps" if a.bit_rate else "")
                    + meta)
                head = "        "
        else:
            lines.append("音频：无")
        lines.append(f"容器：时长 {fmt_clock(self.duration)}    "
                     f"大小 {fmt_size(self.size)}    "
                     f"总码率 {self.bit_rate // 1000 if self.bit_rate else 0} kbps")
        return "\n".join(lines)


def probe_media(path: str | os.PathLike) -> MediaInfo:
    cmd = [FFPROBE, "-v", "error", "-show_streams", "-show_format",
           "-of", "json", str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True,
                         creationflags=CREATE_NO_WINDOW,
                         encoding="utf-8", errors="replace", timeout=20)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "ffprobe 读取失败")
    data = json.loads(out.stdout)
    info = MediaInfo()
    fmt = data.get("format", {})
    info.duration = float(fmt.get("duration", 0) or 0)
    info.size = int(float(fmt.get("size", 0) or 0))
    info.bit_rate = int(float(fmt.get("bit_rate", 0) or 0))
    a_no = 0
    for st in data.get("streams", []):
        ctype = st.get("codec_type")
        if ctype == "video" and not info.vcodec:
            info.vcodec = st.get("codec_name", "")
            info.vprofile = st.get("profile", "")
            info.width = int(st.get("width", 0) or 0)
            info.height = int(st.get("height", 0) or 0)
            info.pix_fmt = st.get("pix_fmt", "")
            num, _, den = st.get("r_frame_rate", "0/1").partition("/")
            den = den or "1"
            info.fps = float(num) / float(den) if float(den) else 0.0
        elif ctype == "audio":
            tags = st.get("tags", {}) or {}
            info.audio_streams.append(AudioStream(
                index=a_no,
                codec=st.get("codec_name", ""),
                channels=int(st.get("channels", 0) or 0),
                channel_layout=st.get("channel_layout", "") or "",
                sample_rate=int(st.get("sample_rate", 0) or 0),
                bit_rate=int(float(st.get("bit_rate", 0) or 0)),
                language=tags.get("language", "") or "",
                title=tags.get("title", "") or "",
            ))
            a_no += 1
    if info.audio_streams:
        a0 = info.audio_streams[0]
        info.acodec = a0.codec
        info.achannels = a0.channels
        info.asample_rate = a0.sample_rate
        info.abit_rate = a0.bit_rate
    return info
