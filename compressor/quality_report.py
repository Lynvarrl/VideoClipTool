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
        pooled = raw_pooled if isinstance(raw_pooled, dict) and raw_pooled else None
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
    """所有窗口都没有 SSIM 日志时，只输出一次输入可用性告警。"""
    if not logs:
        return []
    if any(log.ssim_join is not None for log in logs):
        return []
    return [NO_SSIM_WARNING]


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
