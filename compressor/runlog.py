# -*- coding: utf-8 -*-
"""压片模块的轻量运行日志：pythonw 无控制台时唯一的事后诊断依据。

写入 `data/compressor_run.log`（沿用 `paths.data_dir()`，测试可注入临时目录），
追加写；单个文件超过 `MAX_BYTES` 时轮转为 `compressor_run.log.1`（只保留一份旧档）。
本模块任何写入失败都静默忽略——诊断日志自身绝不能影响编码流程。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from . import paths

# 单文件上限 512 KiB；超限时整体轮转一次，避免长视频/批量任务把盘占满
MAX_BYTES = 512 * 1024

_lock = threading.Lock()


def log_file_path() -> Path:
    """当前日志文件路径（随 paths.set_data_dir 变化）。"""
    return paths.data_dir() / "compressor_run.log"


def log(tag: str, message: str = "") -> None:
    """追加一行日志。任何异常（磁盘只读/被锁/编码问题）都不向外抛。"""
    try:
        path = log_file_path()
        line = (f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                f"[{tag}] {message}\n")
        raw = line.encode("utf-8", errors="replace")
        with _lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if path.exists() and \
                            path.stat().st_size + len(raw) > MAX_BYTES:
                        old = path.with_name(path.name + ".1")
                        if old.exists():
                            old.unlink()
                        path.replace(old)
                except OSError:
                    # 轮转失败（文件被占用等）不阻止本次写入
                    pass
                with path.open("a", encoding="utf-8", errors="replace") as f:
                    f.write(line)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def reset() -> None:
    """清空当前日志文件（测试与排查时使用）。"""
    try:
        with _lock:
            path = log_file_path()
            if path.exists():
                path.write_text("", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
