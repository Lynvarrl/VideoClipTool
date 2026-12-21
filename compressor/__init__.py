# -*- coding: utf-8 -*-
"""压片（转码压缩）能力包。

由独立程序 ffmpeg_compressor.py 拆分而来，分层：

    dialects.py  编码器方言（参数叫法 / 取值范围）
    config.py    EncodeConfig 配置对象
    registry.py  运行时探测本机编码器能力
    media.py     ffprobe 媒体信息（压片口径，独立于主项目）
    builder.py   命令构建（纯函数，可单测）
    util.py      格式化小工具
    presets.py   内置预设与读写
    worker.py    探测线程 / 转码工作器（QProcess）
    runlog.py    运行日志（data/compressor_run.log，无控制台时事后诊断）
    queue.py     批量队列项
    page.py      CompressorPage：可嵌入宿主的界面页面
    paths.py     配置目录（可注入）
    tools.py     ffmpeg / ffprobe 路径与可用性

页面组件不在此处导入，避免为了测命令构建而加载整套 Qt Widgets。
"""

from .builder import CommandBuilder, scale_filter
from .config import EncodeConfig
from .dialects import FAMILIES
from .media import AudioStream, MediaInfo, probe_media
from .naming import DEFAULT_NAMING_TEMPLATE, naming_tokens, render_output_stem
from .presets import BUILTIN_PRESETS, load_presets, save_presets
from .queue import QueueItem
from .registry import CodecRegistry
from .tools import missing_tools
from .util import fmt_clock, fmt_size, parse_speed
from .worker import ProbeThread, TranscodeWorker

__all__ = [
    "AudioStream",
    "BUILTIN_PRESETS",
    "CodecRegistry",
    "CommandBuilder",
    "DEFAULT_NAMING_TEMPLATE",
    "EncodeConfig",
    "FAMILIES",
    "MediaInfo",
    "ProbeThread",
    "QueueItem",
    "TranscodeWorker",

    "fmt_clock",
    "fmt_size",
    "load_presets",
    "missing_tools",
    "naming_tokens",
    "parse_speed",
    "probe_media",
    "render_output_stem",
    "save_presets",
    "scale_filter",
]
