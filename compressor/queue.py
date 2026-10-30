# -*- coding: utf-8 -*-
"""批量队列中的单项。"""

from __future__ import annotations

from dataclasses import dataclass

from .media import MediaInfo

@dataclass
class QueueItem:
    """批量队列中的一项。"""
    input: str
    output: str = ""
    status: str = "pending"     # pending / probing / running / done / failed / skipped
    in_size: int = 0
    out_size: int = 0
    error: str = ""
    media: "MediaInfo | None" = None
    output_manual: bool = False  # 用户是否手动指定过输出路径
