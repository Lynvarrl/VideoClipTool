"""数据模型：片段、媒体信息、项目与输出设置。

本模块不依赖 Qt 与 FFmpeg，可独立单元测试。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional


class TimeParseError(ValueError):
    """时间字符串无法解析或越界。"""


class ExportMode:
    """导出处理模式。"""

    FAST = "fast"    # 快速模式：流复制，不重新编码
    COMPAT = "compat"  # 兼容模式：统一参数重编码

    ALL = (FAST, COMPAT)


# ---------------------------------------------------------------------------
# 时间解析与格式化（精度：毫秒）
# ---------------------------------------------------------------------------

# 支持格式：
#   HH:MM:SS.mmm / MM:SS.mmm / SS.mmm（冒号分隔）
#   123.5（纯秒，允许小数）
_TIME_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:\.(\d{1,3}))?$")


def parse_time_to_ms(text: str) -> int:
    """将时间文本解析为毫秒整数。

    支持的格式：
      - 02:35（分:秒）
      - 01:02:35.250（时:分:秒.毫秒）
      - 95.5（纯秒，支持小数）
    秒和分的取值范围 0-59，毫秒最多 3 位。
    """
    if text is None:
        raise TimeParseError("时间为空")
    s = str(text).strip()
    if not s:
        raise TimeParseError("时间为空")

    # 纯秒形式：仅数字与小数点
    if ":" not in s:
        try:
            sec = float(s)
        except ValueError:
            raise TimeParseError(f"无法解析时间：{text!r}") from None
        if sec < 0:
            raise TimeParseError("时间不能为负数")
        return int(round(sec * 1000))

    m = _TIME_RE.match(s)
    if not m:
        raise TimeParseError(f"无法解析时间：{text!r}，应为 时:分:秒.毫秒 格式，如 01:02:03.500")
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    millis = m.group(4)
    millis = int(millis.ljust(3, "0")) if millis else 0

    if minutes > 59 or seconds > 59:
        raise TimeParseError(f"分/秒超出范围：{text!r}")
    return ((hours * 3600 + minutes * 60 + seconds) * 1000) + millis


def format_ms_to_time(ms: int) -> str:
    """将毫秒格式化为 HH:MM:SS.mmm。"""
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def ms_to_seconds(ms: int) -> float:
    """毫秒 -> 秒（float），用于 FFmpeg 参数。"""
    return ms / 1000.0


_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


def natural_sort_key(text: str):
    """文件名自然排序键：数字段按数值比较（1、2、…、10 而不是 1、10、2）。

    大小写不敏感的文本段与数值段交替比较；返回可比较的元组。
    """
    parts = _NATURAL_SPLIT_RE.split(str(text).casefold())
    return tuple(
        (0, int(p)) if p.isdigit() else (1, p)
        for p in parts
        if p != ""
    )


# ---------------------------------------------------------------------------
# 媒体信息（ffprobe 探测结果）
# ---------------------------------------------------------------------------


@dataclass
class AudioStreamInfo:
    """一条音频流的信息（一个源文件可能含多条音轨，如多语言配音）。"""

    index: int = 0          # ffprobe 中该流的全局 index
    codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    language: str = ""      # tags.language（如 chi / eng / jpn）
    title: str = ""         # tags.title（如「国语」「粤语」）

    @property
    def spec_text(self) -> str:
        """拼接兼容性比较用的参数文本：编码/采样率/声道。"""
        return f"{self.codec}|{self.sample_rate}|{self.channels}"


@dataclass
class MediaInfo:
    """单个源视频文件的媒体基本信息。"""

    path: str
    duration_ms: int
    width: int = 0
    height: int = 0
    video_codec: str = ""
    pix_fmt: str = ""
    fps: float = 0.0
    # 像素宽高比（如 "1:1" / "4:3"）：SAR 不同的源流复制拼接后画面比例会异常
    sample_aspect_ratio: str = ""
    # 编码档次（如 "High" / "Main"）：档次不同的源流复制拼接可能解码异常
    profile: str = ""
    # 估算的关键帧间隔（毫秒，0 表示未知）：快速模式裁剪点会吸附到关键帧
    keyframe_interval_ms: int = 0
    has_audio: bool = False
    audio_codec: str = ""
    audio_sample_rate: int = 0
    audio_channels: int = 0
    container: str = ""
    audio_streams: List[AudioStreamInfo] = field(default_factory=list)

    @property
    def resolution_text(self) -> str:
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return "未知"

    @property
    def duration_text(self) -> str:
        return format_ms_to_time(self.duration_ms)

    @property
    def audio_stream_count(self) -> int:
        return len(self.audio_streams)

    def audio_summary(self) -> str:
        """面向界面的音轨摘要（单行）。"""
        if not self.audio_streams:
            return "无音轨"
        parts = []
        for a in self.audio_streams:
            tag = f"/{a.language}" if a.language else ""
            sr = f"{a.sample_rate / 1000:g}kHz" if a.sample_rate else "?"
            parts.append(f"{a.codec or '?'} {sr} {a.channels or '?'}ch{tag}")
        return f"{len(self.audio_streams)} 条音轨：" + "；".join(parts)

    @property
    def summary(self) -> str:
        parts = [self.resolution_text]
        if self.fps:
            parts.append(f"{self.fps:.2f}fps")
        parts.append(self.video_codec or "?")
        parts.append(f"{self.audio_stream_count}音轨" if self.audio_stream_count else "无音轨")
        return " / ".join(parts)


# ---------------------------------------------------------------------------
# 片段与项目
# ---------------------------------------------------------------------------


@dataclass
class ClipItem:
    """一个待导出片段：源文件 + 入点/出点（毫秒）。"""

    source_path: str
    source_name: str  # 仅文件名（用于显示）
    start_ms: int
    end_ms: int
    media: Optional[MediaInfo] = None  # 该源文件的探测信息（同源共享）

    def __post_init__(self) -> None:
        if self.end_ms < self.start_ms:
            raise ValueError("片段出点不能早于入点")
        if self.start_ms < 0:
            raise ValueError("片段入点不能为负")

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    @property
    def duration_text(self) -> str:
        return format_ms_to_time(self.duration_ms)


@dataclass
class OutputSettings:
    """输出设置。"""

    directory: str = ""
    filename: str = ""
    mode: str = ExportMode.FAST

    @property
    def output_path(self) -> str:
        return _join_path(self.directory, self.filename)


@dataclass
class Project:
    """一次导出任务：片段列表 + 输出设置。"""

    clips: List[ClipItem] = field(default_factory=list)
    output: OutputSettings = field(default_factory=OutputSettings)

    @property
    def total_duration_ms(self) -> int:
        return sum(c.duration_ms for c in self.clips)

    @property
    def total_duration_text(self) -> str:
        return format_ms_to_time(self.total_duration_ms)

    @property
    def has_audio_consistency(self) -> bool:
        """所有片段是否拥有一致的音轨状态（全有或全无）。"""
        flags = {bool(c.media and c.media.has_audio) for c in self.clips}
        return len(flags) <= 1

    def validate_clips(self) -> List[str]:
        """返回片段级问题列表（空列表表示通过）。"""
        problems: List[str] = []
        for i, clip in enumerate(self.clips, start=1):
            if clip.start_ms >= clip.end_ms:
                problems.append(f"片段 {i}：出点必须晚于入点")
            if clip.media is not None and clip.end_ms > clip.media.duration_ms:
                problems.append(
                    f"片段 {i}：出点 {clip.end_ms}ms 超过源视频时长 {clip.media.duration_ms}ms"
                )
        return problems


def _join_path(directory: str, filename: str) -> str:
    import os

    if not filename:
        return directory
    return os.path.join(directory, filename)
