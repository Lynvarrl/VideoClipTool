# -*- coding: utf-8 -*-
"""编码器方言：描述各编码器家族"参数叫什么、取值范围是什么"。

程序只内置 ffmpeg 没有统一元数据的那部分知识（质量参数名、preset/tune 取值等）；
某编码器在本机是否存在、支持哪些像素格式，全部由 registry 运行时探测。

（本文件由 ffmpeg_compressor.py 的"一、编码器方言"段原样搬迁）
"""

from __future__ import annotations

from dataclasses import dataclass

@dataclass
class QualitySpec:
    """固定质量速率控制的参数描述。"""
    opt: str            # 质量参数名：crf / cq / global_quality
    lo: int
    hi: int
    default: int
    label: str = "CRF"
    need_zero_bitrate: bool = False   # vp9/aom 需要同时给 -b:v 0
    qp3: bool = False                 # AMF：qp_i/qp_p/qp_b 三件套，配合 -rc cqp


@dataclass
class Dialect:
    """一个具体编码器的参数方言。"""
    name: str
    family: str
    quality: QualitySpec | None = None
    # preset：named=直接 -preset 取值；cpuused=-cpu-used（越大越快）；
    # amfquality=-quality；None=不支持
    preset_kind: str | None = None
    presets: tuple[tuple[str, str], ...] = ()   # (显示名, 实际值)
    tunes: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()
    has_level: bool = False
    aq: str | None = None          # x264 / x265params / nvenc / amf
    lookahead: str | None = None   # rclookahead / x265params / qsv
    refs: str | None = None        # direct / x265params
    gop: bool = True               # 通用 -g
    bframes: bool = True           # 通用 -bf
    fixed_args: tuple[str, ...] = ()
    note: str = ""


FAMILY_H264 = "H.264 / AVC"
FAMILY_H265 = "H.265 / HEVC"
FAMILY_AV1 = "AV1"
FAMILY_VP9 = "VP9"
FAMILY_MPEG4 = "MPEG-4 (XviD/DivX 兼容)"
FAMILY_COPY = "流复制（不重编码）"

_X264_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                 "medium", "slow", "slower", "veryslow", "placebo")
_NVENC_PRESETS = ("p1", "p2", "p3", "p4", "p5", "p6", "p7",
                  "slow", "medium", "fast")
_CPUUSED = (("最高质量（慢）", "0"), ("质量优先", "2"), ("均衡", "4"),
            ("速度优先", "6"), ("最快", "8"))

# 家族 -> 推荐容器、候选编码器（有序；运行时与 ffmpeg -encoders 取交集）
FAMILIES: dict[str, dict] = {
    FAMILY_H264: {
        "ext": ".mp4",
        "encoders": [
            Dialect("libx264", FAMILY_H264,
                    QualitySpec("crf", 0, 51, 23),
                    preset_kind="named",
                    presets=tuple((p, p) for p in _X264_PRESETS),
                    tunes=("film", "animation", "grain", "stillimage",
                           "fastdecode", "zerolatency"),
                    profiles=("baseline", "main", "high", "high10",
                              "high422", "high444"),
                    has_level=True, aq="x264", lookahead="rclookahead",
                    refs="direct", gop=True, bframes=True),
            Dialect("h264_nvenc", FAMILY_H264,
                    QualitySpec("cq", 0, 51, 23, label="CQ"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in _NVENC_PRESETS),
                    tunes=("hq", "ll", "ull", "lossless"),
                    profiles=("baseline", "main", "high", "high10",
                              "high422", "high444p"),
                    has_level=True, aq="nvenc", lookahead="rclookahead",
                    refs=None, gop=True, bframes=True,
                    note="NVIDIA 显卡硬件编码"),
            Dialect("h264_qsv", FAMILY_H264,
                    QualitySpec("global_quality", 1, 51, 23, label="质量"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in
                                  ("veryfast", "faster", "fast", "medium",
                                   "slow", "slower", "veryslow")),
                    profiles=("baseline", "main", "high"),
                    has_level=False, aq=None, lookahead="qsv",
                    refs=None, gop=True, bframes=True,
                    note="Intel 核显硬件编码"),
            Dialect("h264_amf", FAMILY_H264,
                    QualitySpec("qp_i", 0, 51, 23, label="QP", qp3=True),
                    preset_kind="amfquality",
                    presets=(("速度优先 speed", "speed"),
                             ("均衡 balanced", "balanced"),
                             ("质量优先 quality", "quality")),
                    profiles=("baseline", "main", "high"),
                    has_level=True, aq="amf", lookahead=None,
                    refs=None, gop=True, bframes=True,
                    note="AMD 显卡硬件编码"),
        ],
    },
    FAMILY_H265: {
        "ext": ".mp4",
        "encoders": [
            Dialect("libx265", FAMILY_H265,
                    QualitySpec("crf", 0, 51, 28),
                    preset_kind="named",
                    presets=tuple((p, p) for p in _X264_PRESETS),
                    tunes=("psnr", "ssim", "grain", "zerolatency",
                           "fastdecode", "animation"),
                    profiles=("main", "main10", "main12"),
                    has_level=True, aq="x265params",
                    lookahead="x265params", refs="x265params",
                    gop=True, bframes=True),
            Dialect("hevc_nvenc", FAMILY_H265,
                    QualitySpec("cq", 0, 51, 28, label="CQ"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in _NVENC_PRESETS),
                    tunes=("hq", "ll", "ull", "lossless"),
                    profiles=("main", "main10", "rext"),
                    has_level=True, aq="nvenc", lookahead="rclookahead",
                    refs=None, gop=True, bframes=True,
                    note="NVIDIA 显卡硬件编码"),
            Dialect("hevc_qsv", FAMILY_H265,
                    QualitySpec("global_quality", 1, 51, 28, label="质量"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in
                                  ("veryfast", "faster", "fast", "medium",
                                   "slow", "slower", "veryslow")),
                    profiles=("main", "main10"),
                    has_level=False, aq=None, lookahead="qsv",
                    refs=None, gop=True, bframes=True,
                    note="Intel 核显硬件编码"),
            Dialect("hevc_amf", FAMILY_H265,
                    QualitySpec("qp_i", 0, 51, 28, label="QP", qp3=True),
                    preset_kind="amfquality",
                    presets=(("速度优先 speed", "speed"),
                             ("均衡 balanced", "balanced"),
                             ("质量优先 quality", "quality")),
                    profiles=("main", "main10"),
                    has_level=True, aq="amf", lookahead=None,
                    refs=None, gop=True, bframes=True,
                    note="AMD 显卡硬件编码"),
        ],
    },
    FAMILY_AV1: {
        "ext": ".mkv",
        "encoders": [
            Dialect("libsvtav1", FAMILY_AV1,
                    QualitySpec("crf", 0, 63, 30),
                    preset_kind="named",
                    presets=tuple((f"preset {i}", str(i)) for i in range(14)),
                    profiles=(), has_level=False, aq=None,
                    lookahead=None, refs=None, gop=True, bframes=False),
            Dialect("libaom-av1", FAMILY_AV1,
                    QualitySpec("crf", 0, 63, 30, need_zero_bitrate=True),
                    preset_kind="cpuused", presets=_CPUUSED,
                    profiles=(), has_level=False, aq=None,
                    lookahead=None, refs=None, gop=True, bframes=False,
                    fixed_args=("-row-mt", "1")),
            Dialect("av1_nvenc", FAMILY_AV1,
                    QualitySpec("cq", 0, 63, 30, label="CQ"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in _NVENC_PRESETS),
                    tunes=("hq", "ll", "ull"),
                    profiles=("main",), has_level=False, aq="nvenc",
                    lookahead="rclookahead", refs=None,
                    gop=True, bframes=True, note="NVIDIA 硬件编码"),
            Dialect("av1_qsv", FAMILY_AV1,
                    QualitySpec("global_quality", 1, 63, 30, label="质量"),
                    preset_kind="named",
                    presets=tuple((p, p) for p in
                                  ("veryfast", "faster", "fast", "medium",
                                   "slow", "slower", "veryslow")),
                    profiles=(), has_level=False, aq=None,
                    lookahead="qsv", refs=None, gop=True, bframes=True,
                    note="Intel 硬件编码"),
            Dialect("av1_amf", FAMILY_AV1,
                    QualitySpec("qp_i", 0, 63, 30, label="QP", qp3=True),
                    preset_kind="amfquality",
                    presets=(("速度优先 speed", "speed"),
                             ("均衡 balanced", "balanced"),
                             ("质量优先 quality", "quality")),
                    profiles=(), has_level=False, aq="amf",
                    lookahead=None, refs=None, gop=True, bframes=True,
                    note="AMD 硬件编码"),
        ],
    },
    FAMILY_VP9: {
        "ext": ".webm",
        "encoders": [
            Dialect("libvpx-vp9", FAMILY_VP9,
                    QualitySpec("crf", 0, 63, 32, need_zero_bitrate=True),
                    preset_kind="cpuused", presets=_CPUUSED,
                    profiles=(), has_level=False, aq=None,
                    lookahead=None, refs=None, gop=True, bframes=False,
                    fixed_args=("-row-mt", "1")),
        ],
    },
    FAMILY_MPEG4: {
        "ext": ".mp4",
        "encoders": [
            Dialect("mpeg4", FAMILY_MPEG4, quality=None,
                    preset_kind=None, profiles=(), has_level=False,
                    aq=None, lookahead=None, refs=None,
                    gop=True, bframes=True),
            Dialect("libxvid", FAMILY_MPEG4, quality=None,
                    preset_kind=None, profiles=(), has_level=False,
                    aq=None, lookahead=None, refs=None,
                    gop=True, bframes=True),
        ],
    },
    FAMILY_COPY: {
        "ext": None,
        "encoders": [
            Dialect("copy", FAMILY_COPY, quality=None, preset_kind=None,
                    gop=False, bframes=False),
        ],
    },
}

ALL_DIALECTS: dict[str, Dialect] = {
    d.name: d for fam in FAMILIES.values() for d in fam["encoders"]
}

AUDIO_ENCODER_CANDIDATES = ("aac", "libmp3lame", "libopus", "libfdk_aac",
                            "ac3", "flac", "libvorbis")

CONTAINERS = ("auto", ".mp4", ".mkv", ".webm", ".mov", ".avi")

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm", ".ts", ".wmv",
              ".m4v", ".mpg", ".mpeg", ".m2ts", ".3gp", ".ogv", ".vob",
              ".divx", ".mts"}

RESOLUTION_MODES = {"keep": "保持原始分辨率",
                    "480p": "480p（按高度等比）",
                    "720p": "720p（按高度等比）",
                    "1080p": "1080p（按高度等比）",
                    "custom": "自定义"}
FPS_VALUES = {"keep": "保持原始帧率", "24": "24 fps", "25": "25 fps",
              "30": "30 fps", "60": "60 fps", "custom": "自定义"}
LEVEL_VALUES = ("3.0", "3.1", "4.0", "4.1", "4.2",
                "5.0", "5.1", "5.2", "6.0", "6.1", "6.2")
