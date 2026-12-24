"""ffprobe 媒体信息探测。

通过 ffprobe 获取视频的时长、分辨率、编码、帧率与音频流信息。
所有路径以参数数组传递，不经过 shell。
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Optional

from models import AudioStreamInfo, MediaInfo

FFPROBE_NAME = "ffprobe"
FFPROBE_PATH_ENV = "FFPROBE_PATH"


def resolve_ffprobe() -> str:
    """返回 ffprobe 可执行文件：优先 FFPROBE_PATH 环境变量，否则用 PATH 中的 ffprobe。"""
    configured = os.environ.get(FFPROBE_PATH_ENV, "").strip()
    return os.path.expanduser(configured) if configured else FFPROBE_NAME


class ProbeError(Exception):
    """探测失败（文件不存在 / ffprobe 不可用 / 解析失败）。"""


def _eval_fraction(text: str) -> float:
    """解析 FFmpeg 的分数形式帧率，如 '30000/1001' -> 29.97。"""
    if not text or text in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in text:
            num, _, den = text.partition("/")
            den = float(den)
            if den == 0:
                return 0.0
            return float(num) / den
        return float(text)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _stream_duration_ms(stream: dict) -> Optional[int]:
    dur = stream.get("duration")
    if not dur:
        return None
    try:
        return int(round(float(dur) * 1000))
    except (TypeError, ValueError):
        return None


def probe_media(path: str, ffprobe_path: str | None = None,
                with_keyframe_interval: bool = True) -> MediaInfo:
    """探测单个媒体文件的基本信息。

    抛出 ProbeError：文件不存在、ffprobe 不可用、无视频流或无法解析。

    with_keyframe_interval=False 可跳过关键帧间隔探测（导出后复测不需要，省一次 ffprobe）。
    """
    if not os.path.isfile(path):
        raise ProbeError(f"文件不存在：{path}")

    ffprobe_path = ffprobe_path or resolve_ffprobe()
    cmd = [
        ffprobe_path,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=60, creationflags=_no_window_flag()
        )
    except FileNotFoundError:
        raise ProbeError(
            f"未找到 ffprobe（{ffprobe_path}）。请安装 FFmpeg 并加入 PATH，"
            "或在 README 中查看配置方式。"
        ) from None
    except subprocess.TimeoutExpired:
        raise ProbeError(f"ffprobe 探测超时：{path}") from None

    if proc.returncode != 0:
        err = _decode(proc.stderr) or _decode(proc.stdout)
        raise ProbeError(f"ffprobe 失败（退出码 {proc.returncode}）：{err.strip()[:500]}")

    try:
        data = json.loads(_decode(proc.stdout) or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe 输出解析失败：{exc}") from None

    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise ProbeError(f"文件中未找到视频流：{path}")

    # 解析全部音频流（保留多音轨，如多语言配音）
    audio_streams: list[AudioStreamInfo] = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") or {}
        audio_streams.append(AudioStreamInfo(
            index=int(s.get("index") or 0),
            codec=s.get("codec_name") or "",
            sample_rate=int(s.get("sample_rate") or 0),
            channels=int(s.get("channels") or 0),
            language=str(tags.get("language") or ""),
            title=str(tags.get("title") or ""),
        ))
    audio = audio_streams[0] if audio_streams else None

    # 时长：优先容器时长，其次视频流时长
    duration_ms: Optional[int] = None
    fmt = data.get("format") or {}
    if fmt.get("duration"):
        try:
            duration_ms = int(round(float(fmt["duration"]) * 1000))
        except (TypeError, ValueError):
            duration_ms = None
    if duration_ms is None:
        duration_ms = _stream_duration_ms(video)
    if duration_ms is None or duration_ms <= 0:
        raise ProbeError(f"无法获取视频时长：{path}")

    fps = _eval_fraction(video.get("avg_frame_rate", "")) or _eval_fraction(
        video.get("r_frame_rate", "")
    )

    return MediaInfo(
        path=path,
        duration_ms=duration_ms,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        video_codec=video.get("codec_name") or "",
        pix_fmt=video.get("pix_fmt") or "",
        sample_aspect_ratio=video.get("sample_aspect_ratio") or "",
        profile=video.get("profile") or "",
        fps=fps,
        keyframe_interval_ms=(
            probe_keyframe_interval_ms(path, ffprobe_path)
            if with_keyframe_interval else 0
        ),
        has_audio=audio is not None,
        audio_codec=audio.codec if audio else "",
        audio_sample_rate=audio.sample_rate if audio else 0,
        audio_channels=audio.channels if audio else 0,
        container=(fmt.get("format_name") or "").split(",")[0],
        audio_streams=audio_streams,
    )


def probe_keyframe_interval_ms(path: str, ffprobe_path: str | None = None,
                               window_s: float = 60.0) -> Optional[int]:
    """估算视频的平均关键帧间隔（毫秒）；无法获取时返回 None。

    只读取开头 ``window_s`` 秒内的关键帧时间戳，代价很小。用于提示：
    快速模式（流复制）的裁剪起点会被吸附到最近的关键帧，GOP 越大偏差越大。
    """
    ffprobe_path = ffprobe_path or resolve_ffprobe()
    cmd = [
        ffprobe_path, "-v", "error",
        "-select_streams", "v:0",
        "-skip_frame", "nokey",
        "-show_entries", "frame=pts_time",
        "-read_intervals", f"%+{window_s:g}",
        "-of", "csv=p=0",
        path,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=60, creationflags=_no_window_flag()
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None

    pts: list[float] = []
    for line in _decode(proc.stdout).splitlines():
        token = line.strip().split(",")[0].strip()
        if not token:
            continue
        try:
            pts.append(float(token))
        except ValueError:
            continue
    if len(pts) < 2:
        return None
    gaps = sorted(b - a for a, b in zip(pts, pts[1:]) if b > a)
    if not gaps:
        return None
    return int(round(gaps[len(gaps) // 2] * 1000))  # 取中位数，抵抗偶发大间隔


def _decode(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _no_window_flag():
    """Windows 下禁止 ffmpeg/ffprobe 弹出控制台窗口。"""
    if os.name == "nt":
        return subprocess.CREATE_NO_WINDOW
    return 0
