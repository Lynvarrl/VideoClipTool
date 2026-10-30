# -*- coding: utf-8 -*-
"""预设的内置默认值与读写。"""

from __future__ import annotations

import json

from .config import EncodeConfig
from .dialects import FAMILY_AV1, FAMILY_H264, FAMILY_H265, FAMILY_VP9
from .paths import preset_path

BUILTIN_PRESETS: dict[str, dict] = {
    "H.264 通用压缩 (CRF23)":
        EncodeConfig(family=FAMILY_H264, video_codec="libx264", quality=23,
                     preset="medium").to_dict(),
    "H.265 高压缩 (CRF28)":
        EncodeConfig(family=FAMILY_H265, video_codec="libx265", quality=28,
                     preset="medium").to_dict(),
    "H.264 720p 压缩 (CRF23)":
        EncodeConfig(family=FAMILY_H264, video_codec="libx264", quality=23,
                     preset="medium", resolution_mode="720p").to_dict(),
    "H.265 1080p 高质 (CRF26 slow)":
        EncodeConfig(family=FAMILY_H265, video_codec="libx265", quality=26,
                     preset="slow", resolution_mode="1080p",
                     audio_bitrate="160k").to_dict(),
    "AV1 高压缩 (CRF30)":
        EncodeConfig(family=FAMILY_AV1, video_codec="libaom-av1", quality=30,
                     preset="4", audio_codec="libopus",
                     container=".mkv").to_dict(),
    "VP9 网页用 (CRF32+Opus)":
        EncodeConfig(family=FAMILY_VP9, video_codec="libvpx-vp9", quality=32,
                     preset="4", audio_codec="libopus",
                     container=".webm").to_dict(),
    "快速预览代理 (ultrafast CRF28 720p)":
        EncodeConfig(family=FAMILY_H264, video_codec="libx264", quality=28,
                     preset="ultrafast", resolution_mode="720p",
                     audio_bitrate="96k").to_dict(),
}


def load_presets() -> dict[str, EncodeConfig]:
    if not preset_path().exists():
        built = {k: EncodeConfig.from_dict(v) for k, v in BUILTIN_PRESETS.items()}
        save_presets(built)
        return built
    try:
        raw = json.loads(preset_path().read_text(encoding="utf-8"))
        result = {}
        for name, data in raw.items():
            # 新格式以 family/video_codec 为标志；缺少则视为旧版（tk 版）
            # 或损坏条目，直接忽略。
            if (isinstance(data, dict) and "family" in data
                    and "video_codec" in data):
                result[name] = EncodeConfig.from_dict(data)
        if not result:
            # 整份都是旧格式/损坏：用内置预设重建并覆盖。
            built = {k: EncodeConfig.from_dict(v)
                     for k, v in BUILTIN_PRESETS.items()}
            save_presets(built)
            return built
        return result
    except Exception:
        return {k: EncodeConfig.from_dict(v) for k, v in BUILTIN_PRESETS.items()}


def save_presets(presets: dict[str, EncodeConfig]):
    preset_path().write_text(
        json.dumps({k: v.to_dict() for k, v in presets.items()},
                   ensure_ascii=False, indent=2), encoding="utf-8")
