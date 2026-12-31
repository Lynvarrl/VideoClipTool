# -*- coding: utf-8 -*-
"""画质日志的安全解析、元数据合并与基础统计（纯标准库）。

本模块是离线诊断与报告层（quality_report）的核心底座，**不得 import
quality.py**（避免循环依赖），也不依赖 Qt / matplotlib。quality.py 只通过
兼容包装调用这里，保持旧公开 API 与输出格式。

阶段 A 覆盖范围：
* JSON 完整/截断解析（``json.JSONDecoder.raw_decode`` 逐对象救援）；
* 每窗状态机 ``complete / partial / invalid`` 与解析告警；
* 动态字段与 canonical 映射（不虚构缺失字段）；
* SSIM 日志解析与 1-based / 0-based 对齐，只并入 VMAF 实际抽样点；
* metadata 合并：refine 来源优先序、video_fps 与 libvmaf_fps 分离、
  subsample 推断与交叉核对；
* 边界帧 / 静帧标记、四象限统计、N/均值/min/P1/P5、调和均值、
  1 秒居中滑窗与 QBVE。

后续阶段（运动分桶、重复帧、邻帧归因、事件、图表、CLI）继续在本模块
扩展，但不改变这里已确定的口径。
"""

from __future__ import annotations

import json
import math
import re
import statistics
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------- 常量
STATUS_COMPLETE = "complete"
STATUS_PARTIAL = "partial"
STATUS_INVALID = "invalid"

DEFAULT_VIDEO_FPS = Fraction(60, 1)
DEFAULT_STATIC_PSNR = 55.0          # psnr_y >= 55 dB 标 static_or_black_psnr
DEFAULT_NORMAL_MOTION2 = 1.0        # integer_motion2 >= 1.0 视为正常运动
DEFAULT_QBVE_THRESHOLDS = (93.0, 85.0, 72.0)
DEFAULT_EVENT_THRESHOLD = 93.0
DEFAULT_REPEAT_MOTION2 = 0.3
DEFAULT_REPEAT_SAD_NEAR_ZERO = 0.3
DEFAULT_REPEAT_SAD_HIGH = 1.0
DEFAULT_NEIGHBOR_RADIUS_S = 1.25
DEFAULT_NEIGHBOR_MAX = 8
DEFAULT_NEIGHBOR_MIN_SIMILARITY = 2
DEFAULT_NEIGHBOR_TOLERANCES: dict[str, float] = {
    "psnr_y": 2.5,
    "integer_adm2": 0.03,
    "integer_vif_scale0": 0.08,
}
DEFAULT_ROBUST_SIGMA = 3.0
DEFAULT_MAD_SCALE = 1.4826
DEFAULT_SPIKE_MIN_SAD = 1.0
DEFAULT_SPIKE_IQR_MULT = 3.0
DEFAULT_PERIODIC_MIN_HITS = 4
DEFAULT_PERIODIC_MIN_MODE_COUNT = 3
DEFAULT_PERIODIC_MIN_RATIO = 0.40
DEFAULT_PERIODIC_TOP_K = 5
DEFAULT_EVENT_GAP_FACTOR = 2.5
DEFAULT_EVENT_SORT = "qbve"
QBVE_SORT_THRESHOLD = 93.0
DEFAULT_EVENT_TOP_N = 10
DEFAULT_RECHECK_COUNT = 3
DEFAULT_RECHECK_PAD_S = 1.5
DEFAULT_VMAF_MODEL = "version=vmaf_v0.6.1"

MOTION_COARSE_BUCKETS: tuple[tuple[str, str], ...] = (
    ("lt_1_0", "<1.0"),
    ("ge_1_0", ">=1.0"),
)
MOTION_FINE_BUCKETS: tuple[tuple[str, str], ...] = (
    ("0_0_lt_0_3", "[0.0,0.3)"),
    ("0_3_lt_1_0", "[0.3,1.0)"),
    ("1_0_lt_5_0", "[1.0,5.0)"),
    ("5_0_lt_15_0", "[5.0,15.0)"),
    ("ge_15_0", ">=15.0"),
)
BUCKET_STAT_METRICS: tuple[str, ...] = (
    "vmaf", "psnr_y", "integer_adm2", "integer_vif_scale0", "ssim_all",
)
PIXEL_SIMILARITY_METRICS: tuple[str, ...] = (
    "psnr_y", "integer_adm2", "integer_vif_scale0",
)
EVENT_METRIC_KEYS: tuple[str, ...] = (
    "psnr_y", "integer_adm2", "integer_vif_scale0", "ssim_all",
)
EVENT_SORT_MODES: tuple[str, ...] = ("qbve", "min", "duration", "time")
EVENT_SORT_RULES: dict[str, str] = {
    "qbve": "QBVE(93) 降序 → 最低 VMAF 升序 → duration_s 降序 → start_s 升序",
    "min": "最低 VMAF 升序 → duration_s 降序 → start_s 升序",
    "duration": "duration_s 降序 → 最低 VMAF 升序 → start_s 升序",
    "time": "全片 start_s 升序（window_index / frame_start 破平）",
}

NO_SSIM_WARNING = "未提供 SSIM 日志，相关分析略过"

# raw key -> canonical key（仅别名；其余 key 按原名保留）
RAW_ALIASES: dict[str, str] = {
    "VMAF_integer_feature_motion_sad_score": "motion_sad_score",
}

# canonical 字段展示顺序（只影响输出顺序，不虚构不存在的字段）
CANONICAL_ORDER: tuple[str, ...] = (
    "vmaf",
    "psnr_y", "psnr_cb", "psnr_cr",
    "integer_adm2", "integer_adm3",
    "integer_adm_scale0", "integer_adm_scale1",
    "integer_adm_scale2", "integer_adm_scale3",
    "integer_aim",
    "integer_vif_scale0", "integer_vif_scale1",
    "integer_vif_scale2", "integer_vif_scale3",
    "integer_motion", "integer_motion2", "integer_motion3",
    "motion_sad_score",
    "ssim_y", "ssim_u", "ssim_v", "ssim_all",
)

# 统计与四象限默认覆盖的核心指标（实际不存在则不产生该项）
CORE_STAT_METRICS: tuple[str, ...] = (
    "vmaf", "psnr_y", "psnr_cb", "psnr_cr",
    "integer_adm2", "integer_adm3",
    "integer_vif_scale0", "integer_vif_scale1",
    "integer_vif_scale2", "integer_vif_scale3",
    "integer_motion", "integer_motion2", "integer_motion3",
    "motion_sad_score",
    "ssim_y", "ssim_u", "ssim_v", "ssim_all",
)

QUADRANT_LABELS: dict[str, str] = {
    "all_all": "全量 × 全部帧",
    "all_normal_motion": "全量 × 正常运动帧（integer_motion2 >= 1.0）",
    "valid_all": "有效画面（剔除静帧）× 全部帧",
    "valid_normal_motion": "有效画面（剔除静帧）× 正常运动帧",
}


# ---------------------------------------------------------------- 数据模型
@dataclass
class FrameRecord:
    """一个 VMAF 评分点（frameNum 是窗口内局部序号）。"""

    frame_num: int
    raw_metrics: dict[str, float] = field(default_factory=dict)
    canonical: dict[str, float] = field(default_factory=dict)
    boundary: str = ""               # ""/start/end/parse_tail，单帧可为 start+end
    static_or_black: bool = False    # psnr_y >= static_psnr 的代理标记
    normal_motion: bool = False      # integer_motion2 >= normal_motion2
    flags: list[str] = field(default_factory=list)

    @property
    def boundary_flags(self) -> list[str]:
        return [x for x in self.boundary.split("+") if x]

    @property
    def is_boundary(self) -> bool:
        return bool(self.boundary)

    @property
    def has_vmaf(self) -> bool:
        return "vmaf" in self.canonical


@dataclass
class SsimRow:
    n: int
    all: float
    y: float | None = None
    u: float | None = None
    v: float | None = None
    db: float | None = None
    line_no: int = 0


@dataclass
class SsimLog:
    """解析后的 SSIM 日志（全量逐帧，尚未与 VMAF 抽样点对齐）。"""

    rows: list[SsimRow] = field(default_factory=list)
    total_lines: int = 0
    parsed_lines: int = 0
    bad_lines: int = 0
    duplicate_rows: int = 0
    duplicate_ns: list[int] = field(default_factory=list)
    n_min: int | None = None
    n_base: int = 1                  # 1: frameNum=n-1；0: frameNum=n

    @property
    def frames(self) -> int:
        return len(self.rows)


@dataclass
class SsimJoin:
    """SSIM 与当前 VMAF 抽样集合的对齐结果。"""

    n_base: int = 1
    total_ssim_rows: int = 0
    total_lines: int = 0
    bad_lines: int = 0
    duplicate_rows: int = 0
    matched: int = 0
    only_ssim: int = 0
    only_vmaf: int = 0
    values: dict[int, dict[str, float]] = field(default_factory=dict)


@dataclass
class SubsampleResult:
    value: int = 1
    source: str = ""
    regular: bool | None = None
    mode_diff: int | None = None
    plan: int | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class WindowLog:
    """一个 win_N.json 的解析结果与合并后的元数据。"""

    index: int = 0
    path: str = ""
    status: str = STATUS_INVALID
    frames: list[FrameRecord] = field(default_factory=list)

    # 解析层
    syntax_ok: bool = False
    rescued: bool = False
    json_error: dict[str, Any] | None = None
    pooled_metrics: dict[str, Any] | None = None
    missing_pooled: bool = True
    version: str = ""
    libvmaf_fps: float | None = None   # JSON 顶层 fps：libvmaf 处理速率，不是片源帧率
    invalid_frame_count: int = 0
    duplicate_frame_nums: list[int] = field(default_factory=list)
    nonfinite_count: int = 0
    nonfinite_fields: dict[str, int] = field(default_factory=dict)
    raw_field_counts: dict[str, int] = field(default_factory=dict)
    canonical_field_counts: dict[str, int] = field(default_factory=dict)
    available_fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # SSIM
    ssim_log: SsimLog | None = None
    ssim_join: SsimJoin | None = None

    # 元数据
    start_s: float = 0.0
    dur_s: float = 0.0
    elapsed_s: float | None = None
    refine: bool = False
    refine_source: str = ""
    video_fps: Fraction = field(default_factory=lambda: DEFAULT_VIDEO_FPS)
    video_fps_source: str = "default"
    subsample: int = 1
    subsample_source: str = ""
    subsample_regular: bool | None = None

    @property
    def duplicate_count(self) -> int:
        return len(self.duplicate_frame_nums)

    @property
    def anomalous(self) -> bool:
        """重复 frameNum 的窗口默认视为异常，不进入全局统计。"""
        return self.duplicate_count > 0

    @property
    def global_eligible(self) -> bool:
        return (self.status == STATUS_COMPLETE and not self.refine
                and not self.anomalous)

    @property
    def parse_tail(self) -> bool:
        return bool(self.frames) and "parse_tail" in self.frames[-1].boundary_flags

    @property
    def first_frame_num(self) -> int | None:
        return self.frames[0].frame_num if self.frames else None

    @property
    def last_frame_num(self) -> int | None:
        return self.frames[-1].frame_num if self.frames else None

    @property
    def points_per_second_1s(self) -> int:
        return rolling_points_per_second(self.video_fps, self.subsample)


# ---------------------------------------------------------------- 解析工具
def _coerce_frame_num(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _canonicalize(raw: dict[str, float]) -> dict[str, float]:
    canonical: dict[str, float] = {}
    for key, value in raw.items():
        if key in RAW_ALIASES:
            continue
        canonical[key] = value
    for key, value in raw.items():
        target = RAW_ALIASES.get(key)
        if target and target not in canonical:
            canonical[target] = value
    return canonical


def _ordered_fields(counts: dict[str, int]) -> list[str]:
    known = [k for k in CANONICAL_ORDER if counts.get(k, 0) > 0]
    extra = sorted(k for k, n in counts.items()
                   if n > 0 and k not in CANONICAL_ORDER)
    return known + extra


def _count_fields(frames: Sequence[FrameRecord]
                  ) -> tuple[dict[str, int], dict[str, int]]:
    raw_counts: dict[str, int] = {}
    canon_counts: dict[str, int] = {}
    for fr in frames:
        for key in fr.raw_metrics:
            raw_counts[key] = raw_counts.get(key, 0) + 1
        for key in fr.canonical:
            canon_counts[key] = canon_counts.get(key, 0) + 1
    return raw_counts, canon_counts


def _build_frames(items: Sequence[Any]) -> dict[str, Any]:
    """把原始 frames 数组条目校验成 FrameRecord 列表。"""
    frames: list[FrameRecord] = []
    seen: set[int] = set()
    duplicate_nums: list[int] = []
    invalid_entries = 0
    nonfinite_count = 0
    nonfinite_fields: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            invalid_entries += 1
            continue
        num = _coerce_frame_num(item.get("frameNum"))
        metrics = item.get("metrics")
        if num is None or not isinstance(metrics, dict):
            invalid_entries += 1
            continue
        if num in seen:
            duplicate_nums.append(num)
            continue
        raw: dict[str, float] = {}
        for key, value in metrics.items():
            key_s = str(key)
            f = _finite_number(value)
            if f is None:
                nonfinite_count += 1
                nonfinite_fields[key_s] = nonfinite_fields.get(key_s, 0) + 1
                continue
            raw[key_s] = f
        seen.add(num)
        frames.append(FrameRecord(frame_num=num, raw_metrics=raw,
                                  canonical=_canonicalize(raw)))
    return {
        "frames": frames,
        "duplicate_nums": duplicate_nums,
        "invalid_entries": invalid_entries,
        "nonfinite_count": nonfinite_count,
        "nonfinite_fields": nonfinite_fields,
    }


_FRAMES_ARRAY_RE = re.compile(r'"frames"\s*:\s*\[')
_POOLED_OBJ_RE = re.compile(r'"pooled_metrics"\s*:\s*\{')
_VERSION_RE = re.compile(r'"version"\s*:\s*"((?:[^"\\]|\\.)*)"')
_FPS_RE = re.compile(r'"fps"\s*:\s*([-+0-9.eE]+)')


def _rescue_frame_objects(text: str) -> tuple[list[Any], bool]:
    """在 "frames" 数组范围内用 raw_decode 逐对象救援。"""
    match = _FRAMES_ARRAY_RE.search(text)
    if not match:
        return [], False
    decoder = json.JSONDecoder()
    idx = match.end()
    n = len(text)
    items: list[Any] = []
    had_decode_failure = False
    while idx < n:
        while idx < n and text[idx] in " \t\r\n,":
            idx += 1
        if idx >= n:
            break
        ch = text[idx]
        if ch == "]":
            break
        if ch != "{":
            nxt = text.find("{", idx + 1)
            if nxt < 0:
                break
            idx = nxt
            continue
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            had_decode_failure = True
            nxt = text.find("{", idx + 1)
            if nxt < 0:
                break
            idx = nxt
            continue
        items.append(obj)
        idx = end
    return items, had_decode_failure


def _rescue_pooled(text: str) -> dict[str, Any] | None:
    match = _POOLED_OBJ_RE.search(text)
    if not match:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, _end = decoder.raw_decode(text, match.end() - 1)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) and obj else None


def _rescue_top_meta(text: str) -> tuple[str, float | None]:
    match = _FRAMES_ARRAY_RE.search(text)
    prefix = text[:match.start()] if match else text
    version = ""
    v_m = _VERSION_RE.search(prefix)
    if v_m:
        try:
            version = str(json.loads('"' + v_m.group(1) + '"'))
        except (ValueError, json.JSONDecodeError):
            version = v_m.group(1)
    fps_val = None
    f_m = _FPS_RE.search(prefix)
    if f_m:
        try:
            parsed = float(f_m.group(1))
            if math.isfinite(parsed):
                fps_val = parsed
        except ValueError:
            pass
    return version, fps_val


def apply_frame_flags(log: WindowLog, *,
                      static_psnr: float = DEFAULT_STATIC_PSNR,
                      normal_motion2: float = DEFAULT_NORMAL_MOTION2) -> None:
    """按窗口状态与阈值给每帧标边界、静帧与正常运动。

    首帧标 start；complete 末帧标 end；partial 救援末帧只标 parse_tail
    （不能冒充真正末帧）；单帧同时标 start+end 或 start+parse_tail。
    """
    for fr in log.frames:
        fr.boundary = ""
        fr.static_or_black = False
        fr.normal_motion = False
        fr.flags = []
    frames = log.frames
    if not frames:
        return
    if len(frames) == 1:
        if log.status == STATUS_PARTIAL:
            frames[0].boundary = "start+parse_tail"
        elif log.status == STATUS_COMPLETE:
            frames[0].boundary = "start+end"
        else:
            frames[0].boundary = "start"
    else:
        frames[0].boundary = "start"
        if log.status == STATUS_COMPLETE:
            frames[-1].boundary = "end"
        elif log.status == STATUS_PARTIAL:
            frames[-1].boundary = "parse_tail"
    for fr in frames:
        for tag in fr.boundary_flags:
            if tag == "start":
                fr.flags.append("window_boundary_start")
            elif tag == "end":
                fr.flags.append("window_boundary_end")
            elif tag == "parse_tail":
                fr.flags.append("parse_tail")
        psnr = fr.canonical.get("psnr_y")
        if psnr is not None and psnr >= float(static_psnr):
            fr.static_or_black = True
            fr.flags.append("static_or_black_psnr")
        motion = fr.canonical.get("integer_motion2")
        if motion is not None and motion >= float(normal_motion2):
            fr.normal_motion = True


def parse_vmaf_text(text: str, *, source_name: str = "",
                    static_psnr: float = DEFAULT_STATIC_PSNR,
                    normal_motion2: float = DEFAULT_NORMAL_MOTION2) -> WindowLog:
    """解析 libvmaf JSON 文本，得到带状态的 WindowLog。"""
    name = source_name or "<memory>"
    log = WindowLog(path=source_name)
    if not text.strip():
        log.status = STATUS_INVALID
        log.missing_pooled = True
        log.warnings.append(f"{name}: 文件为空，无有效 frame，状态 invalid")
        return log

    parsed: Any = None
    syntax_ok = False
    json_error: dict[str, Any] | None = None
    try:
        parsed = json.loads(text)
        syntax_ok = True
    except json.JSONDecodeError as exc:
        json_error = {"line": exc.lineno, "column": exc.colno,
                      "pos": exc.pos, "message": exc.msg}
    except (ValueError, TypeError) as exc:  # 极端防御
        json_error = {"line": 0, "column": 0, "pos": 0, "message": str(exc)}

    log.syntax_ok = syntax_ok
    log.rescued = not syntax_ok
    log.json_error = json_error

    items: list[Any] = []
    pooled: dict[str, Any] | None = None
    if syntax_ok:
        if not isinstance(parsed, dict):
            log.status = STATUS_INVALID
            log.warnings.append(
                f"{name}: JSON 顶层不是对象（{type(parsed).__name__}），状态 invalid")
            return log
        raw_frames = parsed.get("frames")
        if not isinstance(raw_frames, list):
            log.status = STATUS_INVALID
            log.warnings.append(f"{name}: 缺少 frames 数组或类型错误，状态 invalid")
            return log
        items = raw_frames
        raw_pooled = parsed.get("pooled_metrics")
        pooled = raw_pooled if isinstance(raw_pooled, dict) else None
        log.version = str(parsed.get("version", "") or "")
        log.libvmaf_fps = _finite_number(parsed.get("fps"))
    else:
        items, _failed = _rescue_frame_objects(text)
        pooled = _rescue_pooled(text)
        log.version, log.libvmaf_fps = _rescue_top_meta(text)

    built = _build_frames(items)
    frames: list[FrameRecord] = built["frames"]
    log.frames = frames
    log.pooled_metrics = pooled
    log.missing_pooled = pooled is None
    log.invalid_frame_count = int(built["invalid_entries"])
    log.duplicate_frame_nums = list(built["duplicate_nums"])
    log.nonfinite_count = int(built["nonfinite_count"])
    log.nonfinite_fields = dict(built["nonfinite_fields"])
    log.raw_field_counts, log.canonical_field_counts = _count_fields(frames)
    log.available_fields = _ordered_fields(log.canonical_field_counts)

    if log.nonfinite_count:
        log.warnings.append(
            f"{name}: {log.nonfinite_count} 个字段值为 NaN/Inf 或非数值，已按缺失处理"
            + (f"（涉及 {', '.join(sorted(log.nonfinite_fields))}）"
               if log.nonfinite_fields else ""))
    if log.invalid_frame_count:
        log.warnings.append(
            f"{name}: 跳过 {log.invalid_frame_count} 个无效 frame 条目"
            "（frameNum 无效或 metrics 非对象）")
    if log.duplicate_count:
        sample = ",".join(str(x) for x in log.duplicate_frame_nums[:8])
        log.warnings.append(
            f"{name}: 发现 {log.duplicate_count} 个重复 frameNum（保留首笔："
            f"{sample}），窗口标记异常，默认不进入全局统计")

    has_vmaf = any(fr.has_vmaf for fr in frames)
    if not frames:
        log.status = STATUS_INVALID
        if not syntax_ok and json_error is not None:
            log.warnings.append(
                f"{name}: JSON 语法错误/截断（第{json_error['line']}行第"
                f"{json_error['column']}列：{json_error['message']}），"
                "raw_decode 未能救援任何有效 frame，状态 invalid")
        else:
            log.warnings.append(f"{name}: frames 为空，无有效 frame，状态 invalid")
        return log
    if not has_vmaf:
        log.status = STATUS_INVALID
        log.warnings.append(f"{name}: 没有任何含 vmaf 的有效评分点，状态 invalid")
        return log

    if not syntax_ok and json_error is not None:
        log.status = STATUS_PARTIAL
        first, last = frames[0].frame_num, frames[-1].frame_num
        log.warnings.append(
            f"{name}: JSON 语法错误/截断（第{json_error['line']}行第"
            f"{json_error['column']}列：{json_error['message']}），"
            f"raw_decode 救援成功 {len(frames)} 帧（首 frameNum={first}，"
            f"末 frameNum={last}），缺 pooled_metrics={log.missing_pooled}；"
            "救援末帧不代表窗口真正末帧，状态 partial（不进入全局统计）")
    elif log.invalid_frame_count:
        log.status = STATUS_PARTIAL
        log.warnings.append(
            f"{name}: 语法完整但含无效 frame 条目，状态 partial（不进入全局统计）")
    elif log.missing_pooled:
        log.status = STATUS_PARTIAL
        log.warnings.append(
            f"{name}: 缺少或损坏 pooled_metrics，状态 partial"
            "（仅保留局部诊断，不进入全局统计）")
    else:
        log.status = STATUS_COMPLETE

    apply_frame_flags(log, static_psnr=static_psnr,
                      normal_motion2=normal_motion2)
    return log


def parse_vmaf_file(path: str | Path, *, source_name: str | None = None,
                    static_psnr: float = DEFAULT_STATIC_PSNR,
                    normal_motion2: float = DEFAULT_NORMAL_MOTION2) -> WindowLog:
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    log = parse_vmaf_text(text, source_name=source_name or p.name,
                          static_psnr=static_psnr,
                          normal_motion2=normal_motion2)
    log.path = str(p)
    return log


def load_vmaf_frames_safe(path: str | Path) -> list[tuple[int, float]]:
    """安全读取 (frameNum, vmaf)；invalid 抛 ValueError（兼容旧 json 解析失败）。"""
    log = parse_vmaf_file(path)
    if log.status == STATUS_INVALID:
        raise ValueError("；".join(log.warnings) or "VMAF JSON 无法解析")
    return [(fr.frame_num, fr.canonical["vmaf"])
            for fr in log.frames if fr.has_vmaf]


# ---------------------------------------------------------------- SSIM
_NUM_PATTERN = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_N_RE = re.compile(r"(?:^|\s)n:(-?\d+)")
_Y_RE = re.compile(r"(?:^|\s)Y:(" + _NUM_PATTERN + r")")
_U_RE = re.compile(r"(?:^|\s)U:(" + _NUM_PATTERN + r")")
_V_RE = re.compile(r"(?:^|\s)V:(" + _NUM_PATTERN + r")")
_ALL_RE = re.compile(r"(?:^|\s)All:(" + _NUM_PATTERN + r")")
_DB_RE = re.compile(r"\((" + _NUM_PATTERN + r")\)\s*$")


def _parse_float_token(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        f = float(text)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def parse_ssim_text(text: str, *, source_name: str = "") -> SsimLog:
    log = SsimLog()
    lines = text.splitlines()
    log.total_lines = len(lines)
    seen: set[int] = set()
    for line_no, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        m_n = _N_RE.search(line)
        m_all = _ALL_RE.search(line)
        if not m_n or not m_all:
            log.bad_lines += 1
            continue
        try:
            n_val = int(m_n.group(1))
        except ValueError:
            log.bad_lines += 1
            continue
        all_val = _parse_float_token(m_all.group(1))
        if all_val is None:
            log.bad_lines += 1
            continue
        y_val = _parse_float_token(_Y_RE.search(line).group(1)) if _Y_RE.search(line) else None
        u_val = _parse_float_token(_U_RE.search(line).group(1)) if _U_RE.search(line) else None
        v_val = _parse_float_token(_V_RE.search(line).group(1)) if _V_RE.search(line) else None
        m_db = _DB_RE.search(line)
        db_val = _parse_float_token(m_db.group(1)) if m_db else None
        if n_val in seen:
            log.duplicate_rows += 1
            log.duplicate_ns.append(n_val)
            continue
        seen.add(n_val)
        log.rows.append(SsimRow(n=n_val, all=all_val, y=y_val, u=u_val,
                                v=v_val, db=db_val, line_no=line_no))
    log.parsed_lines = len(log.rows)
    if log.rows:
        log.n_min = min(row.n for row in log.rows)
        log.n_base = 0 if log.n_min == 0 else 1
    return log


def parse_ssim_file(path: str | Path) -> SsimLog:
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    return parse_ssim_text(text, source_name=p.name)


def join_ssim(frames: Sequence[FrameRecord], ssim_log: SsimLog) -> SsimJoin:
    """把 SSIM 行按 n 起始值（1-based→n-1；0-based→n）对到 VMAF 抽样点。"""
    join = SsimJoin(
        n_base=ssim_log.n_base,
        total_ssim_rows=len(ssim_log.rows),
        total_lines=ssim_log.total_lines,
        bad_lines=ssim_log.bad_lines,
        duplicate_rows=ssim_log.duplicate_rows,
    )
    row_map: dict[int, dict[str, float]] = {}
    for row in ssim_log.rows:
        frame_num = row.n - 1 if ssim_log.n_base == 1 else row.n
        values: dict[str, float] = {"ssim_all": row.all}
        if row.y is not None:
            values["ssim_y"] = row.y
        if row.u is not None:
            values["ssim_u"] = row.u
        if row.v is not None:
            values["ssim_v"] = row.v
        row_map[frame_num] = values
    vmaf_nums = {fr.frame_num for fr in frames}
    matched_values: dict[int, dict[str, float]] = {}
    for fr in frames:
        values = row_map.get(fr.frame_num)
        if values is not None:
            matched_values[fr.frame_num] = dict(values)
    join.values = matched_values
    join.matched = len(matched_values)
    join.only_ssim = sum(1 for num in row_map if num not in vmaf_nums)
    join.only_vmaf = len(vmaf_nums) - join.matched
    return join


def attach_ssim(log: WindowLog, ssim_log: SsimLog) -> SsimJoin:
    """对齐并把匹配到的 SSIM 值并入 FrameRecord.canonical。"""
    join = join_ssim(log.frames, ssim_log)
    log.ssim_log = ssim_log
    log.ssim_join = join
    for fr in log.frames:
        values = join.values.get(fr.frame_num)
        if values:
            fr.canonical.update(values)
    log.canonical_field_counts = _count_fields(log.frames)[1]
    log.available_fields = _ordered_fields(log.canonical_field_counts)
    if ssim_log.duplicate_rows:
        log.warnings.append(
            f"{log.path or ('win_' + str(log.index))}: SSIM 日志有 "
            f"{ssim_log.duplicate_rows} 行重复 n（保留首行）")
    if ssim_log.bad_lines:
        log.warnings.append(
            f"{log.path or ('win_' + str(log.index))}: SSIM 日志有 "
            f"{ssim_log.bad_lines} 行无法解析，已跳过")
    return join


def missing_ssim_warnings(logs: Sequence[WindowLog]) -> list[str]:
    """按 SSIM 覆盖范围输出输入可用性告警。

    全部窗口无 SSIM 时只输出一次 NO_SSIM_WARNING；部分窗口有有效匹配时
    明确列出覆盖窗口/样本数与缺失窗口，避免下游把子集池化误读为全量。
    """
    if not logs:
        return []
    covered: list[tuple[WindowLog, int]] = []
    missing: list[WindowLog] = []
    for log in logs:
        join = log.ssim_join
        matched = int(getattr(join, "matched", 0) or 0) if join is not None else 0
        if join is not None and matched > 0:
            covered.append((log, matched))
        else:
            missing.append(log)
    if not covered:
        return [NO_SSIM_WARNING]
    if not missing:
        return []

    def label(log: WindowLog) -> str:
        if log.path:
            return Path(str(log.path)).stem
        return f"win_{log.index}"

    covered_text = ", ".join(
        f"{label(log)}({matched}/{len(log.frames)})"
        for log, matched in covered)
    missing_text = ", ".join(label(log) for log in missing)
    total_matched = sum(m for _, m in covered)
    total_base = sum(len(log.frames) for log in logs)
    return [
        f"SSIM 仅覆盖部分窗口：覆盖 {covered_text}；缺失/未匹配 {missing_text}；"
        f"SSIM 相关统计仅按覆盖到的 {total_matched}/{total_base} 个评分点"
        "子集池化，不代表全部窗口"
    ]


# ---------------------------------------------------------------- metadata
def parse_rational(value: Any) -> Fraction | None:
    """把 "60/1" / "30000/1001" / 60 转成正 Fraction；无效返回 None。"""
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value if value > 0 else None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value, 1) if value > 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            return None
        return Fraction(str(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        frac = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    return frac if frac > 0 else None


def fractional_fps(value: Fraction) -> float:
    return float(value)


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "y"):
            return True
        if text in ("false", "0", "no", "n", ""):
            return False
    return None


def _entry_refine(entry: dict | None) -> tuple[bool | None, str]:
    if not isinstance(entry, dict):
        return None, ""
    for key in ("refine", "is_refine"):
        if key in entry and entry[key] is not None:
            val = _as_bool(entry[key])
            if val is not None:
                return val, key
    return None, ""


def resolve_refine(index: int, *, meta: dict | None = None,
                   report_entry: dict | None = None,
                   plan_entry: dict | None = None,
                   cli_refine_indices: Iterable[int] | None = None
                   ) -> tuple[bool, str]:
    """refine 来源优先序：meta > 旧 report > plan > CLI 后备清单。"""
    for source_name, entry in (("meta", meta), ("report", report_entry),
                               ("plan", plan_entry)):
        val, key = _entry_refine(entry)
        if val is not None:
            return val, f"{source_name}.{key}"
    if cli_refine_indices is not None:
        return index in set(int(x) for x in cli_refine_indices), "cli_refine_indices"
    return False, "default_false"


def resolve_video_fps(*, cli_video_fps: Any = None, report_video_fps: Any = None,
                      default: Fraction = DEFAULT_VIDEO_FPS
                      ) -> tuple[Fraction, str]:
    """片源 fps：CLI > 旧 report 参考流帧率 > 默认 60/1。"""
    cli = parse_rational(cli_video_fps)
    if cli is not None:
        return cli, "cli_video_fps"
    rep = parse_rational(report_video_fps)
    if rep is not None:
        return rep, "report.ref_stream_rate"
    return default, "default"


def _positive_diffs(frame_nums: Sequence[int]) -> list[int]:
    diffs: list[int] = []
    for a, b in zip(frame_nums, frame_nums[1:]):
        diff = b - a
        if diff > 0:
            diffs.append(diff)
    return diffs


def _infer_subsample_from_diff_lists(lists: Sequence[Sequence[int]], *,
                                     plan_subsample: int | None,
                                     cli_subsample: int | None,
                                     label: str = "") -> SubsampleResult:
    plan_val = int(plan_subsample) if plan_subsample and int(plan_subsample) > 0 else None
    prefix = f"{label}: " if label else ""
    if cli_subsample is not None and int(cli_subsample) > 0:
        return SubsampleResult(value=int(cli_subsample), source="cli_subsample",
                               plan=plan_val)
    diffs: list[int] = []
    for nums in lists:
        diffs.extend(_positive_diffs(nums))
    if not diffs:
        fallback = plan_val if plan_val else 1
        source = "plan_fallback" if plan_val else "default_fallback"
        return SubsampleResult(
            value=fallback, source=source, regular=None, plan=plan_val,
            warnings=[f"{prefix}没有可用的正 frameNum 间隔，subsample 回退 "
                      f"{source}（{fallback}）"])
    counts = Counter(diffs)
    mode_diff, mode_count = counts.most_common(1)[0]
    if len(counts) == 1:
        warnings: list[str] = []
        source = "observed_interval"
        if plan_val is not None and plan_val != mode_diff:
            warnings.append(
                f"{prefix}观测到的 frameNum 间隔恒为 {mode_diff}，与 plan 的 "
                f"n_subsample={plan_val} 不一致，采用观测值")
        return SubsampleResult(value=mode_diff, source=source, regular=True,
                               mode_diff=mode_diff, plan=plan_val,
                               warnings=warnings)
    fallback = plan_val if plan_val else 1
    source = "plan_fallback" if plan_val else "default_fallback"
    detail = ", ".join(f"{k}×{v}" for k, v in sorted(counts.items()))
    warn = (f"{prefix}frameNum 间隔不规则（{detail}；众数 {mode_diff} 出现 "
            f"{mode_count}/{len(diffs)} 次），不可当作正常均匀采样，"
            f"subsample 回退 {source}（{fallback}）")
    return SubsampleResult(value=fallback, source=source, regular=False,
                           mode_diff=mode_diff, plan=plan_val, warnings=[warn])


def infer_subsample(frames_or_log: WindowLog | Sequence[FrameRecord]
                    | Sequence[int], *, plan_subsample: int | None = None,
                    cli_subsample: int | None = None) -> SubsampleResult:
    """推断单个窗口的 subsample：CLI 优先，否则众数间隔并与 plan 核对。"""
    if isinstance(frames_or_log, WindowLog):
        nums = [fr.frame_num for fr in frames_or_log.frames]
    else:
        nums = []
        for item in frames_or_log:
            nums.append(item.frame_num if isinstance(item, FrameRecord) else int(item))
    return _infer_subsample_from_diff_lists([nums], plan_subsample=plan_subsample,
                                            cli_subsample=cli_subsample)


def infer_batch_subsample(logs: Sequence[WindowLog], *,
                          plan_subsample: int | None = None,
                          cli_subsample: int | None = None) -> SubsampleResult:
    lists = [[fr.frame_num for fr in log.frames] for log in logs]
    return _infer_subsample_from_diff_lists(lists, plan_subsample=plan_subsample,
                                            cli_subsample=cli_subsample)


def _pick_first_float(*values: Any) -> float | None:
    for value in values:
        if value is None:
            continue
        try:
            f = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            return f
    return None


def merge_window_metadata(
    log: WindowLog, *,
    index: int | None = None,
    meta: dict | None = None,
    report_entry: dict | None = None,
    plan_entry: dict | None = None,
    cli_refine_indices: Iterable[int] | None = None,
    cli_video_fps: Any = None,
    report_video_fps: Any = None,
    plan_subsample: int | None = None,
    cli_subsample: int | None = None,
    static_psnr: float = DEFAULT_STATIC_PSNR,
    normal_motion2: float = DEFAULT_NORMAL_MOTION2,
) -> WindowLog:
    """合并单窗 metadata。meta > 旧 report > plan > CLI 后备。"""
    if index is not None:
        log.index = int(index)
    start = _pick_first_float(
        meta.get("start_s") if isinstance(meta, dict) else None,
        report_entry.get("start_s") if isinstance(report_entry, dict) else None,
        plan_entry.get("start_s") if isinstance(plan_entry, dict) else None,
        log.start_s)
    dur = _pick_first_float(
        meta.get("dur_s") if isinstance(meta, dict) else None,
        report_entry.get("dur_s") if isinstance(report_entry, dict) else None,
        plan_entry.get("dur_s") if isinstance(plan_entry, dict) else None,
        log.dur_s)
    if start is not None:
        log.start_s = start
    if dur is not None:
        log.dur_s = dur
    elapsed = _pick_first_float(
        meta.get("elapsed_s") if isinstance(meta, dict) else None,
        report_entry.get("elapsed_s") if isinstance(report_entry, dict) else None,
        log.elapsed_s)
    log.elapsed_s = elapsed

    refine, source = resolve_refine(log.index, meta=meta,
                                    report_entry=report_entry,
                                    plan_entry=plan_entry,
                                    cli_refine_indices=cli_refine_indices)
    log.refine = refine
    log.refine_source = source

    fps, fps_source = resolve_video_fps(cli_video_fps=cli_video_fps,
                                        report_video_fps=report_video_fps)
    log.video_fps = fps
    log.video_fps_source = fps_source

    # libvmaf_fps 保留 JSON 顶层处理速率，绝不被 video_fps 覆盖或推算改写
    if log.libvmaf_fps is None:
        meta_vmaf = meta.get("vmaf") if isinstance(meta, dict) else None
        # 旧 meta 的 vmaf 摘要里没有处理 fps；不虚构
        _ = meta_vmaf

    sub = infer_subsample(log, plan_subsample=plan_subsample,
                          cli_subsample=cli_subsample)
    log.subsample = sub.value
    log.subsample_source = sub.source
    log.subsample_regular = sub.regular
    log.warnings.extend(w for w in sub.warnings if w not in log.warnings)

    apply_frame_flags(log, static_psnr=static_psnr,
                      normal_motion2=normal_motion2)
    return log


# ---------------------------------------------------------------- 基础统计
def nearest_rank_percentile(values: Sequence[float], q: float) -> float | None:
    """nearest-rank 分位数；空集合返回 None。q=0.05 与旧 P5 口径一致。"""
    if not values:
        return None
    s = sorted(float(v) for v in values)
    k = max(1, math.ceil(float(q) * len(s)))
    return s[min(k, len(s)) - 1]


def summary_stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "min": None, "max": None,
                "p1": None, "p5": None}
    vals = [float(v) for v in values]
    return {
        "n": len(vals),
        "mean": sum(vals) / len(vals),
        "min": min(vals),
        "max": max(vals),
        "p1": nearest_rank_percentile(vals, 0.01),
        "p5": nearest_rank_percentile(vals, 0.05),
    }


def harmonic_mean_rules(values: Sequence[float]
                        ) -> tuple[float | None, int, int]:
    """调和均值：只对正值计算；返回 (值, 正值数, 非正数)。"""
    if not values:
        return None, 0, 0
    positives = [float(v) for v in values if float(v) > 0]
    nonpositive = len(values) - len(positives)
    if not positives:
        return None, 0, nonpositive
    return len(positives) / sum(1.0 / v for v in positives), len(positives), nonpositive


def samples_stats(values: Sequence[float]) -> dict[str, Any]:
    """一个指标样本的基本统计，空集合各值为 null。"""
    stats = summary_stats(values)
    return stats


def metric_values(frames: Sequence[FrameRecord], metric: str) -> list[float]:
    return [fr.canonical[metric] for fr in frames if metric in fr.canonical]


def metric_summary(frames: Sequence[FrameRecord], metric: str) -> dict[str, Any]:
    values = metric_values(frames, metric)
    stats = summary_stats(values)
    if metric == "vmaf":
        hmean, n_pos, n_nonpos = harmonic_mean_rules(values)
        stats.update({
            "harmonic_mean": hmean,
            "harmonic_n": n_pos,
            "harmonic_nonpositive": n_nonpos,
            "harmonic_rule": "非正值不参与调和均值计算并单独计数",
        })
    return stats


def available_metrics(frames: Sequence[FrameRecord],
                      metrics: Sequence[str] | None = None) -> list[str]:
    if metrics is not None:
        return [m for m in metrics if any(m in fr.canonical for fr in frames)]
    counts: dict[str, int] = {}
    for fr in frames:
        for key in fr.canonical:
            counts[key] = counts.get(key, 0) + 1
    return _ordered_fields(counts)


def summarize_frames(frames: Sequence[FrameRecord],
                     metrics: Sequence[str] | None = None,
                     *, include_empty: bool = False) -> dict[str, dict[str, Any]]:
    """按实际存在的字段输出统计；某字段完全不存在时不产生该项。"""
    if metrics is None:
        keys: list[str] = available_metrics(frames)
    else:
        keys = list(metrics)
    out: dict[str, dict[str, Any]] = {}
    for key in keys:
        if not include_empty and not any(key in fr.canonical for fr in frames):
            continue
        out[key] = metric_summary(frames, key)
    return out


def quadrant_frames(frames: Sequence[FrameRecord]) -> dict[str, list[FrameRecord]]:
    valid = [fr for fr in frames if not fr.static_or_black]
    return {
        "all_all": list(frames),
        "all_normal_motion": [fr for fr in frames if fr.normal_motion],
        "valid_all": valid,
        "valid_normal_motion": [fr for fr in valid if fr.normal_motion],
    }


def quadrant_stats(frames: Sequence[FrameRecord],
                   metrics: Sequence[str] | None = None
                   ) -> dict[str, dict[str, Any]]:
    """四象限统计；空象限各指标 n=0、其余值为 null。"""
    keys = available_metrics(frames, metrics)
    buckets = quadrant_frames(frames)
    out: dict[str, dict[str, Any]] = {}
    for q_key, q_frames in buckets.items():
        out[q_key] = {
            "key": q_key,
            "label": QUADRANT_LABELS[q_key],
            "n_frames": len(q_frames),
            "n_static": sum(1 for fr in q_frames if fr.static_or_black),
            "n_boundary": sum(1 for fr in q_frames if fr.is_boundary),
            "metrics": {key: metric_summary(q_frames, key) for key in keys},
        }
    return out


def qbve(values: Sequence[float], threshold: float) -> float | None:
    """QBVE(T) = mean(max(0, T - VMAF_i)^2)，N 为当前口径全部样本。"""
    if not values:
        return None
    t = float(threshold)
    total = 0.0
    for value in values:
        d = t - float(value)
        if d > 0:
            total += d * d
    return total / len(values)


def qbve_table(values: Sequence[float],
               thresholds: Sequence[float] = DEFAULT_QBVE_THRESHOLDS
               ) -> dict[float, float | None]:
    return {float(t): qbve(values, t) for t in thresholds}


def rolling_points_per_second(video_fps: Any, subsample: int) -> int:
    fps = float(video_fps)
    sub = max(1, int(subsample))
    return max(1, int(round(fps / sub)))


def centered_rolling_apply(values: Sequence[float], window_points: int,
                           stat: str = "mean") -> list[float | None]:
    """居中滑动窗口，min_periods=1，边界自动缩短。

    窗口取 ``[i - k//2, i - k//2 + k)`` 再夹到 ``[0, n)``。
    例如 k=12、n 足够时内部点 i 覆盖 i-6..i+5 共 12 点。
    """
    k = max(1, int(window_points))
    n = len(values)
    if n == 0:
        return []
    left = k // 2
    out: list[float | None] = []
    for i in range(n):
        raw_start = i - left
        start = max(0, raw_start)
        end = min(n, raw_start + k)
        window = [float(v) for v in values[start:end]]
        if not window:
            out.append(None)
            continue
        if stat == "mean":
            out.append(sum(window) / len(window))
        elif stat == "min":
            out.append(min(window))
        elif stat == "max":
            out.append(max(window))
        elif stat == "p1":
            out.append(nearest_rank_percentile(window, 0.01))
        elif stat == "p5":
            out.append(nearest_rank_percentile(window, 0.05))
        else:
            raise ValueError(f"未知 rolling 统计量：{stat}")
    return out


def rolling_1s_stats(values: Sequence[float], video_fps: Any, subsample: int,
                     *, stats: Sequence[str] = ("mean", "min", "p1", "p5")
                     ) -> dict[str, Any]:
    """1 秒居中滑窗序列与汇总；60 fps、subsample 5 时必为 12 点。"""
    k = rolling_points_per_second(video_fps, subsample)
    series: dict[str, list[float | None]] = {}
    summary: dict[str, dict[str, Any]] = {}
    for stat in stats:
        vals = centered_rolling_apply(values, k, stat)
        series[stat] = vals
        numeric = [float(v) for v in vals if v is not None]
        summary[stat] = summary_stats(numeric)
    return {
        "points_per_second": k,
        "video_fps": float(video_fps),
        "subsample": int(subsample),
        "centered": True,
        "min_periods": 1,
        "edge_truncated": True,
        "window_rule": "[i - k//2, i - k//2 + k) 夹到 [0, n)",
        "series": series,
        "summary": summary,
    }


def boundary_and_static_counts(frames: Sequence[FrameRecord]) -> dict[str, int]:
    return {
        "n": len(frames),
        "n_boundary": sum(1 for fr in frames if fr.is_boundary),
        "n_start": sum(1 for fr in frames if "start" in fr.boundary_flags),
        "n_end": sum(1 for fr in frames if "end" in fr.boundary_flags),
        "n_parse_tail": sum(1 for fr in frames if "parse_tail" in fr.boundary_flags),
        "n_static_or_black": sum(1 for fr in frames if fr.static_or_black),
    }


def window_basic_stats(log: WindowLog,
                       metrics: Sequence[str] | None = None,
                       *, include_rolling: bool = True,
                       thresholds: Sequence[float] = DEFAULT_QBVE_THRESHOLDS
                       ) -> dict[str, Any]:
    """单窗基础统计（局部口径；不改窗口是否进全局的判断）。"""
    frames = log.frames
    out: dict[str, Any] = {
        "index": log.index,
        "status": log.status,
        "refine": log.refine,
        "global_eligible": log.global_eligible,
        "counts": boundary_and_static_counts(frames),
        "quadrants": quadrant_stats(frames, metrics),
        "fields": list(log.available_fields),
    }
    vmaf_vals = metric_values(frames, "vmaf")
    out["qbve"] = qbve_table(vmaf_vals, thresholds)
    if include_rolling and vmaf_vals:
        out["rolling_1s"] = rolling_1s_stats(vmaf_vals, log.video_fps,
                                             log.subsample)
    else:
        out["rolling_1s"] = None
    return out


def select_global_windows(logs: Sequence[WindowLog]) -> list[WindowLog]:
    return [log for log in logs if log.global_eligible]


def select_refine_windows(logs: Sequence[WindowLog]) -> list[WindowLog]:
    return [log for log in logs if log.status == STATUS_COMPLETE and log.refine]


def select_partial_windows(logs: Sequence[WindowLog]) -> list[WindowLog]:
    return [log for log in logs if log.status == STATUS_PARTIAL]


def global_frames(logs: Sequence[WindowLog]) -> list[FrameRecord]:
    frames: list[FrameRecord] = []
    for log in sorted(select_global_windows(logs), key=lambda x: x.index):
        frames.extend(log.frames)
    return frames


def global_basic_stats(logs: Sequence[WindowLog], *,
                       thresholds: Sequence[float] = DEFAULT_QBVE_THRESHOLDS
                       ) -> dict[str, Any]:
    """uniform complete 全局基础统计（不含 refine / partial / 异常窗）。"""
    eligible = sorted(select_global_windows(logs), key=lambda x: x.index)
    frames = [fr for log in eligible for fr in log.frames]
    metrics = available_metrics(frames)
    quadrants = quadrant_stats(frames, metrics)
    qbve_by_quadrant: dict[str, dict[float, float | None]] = {}
    for q_key, q in quadrants.items():
        subset = quadrant_frames(frames)[q_key]
        qbve_by_quadrant[q_key] = qbve_table(
            metric_values(subset, "vmaf"), thresholds)

    rolling_series: dict[str, list[float | None]] = {
        "mean": [], "min": [], "p1": [], "p5": []}
    window_rollings: list[dict[str, Any]] = []
    for log in eligible:
        vmaf_vals = metric_values(log.frames, "vmaf")
        if not vmaf_vals:
            continue
        r = rolling_1s_stats(vmaf_vals, log.video_fps, log.subsample)
        window_rollings.append({"index": log.index,
                                "points_per_second": r["points_per_second"],
                                "summary": r["summary"]})
        # 不跨窗口平滑：每窗独立算完再拼接序列用于全局摘要
        for stat in rolling_series:
            rolling_series[stat].extend(r["series"][stat])
    rolling_summary = {
        stat: summary_stats([float(v) for v in series if v is not None])
        for stat, series in rolling_series.items()
    }
    excluded: list[dict[str, Any]] = []
    for log in logs:
        if log.global_eligible:
            continue
        reason = []
        if log.status != STATUS_COMPLETE:
            reason.append(log.status)
        if log.refine:
            reason.append("refine")
        if log.anomalous:
            reason.append("duplicate_frame_num")
        excluded.append({"index": log.index, "reason": ",".join(reason) or "excluded"})
    return {
        "eligible_window_indices": [log.index for log in eligible],
        "excluded": excluded,
        "counts": boundary_and_static_counts(frames),
        "metrics": summarize_frames(frames, metrics),
        "quadrants": quadrants,
        "qbve_by_quadrant": qbve_by_quadrant,
        "rolling_1s": {
            "series": rolling_series,
            "summary": rolling_summary,
            "windows": window_rollings,
        },
    }


# ================================================================ B 阶段：运动诊断
@dataclass
class DiagConfig:
    """运动诊断、归因、事件与复核命令阈值。"""

    static_psnr: float = DEFAULT_STATIC_PSNR
    normal_motion2: float = DEFAULT_NORMAL_MOTION2

    repeat_motion2: float = DEFAULT_REPEAT_MOTION2
    repeat_sad_near_zero: float = DEFAULT_REPEAT_SAD_NEAR_ZERO
    repeat_sad_high: float = DEFAULT_REPEAT_SAD_HIGH

    spike_min_sad: float = DEFAULT_SPIKE_MIN_SAD
    spike_iqr_mult: float = DEFAULT_SPIKE_IQR_MULT

    periodic_min_hits: int = DEFAULT_PERIODIC_MIN_HITS
    periodic_min_mode_count: int = DEFAULT_PERIODIC_MIN_MODE_COUNT
    periodic_min_ratio: float = DEFAULT_PERIODIC_MIN_RATIO
    periodic_top_k: int = DEFAULT_PERIODIC_TOP_K

    event_threshold: float = 93.0
    event_gap_factor: float = DEFAULT_EVENT_GAP_FACTOR
    event_sort: str = DEFAULT_EVENT_SORT
    event_top_n: int = DEFAULT_EVENT_TOP_N
    qbve_thresholds: tuple[float, ...] = DEFAULT_QBVE_THRESHOLDS

    neighbor_radius_s: float = DEFAULT_NEIGHBOR_RADIUS_S
    neighbor_max: int = DEFAULT_NEIGHBOR_MAX
    neighbor_min_similarity: int = DEFAULT_NEIGHBOR_MIN_SIMILARITY
    neighbor_tolerances: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_NEIGHBOR_TOLERANCES))

    robust_sigma: float = DEFAULT_ROBUST_SIGMA
    mad_scale: float = DEFAULT_MAD_SCALE

    recheck_count: int = DEFAULT_RECHECK_COUNT
    recheck_pad_s: float = DEFAULT_RECHECK_PAD_S

    def __post_init__(self) -> None:
        if self.event_sort not in EVENT_SORT_MODES:
            raise ValueError(
                f"unsupported event_sort: {self.event_sort!r}; "
                f"expected one of {EVENT_SORT_MODES}")
        self.qbve_thresholds = tuple(float(x) for x in self.qbve_thresholds)


def _cfg(cfg: DiagConfig | None) -> DiagConfig:
    return cfg if cfg is not None else DiagConfig()


def _fps_float(value: Any) -> float:
    frac = value if isinstance(value, Fraction) else parse_rational(value)
    if frac is None:
        frac = parse_rational(DEFAULT_VIDEO_FPS)
    return float(frac) if frac is not None and frac > 0 else 0.0


def _frame_motion2(fr: FrameRecord) -> float | None:
    v = fr.canonical.get("integer_motion2")
    return float(v) if v is not None else None


def _frame_sad(fr: FrameRecord) -> float | None:
    v = fr.canonical.get("motion_sad_score")
    return float(v) if v is not None else None


def _frame_vmaf(fr: FrameRecord) -> float | None:
    v = fr.canonical.get("vmaf")
    return float(v) if v is not None else None


def _is_static_frame(fr: FrameRecord, cfg: DiagConfig) -> bool:
    psnr = fr.canonical.get("psnr_y")
    return psnr is not None and float(psnr) >= cfg.static_psnr


def _is_normal_motion(fr: FrameRecord, cfg: DiagConfig) -> bool:
    m = _frame_motion2(fr)
    return m is not None and m >= cfg.normal_motion2


def _is_low_motion_base(fr: FrameRecord, cfg: DiagConfig) -> bool:
    """非边界、非静帧且 motion2 低于 repeat_motion2。"""
    if fr.is_boundary or _is_static_frame(fr, cfg):
        return False
    m = _frame_motion2(fr)
    return m is not None and m < cfg.repeat_motion2


# ---------------------------------------------------------------- 7.1 运动分桶
def assign_coarse_motion_bucket(motion2: float) -> str:
    return "lt_1_0" if float(motion2) < 1.0 else "ge_1_0"


def assign_fine_motion_bucket(motion2: float) -> str:
    m = float(motion2)
    if m < 0.3:
        return "0_0_lt_0_3"
    if m < 1.0:
        return "0_3_lt_1_0"
    if m < 5.0:
        return "1_0_lt_5_0"
    if m < 15.0:
        return "5_0_lt_15_0"
    return "ge_15_0"


def motion_bucket_stats(
    frames: Sequence[FrameRecord],
    metrics: Sequence[str] = BUCKET_STAT_METRICS,
) -> dict[str, Any]:
    """按 motion2 粗桶/细桶统计；仅统计实际存在的指标字段。"""
    with_motion = [fr for fr in frames if _frame_motion2(fr) is not None]
    total = len(with_motion)
    present_metrics = [m for m in metrics
                       if any(m in fr.canonical and fr.canonical[m] is not None
                              for fr in with_motion)]

    def build(defs: Sequence[tuple[str, str]],
              key_fn) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key, label in defs:
            subset = [fr for fr in with_motion
                      if key_fn(float(fr.canonical["integer_motion2"])) == key]
            n = len(subset)
            stats: dict[str, Any] = {}
            for metric in present_metrics:
                ms = metric_summary(subset, metric)
                if metric == "vmaf":
                    hm = harmonic_mean_rules(metric_values(subset, metric))
                    ms["harmonic_mean"] = hm[0]
                    ms["positive_n"] = hm[1]
                    ms["nonpositive_n"] = hm[2]
                stats[metric] = ms
            out.append({
                "key": key,
                "label": label,
                "n": n,
                "share": (n / total) if total else 0.0,
                "metrics": stats,
            })
        return out

    return {
        "n_total": total,
        "n_frames": len(frames),
        "n_missing_motion2": len(frames) - total,
        "metrics_present": present_metrics,
        "coarse": build(MOTION_COARSE_BUCKETS, assign_coarse_motion_bucket),
        "fine": build(MOTION_FINE_BUCKETS, assign_fine_motion_bucket),
    }


def window_motion_buckets(log: WindowLog,
                          cfg: DiagConfig | None = None) -> dict[str, Any]:
    cfg = _cfg(cfg)
    return {
        "window_index": log.index,
        "status": log.status,
        "refine": log.refine,
        "global_eligible": log.global_eligible,
        "start_s": log.start_s,
        "dur_s": log.dur_s,
        "stats": motion_bucket_stats(log.frames),
        "static_psnr": cfg.static_psnr,
    }


def global_motion_buckets(logs: Sequence[WindowLog],
                          cfg: DiagConfig | None = None) -> dict[str, Any]:
    """全局桶只用 uniform complete；refine 分窗局部表另列。"""
    eligible = sorted(select_global_windows(logs), key=lambda x: x.index)
    frames = [fr for log in eligible for fr in log.frames]
    refine_local = [
        window_motion_buckets(log, cfg)
        for log in sorted(select_refine_windows(logs), key=lambda x: x.index)
    ]
    excluded: list[dict[str, Any]] = []
    for log in sorted(logs, key=lambda x: x.index):
        if log.global_eligible:
            continue
        reasons = []
        if log.status != STATUS_COMPLETE:
            reasons.append(log.status)
        if log.refine:
            reasons.append("refine")
        if log.anomalous:
            reasons.append("duplicate_frame_num")
        excluded.append({
            "window_index": log.index,
            "status": log.status,
            "refine": log.refine,
            "reason": ",".join(reasons) or "excluded",
        })
    return {
        "eligible_window_indices": [log.index for log in eligible],
        "global": motion_bucket_stats(frames),
        "refine_local": refine_local,
        "excluded": excluded,
    }


# ---------------------------------------------------------------- 7.2 重复方向 / 切镜
def classify_repeat_frame(fr: FrameRecord, cfg: DiagConfig | None = None
                          ) -> tuple[str | None, str]:
    """仅对非边界、非静帧且 motion2<repeat_motion2 的低运动帧分类。"""
    cfg = _cfg(cfg)
    if fr.is_boundary:
        return None, "boundary"
    if _is_static_frame(fr, cfg):
        return None, "static_or_black"
    m = _frame_motion2(fr)
    if m is None:
        return None, "missing_motion2"
    if m >= cfg.repeat_motion2:
        return None, "motion2>=repeat_motion2"
    sad = _frame_sad(fr)
    if sad is None:
        return "low_motion_unclassified", "missing_motion_sad_score"
    if sad < cfg.repeat_sad_near_zero:
        return "forward_repeat_suspect", "sad<repeat_sad_near_zero"
    if sad >= cfg.repeat_sad_high:
        return "backward_repeat_suspect", "sad>=repeat_sad_high"
    return "low_motion_unclassified", "sad_between_thresholds"


def repeat_direction_analysis(frames: Sequence[FrameRecord],
                              cfg: DiagConfig | None = None
                              ) -> dict[str, Any]:
    cfg = _cfg(cfg)
    details: list[dict[str, Any]] = []
    for fr in frames:
        label, reason = classify_repeat_frame(fr, cfg)
        if label is None:
            continue
        details.append({
            "frame_num": fr.frame_num,
            "motion2": _frame_motion2(fr),
            "motion_sad_score": _frame_sad(fr),
            "vmaf": _frame_vmaf(fr),
            "label": label,
            "reason": reason,
        })
    forward = [d["frame_num"] for d in details
               if d["label"] == "forward_repeat_suspect"]
    backward = [d["frame_num"] for d in details
                if d["label"] == "backward_repeat_suspect"]
    unclassified = [d["frame_num"] for d in details
                    if d["label"] == "low_motion_unclassified"]
    return {
        "thresholds": {
            "repeat_motion2": cfg.repeat_motion2,
            "repeat_sad_near_zero": cfg.repeat_sad_near_zero,
            "repeat_sad_high": cfg.repeat_sad_high,
            "static_psnr": cfg.static_psnr,
        },
        "candidate_count": len(details),
        "forward_repeat_suspect_frames": forward,
        "backward_repeat_suspect_frames": backward,
        "low_motion_unclassified_frames": unclassified,
        "counts": {
            "forward_repeat_suspect": len(forward),
            "backward_repeat_suspect": len(backward),
            "low_motion_unclassified": len(unclassified),
        },
        "details": details,
    }


def _sad_record(fr: FrameRecord) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "frame_num": fr.frame_num,
        "motion_sad_score": _frame_sad(fr),
    }
    vmaf = _frame_vmaf(fr)
    if vmaf is not None:
        rec["vmaf"] = vmaf
    m = _frame_motion2(fr)
    if m is not None:
        rec["motion2"] = m
    return rec


def sad_spike_analysis(frames: Sequence[FrameRecord],
                       cfg: DiagConfig | None = None) -> dict[str, Any]:
    cfg = _cfg(cfg)
    sad_values = metric_values(frames, "motion_sad_score")
    if not sad_values:
        return {
            "n": 0, "q1": None, "q3": None, "iqr": None,
            "threshold": cfg.spike_min_sad,
            "spike_frame_nums": [],
            "spikes": [],
            "thresholds": {
                "spike_min_sad": cfg.spike_min_sad,
                "spike_iqr_mult": cfg.spike_iqr_mult,
            },
        }
    q1 = nearest_rank_percentile(sad_values, 0.25)
    q3 = nearest_rank_percentile(sad_values, 0.75)
    assert q1 is not None and q3 is not None
    iqr = q3 - q1
    threshold = max(cfg.spike_min_sad, q3 + cfg.spike_iqr_mult * iqr)
    spikes: list[dict[str, Any]] = []
    for i, fr in enumerate(frames):
        sad = _frame_sad(fr)
        # sad > q3 排除分布完全平坦（IQR=0）且整体偏高时所有点都≥阈值
        # 的伪 spike；在正常分散分布下与 sad >= max(1, Q3+3*IQR) 等价。
        if sad is None or sad < threshold or sad <= q3:
            continue
        spikes.append({
            "frame_num": fr.frame_num,
            "sad": sad,
            "threshold": threshold,
            "prev": _sad_record(frames[i - 1]) if i > 0 else None,
            "next": _sad_record(frames[i + 1]) if i + 1 < len(frames) else None,
            "is_boundary": fr.is_boundary,
        })
    return {
        "n": len(sad_values),
        "q1": q1,
        "q3": q3,
        "iqr": iqr,
        "threshold": threshold,
        "spike_frame_nums": [s["frame_num"] for s in spikes],
        "spikes": spikes,
        "thresholds": {
            "spike_min_sad": cfg.spike_min_sad,
            "spike_iqr_mult": cfg.spike_iqr_mult,
        },
    }


# ---------------------------------------------------------------- 7.3 间距周期
def low_motion_hits(frames: Sequence[FrameRecord],
                    cfg: DiagConfig | None = None) -> list[FrameRecord]:
    cfg = _cfg(cfg)
    return [fr for fr in frames if _is_low_motion_base(fr, cfg)]


def periodicity_analysis(frames: Sequence[FrameRecord],
                         cfg: DiagConfig | None = None) -> dict[str, Any]:
    """窗内低运动命中点相邻 frameNum 间距分布与周期候选判定。"""
    cfg = _cfg(cfg)
    hits = sorted(low_motion_hits(frames, cfg), key=lambda x: x.frame_num)
    hit_nums = [fr.frame_num for fr in hits]
    diffs = [b - a for a, b in zip(hit_nums, hit_nums[1:])]
    counter = Counter(diffs)
    total_intervals = len(diffs)
    ordered = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    distribution = [
        {"interval": int(iv), "count": int(cnt),
         "share": (cnt / total_intervals) if total_intervals else 0.0}
        for iv, cnt in ordered
    ]
    top_k = distribution[:max(0, int(cfg.periodic_top_k))]
    if ordered:
        mode_interval, mode_count = int(ordered[0][0]), int(ordered[0][1])
        mode_ratio = (mode_count / total_intervals) if total_intervals else None
    else:
        mode_interval, mode_count, mode_ratio = None, 0, None
    periodic_candidate = bool(
        len(hits) >= cfg.periodic_min_hits
        and mode_count >= cfg.periodic_min_mode_count
        and mode_ratio is not None
        and mode_ratio >= cfg.periodic_min_ratio
    )
    return {
        "hit_frames": hit_nums,
        "hit_count": len(hits),
        "intervals": diffs,
        "interval_total": total_intervals,
        "distribution": distribution,
        "top_k": top_k,
        "mode_interval": mode_interval,
        "mode_count": mode_count,
        "mode_ratio": mode_ratio,
        "periodic_candidate": periodic_candidate,
        "thresholds": {
            "min_hits": cfg.periodic_min_hits,
            "min_mode_count": cfg.periodic_min_mode_count,
            "min_ratio": cfg.periodic_min_ratio,
            "top_k": cfg.periodic_top_k,
            "repeat_motion2": cfg.repeat_motion2,
            "normal_motion2": cfg.normal_motion2,
            "static_psnr": cfg.static_psnr,
        },
    }


def window_periodicity(log: WindowLog,
                       cfg: DiagConfig | None = None) -> dict[str, Any]:
    return {
        "window_index": log.index,
        "status": log.status,
        "refine": log.refine,
        **periodicity_analysis(log.frames, cfg),
    }


def batch_periodicity(logs: Sequence[WindowLog],
                      cfg: DiagConfig | None = None) -> list[dict[str, Any]]:
    """每窗独立计算间距，不跨窗。"""
    return [window_periodicity(log, cfg)
            for log in sorted(logs, key=lambda x: x.index)
            if log.status == STATUS_COMPLETE]


# ---------------------------------------------------------------- 7.4 邻帧对照
def normal_motion_reference(frames: Sequence[FrameRecord],
                            cfg: DiagConfig | None = None) -> dict[str, Any]:
    """同窗非边界、非静帧、正常运动样本的像素参考分布。"""
    cfg = _cfg(cfg)
    ref_frames = [
        fr for fr in frames
        if not fr.is_boundary and not _is_static_frame(fr, cfg)
        and _is_normal_motion(fr, cfg)
    ]
    ref_frame_nums = [fr.frame_num for fr in ref_frames]
    metrics: dict[str, Any] = {}
    for metric in PIXEL_SIMILARITY_METRICS:
        vals = metric_values(ref_frames, metric)
        if not vals:
            continue
        med = float(statistics.median(vals))
        p5 = nearest_rank_percentile(vals, 0.05)
        mad = float(statistics.median([abs(v - med) for v in vals]))
        sigma = cfg.mad_scale * mad
        robust_low = med - cfg.robust_sigma * sigma
        assert p5 is not None
        metrics[metric] = {
            "n": len(vals),
            "median": med,
            "p5": p5,
            "mad": mad,
            "sigma": sigma,
            "robust_low": robust_low,
            "marked_drop_threshold": min(p5, robust_low),
        }
    return {
        "n_frames": len(ref_frames),
        "frame_nums": ref_frame_nums,
        "metrics": metrics,
        "rule": {
            "reference_sample": "同窗 非边界 && 非静帧 && integer_motion2>=normal_motion2",
            "normal_motion2": cfg.normal_motion2,
            "static_psnr": cfg.static_psnr,
            "mad_scale": cfg.mad_scale,
            "robust_sigma": cfg.robust_sigma,
            "below_reference": "value < P5 或 value < median - robust_sigma*mad_scale*MAD",
            "marked_drop": "同时满足 value < P5 且 value < median - robust_sigma*mad_scale*MAD",
        },
    }


def pixel_reference_flags(fr: FrameRecord, reference: dict[str, Any]
                          ) -> dict[str, Any]:
    below: list[str] = []
    marked_drop: list[str] = []
    for metric, ref in reference.get("metrics", {}).items():
        val = fr.canonical.get(metric)
        if val is None:
            continue
        v = float(val)
        is_below = v < ref["p5"] or v < ref["robust_low"]
        is_drop = v < ref["p5"] and v < ref["robust_low"]
        if is_below:
            below.append(metric)
        if is_drop:
            marked_drop.append(metric)
    return {
        "below_reference": below,
        "marked_drop": marked_drop,
        "below_reference_count": len(below),
        "marked_drop_count": len(marked_drop),
    }


def _similarity_metrics(target: FrameRecord, candidate: FrameRecord,
                        cfg: DiagConfig) -> tuple[list[str], int]:
    compared: list[str] = []
    similar: list[str] = []
    for metric in PIXEL_SIMILARITY_METRICS:
        tv = target.canonical.get(metric)
        cv = candidate.canonical.get(metric)
        if tv is None or cv is None:
            continue
        compared.append(metric)
        tol = cfg.neighbor_tolerances.get(
            metric, DEFAULT_NEIGHBOR_TOLERANCES[metric])
        if abs(float(tv) - float(cv)) <= tol:
            similar.append(metric)
    return compared, len(similar)


def find_neighbors(target: FrameRecord,
                   window_frames: Sequence[FrameRecord],
                   video_fps: Any,
                   cfg: DiagConfig | None = None) -> dict[str, Any]:
    """为低分点找同窗正常运动对照（按 frame 距离取最近至多 neighbor_max）。"""
    cfg = _cfg(cfg)
    fps = _fps_float(video_fps)
    radius_frames = cfg.neighbor_radius_s * fps if fps > 0 else float("inf")
    candidates: list[dict[str, Any]] = []
    for fr in window_frames:
        if fr.frame_num == target.frame_num:
            continue
        if fr.is_boundary or _is_static_frame(fr, cfg):
            continue
        if fr.canonical.get("vmaf") is None:
            continue
        if not _is_normal_motion(fr, cfg):
            continue
        distance = abs(fr.frame_num - target.frame_num)
        if distance > radius_frames + 1e-9:
            continue
        compared, similar_count = _similarity_metrics(target, fr, cfg)
        if len(compared) < cfg.neighbor_min_similarity:
            continue
        if similar_count < cfg.neighbor_min_similarity:
            continue
        rec: dict[str, Any] = {
            "frame_num": fr.frame_num,
            "frame_distance": distance,
            "time_delta_s": (distance / fps) if fps > 0 else None,
            "similarity_count": similar_count,
            "compared_metrics": compared,
        }
        for key in ("vmaf", "psnr_y", "integer_adm2",
                    "integer_vif_scale0", "integer_motion2",
                    "motion_sad_score"):
            val = fr.canonical.get(key)
            if val is not None:
                rec[key] = float(val)
        candidates.append(rec)
    candidates.sort(key=lambda r: (r["frame_distance"], r["frame_num"]))
    comparators = candidates[:max(0, int(cfg.neighbor_max))]
    comp_vmaf = [c["vmaf"] for c in comparators if c.get("vmaf") is not None]
    normal_min = min(comp_vmaf) if comp_vmaf else None
    normal_median = (float(statistics.median(comp_vmaf))
                     if comp_vmaf else None)
    observed = _frame_vmaf(target)
    delta = (normal_min - observed
             if normal_min is not None and observed is not None else None)
    return {
        "radius_s": cfg.neighbor_radius_s,
        "radius_frames": (radius_frames
                          if math.isfinite(radius_frames) else None),
        "max_comparators": cfg.neighbor_max,
        "min_similarity": cfg.neighbor_min_similarity,
        "tolerances": dict(cfg.neighbor_tolerances),
        "comparators": comparators,
        "comparator_count": len(comparators),
        "comparator_frames": [c["frame_num"] for c in comparators],
        "normal_motion_min": normal_min,
        "normal_motion_median": normal_median,
        "observed_min": observed,
        "motion_penalty_delta": delta,
        "insufficient_neighbor_evidence": (
            len(comparators) == 0 or normal_min is None),
    }


# ---------------------------------------------------------------- 7.5 归因
def _comparator_pixel_drop(target: FrameRecord,
                           comparators: Sequence[dict[str, Any]],
                           cfg: DiagConfig) -> tuple[list[str], dict[str, Any]]:
    """相对 comparator 中位数、超出相似容差的明显下跌指标。"""
    drops: list[str] = []
    details: dict[str, Any] = {}
    for metric in PIXEL_SIMILARITY_METRICS:
        tv = target.canonical.get(metric)
        vals = [float(c[metric]) for c in comparators
                if c.get(metric) is not None]
        if tv is None or not vals:
            continue
        med = float(statistics.median(vals))
        tol = cfg.neighbor_tolerances.get(
            metric, DEFAULT_NEIGHBOR_TOLERANCES[metric])
        threshold = med - tol
        is_drop = float(tv) < threshold
        details[metric] = {
            "target": float(tv),
            "comparator_median": med,
            "tolerance": tol,
            "threshold": threshold,
            "drop": is_drop,
        }
        if is_drop:
            drops.append(metric)
    return drops, details


def classify_frame_attribution(
    fr: FrameRecord,
    window_frames: Sequence[FrameRecord],
    *,
    spike_frame_nums: set[int] | Sequence[int],
    reference: dict[str, Any],
    video_fps: Any,
    cfg: DiagConfig | None = None,
    neighbors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """单帧归因：window_boundary → scene_change → 低 motion → 正常运动低分。"""
    cfg = _cfg(cfg)
    spikes = set(int(x) for x in spike_frame_nums)
    repeat_label, repeat_reason = classify_repeat_frame(fr, cfg)
    pixel_flags = pixel_reference_flags(fr, reference)

    secondary: list[str] = []

    def add_secondary(flag: str) -> None:
        if flag and flag not in secondary:
            secondary.append(flag)

    for tag in fr.boundary_flags:
        if tag == "start":
            add_secondary("window_boundary_start")
        elif tag == "end":
            add_secondary("window_boundary_end")
        elif tag == "parse_tail":
            add_secondary("parse_tail")
    if _is_static_frame(fr, cfg):
        add_secondary("static_or_black_psnr")
    if repeat_label:
        add_secondary(repeat_label)
    is_spike = fr.frame_num in spikes
    if is_spike:
        add_secondary("scene_change")

    vmaf = _frame_vmaf(fr)
    is_low = vmaf is not None and vmaf < cfg.event_threshold
    if neighbors is None and is_low:
        neighbors = find_neighbors(fr, window_frames, video_fps, cfg)

    reasons: list[str] = []
    comp_drop: list[str] = []
    primary: str

    if fr.is_boundary:
        primary = "window_boundary"
        reasons.append("frame is at window boundary")
    elif is_spike:
        primary = "scene_change"
        reasons.append("SAD robust spike")
    else:
        m = _frame_motion2(fr)
        if m is None:
            primary = "normal_motion_unresolved"
            reasons.append("missing integer_motion2")
        elif m < cfg.repeat_motion2:
            if neighbors is None:
                neighbors = find_neighbors(fr, window_frames, video_fps, cfg)
            if neighbors.get("insufficient_neighbor_evidence"):
                primary = "low_motion_unresolved"
                add_secondary("insufficient_neighbor_evidence")
                reasons.append("near-zero motion with no valid neighbor evidence")
            else:
                comparators = neighbors.get("comparators", [])
                all_comparators_high = bool(comparators) and all(
                    c.get("vmaf") is not None
                    and float(c["vmaf"]) >= cfg.event_threshold
                    for c in comparators)
                comp_drop, _ = _comparator_pixel_drop(fr, comparators, cfg)
                marked_drop = pixel_flags["marked_drop"]
                if (not all_comparators_high) or comp_drop or marked_drop:
                    primary = "double_overlay"
                    if not all_comparators_high:
                        reasons.append(
                            "near-zero motion with at least one low-VMAF "
                            "normal-motion comparator")
                    if comp_drop:
                        reasons.append(
                            "pixel drop vs comparator median: "
                            + ",".join(comp_drop))
                    if marked_drop:
                        reasons.append(
                            "pixel marked drop vs normal-motion reference: "
                            + ",".join(marked_drop))
                else:
                    primary = "pure_motion_zero_penalty"
                    reasons.append(
                        "near-zero motion, all comparators high quality, "
                        "no marked pixel drop")
        elif m < cfg.normal_motion2:
            primary = "low_motion_unresolved"
            reasons.append("0.3<=motion2<normal_motion2, unresolved")
        else:
            low_metrics = pixel_flags["below_reference"]
            if len(low_metrics) >= 2:
                primary = "true_compression_candidate"
                reasons.append(
                    "normal motion and >=2 pixel metrics below reference: "
                    + ",".join(low_metrics))
            else:
                primary = "normal_motion_unresolved"
                reasons.append(
                    "normal motion but <2 pixel metrics below reference")

    return {
        "primary_label": primary,
        "secondary_flags": secondary,
        "reasons": reasons,
        "repeat_label": repeat_label,
        "repeat_reason": repeat_reason,
        "scene_change": is_spike,
        "is_low_score": is_low,
        "event_threshold": cfg.event_threshold,
        "pixel_flags": pixel_flags,
        "comparator_pixel_drop": comp_drop,
        "neighbors": neighbors,
    }


def analyze_window_diagnostics(log: WindowLog,
                               cfg: DiagConfig | None = None,
                               *, video_fps: Any = None) -> dict[str, Any]:
    cfg = _cfg(cfg)
    fps_val = video_fps if video_fps is not None else log.video_fps
    fps = _fps_float(fps_val)
    reference = normal_motion_reference(log.frames, cfg)
    repeat = repeat_direction_analysis(log.frames, cfg)
    sad = sad_spike_analysis(log.frames, cfg)
    periodic = periodicity_analysis(log.frames, cfg)
    spike_set = set(sad["spike_frame_nums"])

    entries: list[dict[str, Any]] = []
    for fr in log.frames:
        repeat_label, repeat_reason = classify_repeat_frame(fr, cfg)
        is_low = (_frame_vmaf(fr) is not None
                  and float(_frame_vmaf(fr)) < cfg.event_threshold)
        attribution = classify_frame_attribution(
            fr, log.frames,
            spike_frame_nums=spike_set,
            reference=reference,
            video_fps=fps,
            cfg=cfg) if is_low else None
        entries.append({
            "frame_num": fr.frame_num,
            "boundary": fr.is_boundary,
            "boundary_flags": list(fr.boundary_flags),
            "static_or_black": _is_static_frame(fr, cfg),
            "normal_motion": _is_normal_motion(fr, cfg),
            "motion2": _frame_motion2(fr),
            "repeat_label": repeat_label,
            "repeat_reason": repeat_reason,
            "scene_change": fr.frame_num in spike_set,
            "pixel_flags": pixel_reference_flags(fr, reference),
            "is_low_score": is_low,
            "attribution": attribution,
            "canonical": dict(fr.canonical),
            "raw_metrics": dict(fr.raw_metrics),
        })
    return {
        "window_index": log.index,
        "status": log.status,
        "refine": log.refine,
        "global_eligible": log.global_eligible,
        "start_s": log.start_s,
        "dur_s": log.dur_s,
        "video_fps": fps,
        "subsample": log.subsample,
        "libvmaf_fps": log.libvmaf_fps,
        "thresholds": {
            "event_threshold": cfg.event_threshold,
            "static_psnr": cfg.static_psnr,
            "normal_motion2": cfg.normal_motion2,
            "repeat_motion2": cfg.repeat_motion2,
            "repeat_sad_near_zero": cfg.repeat_sad_near_zero,
            "repeat_sad_high": cfg.repeat_sad_high,
        },
        "normal_motion_reference": reference,
        "repeat_direction": repeat,
        "sad_spikes": sad,
        "periodicity": periodic,
        "frames": entries,
    }


# ---------------------------------------------------------------- 8 Top-N 连续低分事件
def _event_frame_stats(frames: Sequence[FrameRecord],
                       metric: str) -> dict[str, Any]:
    vals = metric_values(frames, metric)
    if not vals:
        return {"n": 0, "mean": None, "min": None, "max": None}
    return {
        "n": len(vals),
        "mean": sum(vals) / len(vals),
        "min": min(vals),
        "max": max(vals),
    }


def _positive_interval_median(frames: Sequence[FrameRecord]) -> float | None:
    nums = [fr.frame_num for fr in frames]
    diffs = [b - a for a, b in zip(nums, nums[1:]) if b > a]
    if not diffs:
        return None
    return float(statistics.median(diffs))


def _rolling_for_window(frames: Sequence[FrameRecord],
                        video_fps: float, subsample: int
                        ) -> tuple[dict[int, float | None], int]:
    valid_frames = [fr for fr in frames
                    if fr.canonical.get("vmaf") is not None]
    values = [float(fr.canonical["vmaf"]) for fr in valid_frames]
    k = rolling_points_per_second(video_fps, subsample)
    if not values or k <= 0:
        return {fr.frame_num: None for fr in valid_frames}, k
    rolling = centered_rolling_apply(values, k, "mean")
    return ({fr.frame_num: rolling[i]
             for i, fr in enumerate(valid_frames)}, k)


def _make_low_event(
    event_frames: Sequence[FrameRecord],
    window_frames: Sequence[FrameRecord],
    diagnostics: dict[str, Any],
    log: WindowLog,
    cfg: DiagConfig,
    video_fps: float,
    event_index: int,
) -> dict[str, Any]:
    frames = sorted(event_frames, key=lambda fr: fr.frame_num)
    window_sorted = sorted(window_frames, key=lambda fr: fr.frame_num)
    frame_values = [float(fr.canonical["vmaf"]) for fr in frames]
    worst = min(frames, key=lambda fr: (float(fr.canonical["vmaf"]),
                                        fr.frame_num))
    first, last = frames[0], frames[-1]
    start_s = (log.start_s or 0.0) + first.frame_num / video_fps
    end_s = (log.start_s or 0.0) + last.frame_num / video_fps
    span_s = end_s - start_s
    subsample = log.subsample if log.subsample and log.subsample > 0 else 1
    duration_s = span_s + subsample / video_fps

    rolling, rpps = _rolling_for_window(window_sorted, video_fps, subsample)
    rolling_at_min = rolling.get(worst.frame_num)
    event_rolls = [rolling.get(fr.frame_num) for fr in frames]
    valid_rolls = [float(v) for v in event_rolls if v is not None]
    rolling_min = min(valid_rolls) if valid_rolls else None

    diag_by_num = {entry["frame_num"]: entry for entry in diagnostics["frames"]}
    worst_attr = diag_by_num[worst.frame_num]["attribution"]
    assert worst_attr is not None
    neighbors = worst_attr.get("neighbors") or {}

    secondary: list[str] = []
    for fr in frames:
        attr = diag_by_num[fr.frame_num]["attribution"]
        if not attr:
            continue
        for flag in attr.get("secondary_flags", []):
            if flag not in secondary:
                secondary.append(flag)
    forward_frames = [
        fr.frame_num for fr in frames
        if diag_by_num[fr.frame_num]["repeat_label"] == "forward_repeat_suspect"
    ]
    backward_frames = [
        fr.frame_num for fr in frames
        if diag_by_num[fr.frame_num]["repeat_label"] == "backward_repeat_suspect"
    ]
    spike_frames = [
        fr.frame_num for fr in frames
        if diag_by_num[fr.frame_num]["scene_change"]
    ]
    boundary_only = all(fr.is_boundary for fr in frames)
    static_only = all(_is_static_frame(fr, cfg) for fr in frames)

    metric_means: dict[str, float] = {}
    metric_mins: dict[str, float] = {}
    for metric in EVENT_METRIC_KEYS:
        vals = metric_values(frames, metric)
        if vals:
            metric_means[metric] = sum(vals) / len(vals)
            metric_mins[metric] = min(vals)

    motion2_stats = _event_frame_stats(frames, "integer_motion2")
    sad_stats = _event_frame_stats(frames, "motion_sad_score")
    observed_min = min(frame_values)
    comparator_frames = list(neighbors.get("comparator_frames", []))
    evidence_frames = sorted(set(fr.frame_num for fr in frames)
                             | set(comparator_frames))
    frame_primary_labels = {
        fr.frame_num: diag_by_num[fr.frame_num]["attribution"]["primary_label"]
        for fr in frames
        if diag_by_num[fr.frame_num]["attribution"] is not None
    }
    qbve_values = qbve_table(frame_values, cfg.qbve_thresholds)
    if QBVE_SORT_THRESHOLD not in qbve_values:
        # 事件排序固定按 QBVE(93)；即使 --qbve-thresholds 未包含 93 也补齐。
        qbve_values.update(qbve_table(frame_values, (QBVE_SORT_THRESHOLD,)))
    event_id = f"w{log.index}_e{event_index}"
    return {
        "event_id": event_id,
        "window_index": log.index,
        "scope": "refine_local" if log.refine else "global_uniform",
        "is_refine": bool(log.refine),
        "global_eligible": bool(log.global_eligible),
        "status": log.status,
        "start_s": start_s,
        "end_s": end_s,
        "span_s": span_s,
        "duration_s": duration_s,
        "frame_start": first.frame_num,
        "frame_end": last.frame_num,
        "sample_count": len(frames),
        "event_threshold": cfg.event_threshold,
        "min_vmaf": observed_min,
        "worst_frame_num": worst.frame_num,
        "rolling_1s_at_min": rolling_at_min,
        "rolling_1s_min": rolling_min,
        "rolling_1s_points_per_second": rpps,
        "qbve": qbve_values,
        "metric_means": metric_means,
        "metric_mins": metric_mins,
        "motion2": motion2_stats,
        "motion_sad": sad_stats,
        "forward_repeat_suspect_count": len(forward_frames),
        "forward_repeat_suspect_frames": forward_frames,
        "backward_repeat_suspect_count": len(backward_frames),
        "backward_repeat_suspect_frames": backward_frames,
        "sad_spike_frames": spike_frames,
        "primary_label": worst_attr["primary_label"],
        "secondary_flags": secondary,
        "frame_primary_labels": frame_primary_labels,
        "normal_motion_min": neighbors.get("normal_motion_min"),
        "normal_motion_median": neighbors.get("normal_motion_median"),
        "observed_min": observed_min,
        "motion_penalty_delta": neighbors.get("motion_penalty_delta"),
        "insufficient_neighbor_evidence": bool(
            neighbors.get("insufficient_neighbor_evidence", True)),
        "comparator_frames": comparator_frames,
        "evidence_frames": evidence_frames,
        "boundary_only": boundary_only,
        "static_only": static_only,
        "boundary_frame_count": sum(1 for fr in frames if fr.is_boundary),
        "static_frame_count": sum(
            1 for fr in frames if _is_static_frame(fr, cfg)),
    }


def build_window_low_events(
    log: WindowLog,
    diagnostics: dict[str, Any],
    cfg: DiagConfig | None = None,
    *, video_fps: Any = None,
) -> list[dict[str, Any]]:
    cfg = _cfg(cfg)
    fps = _fps_float(video_fps if video_fps is not None else log.video_fps)
    frames = sorted(log.frames, key=lambda fr: fr.frame_num)
    median_interval = _positive_interval_median(frames)
    gap_limit = (cfg.event_gap_factor * median_interval
                 if median_interval is not None else None)
    events: list[dict[str, Any]] = []
    current: list[FrameRecord] = []
    last_low: FrameRecord | None = None

    def close_current() -> None:
        nonlocal current
        if current:
            events.append(_make_low_event(
                current, frames, diagnostics, log, cfg, fps,
                len(events) + 1))
            current = []

    for fr in frames:
        vmaf = _frame_vmaf(fr)
        is_low = vmaf is not None and vmaf < cfg.event_threshold
        if not is_low:
            close_current()
            last_low = None
            continue
        if current and last_low is not None and gap_limit is not None:
            diff = fr.frame_num - last_low.frame_num
            if diff > gap_limit:
                close_current()
        current.append(fr)
        last_low = fr
    close_current()
    return events


def sort_low_events(events: Sequence[dict[str, Any]],
                    sort_by: str = DEFAULT_EVENT_SORT,
                    *, qbve_threshold: float = QBVE_SORT_THRESHOLD
                    ) -> list[dict[str, Any]]:
    if sort_by not in EVENT_SORT_MODES:
        raise ValueError(f"unsupported sort_by: {sort_by!r}")

    def min_v(e: dict[str, Any]) -> float:
        v = e.get("min_vmaf")
        return float(v) if v is not None else float("-inf")

    def dur(e: dict[str, Any]) -> float:
        v = e.get("duration_s")
        return float(v) if v is not None else 0.0

    def start(e: dict[str, Any]) -> float:
        v = e.get("start_s")
        return float(v) if v is not None else 0.0

    def qbve_value(e: dict[str, Any]) -> float:
        table = e.get("qbve") or {}
        v = table.get(float(qbve_threshold))
        if v is None:
            v = table.get(str(qbve_threshold))
        return float(v) if v is not None else -1.0

    if sort_by == "qbve":
        key = lambda e: (-qbve_value(e), min_v(e), -dur(e), start(e),
                         e.get("window_index", 0), e.get("frame_start", 0))
    elif sort_by == "min":
        key = lambda e: (min_v(e), -dur(e), start(e),
                         e.get("window_index", 0), e.get("frame_start", 0))
    elif sort_by == "duration":
        key = lambda e: (-dur(e), min_v(e), start(e),
                         e.get("window_index", 0), e.get("frame_start", 0))
    else:
        key = lambda e: (start(e), e.get("window_index", 0),
                         e.get("frame_start", 0))
    return sorted(events, key=key)


def _diagnostics_for_log(log: WindowLog, cfg: DiagConfig,
                         cache: dict[int, dict[str, Any]] | None,
                         video_fps: Any = None) -> dict[str, Any]:
    if cache is not None and log.index in cache:
        return cache[log.index]
    diag = analyze_window_diagnostics(log, cfg, video_fps=video_fps)
    if cache is not None:
        cache[log.index] = diag
    return diag


def build_low_events(logs: Sequence[WindowLog],
                     cfg: DiagConfig | None = None,
                     *, video_fps: Any = None,
                     diagnostics_by_window: dict[int, dict[str, Any]] | None = None,
                     ) -> dict[str, Any]:
    """构造 Top-N 连续低分事件（不跨窗、不混 refine、排除 partial）。"""
    cfg = _cfg(cfg)
    if cfg.event_sort not in EVENT_SORT_MODES:
        raise ValueError(f"unsupported event_sort: {cfg.event_sort!r}")
    cache: dict[int, dict[str, Any]] = (
        dict(diagnostics_by_window) if diagnostics_by_window else {})
    global_events: list[dict[str, Any]] = []
    refine_local: list[dict[str, Any]] = []
    excluded_windows: list[dict[str, Any]] = []
    for log in sorted(logs, key=lambda x: x.index):
        if log.status != STATUS_COMPLETE:
            excluded_windows.append({
                "window_index": log.index,
                "status": log.status,
                "refine": log.refine,
                "reason": log.status,
            })
            continue
        if log.anomalous:
            excluded_windows.append({
                "window_index": log.index,
                "status": log.status,
                "refine": log.refine,
                "reason": "anomalous_duplicate_frame_num",
            })
            continue
        diag = _diagnostics_for_log(log, cfg, cache, video_fps)
        events = build_window_low_events(log, diag, cfg, video_fps=video_fps)
        ev_sorted = sort_low_events(
            events, cfg.event_sort,
            qbve_threshold=QBVE_SORT_THRESHOLD)
        if log.refine:
            refine_local.append({
                "window_index": log.index,
                "is_refine": True,
                "scope": "refine_local",
                "global_eligible": False,
                "event_count": len(ev_sorted),
                "sort_by": cfg.event_sort,
                "events": ev_sorted,
                "top_events": ev_sorted[:max(0, cfg.event_top_n)],
            })
        else:
            global_events.extend(ev_sorted)
    global_events = sort_low_events(
        global_events, cfg.event_sort,
        qbve_threshold=QBVE_SORT_THRESHOLD)
    return {
        "sort_by": cfg.event_sort,
        "sort_rule": EVENT_SORT_RULES[cfg.event_sort],
        "event_threshold": cfg.event_threshold,
        "qbve_thresholds": list(cfg.qbve_thresholds),
        "global_sort_by": cfg.event_sort,
        "global_sort_rule": EVENT_SORT_RULES[cfg.event_sort],
        "refine_sort_by": cfg.event_sort,
        "refine_sort_rule": EVENT_SORT_RULES[cfg.event_sort],
        "global_window_indices": [log.index for log in logs
                                  if log.global_eligible],
        "refine_window_indices": [log.index for log in logs
                                  if log.status == STATUS_COMPLETE
                                  and log.refine],
        "excluded_windows": excluded_windows,
        "global_event_count": len(global_events),
        "global_events": global_events,
        "global_top_events": global_events[:max(0, cfg.event_top_n)],
        "refine_local": refine_local,
        "top_n": cfg.event_top_n,
    }


def iter_all_events(events_result: dict[str, Any]) -> Iterable[tuple[str, dict[str, Any]]]:
    for ev in events_result.get("global_events", []):
        yield "global_uniform", ev
    for block in events_result.get("refine_local", []):
        for ev in block.get("events", []):
            yield "refine_local", ev


def _qbve_column_name(threshold: float) -> str:
    value = float(threshold)
    if value.is_integer():
        return f"qbve_{int(value)}"
    return f"qbve_{value:g}".replace(".", "_")


def events_csv_rows(events_result: dict[str, Any]) -> list[dict[str, Any]]:
    """事件 CSV 行数据（只生成结构，不落盘）。"""
    rows: list[dict[str, Any]] = []
    thresholds = events_result.get("qbve_thresholds") \
        or list(DEFAULT_QBVE_THRESHOLDS)
    sort_by = events_result.get("sort_by", DEFAULT_EVENT_SORT)
    for scope, ev in iter_all_events(events_result):
        row: dict[str, Any] = {
            "event_id": ev.get("event_id"),
            "scope": ev.get("scope", scope),
            "window_index": ev.get("window_index"),
            "is_refine": ev.get("is_refine"),
            "global_eligible": ev.get("global_eligible"),
            "current_sort_by": sort_by,
            "current_sort_rule": events_result.get("sort_rule"),
            "start_s": ev.get("start_s"),
            "end_s": ev.get("end_s"),
            "span_s": ev.get("span_s"),
            "duration_s": ev.get("duration_s"),
            "frame_start": ev.get("frame_start"),
            "frame_end": ev.get("frame_end"),
            "sample_count": ev.get("sample_count"),
            "min_vmaf": ev.get("min_vmaf"),
            "worst_frame_num": ev.get("worst_frame_num"),
            "rolling_1s_at_min": ev.get("rolling_1s_at_min"),
            "rolling_1s_min": ev.get("rolling_1s_min"),
            "primary_label": ev.get("primary_label"),
            "secondary_flags": ";".join(ev.get("secondary_flags") or []),
            "normal_motion_min": ev.get("normal_motion_min"),
            "normal_motion_median": ev.get("normal_motion_median"),
            "observed_min": ev.get("observed_min"),
            "motion_penalty_delta": ev.get("motion_penalty_delta"),
            "insufficient_neighbor_evidence": ev.get(
                "insufficient_neighbor_evidence"),
            "boundary_only": ev.get("boundary_only"),
            "static_only": ev.get("static_only"),
            "forward_repeat_suspect_count": ev.get(
                "forward_repeat_suspect_count"),
            "forward_repeat_suspect_frames": ";".join(
                str(x) for x in ev.get("forward_repeat_suspect_frames") or []),
            "backward_repeat_suspect_count": ev.get(
                "backward_repeat_suspect_count"),
            "backward_repeat_suspect_frames": ";".join(
                str(x) for x in ev.get("backward_repeat_suspect_frames") or []),
            "sad_spike_frames": ";".join(
                str(x) for x in ev.get("sad_spike_frames") or []),
            "comparator_frames": ";".join(
                str(x) for x in ev.get("comparator_frames") or []),
            "evidence_frames": ";".join(
                str(x) for x in ev.get("evidence_frames") or []),
        }
        for t in thresholds:
            row[_qbve_column_name(float(t))] = (
                (ev.get("qbve") or {}).get(float(t)))
        for metric in EVENT_METRIC_KEYS:
            mean_val = (ev.get("metric_means") or {}).get(metric)
            min_val = (ev.get("metric_mins") or {}).get(metric)
            if mean_val is not None:
                row[f"{metric}_mean"] = mean_val
            if min_val is not None:
                row[f"{metric}_min"] = min_val
        for stat_name, key in (("motion2", "motion2"),
                               ("motion_sad", "motion_sad")):
            stats = ev.get(key) or {}
            for field_name in ("mean", "min", "max"):
                if stats.get(field_name) is not None:
                    row[f"{stat_name}_{field_name}"] = stats[field_name]
        rows.append(row)
    return rows


# ---------------------------------------------------------------- 11.2 复核命令
def _default_ffmpeg_bin() -> str:
    try:
        from .tools import FFMPEG
        return FFMPEG
    except Exception:
        return "ffmpeg"


def _default_ffprobe_bin() -> str:
    try:
        from .tools import FFPROBE
        return FFPROBE
    except Exception:
        return "ffprobe"


def validate_relative_log_name(name: str) -> str:
    """复核新 log 必须是独立相对文件名，不能含路径分隔符/驱动器。"""
    if not name or not isinstance(name, str):
        raise ValueError("log name must be a non-empty string")
    if any(ch in name for ch in ("/", "\\", ":", "*", "?", '"', "<", ">", "|")):
        raise ValueError(f"log name must be a relative file name: {name!r}")
    if name in (".", "..") or name.startswith("."):
        raise ValueError(f"invalid log name: {name!r}")
    return name


def _safe_event_token(event_id: Any) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(event_id or "event"))
    token = token.strip("._-") or "event"
    return token


def _windows_cmd(argv: Sequence[str]) -> str:
    return subprocess.list2cmdline([str(x) for x in argv])


def build_recheck_commands(
    events_result: dict[str, Any] | Sequence[dict[str, Any]],
    *,
    video_duration_s: float,
    dist_path: str | Path,
    ref_path: str | Path,
    output_dir: str | Path = "recheck",
    model: str = DEFAULT_VMAF_MODEL,
    config: DiagConfig | None = None,
    events: Sequence[dict[str, Any]] | None = None,
    ffmpeg_bin: str | None = None,
    ffprobe_bin: str | None = None,
    mpdecimate_filter: str | None = None,
) -> dict[str, Any]:
    """生成 1–3 段复核命令数据；只构造/校验字符串，不执行 ffmpeg。"""
    cfg = _cfg(config)
    if events is None:
        if isinstance(events_result, dict):
            src = events_result.get("global_top_events")
            if not src:
                src = events_result.get("global_events") or []
            events = src
        else:
            events = events_result
    events = list(events or [])
    ffmpeg_exe = ffmpeg_bin or _default_ffmpeg_bin()
    ffprobe_exe = ffprobe_bin or _default_ffprobe_bin()
    duration = float(video_duration_s)
    recheck_limit = min(3, max(0, int(cfg.recheck_count)))
    if duration <= 0:
        return {
            "recheck_dir": str(output_dir),
            "recommended_cwd": str(output_dir),
            "video_duration_s": duration,
            "pad_s": cfg.recheck_pad_s,
            "recheck_count": recheck_limit,
            "model": model,
            "commands": [],
            "skipped_events": [],
            "merged_candidates": 0,
        }
    mp_filter = mpdecimate_filter or (
        "mpdecimate=hi=768:lo=320:frac=0.33,showinfo")

    skipped: list[dict[str, Any]] = []
    merged_candidates = 0
    selected: list[dict[str, Any]] = []

    for ev in events:
        if not isinstance(ev, dict):
            skipped.append({"event_id": None, "reason": "invalid_event"})
            continue
        eid = ev.get("event_id")
        if ev.get("boundary_only"):
            skipped.append({"event_id": eid, "reason": "boundary_only"})
            continue
        if ev.get("static_only"):
            skipped.append({"event_id": eid, "reason": "static_only"})
            continue
        if ev.get("start_s") is None or ev.get("end_s") is None:
            skipped.append({"event_id": eid, "reason": "missing_event_time"})
            continue
        ev_start = float(ev["start_s"])
        ev_end = float(ev["end_s"])
        if ev_end < ev_start:
            skipped.append({"event_id": eid, "reason": "invalid_event_range"})
            continue
        seg_start = max(0.0, ev_start - cfg.recheck_pad_s)
        seg_end = min(duration, ev_end + cfg.recheck_pad_s)
        if seg_end <= seg_start:
            skipped.append({"event_id": eid, "reason": "empty_segment"})
            continue
        seg = {
            "start_s": seg_start,
            "end_s": seg_end,
            "duration_s": seg_end - seg_start,
            "primary_event": ev,
            "event_ids": [eid],
        }
        # 完全重叠：新段被已有段包含则并入已有段，不再单独出命令
        contained_in = None
        for existing in selected:
            if (existing["start_s"] <= seg_start + 1e-9
                    and seg_end <= existing["end_s"] + 1e-9):
                contained_in = existing
                break
        if contained_in is not None:
            contained_in["event_ids"].append(eid)
            merged_candidates += 1
            skipped.append({
                "event_id": eid,
                "reason": "fully_overlapped_merged",
                "merged_into": contained_in["primary_event"].get("event_id"),
            })
            continue
        # 新段完全包含已有段：用更大的段替换，保留已有事件依据
        replaced = False
        for idx, existing in enumerate(selected):
            if (seg_start <= existing["start_s"] + 1e-9
                    and existing["end_s"] <= seg_end + 1e-9):
                seg["event_ids"] = list(existing["event_ids"]) + [eid]
                selected[idx] = seg
                merged_candidates += 1
                skipped.append({
                    "event_id": eid,
                    "reason": "fully_overlapped_expanded",
                    "replaces": existing["primary_event"].get("event_id"),
                })
                replaced = True
                break
        if replaced:
            continue
        if len(selected) >= recheck_limit:
            skipped.append({"event_id": eid, "reason": "recheck_count_limit"})
            continue
        selected.append(seg)
        if len(selected) >= recheck_limit:
            # 继续扫描用于收集 skipped 原因，但不再新增段
            pass

    commands: list[dict[str, Any]] = []
    for idx, seg in enumerate(selected, start=1):
        ev = seg["primary_event"]
        token = _safe_event_token(ev.get("event_id") or f"ev{idx}")
        vmaf_log = validate_relative_log_name(
            f"recheck_{idx:02d}_{token}_subsample1.json")
        mp_log = validate_relative_log_name(
            f"recheck_{idx:02d}_{token}_mpdecimate.log")
        pts_log = validate_relative_log_name(
            f"recheck_{idx:02d}_{token}_pts.csv")
        start_str = f"{seg['start_s']:.3f}"
        dur_str = f"{seg['duration_s']:.3f}"
        graph = (
            "[0:v][1:v]libvmaf=log_fmt=json:"
            f"log_path={vmaf_log}:n_subsample=1:model={model}:"
            "feature=name=psnr")
        vmaf_argv = [
            str(ffmpeg_exe), "-hide_banner", "-nostats",
            "-ss", start_str, "-i", str(dist_path),
            "-ss", start_str, "-i", str(ref_path),
            "-lavfi", graph,
            "-t", dur_str,
            "-f", "null", "-",
        ]
        mp_argv = [
            str(ffmpeg_exe), "-hide_banner", "-nostats",
            "-ss", start_str, "-t", dur_str, "-i", str(ref_path),
            "-vf", mp_filter,
            "-an", "-f", "null", "-",
        ]
        ffprobe_argv = [
            str(ffprobe_exe), "-v", "error",
            "-select_streams", "v:0",
            "-read_intervals", f"{start_str}%+{dur_str}",
            "-show_entries", "frame=pts_time",
            "-of", "csv=p=0",
            str(ref_path),
        ]
        mp_shell = (_windows_cmd(mp_argv) + " 2> "
                    + _windows_cmd([mp_log]))
        ffprobe_shell = (_windows_cmd(ffprobe_argv) + " > "
                         + _windows_cmd([pts_log]))
        vmaf_shell = _windows_cmd(vmaf_argv)
        # 防御性校验：禁止 framestep、log 必须相对且不得指向原 win_N.json
        for cmd_text in (vmaf_shell, mp_shell, ffprobe_shell):
            if "framestep" in cmd_text.lower():
                raise ValueError("framestep is forbidden in recheck command")
        if vmaf_log.lower().endswith(".json") and re.fullmatch(
                r"win_\d+\.json", vmaf_log.lower()):
            raise ValueError("recheck must not overwrite original win_N.json")
        commands.append({
            "index": idx,
            "event_id": ev.get("event_id"),
            "event_ids": list(seg["event_ids"]),
            "window_index": ev.get("window_index"),
            "scope": ev.get("scope"),
            "event_start_s": ev.get("start_s"),
            "event_end_s": ev.get("end_s"),
            "event_min_vmaf": ev.get("min_vmaf"),
            "event_primary_label": ev.get("primary_label"),
            "event_basis": {
                "event_id": ev.get("event_id"),
                "window_index": ev.get("window_index"),
                "scope": ev.get("scope"),
                "start_s": ev.get("start_s"),
                "end_s": ev.get("end_s"),
                "min_vmaf": ev.get("min_vmaf"),
                "primary_label": ev.get("primary_label"),
                "secondary_flags": list(ev.get("secondary_flags") or []),
                "normal_motion_min": ev.get("normal_motion_min"),
                "observed_min": ev.get("observed_min"),
            },
            "start_s": seg["start_s"],
            "end_s": seg["end_s"],
            "duration_s": seg["duration_s"],
            "vmaf_log_name": vmaf_log,
            "vmaf_argv": vmaf_argv,
            "vmaf_command": vmaf_shell,
            "mpdecimate_filter": mp_filter,
            "mpdecimate_log_name": mp_log,
            "mpdecimate_argv": mp_argv,
            "mpdecimate_command": mp_shell,
            "ffprobe_pts_log_name": pts_log,
            "ffprobe_argv": ffprobe_argv,
            "ffprobe_command": ffprobe_shell,
            "notes": [
                "复核命令仅生成与校验字符串，不自动执行 ffmpeg。",
                "请在 recommended_cwd（独立 recheck 目录）下执行，log 为相对文件名。",
                "A：subsample=1 VMAF 复核，输入 0=成片(dist)、输入 1=原片(ref)。",
                "B：mpdecimate/showinfo 仅用于相邻帧差筛查，不能当作精确复制证明。",
            ],
        })

    return {
        "recheck_dir": str(output_dir),
        "recommended_cwd": str(output_dir),
        "video_duration_s": duration,
        "pad_s": cfg.recheck_pad_s,
        "recheck_count": recheck_limit,
        "model": model,
        "dist_path": str(dist_path),
        "ref_path": str(ref_path),
        "commands": commands,
        "command_count": len(commands),
        "skipped_events": skipped,
        "merged_candidates": merged_candidates,
    }
