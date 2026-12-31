# -*- coding: utf-8 -*-
"""长视频抽样：窗口规划、分级加密采样、耗时估算与计划持久化。

本模块是**纯函数**模块，不依赖 `quality.py`（避免循环导入），只做规划与读写
JSON，不碰 ffmpeg。真正的命令构建与评分在 `quality.py`。

要点：

* 长视频不跑全片：按时间均匀取若干窗口，窗口内做完整预检与评分。
* 预检的时间轴核对也只在窗口内做（`-read_intervals` 只读局部，成本极低）。
* 分级检测：粗抽之后，均分明显偏低的窗口前后各加密一个窗口。
* 计划与每个窗口的结论落盘，重新执行时可以跳过已完成的窗口（续跑）。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

# ---------------------------------------------------------------- 触发阈值
LONG_DURATION_S = 1200.0              # 20 分钟以上默认抽样
LONG_SIZE_BYTES = 2 * 1024 ** 3       # 或 2 GB 以上默认抽样

# ---------------------------------------------------------------- 默认窗口
DEFAULT_WINDOW_COUNT = 5
DEFAULT_WINDOW_DUR = 60.0
MIN_WINDOW_DUR = 5.0

# ---------------------------------------------------------------- 分级检测
MAX_REFINE_WINDOWS = 2
REFINE_MARGIN = 3.0                   # 均分低于窗口中位数这么多分才加密

# ---------------------------------------------------------------- 耗时估算
# 本机实测（1440×1080 / 60fps / 7.27 小时素材，60 秒窗口）：
#   VMAF(n_subsample=5) 40.8s、SSIM 全量 5.6s  →  约 7.3e-9 / 1.0e-9 秒每像素每帧
VMAF_COST_PER_PX_FRAME = 7.3e-9
SSIM_COST_PER_PX_FRAME = 1.0e-9

# ---------------------------------------------------------------- 文件名
def window_vmaf_name(index: int) -> str:
    return f"win_{index}.json"


def window_ssim_name(index: int) -> str:
    return f"win_{index}_ssim.log"


def window_meta_name(index: int) -> str:
    return f"win_{index}.meta.json"


PLAN_NAME = "plan.json"


@dataclass
class WindowSpec:
    """一个采样窗口：起点（秒）与时长（秒）。"""

    index: int = 0
    start_s: float = 0.0
    dur_s: float = 0.0
    refine: bool = False              # 分级检测追加的加密采样窗口

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "WindowSpec":
        raw_refine = data.get("refine")
        if raw_refine is None:
            raw_refine = data.get("is_refine", False)
        return cls(index=int(data.get("index", 0)),
                   start_s=float(data.get("start_s", 0.0)),
                   dur_s=float(data.get("dur_s", 0.0)),
                   refine=bool(raw_refine))


# ---------------------------------------------------------------- 是否抽样
def should_sample(duration: float, size_bytes: int,
                  mode: str = "auto") -> tuple[bool, str]:
    """返回 (是否抽样, 原因)。mode ∈ auto / sampled / full。"""
    if mode == "sampled":
        return True, "手动指定抽样"
    if mode == "full":
        return False, "手动指定全量"
    if duration >= LONG_DURATION_S:
        return True, (f"时长 {duration / 60:.1f} 分钟 ≥ "
                      f"{LONG_DURATION_S / 60:.0f} 分钟")
    if size_bytes >= LONG_SIZE_BYTES:
        return True, f"文件 {size_bytes / 1024 ** 3:.2f} GB ≥ 2 GB"
    return False, "短片，直接全量"


# ---------------------------------------------------------------- 窗口规划
def plan_windows(duration: float, count: int = DEFAULT_WINDOW_COUNT,
                 win_dur: float = DEFAULT_WINDOW_DUR) -> list[WindowSpec]:
    """在时长上均匀取窗口（按中心均分），避开首尾。

    片子不比窗口长多少时退化为「全片单窗口」，避免出现大量重叠窗口。
    """
    if duration <= 0:
        return []
    win_dur = max(MIN_WINDOW_DUR, min(float(win_dur), float(duration)))
    count = max(1, int(count))
    if duration <= win_dur * 1.2 or count == 1:
        return [WindowSpec(index=0, start_s=0.0, dur_s=round(duration, 3))]

    span = duration - win_dur
    windows: list[WindowSpec] = []
    for i in range(count):
        frac = (i + 0.5) / count
        windows.append(WindowSpec(index=i,
                                  start_s=round(span * frac, 3),
                                  dur_s=round(win_dur, 3)))
    return windows


def refine_windows(windows: list[WindowSpec], means: list[float | None],
                   duration: float, margin: float = REFINE_MARGIN,
                   max_extra: int = MAX_REFINE_WINDOWS) -> list[WindowSpec]:
    """分级检测：均分明显低于中位数的窗口，在其前后各加密一个窗口。

    返回的窗口 `index` 由调用方分配（这里留 0），`refine=True`。
    """
    scored = [(w, m) for w, m in zip(windows, means) if m is not None]
    if len(scored) < 3 or max_extra <= 0:
        return []
    values = sorted(m for _, m in scored)
    mid = len(values) // 2
    median = (values[mid] if len(values) % 2
              else (values[mid - 1] + values[mid]) / 2.0)

    bad = sorted(((m, w) for w, m in scored if m <= median - margin),
                 key=lambda it: it[0])
    seen = {(round(w.start_s, 1), round(w.dur_s, 1)) for w in windows}
    extra: list[WindowSpec] = []
    for _mean, w in bad:
        for delta in (-w.dur_s, w.dur_s):
            if len(extra) >= max_extra:
                return extra
            start = w.start_s + delta
            if start < 0 or start + w.dur_s > duration:
                continue
            key = (round(start, 1), round(w.dur_s, 1))
            if key in seen:
                continue
            seen.add(key)
            extra.append(WindowSpec(index=0, start_s=round(start, 3),
                                   dur_s=w.dur_s, refine=True))
    return extra


# ---------------------------------------------------------------- 耗时估算
def estimate_seconds(duration: float, width: int, height: int, fps: float,
                     *, scored_seconds: float | None = None,
                     n_subsample: int = 5, with_ssim: bool = True) -> float:
    """粗估耗时（秒）。

    `scored_seconds` 是实际要评分的总时长（抽样模式为各窗口时长之和）；
    None 表示全片。系数按 `n_subsample=5` 实测，其他取值按 5/n 保守放大。
    """
    seconds = float(duration) if scored_seconds is None else max(0.0, float(scored_seconds))
    frames = seconds * max(0.0, float(fps))
    px = max(1, int(width)) * max(1, int(height))
    vmaf = VMAF_COST_PER_PX_FRAME * max(1.0, 5.0 / max(1, int(n_subsample)))
    ssim = SSIM_COST_PER_PX_FRAME if with_ssim else 0.0
    return frames * px * (vmaf + ssim)


def fmt_duration(seconds: float) -> str:
    """把秒数写成人能读的「1 小时 5 分」/「3 分 20 秒」。"""
    s = max(0.0, float(seconds))
    if s < 90:
        return f"{s:.0f} 秒"
    if s < 3600:
        return f"{int(s // 60)} 分 {int(s % 60)} 秒"
    return f"{int(s // 3600)} 小时 {int((s % 3600) // 60)} 分"


# ---------------------------------------------------------------- 持久化
def inputs_fingerprint(paths: list[str]) -> list[dict]:
    """记录输入文件的路径/大小/修改时间，用于判断能否续跑。"""
    out: list[dict] = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append({"path": str(p), "size": st.st_size,
                        "mtime": int(st.st_mtime)})
        except OSError:
            out.append({"path": str(p), "size": -1, "mtime": -1})
    return out


def save_plan(workdir: str | Path, data: dict) -> None:
    Path(workdir).mkdir(parents=True, exist_ok=True)
    (Path(workdir) / PLAN_NAME).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_plan(workdir: str | Path) -> dict | None:
    p = Path(workdir) / PLAN_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def plan_matches(saved: dict | None, *, inputs: list[dict],
                 n_subsample: int, model: str,
                 windows: list[WindowSpec], compare: str = "") -> bool:
    """判断已保存的计划是否与本次请求一致（一致才能续跑）。"""
    if not saved:
        return False
    if saved.get("n_subsample") != int(n_subsample):
        return False
    if saved.get("model") != model:
        return False
    if compare and saved.get("compare", "strict") != compare:
        return False
    if saved.get("inputs") != inputs:
        return False
    saved_windows = [WindowSpec.from_dict(w) for w in saved.get("windows", [])]
    if len(saved_windows) != len(windows):
        return False
    for a, b in zip(saved_windows, windows):
        if (abs(a.start_s - b.start_s) > 1e-3 or abs(a.dur_s - b.dur_s) > 1e-3
                or a.refine != b.refine):
            return False
    return True


def save_window_meta(workdir: str | Path, index: int, data: dict) -> None:
    (Path(workdir) / window_meta_name(index)).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_window_meta(workdir: str | Path, index: int) -> dict | None:
    p = Path(workdir) / window_meta_name(index)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
