# -*- coding: utf-8 -*-
"""输出文件命名：把 EncodeConfig 转成一眼可读的规格标签，并渲染命名模板。

默认模板 ``{name}_{spec}``，例如:
    D:/x/旅行.mp4 + H.265/hevc_nvenc/CQ28/1080p
    -> 旅行_hevc_nvenc_cq28_1080p.mp4

可用占位符（由 naming_tokens() 生成，空参数替换为空串）:
    {name}     源文件名（不含扩展名）
    {codec}    视频编码器名（原样：libx264 / hevc_nvenc / libsvtav1 / copy）
    {rc}       码控描述：crf23 / cq28 / qp23 / 4000k
    {quality}  质量数值（仅质量模式；码率模式或流复制为空）
    {bitrate}  视频码率（仅码率模式；质量模式或流复制为空）
    {preset} {tune} {profile} {level} {pix_fmt}
    {res}      分辨率：480p / 720p / 1080p / 1280x720（保持原始时为空）
    {fps}      帧率：30fps（保持原始时为空）
    {audio}    音频：noaudio / acopy / aac160k / opus128k（默认 aac 128k 全部音轨时为空）
    {spec}     "精简核心"复合标签：codec_rc[_res][_fps][_audio]
"""

from __future__ import annotations

import re
from pathlib import Path

from .config import EncodeConfig
from .dialects import ALL_DIALECTS

DEFAULT_NAMING_TEMPLATE = "{name}_{spec}"
MAX_STEM_LEN = 150

AUDIO_SHORT_NAMES = {
    "aac": "aac",
    "libfdk_aac": "aac",
    "libmp3lame": "mp3",
    "libopus": "opus",
    "libvorbis": "vorbis",
    "ac3": "ac3",
    "flac": "flac",
}

# QualitySpec.label -> 文件名里的小写标签
_QUALITY_LABELS = {"CRF": "crf", "CQ": "cq", "QP": "qp", "质量": "qp"}

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_UNDERSCORE = re.compile(r"_{2,}")


def _clean_token(value: str) -> str:
    """把 token 值清洗成适合放进 Windows 文件名的片段。"""
    value = _ILLEGAL_CHARS.sub("_", str(value).strip())
    value = re.sub(r"\s+", "_", value)
    return value.strip("._-")


def _rate_tokens(cfg: EncodeConfig) -> tuple[str, str, str]:
    """返回 (rc, quality, bitrate)。流复制三者皆空。

    质量模式但编码器没有质量参数（如 MPEG-4）时，与 builder 一致走码率分支。
    """
    if cfg.video_codec == "copy":
        return "", "", ""
    d = ALL_DIALECTS.get(cfg.video_codec)
    if cfg.rate_mode == "quality" and d and d.quality:
        label = _QUALITY_LABELS.get(
            d.quality.label, (d.quality.label or "q").lower())
        q = str(cfg.quality)
        return f"{label}{q}", q, ""
    bitrate = cfg.video_bitrate.strip() or "1500k"
    return bitrate, "", bitrate


def _res_token(cfg: EncodeConfig) -> str:
    if cfg.resolution_mode in ("480p", "720p", "1080p"):
        return cfg.resolution_mode
    if cfg.resolution_mode != "custom":
        return ""
    w_raw, h_raw = cfg.scale_w.strip(), cfg.scale_h.strip()
    if not w_raw and not h_raw:
        return ""

    def dim(raw: str) -> str:
        if not raw:
            return "auto"
        try:
            v = int(raw)
        except ValueError:
            return _clean_token(raw) or "auto"
        return str(max(2, v - v % 2))   # 与 builder 的取偶规则一致

    return f"{dim(w_raw)}x{dim(h_raw)}"


def _fps_token(cfg: EncodeConfig) -> str:
    if cfg.fps_mode == "keep":
        return ""
    fps = cfg.fps_custom.strip() if cfg.fps_mode == "custom" else cfg.fps_mode
    return f"{fps}fps" if fps else ""


def _audio_token(cfg: EncodeConfig) -> str:
    codec = cfg.audio_codec
    if codec == "none":
        return "noaudio"
    if codec == "copy":
        token = "acopy"
    else:
        name = AUDIO_SHORT_NAMES.get(codec, codec)
        bitrate = cfg.audio_bitrate.strip()
        # 默认规格（AAC 128k + 全部音轨）省略，保持文件名简短
        is_default = (codec == "aac"
                      and bitrate.lower() == "128k"
                      and cfg.audio_tracks != "first")
        if is_default:
            return ""
        token = f"{name}{bitrate}" if bitrate else name
    if cfg.audio_tracks == "first":
        token += "-1tr"
    return token


def naming_tokens(cfg: EncodeConfig) -> dict[str, str]:
    """把配置展开成占位符字典（{name} 由 render_output_stem 填）。"""
    rc, quality, bitrate = _rate_tokens(cfg)
    codec = _clean_token(cfg.video_codec)
    res = _clean_token(_res_token(cfg))
    fps = _clean_token(_fps_token(cfg))
    audio = _clean_token(_audio_token(cfg))
    spec_parts = [p for p in (codec, _clean_token(rc), res, fps, audio) if p]
    tokens = {
        "name": "",
        "codec": codec,
        "rc": _clean_token(rc),
        "quality": quality,
        "bitrate": _clean_token(bitrate),
        "preset": _clean_token(cfg.preset),
        "tune": _clean_token(cfg.tune),
        "profile": _clean_token(cfg.profile),
        "level": _clean_token(cfg.level),
        "pix_fmt": _clean_token(cfg.pix_fmt),
        "res": res,
        "fps": fps,
        "audio": audio,
        "spec": _clean_token("_".join(spec_parts)),
    }
    return tokens


def render_output_stem(template: str, cfg: EncodeConfig,
                       source_name: str) -> str:
    """按模板渲染输出文件主名（不含扩展名）。

    source_name 传源文件名或完整路径均可；未知占位符替换为空，
    连续下划线合并、首尾分隔符去除，并剔除 Windows 非法文件名字符。
    """
    source_stem = Path(source_name).stem
    tokens = naming_tokens(cfg)
    tokens["name"] = _clean_token(source_stem) or source_stem

    tmpl = (template or "").strip() or DEFAULT_NAMING_TEMPLATE
    stem = _PLACEHOLDER.sub(lambda m: tokens.get(m.group(1), ""), tmpl)
    stem = _ILLEGAL_CHARS.sub("_", stem)
    stem = _MULTI_UNDERSCORE.sub("_", stem)
    stem = stem.strip(" ._-")
    if not stem:
        stem = _clean_token(source_stem) or "output"
    if len(stem) > MAX_STEM_LEN:
        stem = stem[:MAX_STEM_LEN].rstrip(" ._-")
    return stem
