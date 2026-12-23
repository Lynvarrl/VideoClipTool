# -*- coding: utf-8 -*-
"""ffmpeg 命令构建：EncodeConfig + Dialect -> 参数数组。"""

from __future__ import annotations

import shlex
from pathlib import Path

from .config import EncodeConfig
from .dialects import ALL_DIALECTS, FAMILIES
from .naming import DEFAULT_NAMING_TEMPLATE, render_output_stem
from .tools import FFMPEG

def scale_filter(cfg: EncodeConfig) -> str | None:
    if cfg.resolution_mode == "keep":
        return None
    if cfg.resolution_mode in ("480p", "720p", "1080p"):
        h = {"480p": 480, "720p": 720, "1080p": 1080}[cfg.resolution_mode]
        return f"scale=-2:{h}:flags=lanczos"
    w_raw, h_raw = cfg.scale_w.strip(), cfg.scale_h.strip()
    if not w_raw and not h_raw:
        return None
    w = int(w_raw) if w_raw else -2
    h = int(h_raw) if h_raw else -2
    if w != -2:
        w = max(2, w - w % 2)
    if h != -2:
        h = max(2, h - h % 2)
    return f"scale={w}:{h}:flags=lanczos"


class CommandBuilder:
    """根据 EncodeConfig + Dialect 动态生成 ffmpeg 参数。"""

    @staticmethod
    def build(cfg: EncodeConfig, input_path: str, output_path: str,
              with_progress: bool = True) -> list[str]:
        d = ALL_DIALECTS.get(cfg.video_codec)
        cmd = [FFMPEG, "-hide_banner", "-y", "-i", str(input_path)]

        # ---------- 流映射（显式 -map；默认只取每类一条流，
        #            不写 map 会丢掉后续音轨）----------
        cmd += ["-map", "0:v:0?"]
        if cfg.audio_codec != "none":
            if cfg.audio_tracks == "first":
                cmd += ["-map", "0:a:0?"]
            else:
                cmd += ["-map", "0:a?"]

        # ---------- 视频 ----------
        if cfg.video_codec == "copy":
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", cfg.video_codec]

            if d and d.quality and cfg.rate_mode == "quality":
                q = d.quality
                if q.need_zero_bitrate:
                    cmd += ["-b:v", "0"]
                if q.qp3:
                    cmd += ["-rc", "cqp",
                            "-qp_i", str(cfg.quality),
                            "-qp_p", str(cfg.quality),
                            "-qp_b", str(cfg.quality)]
                else:
                    cmd += [f"-{q.opt}", str(cfg.quality)]
            else:
                cmd += ["-b:v", cfg.video_bitrate.strip() or "1500k"]

            if cfg.preset and d:
                if d.preset_kind == "named":
                    cmd += ["-preset", cfg.preset]
                elif d.preset_kind == "cpuused":
                    cmd += ["-cpu-used", cfg.preset]
                elif d.preset_kind == "amfquality":
                    cmd += ["-quality", cfg.preset]

            if cfg.tune:
                cmd += ["-tune", cfg.tune]
            if cfg.profile:
                cmd += ["-profile:v", cfg.profile]
            if cfg.level:
                cmd += ["-level", cfg.level]
            if cfg.pix_fmt:
                cmd += ["-pix_fmt", cfg.pix_fmt]

            x265_params: list[str] = []

            if cfg.gop >= 0:
                cmd += ["-g", str(cfg.gop)]
            if cfg.bframes >= 0 and d and d.bframes:
                cmd += ["-bf", str(cfg.bframes)]
            if cfg.refs >= 0 and d:
                if d.refs == "direct":
                    cmd += ["-refs", str(cfg.refs)]
                elif d.refs == "x265params":
                    x265_params.append(f"refs={cfg.refs}")
            if cfg.lookahead >= 0 and d:
                if d.lookahead == "rclookahead":
                    cmd += ["-rc-lookahead", str(cfg.lookahead)]
                elif d.lookahead == "qsv":
                    cmd += ["-look_ahead", "1",
                            "-look_ahead_depth", str(cfg.lookahead)]
                elif d.lookahead == "x265params":
                    x265_params.append(f"rc-lookahead={cfg.lookahead}")
            if cfg.aq and d and d.aq:
                if d.aq == "x264":
                    cmd += ["-aq-mode", cfg.aq]
                elif d.aq == "x265params":
                    x265_params.append(f"aq-mode={cfg.aq}")
                elif d.aq == "nvenc":
                    if cfg.aq in ("spatial", "spatial-temporal"):
                        cmd += ["-spatial-aq", "1"]
                    if cfg.aq == "spatial-temporal":
                        cmd += ["-temporal-aq", "1"]
                elif d.aq == "amf":
                    cmd += ["-vbaq", "1"]
            if cfg.threads > 0:
                cmd += ["-threads", str(cfg.threads)]

            if x265_params:
                cmd += ["-x265-params", ":".join(x265_params)]

            cmd += list(d.fixed_args) if d else []

            vf_parts: list[str] = []
            vf = scale_filter(cfg)
            if vf:
                vf_parts.append(vf)
            if cfg.fps_mode != "keep":
                fps = (cfg.fps_custom if cfg.fps_mode == "custom"
                       else cfg.fps_mode).strip()
                # 帧率用 fps 滤镜改，不用输出端 -r：-r 是按时间戳重采样，
                # 成片帧内容与时间网格错位（实测 60→30 时滞后 2~5 个源帧），
                # 画质对比的帧率对齐评价会拒绝出分；fps 滤镜按帧序取帧，
                # 首帧非 0 时固定取网格后一源帧，相位恒定可被内容探针校准
                vf_parts.append(f"fps={fps}")
            if vf_parts:
                cmd += ["-vf", ",".join(vf_parts)]

        # ---------- 音频 ----------
        if cfg.audio_codec == "none":
            cmd += ["-an"]
        elif cfg.audio_codec == "copy":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", cfg.audio_codec]
            if cfg.audio_bitrate.strip():
                cmd += ["-b:a", cfg.audio_bitrate.strip()]

        # ---------- 原始参数 ----------
        if cfg.extra_args.strip():
            cmd += shlex.split(cfg.extra_args.strip(), posix=False)

        if with_progress:
            cmd += ["-progress", "pipe:1", "-nostats"]
        cmd.append(str(output_path))
        return cmd

    @staticmethod
    def default_output(cfg: EncodeConfig, input_path: str) -> Path:
        p = Path(input_path)
        if cfg.container != "auto":
            ext = cfg.container
        elif cfg.video_codec == "copy":
            ext = p.suffix or ".mp4"
        else:
            ext = FAMILIES[cfg.family]["ext"] or ".mp4"
        stem = render_output_stem(DEFAULT_NAMING_TEMPLATE, cfg, p.stem)
        return p.with_name(stem + ext)
