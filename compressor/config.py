# -*- coding: utf-8 -*-
"""编码配置对象 EncodeConfig：一次编码任务的全部参数（不含输入/输出路径）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields

from .dialects import ALL_DIALECTS, FAMILIES, FAMILY_H264

@dataclass
class EncodeConfig:
    """一次编码任务的全部参数（输入/输出路径不属于配置，运行时传入）。"""
    family: str = FAMILY_H264
    video_codec: str = "libx264"
    rate_mode: str = "quality"          # quality / bitrate
    quality: int = 23
    video_bitrate: str = "4000k"
    preset: str = ""
    tune: str = ""
    profile: str = ""
    level: str = ""
    pix_fmt: str = ""
    gop: int = -1                       # -1 = 自动
    bframes: int = -1
    refs: int = -1
    lookahead: int = -1
    aq: str = ""
    threads: int = 0                    # 0 = 自动
    resolution_mode: str = "keep"
    scale_w: str = ""
    scale_h: str = ""
    fps_mode: str = "keep"
    fps_custom: str = "30"
    audio_codec: str = "aac"
    audio_bitrate: str = "128k"
    audio_tracks: str = "all"           # all=保留全部音轨 / first=仅第一音轨
    container: str = "auto"
    extra_args: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "EncodeConfig":
        known = {f.name for f in fields(cls)}
        cfg = cls()
        for k, v in data.items():
            if k in known:
                setattr(cfg, k, v)
        if cfg.family not in FAMILIES:
            d = ALL_DIALECTS.get(cfg.video_codec)
            cfg.family = d.family if d else FAMILY_H264
        return cfg
