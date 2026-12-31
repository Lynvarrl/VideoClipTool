# -*- coding: utf-8 -*-
"""压缩质量分析：可比性预检 + VMAF 抽样 + SSIM 全量（支持长视频窗口抽样）。

设计要点（详见 docs/quality-plan.md）：

* **严格模式**：分辨率 / 像素格式 / 帧率 / 帧数 / 时间轴 / 色彩参数必须一致。
  阶段 0 不实现缩放评价、HDR、MS-SSIM、多方案对比与曲线。
* **输入顺序锁死**：失真（成片）在前，参考（原始）在后。顺序颠倒不会报错，
  只会得到一个虚高的分数，因此不开放给调用方决定。
* **日志一律写相对文件名 + 进程工作目录**：Windows 绝对路径里的冒号会破坏
  filter 参数解析（实测只有 `E\\\\:/...` 这种双反斜杠转义可用）。
* **VMAF 用 `n_subsample` 抽样**（全帧进滤镜，保持 motion 特征），SSIM 全量；
  禁止用 `framestep` 预抽帧（会让 VMAF 虚高数分）。
* **时间轴判据是「逐帧配对」而不是「间隔均匀」**：录制素材常有丢帧缺口，
  只要两侧时间戳一一对应就可比；一侧均匀、另一侧不均匀才危险（会静默错配）。
* **预检三层**：L1 流级 / L2 逐帧 pts 配对 / L3 内容探针。L3 是**风险探测**而非
  对齐证明：无法确认（画面过于静态）时同样拒绝出分。
* **长视频走窗口抽样**：不跑全片，每个窗口独立预检与评分；原始逐帧数据留在
  workdir，结果对象只带汇总（见 quality_result.py）。
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from . import quality_report as qr
from . import quality_sampling as qs
from . import runlog
from .media import probe_media
from .quality_result import (CheckItem, PrecheckResult, ProbeResult,
                             QualityResult, SsimSummary, VideoSpec,
                             VmafSummary, WindowResult, WorstFrame, parse_rate)
from .tools import CREATE_NO_WINDOW, FFMPEG, FFPROBE

DEFAULT_MODEL = "version=vmaf_v0.6.1"
DEFAULT_N_SUBSAMPLE = 5
WORST_FRAME_COUNT = 5

# 评价模式（分辨率不同怎么办 / 帧率不同怎么办）
COMPARE_STRICT = "strict"
COMPARE_FINAL_VIEW = "final_view"
COMPARE_SAME_RES = "same_res"
COMPARE_FRAME_MATCH = "frame_match"
COMPARE_MODES = (COMPARE_STRICT, COMPARE_FINAL_VIEW, COMPARE_SAME_RES,
                 COMPARE_FRAME_MATCH)
COMPARE_LABELS = {
    COMPARE_STRICT: "严格模式（同分辨率）",
    COMPARE_FINAL_VIEW: "最终观看质量（成片上采样到原始分辨率）",
    COMPARE_SAME_RES: "同分辨率编码质量（原始下采样到成片分辨率）",
    COMPARE_FRAME_MATCH: "帧率对齐评价（参考抽帧到成片帧率）",
}
SCALE_FLAGS = "bicubic"
ASPECT_TOLERANCE = 0.01     # 宽高比差异超过 1% 视为不可比（拉伸会引入无意义损失）

# 帧率对齐评价：只支持「原片帧率是成片的整数倍且更高」的抽帧
FPS_RATIO_TOLERANCE = 0.02  # 整数倍判定容差（2%）
# 严格模式下两侧帧率的相对误差容限：容器时长的小数位舍入会让
# 695 帧 / 11.583s 读成 60.0017fps，与 60fps 只差 0.003%，并不是真的帧率不同
FPS_SAME_TOLERANCE = 5e-4  # 0.05%
# 严格模式下时长的附加容差：与 L2「允许的未配对帧数」保持同一预算
# （少量补帧 / 尾部多一两帧不该在 L1 就被时长一项拦掉）

# 低分区间聚合
LOW_MARGIN = 3.0            # 低于本片中位数这么多分才算「相对偏低」
ABS_LOW_VMAF = 80.0         # 绝对偏低阈值（仅作标注，不参与区间划分）
LOW_RANGE_MAX = 10          # 报告最多列出的区间数

# L3 探针
PROBE_FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)
PROBE_MARGIN = 0.02        # 探针中位数 − 错位基线中位数 的最小可接受差
STATIC_LEVEL = 0.98        # 两者都 ≥ 该值 → 画面过于静态，无法验证对齐
# 帧率对齐评价的邻帧探针：成片同一帧对参考的「同时间网格 / 相邻源帧」五方向比对。
# ±1 个源帧是降帧率取帧相位的自由度（如 ffmpeg fps 滤镜在源首帧非 0 时固定取
# 后一源帧）；±2 及以上、或最好方向在各探针点之间摇摆，都说明帧没有稳定对应，拒绝出分。
NEIGHBOR_OFFSETS = (-2, -1, 0, 1, 2)
NEIGHBOR_ACCEPT_OFFSETS = (-1, 0, 1)
NEIGHBOR_LABELS = {-2: "前二源帧", -1: "前一源帧", 0: "同时间网格帧",
                   1: "后一源帧", 2: "后二源帧"}
NEIGHBOR_FILE_TAG = {-2: "prev2", -1: "prev", 0: "grid", 1: "next", 2: "next2"}
# 某点各方向与最好方向相差 ≤ 该值即视为「该点分辨不出」（60fps 录屏相邻源帧
# 本来就几乎一样、静态画面各方向完全相同，不能把「分不出来」当成「对不上」）。
NEIGHBOR_TIE_EPS = 0.005
# 严格模式（同帧率）的 L3：三方向内容比对 —— 成片同一帧分别对参考的
# 「前一帧 / 同帧 / 后一帧」。看排名不看绝对分：重压缩会把三个方向的 SSIM
# 一起拉低（旧的固定差阈值 p-b≥0.02 会把 cq38 这类重压缩成片误判成时间轴错位），
# 但「成片帧与同时间帧最像」的相对关系不受压缩率影响。
STRICT_PROBE_OFFSETS = (-1, 0, 1)
STRICT_PROBE_FILE_TAG = {-1: "prev", 0: "grid", 1: "next"}
STRICT_PROBE_LABELS = {-1: "参考前一帧", 0: "参考同帧", 1: "参考后一帧"}
# 帧率对齐评价的探针点自适应：先用「关键帧活动度预扫」估计画面变化速度，
# 每个等分时间段取活动度最高的时刻 —— 固定百分比探针可能整体落在静态/慢画面
# 上（60fps 素材那里相邻源帧几乎一模一样，五个方向分辨不出）。
ACTIVITY_SCAN_WIDTH = 320
ACTIVITY_SCAN_HEIGHT = 180
ACTIVITY_SCAN_TIMEOUT_S = 30.0   # 预扫最多等这么久，超时/失败退回等间距探针点
ACTIVITY_EDGE_MARGIN_S = 10.0    # 探针点避开首尾（给 seek / 取帧留余量）

# L2 时间轴配对
PAIR_RATIO_LIMIT = 0.005   # 允许的未配对比例（0.5%）
PAIR_ABS_LIMIT = 2         # 与比例取较大者
GAP_FACTOR = 1.5           # 间隔 > 1.5×帧间隔 记为丢帧缺口（只做备注）
PTS_MARGIN_BACK = 12.0     # 区间读取向前余量：seek 会落在更早的关键帧
PTS_MARGIN_FWD = 25.0      # 向后余量
TAIL_BACK_S = 5.0          # 末段 pts 读取回退秒数（测帧时间轴跨度用，seek 到末段读至文件尾）
VERIFY_WINDOW_COUNT = 5    # 全量模式下的时间轴核对窗口数
VERIFY_WINDOW_DUR = 30.0
PROBE_WINDOW_S = 0.35      # L3 探针取帧窗口：单帧与 framesync 起转不稳，取短窗口

# 并行与线程（跨设备自适应）：
# * libvmaf 的 n_threads 默认 0，是单线程打分；2560×1440@60fps 实测同一 2s 窗口
#   单线程 5.94s → 8 线程 2.37s，12/16 线程不再更快（还和两个解码器抢核）。
#   因此取逻辑核数的一半、上限 8；老版本 ffmpeg 没有 n_threads 选项时自动不加。
# * 同一窗口的 VMAF 与 SSIM 两个进程互相独立，逻辑核数 ≥ 4 时并行跑，否则维持
#   串行（双核/低配设备并发只会互相抢核，反而更慢）。
LIBVMAF_MAX_THREADS = 8
PARALLEL_SCORE_MIN_CPUS = 4

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
HDR_SPACES = {"bt2020", "bt2020nc", "bt2020c"}

_FFMPEG_VERSION: str | None = None
_LIBVMAF: bool | None = None
_LIBVMAF_THREADS: bool | None = None


# ---------------------------------------------------------------- 工具
def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _opt_float(value) -> float | None:
    """同 `_to_float`，但缺失 / `N/A` 时返回 None（用于区分「没有」与 0）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.upper() in ("N/A", "NAN", "UNKNOWN"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_clock_duration(value) -> float:
    """解析 ffprobe 的 `HH:MM:SS.fffffffff` 时长（Matroska 流标签 DURATION）。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    parts = text.split(":")
    if len(parts) != 3:
        return _to_float(text)
    try:
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
    except ValueError:
        return 0.0
    return max(0.0, h * 3600 + m * 60 + s)


def _norm_color(value: str) -> str:
    v = (value or "").strip().lower()
    return "" if v in ("unknown", "unspecified", "n/a") else v


def _pix_fmt_key(spec: VideoSpec) -> tuple[str, str]:
    """像素格式比较键：(基础格式, 有效色彩范围)。

    `yuvj420p` 是「yuv420p + 全范围」的 JPEG 写法（ffmpeg 用 j 前缀表示隐含
    range=pc），采样布局与 yuv420p 完全相同。归一后它与「yuv420p +
    color_range=pc」视为同一种格式，避免同一格式的两种写法被误判为不一致；
    其他格式按原样比较。
    """
    fmt = (spec.pix_fmt or "").strip().lower()
    implied = ""
    if fmt.startswith("yuvj"):
        fmt = "yuv" + fmt[len("yuvj"):]
        implied = "pc"
    return fmt, implied or _norm_color(spec.color_range)


def _frame_interval(spec: VideoSpec) -> float:
    fps = spec.fps
    return 1.0 / fps if fps > 0 else 0.05


def _time_tolerance(spec: VideoSpec) -> float:
    """时间轴容差：半个帧间隔。"""
    return 0.5 * _frame_interval(spec)


def _check_log_name(name: str) -> str:
    """日志名必须是纯文件名：含盘符冒号或路径分隔符都会被 filter 解析破坏。"""
    text = str(name)
    if (not text or ":" in text or "/" in text or "\\" in text
            or text.startswith(".")):
        raise ValueError(f"日志名必须是纯文件名（不含盘符与路径分隔符）：{name!r}")
    return text


def escape_filter_path(path: str) -> str:
    """把 Windows 绝对路径转成 filter 参数里可用的形式。

    实测：`log_path=E:/x` 失败、单引号包裹也失败，只有 `E\\\\:/x`（冒号前两个
    反斜杠）可用。本模块默认用「相对文件名 + 工作目录」，此函数仅在确需绝对
    路径时使用。
    """
    return str(path).replace("\\", "/").replace(":", "\\\\:")


def ffmpeg_version() -> str:
    """本机 ffmpeg 版本首行（结果里必须记录，换版本可能改变分数）。"""
    global _FFMPEG_VERSION
    if _FFMPEG_VERSION is None:
        _FFMPEG_VERSION = ""
        try:
            out = subprocess.run(
                [FFMPEG, "-hide_banner", "-version"], capture_output=True,
                text=True, creationflags=CREATE_NO_WINDOW, encoding="utf-8",
                errors="replace", timeout=20)
            lines = (out.stdout or "").splitlines()
            if lines:
                _FFMPEG_VERSION = lines[0].strip()
        except Exception:  # noqa: BLE001
            _FFMPEG_VERSION = ""
    return _FFMPEG_VERSION


def libvmaf_available() -> bool:
    """本机 ffmpeg 是否带 libvmaf 滤镜（缺失时功能应置灰并说明）。"""
    global _LIBVMAF
    if _LIBVMAF is None:
        _LIBVMAF = False
        try:
            out = subprocess.run(
                [FFMPEG, "-hide_banner", "-filters"], capture_output=True,
                text=True, creationflags=CREATE_NO_WINDOW, encoding="utf-8",
                errors="replace", timeout=20)
            _LIBVMAF = "libvmaf" in (out.stdout or "")
        except Exception:  # noqa: BLE001
            _LIBVMAF = False
    return _LIBVMAF


def libvmaf_threads_supported() -> bool:
    """本机 ffmpeg 的 libvmaf 滤镜是否带 n_threads 选项（旧版本没有）。"""
    global _LIBVMAF_THREADS
    if _LIBVMAF_THREADS is None:
        _LIBVMAF_THREADS = False
        try:
            out = subprocess.run(
                [FFMPEG, "-hide_banner", "-h", "filter=libvmaf"],
                capture_output=True, text=True,
                creationflags=CREATE_NO_WINDOW, encoding="utf-8",
                errors="replace", timeout=20)
            text = (out.stdout or "") + (out.stderr or "")
            _LIBVMAF_THREADS = "n_threads" in text
        except Exception:  # noqa: BLE001
            _LIBVMAF_THREADS = False
    return _LIBVMAF_THREADS


def default_vmaf_threads(cpus: int | None = None) -> int:
    """libvmaf 打分线程数：逻辑核数的一半、上限 8（跨设备自适应）。

    成片与参考的两路解码器也要吃核，所以不给 libvmaf 全核；实测 24 线程机器上
    8 线程与 12 线程持平，小机器按一半线性收缩。
    """
    if cpus is None:
        cpus = os.cpu_count() or 2
    cpus = max(1, int(cpus))
    return max(1, min(LIBVMAF_MAX_THREADS, cpus // 2))


def score_parallel_enabled(cpus: int | None = None) -> bool:
    """是否把同一窗口的 VMAF 与 SSIM 两个评分进程并行执行。"""
    if cpus is None:
        cpus = os.cpu_count() or 1
    return int(cpus) >= PARALLEL_SCORE_MIN_CPUS


# ---------------------------------------------------------------- 缩放评价
def _aspect_ok(ref: VideoSpec, dist: VideoSpec) -> bool:
    """两侧宽高比是否一致（差异 ≤ 1%）。拉伸会引入与压缩无关的损失，必须拒绝。"""
    if not (ref.width and ref.height and dist.width and dist.height):
        return False
    a = ref.width / ref.height
    b = dist.width / dist.height
    return abs(a - b) <= ASPECT_TOLERANCE * max(a, b)


def plan_scale(compare: str, ref: VideoSpec, dist: VideoSpec) -> dict | None:
    """缩放评价要插入的缩放；严格模式或两侧分辨率一致时返回 None。

    * `final_view`：把**成片**上采样到参考分辨率——观众实际看到的画面。
    * `same_res` ：把**参考**下采样到成片分辨率——只评价编码损失，不含放大损失。

    返回 ``{"side": "dist"|"ref", "width", "height", "flags", "from", "to"}``。
    """
    if compare not in (COMPARE_FINAL_VIEW, COMPARE_SAME_RES):
        return None
    if (ref.width, ref.height) == (dist.width, dist.height):
        return None
    if compare == COMPARE_FINAL_VIEW:
        return {"side": "dist", "width": ref.width, "height": ref.height,
                "flags": SCALE_FLAGS,
                "from": f"{dist.width}×{dist.height}",
                "to": f"{ref.width}×{ref.height}"}
    return {"side": "ref", "width": dist.width, "height": dist.height,
            "flags": SCALE_FLAGS,
            "from": f"{ref.width}×{ref.height}",
            "to": f"{dist.width}×{dist.height}"}


def plan_frame_match(compare: str, ref: VideoSpec, dist: VideoSpec) -> dict | None:
    """帧率对齐评价的抽帧方案；非该模式返回 None。

    只支持「原片帧率是成片的整数倍且更高」：把参考按**绝对时间**抽帧到成片帧率
    后再比较，这样测的是编码损失，不含降帧率本身的损失。

    * 非整数倍（60→24、30→24）属于真正的重采样，帧对应关系不确定 → 拒绝；
    * 反向（成片帧率更高，例如插帧到 60）无法给原片造帧 → 拒绝；
    * 两侧帧率一致时无需抽帧（`needed=False`）。
    """
    if compare != COMPARE_FRAME_MATCH:
        return None
    rf, df = ref.fps, dist.fps
    plan = {"ref_fps": rf, "dist_fps": df, "k": 1, "phase": 0,
            "needed": False, "ok": True, "detail": ""}
    if rf <= 0 or df <= 0:
        plan.update(ok=False, detail=(
            f"无法读取帧率（原始 {ref.avg_frame_rate or '未知'}，"
            f"成片 {dist.avg_frame_rate or '未知'}）"))
        return plan
    if abs(rf - df) <= 1e-6:
        plan["detail"] = f"两侧帧率一致（{ref.avg_frame_rate or rf}），无需抽帧"
        return plan
    if rf < df:
        plan.update(ok=False, detail=(
            f"成片帧率 {df:.3f} 高于原始 {rf:.3f}：插帧无法还原原始画面，拒绝出分"))
        return plan
    ratio = rf / df
    k = int(round(ratio))
    if k < 2 or abs(ratio - k) > FPS_RATIO_TOLERANCE * k:
        plan.update(ok=False, detail=(
            f"原始 {rf:.3f} fps 不是成片 {df:.3f} fps 的整数倍（比值 {ratio:.3f}）："
            f"属于重采样，帧对应关系不确定，拒绝出分"))
        return plan
    plan.update(needed=True, k=k, detail=(
        f"原始 {rf:.3f} fps → 成片 {df:.3f} fps（整数倍 {k}）："
        f"参考按绝对时间抽帧到成片帧率后再比较"))
    return plan


def decimate_filter(plan: dict, start: float, phase: int) -> str:
    """时间锚定的抽帧滤镜：只保留「绝对时间落在成片帧率网格、相位为 phase」的参考帧。

    `t` 是 seek 之后的**相对**时间戳（实测 ffmpeg 精确减去了 `-ss` 的值），
    因此加回 `start` 才是文件内绝对时间。用绝对时间而不是帧序号 `n` 锚定，
    是为了窗口（带 seek）与全片（不带 seek）能用同一条规则，且源有丢帧缺口时
    仍然对齐成片的时间网格。相位错了会整体偏移一个源帧间隔，由逐帧配对验证拦下。
    """
    return (f"select='eq(mod(round((t+{max(0.0, float(start)):.6f})"
            f"*{float(plan['ref_fps']):.6f}),{int(plan['k'])}),{int(phase)})'")


def _decim_vf(decim: dict | None, start: float) -> str:
    """把抽帧方案转成当前命令要用的滤镜串（无方案时为空串）。"""
    if not decim:
        return ""
    return decimate_filter(decim, start, int(decim.get("phase", 0)))


def pair_graph(main: str, scale: dict | None = None, decim: str = "",
               ref_offset: int = 0, ref_fps: float = 0.0) -> str:
    """拼 `[0:v][1:v]<main>` 滤镜图；需要时先缩放 / 抽帧对应一侧。

    顺序锁死不变：输入 0 = 失真（成片），输入 1 = 参考（原始）。

    抽帧（帧率对齐评价）时两侧都归一化到同一时间基并各自 setpts=PTS-STARTPTS：
    抽帧后的参考帧与成片网格可能差半个到一个源帧，不同容器的时间基也不同
    （mkv 1/1000、mp4 1/15360、原片 1/16000）。不归零的话 framesync 会按
    时间戳错配/补帧：实测 30fps 成片相位 1 时只出 347 帧、SSIM 0.889，
    归零后 348 帧、SSIM 0.974（按帧序一一配对）。

    `ref_offset`：严格模式三方向探针用，让成片帧去对参考的「前/同/后」
    一帧（逻辑偏移：-1 = 参考前一帧，+1 = 参考后一帧）。两侧 seek 时间保持
    完全一致，只在滤镜图里把参考 PTS 反向平移：要配参考前一帧（offset=-1）
    就把参考延后 +1 帧（``PTS + 1/(fps*TB)``）。不能用「参考单独 seek 平移
    ±1 帧」：ffmpeg 9 的 framesync 在两侧 seek 起点相差几十微秒时会丢掉先到
    一侧的首帧、自动重新对齐成同帧号，平移就被悄悄抵消；显式平移 PTS 才能
    让三个方向真正比到不同的相邻帧。
    """
    if not scale and not decim and not ref_offset:
        return f"[0:v][1:v]{main}"
    parts: list[str] = []
    dist_label, ref_label = "0:v", "1:v"
    if ref_offset and ref_fps > 0:
        parts.append(
            f"[1:v]setpts=PTS+({-int(ref_offset)})/({ref_fps:.6g}*TB)[rs]")
        ref_label = "rs"
    if scale and scale["side"] == "dist":
        w, h, flags = scale["width"], scale["height"], scale["flags"]
        parts.append(f"[{dist_label}]scale={w}:{h}:flags={flags}[s0]")
        dist_label = "s0"
    if decim:
        parts.append(f"[{dist_label}]settb=AVTB,setpts=PTS-STARTPTS[ds]")
        dist_label = "ds"
        parts.append(f"[{ref_label}]{decim},settb=AVTB,setpts=PTS-STARTPTS[d1]")
        ref_label = "d1"
    if scale and scale["side"] == "ref":
        w, h, flags = scale["width"], scale["height"], scale["flags"]
        parts.append(f"[{ref_label}]scale={w}:{h}:flags={flags}[s1]")
        ref_label = "s1"
    parts.append(f"[{dist_label}][{ref_label}]{main}")
    return ";".join(parts)


# ---------------------------------------------------------------- 命令构建
def build_probe_spec_command(path: str) -> list[str]:
    """读一侧规格 + 全片逐帧 pts（`-count_packets` 不解码，但长视频要整文件读）。

    Matroska（mkv / webm）的视频流**没有** stream.duration 字段，时长只在
    stream_tags.DURATION 与 format.duration 里 —— 必须一并请求，否则成片时长
    会读成 0.000s，L1 直接判「时长不一致」。
    """
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries",
        "stream=width,height,pix_fmt,color_range,color_space,color_transfer,"
        "color_primaries,avg_frame_rate,r_frame_rate,start_time,duration,"
        "nb_read_packets:stream_tags=DURATION:format=start_time,duration:"
        "packet=pts_time",
        "-of", "json", str(path),
    ]


def build_spec_command(path: str) -> list[str]:
    """只读流规格（不 count_packets、不导 pts）：长视频也能秒回。"""
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=width,height,pix_fmt,color_range,color_space,color_transfer,"
        "color_primaries,avg_frame_rate,r_frame_rate,start_time,duration:"
        "stream_tags=DURATION:format=start_time,duration",
        "-of", "json", str(path),
    ]


def build_tail_pts_command(path: str, duration: float,
                           back: float = TAIL_BACK_S) -> list[str]:
    """只读文件**末段**的逐帧 pts（时长 ≤ `back` 的短片直接全读），代价极低。

    用途：测「帧时间轴跨度」。容器时长字段口径因容器而异 —— MP4 的
    stream.duration 是样本表（stts）求和，不含合成时间空档；MKV 的 DURATION
    标签是「末帧 pts + 末帧时长」，含空档且按毫秒取整。同一批帧（实测 695 帧
    60fps、末帧前有 0.05s 空档）在 MP4 里读 11.583s、在 MKV 里读 11.650s，
    差 67ms，不是画面差异。逐帧 pts 不受容器记账口径影响：两边跨度都是 11.617s。

    只有起点 > 0 才加 `-read_intervals "{start}%"`（只给起点 = 从该处读至文件尾）：
    起点为 0 的区间（`"0.000%"`）在起始时间非 0 的 MP4 上实测偶发返回空包列表
    （同一文件重复跑时好时坏），短片直接全读既便宜又稳定。
    """
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0"]
    start = float(duration) - max(1.0, float(back))
    if start > 0:
        cmd += ["-read_intervals", f"{start:.3f}%"]
    cmd += ["-show_entries", "packet=pts_time", "-of", "json", str(path)]
    return cmd


def build_window_pts_command(path: str, start: float, dur: float) -> list[str]:
    """读取窗口附近的逐帧 pts（带余量，调用方必须按绝对时间过滤）。"""
    lo = max(0.0, float(start) - PTS_MARGIN_BACK)
    span = float(dur) + PTS_MARGIN_BACK + PTS_MARGIN_FWD
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-read_intervals", f"{lo:.3f}%+{span:.3f}",
        "-show_entries", "packet=pts_time", "-of", "json", str(path),
    ]


def _vmaf_thread_option(threads: int | None) -> str:
    """libvmaf 的 n_threads 选项片段；None 用设备自适应默认值，0 表示不加。"""
    t = default_vmaf_threads() if threads is None else int(threads)
    return f":n_threads={t}" if t > 0 else ""


def build_vmaf_command(dist: str, ref: str, log_name: str = "vmaf.json",
                       n_subsample: int = DEFAULT_N_SUBSAMPLE,
                       model: str = DEFAULT_MODEL,
                       with_progress: bool = False,
                       scale: dict | None = None,
                       decim: dict | None = None,
                       threads: int | None = None) -> list[str]:
    """全片 VMAF + PSNR 一次跑完。

    顺序锁死：第一个输入是失真（成片），第二个是参考（原始）。
    """
    log_name = _check_log_name(log_name)
    main = (f"libvmaf=log_fmt=json:log_path={log_name}"
            f":n_subsample={int(n_subsample)}{_vmaf_thread_option(threads)}"
            f":model={model}:feature=name=psnr")
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if with_progress:
        cmd += ["-progress", "pipe:1"]
    cmd += ["-i", str(dist), "-i", str(ref),
            "-lavfi", pair_graph(main, scale, _decim_vf(decim, 0.0))]
    if decim:
        cmd += ["-fps_mode", "passthrough"]   # 抽帧后禁止输出端补帧/丢帧
    cmd += ["-f", "null", "-"]
    return cmd


def build_window_vmaf_command(dist: str, ref: str, start: float, dur: float,
                              log_name: str,
                              n_subsample: int = DEFAULT_N_SUBSAMPLE,
                              model: str = DEFAULT_MODEL,
                              with_progress: bool = False,
                              scale: dict | None = None,
                              decim: dict | None = None,
                              threads: int | None = None) -> list[str]:
    """窗口 VMAF：两侧 accurate seek 到同一时间点，只评 `dur` 秒。"""
    log_name = _check_log_name(log_name)
    main = (f"libvmaf=log_fmt=json:log_path={log_name}"
            f":n_subsample={int(n_subsample)}{_vmaf_thread_option(threads)}"
            f":model={model}:feature=name=psnr")
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if with_progress:
        cmd += ["-progress", "pipe:1"]
    cmd += ["-ss", f"{max(0.0, float(start)):.3f}", "-i", str(dist),
            "-ss", f"{max(0.0, float(start)):.3f}", "-i", str(ref),
            "-lavfi", pair_graph(main, scale, _decim_vf(decim, start)),
            "-t", f"{max(0.0, float(dur)):.3f}"]
    if decim:
        cmd += ["-fps_mode", "passthrough"]
    cmd += ["-f", "null", "-"]
    return cmd


def build_ssim_command(dist: str, ref: str, log_name: str = "ssim.log",
                       with_progress: bool = False,
                       scale: dict | None = None,
                       decim: dict | None = None) -> list[str]:
    """SSIM 全量（成本约为 VMAF 的 1/9，不抽样）。"""
    log_name = _check_log_name(log_name)
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if with_progress:
        cmd += ["-progress", "pipe:1"]
    cmd += ["-i", str(dist), "-i", str(ref),
            "-lavfi", pair_graph(f"ssim=stats_file={log_name}", scale,
                                 _decim_vf(decim, 0.0))]
    if decim:
        cmd += ["-fps_mode", "passthrough"]
    cmd += ["-f", "null", "-"]
    return cmd


def build_window_ssim_command(dist: str, ref: str, start: float, dur: float,
                              log_name: str,
                              with_progress: bool = False,
                              scale: dict | None = None,
                              decim: dict | None = None) -> list[str]:
    """窗口 SSIM（全量逐帧，不抽样）。"""
    log_name = _check_log_name(log_name)
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if with_progress:
        cmd += ["-progress", "pipe:1"]
    cmd += ["-ss", f"{max(0.0, float(start)):.3f}", "-i", str(dist),
            "-ss", f"{max(0.0, float(start)):.3f}", "-i", str(ref),
            "-lavfi", pair_graph(f"ssim=stats_file={log_name}", scale,
                                 _decim_vf(decim, start)),
            "-t", f"{max(0.0, float(dur)):.3f}"]
    if decim:
        cmd += ["-fps_mode", "passthrough"]
    cmd += ["-f", "null", "-"]
    return cmd


def build_probe_command(dist: str, ref: str, t: float,
                        log_name: str,
                        scale: dict | None = None,
                        decim: dict | None = None,
                        ref_offset: int = 0,
                        ref_fps: float = 0.0) -> list[str]:
    """L3 探针：两边 seek 到同一时间点，取短窗口逐帧算 SSIM。

    不用 `-frames:v 1` 只取一帧：ffmpeg 9 的 framesync 在两侧时间基 / 像素
    格式不同时（如 mkv 1/1000 对 mp4 1/16000、yuv420p 对 yuvj420p）单帧就
    退出会来不及配对，日志为空但退出码仍是 0 —— 探针被记为「未取得有效
    分数」而整次分析拒绝出分。给一个短窗口（`PROBE_WINDOW_S`）让 framesync
    起转，日志里第一对就是最早对齐的帧；`parse_probe_score` 取第一行不变。
    抽帧（`decim`，仅帧率对齐的退化路径）仍只取一帧：抽帧后窗口内不一定
    选中帧。

    `ref_offset` / `ref_fps`：严格模式三方向比对用。两侧仍 seek 到同一个
    `t`，只在滤镜图里按 ``ref_offset`` 把参考相对成片平移（-1 = 成片帧对
    参考前一帧，+1 = 对参考后一帧，见 `pair_graph`）。
    """
    log_name = _check_log_name(log_name)
    ts = f"{max(0.0, float(t)):.4f}"
    cmd = [FFMPEG, "-hide_banner", "-nostats",
           "-ss", ts, "-i", str(dist), "-ss", ts, "-i", str(ref),
           "-lavfi", pair_graph(f"ssim=stats_file={log_name}", scale,
                                _decim_vf(decim, t),
                                ref_offset=(0 if decim else ref_offset),
                                ref_fps=ref_fps)]
    if decim:
        cmd += ["-frames:v", "1", "-fps_mode", "passthrough"]
    else:
        cmd += ["-t", f"{PROBE_WINDOW_S:.2f}"]
    cmd += ["-f", "null", "-"]
    return cmd


def build_baseline_command(ref: str, t: float, log_name: str,
                           decim: dict | None = None) -> list[str]:
    """L3 基线：参考自身「错位一帧」的 SSIM，作为该内容的错位参照。

    用单次 seek + split/trim 取相邻两帧，避免两次 seek 落在不同帧边界上。
    帧率对齐评价下「相邻」指**抽帧后**的相邻帧（相隔 k 个源帧）。
    """
    log_name = _check_log_name(log_name)
    ts = f"{max(0.0, float(t)):.4f}"
    vf = _decim_vf(decim, t)
    head, src = (f"[0:v]{vf}[d];", "[d]") if vf else ("", "[0:v]")
    lavfi = (f"{head}{src}split[a][b];[a]trim=end_frame=1[x];"
             "[b]trim=start_frame=1:end_frame=2[y];"
             f"[x][y]ssim=stats_file={log_name}")
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-ss", ts, "-i", str(ref),
           "-lavfi", lavfi, "-frames:v", "1"]
    if vf:
        cmd += ["-fps_mode", "passthrough"]
    cmd += ["-f", "null", "-"]
    return cmd


def build_probe_calib_command(dist: str, seek: float) -> list[str]:
    """L3 邻帧探针的校准步：测出成片在 ``seek`` 处**实际落到哪一帧**。

    读 stdout 的 framecrc（`-an` 只保留视频流）：`-ss` 之后 ffmpeg 会把输出
    时间戳减去 seek 值，所以首帧 pts 是相对量；`-enc_time_base 1/1000000`
    把输出时间基固定到微秒（默认会量化到 1/帧率，精度不够分辨落点帧）。
    滤镜里的 `settb=AVTB` 让帧时间戳先归一到 AV_TIME_BASE 再交给输出端。
    """
    return [FFMPEG, "-hide_banner", "-nostats",
            "-ss", f"{max(0.0, float(seek)):.6f}", "-i", str(dist),
            "-frames:v", "1", "-an",
            "-vf", "settb=AVTB",
            "-enc_time_base", "1/1000000",
            "-f", "framecrc", "-"]


def build_neighbor_probe_command(dist: str, ref: str, d_seek: float,
                                 r_seek: float, log_name: str) -> list[str]:
    """L3 邻帧探针（帧率对齐评价专用）：成片与参考各取 seek 处的**一帧**算 SSIM。

    seek 点由调用方给定（不再共用同一个 t）：

    * 成片侧 ``d_seek`` = 探针时间 − 半个成片帧间隔（中点 seek）；
    * 参考侧 ``r_seek`` 由校准步得到成片落点帧序号 j 后换算：
      ``ref.start_time + (k×j + offset)/ref.fps − 0.5/ref.fps``，
      offset ∈ NEIGHBOR_OFFSETS。不能两侧用同一个 t：ffmpeg CLI 会先减去
      容器 format.start_time，无音轨 mkv 与有音轨 mp4 的起始偏移不同，
      同一个 t 在两侧会落到错开一帧的位置（实测 mkv 上整体误判 +1）。

    * 两侧都用中点 seek（目标帧时间 − 半个帧间隔），避免四舍五入跳过目标帧；
    * 两侧各自 `settb=AVTB,setpts=PTS-STARTPTS`，强制 framesync 按帧序配对
      第一帧，不受两侧 seek 后相对时间戳不一致的影响；
    * 不加抽帧滤镜：要的就是参考的原始相邻源帧。
    """
    log_name = _check_log_name(log_name)
    lavfi = ("[0:v]settb=AVTB,setpts=PTS-STARTPTS[d];"
             "[1:v]settb=AVTB,setpts=PTS-STARTPTS[r];"
             f"[d][r]ssim=stats_file={log_name}")
    return [FFMPEG, "-hide_banner", "-nostats",
            "-ss", f"{max(0.0, float(d_seek)):.6f}", "-i", str(dist),
            "-ss", f"{max(0.0, float(r_seek)):.6f}", "-i", str(ref),
            "-lavfi", lavfi, "-frames:v", "1", "-f", "null", "-"]


def first_frame_offset(spec: VideoSpec) -> float:
    """首帧在 ffmpeg CLI 滤镜时间轴上的位置（= start_time − format.start_time）。

    ffmpeg 读入带 `-ss` 的文件时会把所有时间戳减去 format.start_time。有音轨
    且音轨从 0 起的文件该项为 0；无音轨（或音轨晚于视频）的 mkv 该项是视频
    起点本身。校准落点帧序号必须减去它，否则 j 会整体偏 1。
    """
    st = spec.start_time or 0.0
    return max(0.0, st - (spec.format_start_time or 0.0))


def source_frame_phase(ref: VideoSpec, index: int, k: int) -> int:
    """参考第 index 个源帧会被抽帧滤镜的哪个相位选中。

    与 `decimate_filter` 同一规则：滤镜看到的相对时间 t 是「流内时间 −
    format.start_time」，select 判 `round((t + seek) × fps) mod k`，加回 seek
    后 = `first_frame_offset(ref) + index / fps`，乘 fps 再四舍五入。
    """
    k = max(1, int(k))
    pos = first_frame_offset(ref) * (ref.fps or 0.0) + int(index)
    return int(math.floor(pos + 0.5)) % k


def time_phase_frame_index(ref: VideoSpec, k: int, j_land: int,
                           dist: VideoSpec | None, ts_phase: int) -> int | None:
    """成片第 j_land 帧那个绝对时间点，参考侧最接近的源帧序号（不限相位）。

    用两侧 start_time + 帧序号 / fps 换算绝对时间（与 `decimate_filter` 按
    绝对时间选帧一致），再从四舍五入值往两边找离绝对时间最近的帧。
    """
    if dist is None or dist.fps <= 0 or ref.fps <= 0:
        return None
    t_dist = (dist.start_time or 0.0) + int(j_land) / dist.fps
    i0 = int(round((t_dist - (ref.start_time or 0.0)) * ref.fps))
    return max(0, i0)


def neighbor_base_index(ref: VideoSpec, k: int, j_land: int,
                        dist: VideoSpec | None, ts_phase: int) -> int:
    """探针「0 方向」的参考源帧序号：时间相位 ts_phase 在成片第 j_land 帧处
    实际选中的那一帧（评分时真正会和成片这一帧比的那一帧）。

    不能直接写 k×j_land：抽帧滤镜按**绝对时间**选帧，两侧首帧起点差半个源帧
    时（实测 mkv 原片 start_time 0.021 / 成片 0.033），k×j_land 会落到另一个
    相位上 —— 探针报出的「+1」其实是时间相位早已选对的帧，按它换相位反而会
    把对的相位翻错。
    """
    k = max(1, int(k))
    i0 = time_phase_frame_index(ref, k, j_land, dist, ts_phase)
    if i0 is None:
        return k * int(j_land)
    t_dist = (dist.start_time or 0.0) + int(j_land) / dist.fps
    need = int(ts_phase) % k
    best: int | None = None
    best_dt = 0.0
    for d in (-1, 0, 1, -2, 2):
        idx = i0 + d
        if idx < 0 or source_frame_phase(ref, idx, k) != need:
            continue
        dt = abs((ref.start_time or 0.0) + idx / ref.fps - t_dist)
        if best is None or dt < best_dt - 1e-9:
            best, best_dt = idx, dt
    if best is None:                     # 理论上不会发生：每 k 帧必有一个目标相位
        return i0
    return best


def neighbor_ref_seek(ref: VideoSpec, base_index: int, offset: int) -> float:
    """探针某方向（参考源帧序号 = base_index + offset）的中点 seek 时间。

    源帧序号按 `流起始 start_time + 序号 / fps` 计（首帧序号 0），再减半个
    源帧间隔做中点 seek；结果夹到 ≥ 0。base_index 见 `neighbor_base_index`。
    """
    r_int = (1.0 / ref.fps) if ref.fps > 0 else 0.0
    idx = int(base_index) + int(offset)
    return max(0.0, round((ref.start_time or 0.0) + idx * r_int - r_int / 2.0, 6))


def calibration_frame(text: str, seek: float, first_offset: float,
                      dist_fps: float) -> int | None:
    """从校准步的 framecrc 输出算出成片落点帧序号 j（相对成片视频首帧）。

    framecrc 的 pts 是**相对 -ss 的秒数**（微秒精度，见 build_probe_calib_command），
    加回 seek 得 ffmpeg 滤镜时间轴上的绝对时间，再减首帧偏移 first_offset，
    乘成片帧率四舍五入即帧序号。读不到 pts 或帧率未知时返回 None（不猜）。
    """
    pts = parse_framecrc_pts(text)
    if not pts or dist_fps <= 0:
        return None
    abs_t = max(0.0, float(seek)) + pts[0]
    return int(round(max(0.0, abs_t - first_offset) * dist_fps))


def build_frame_pts_command(path: str, start: float = 0.0,
                            dur: float | None = None,
                            vf: str = "") -> list[str]:
    """读取一侧在窗口内**实际输出**的逐帧时间戳（framecrc，写 stdout）。

    与评分命令用同样的 `-ss` / `-t` / 抽帧滤镜，因此验证的就是评分时真正会被
    配对的帧；两侧都走这条命令，时间戳同为「相对 seek 点」，配对不依赖任何
    关于容器时间基或偏移的假设。

    `settb=AVTB` + `-enc_time_base 1/1000000` 固定微秒时间基：不加的话
    framecrc 会把 `-ss` 之后的相对时间戳量化到各流自己的 1/帧率 时间基
    （原片 1/60、成片 1/30），误差可达 ±16.7ms，超过半个源帧的容差 8.3ms；
    能不能配上就变成看 seek 落在网格哪个位置 —— 实测同一相位在一个窗口
    150/150 全配上、在另一个窗口 0/150 全配不上。
    """
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if float(start) > 0:
        cmd += ["-ss", f"{max(0.0, float(start)):.3f}"]
    cmd += ["-i", str(path)]
    vf_all = ",".join(part for part in (vf, "settb=AVTB") if part)
    cmd += ["-vf", vf_all]
    if dur is not None:
        cmd += ["-t", f"{max(0.0, float(dur)):.3f}"]
    cmd += ["-fps_mode", "passthrough", "-an",
            "-enc_time_base", "1/1000000", "-f", "framecrc", "-"]
    return cmd


# ---------------------------------------------------------------- 解析
def parse_probe_output(path: str, text: str) -> tuple[VideoSpec, list[float]]:
    """解析规格命令（`build_probe_spec_command` / `build_spec_command`）的输出。

    时长取值顺序：stream.duration（MP4 / TS 等）→ stream_tags.DURATION
    （Matroska 流标签）→ format.duration（容器兜底）。MKV / WebM 的视频流
    没有 duration 字段，只看 stream.duration 会把成片时长读成 0。
    `format.duration` 含音轨尾部、口径比视频流略大，所以只作最后兜底。
    """
    data = json.loads(text or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise ValueError("未找到视频流")
    st = streams[0]
    fmt = data.get("format") or {}
    tags = {str(k).upper(): v for k, v in (st.get("tags") or {}).items()}
    start_time = _opt_float(st.get("start_time"))
    if start_time is None:
        start_time = _to_float(fmt.get("start_time"))
    duration = _opt_float(st.get("duration"))
    if not duration or duration <= 0:
        duration = parse_clock_duration(tags.get("DURATION"))
    if duration <= 0:
        duration = max(0.0, _to_float(fmt.get("duration")))
    spec = VideoSpec(
        path=str(path),
        width=int(st.get("width", 0) or 0),
        height=int(st.get("height", 0) or 0),
        pix_fmt=st.get("pix_fmt", "") or "",
        color_range=st.get("color_range", "") or "",
        color_space=st.get("color_space", "") or "",
        color_transfer=st.get("color_transfer", "") or "",
        color_primaries=st.get("color_primaries", "") or "",
        avg_frame_rate=st.get("avg_frame_rate", "") or "",
        r_frame_rate=st.get("r_frame_rate", "") or "",
        start_time=start_time,
        duration=duration,
        frame_count=int(st.get("nb_read_packets", 0) or 0),
        format_start_time=_to_float(fmt.get("start_time")),
    )
    avg, r = parse_rate(spec.avg_frame_rate), parse_rate(spec.r_frame_rate)
    spec.is_vfr = bool(avg and r and abs(avg - r) > 1e-3 * max(avg, r))
    spec.is_hdr = (spec.color_transfer.strip().lower() in HDR_TRANSFERS
                   or spec.color_space.strip().lower() in HDR_SPACES)
    pts = sorted(_to_float(p.get("pts_time"))
                 for p in (data.get("packets") or [])
                 if p.get("pts_time") is not None)
    return spec, pts


def parse_window_pts(text: str, start: float, dur: float,
                     tol: float) -> list[float]:
    """解析区间 pts，并**按绝对时间过滤**到 [start, start+dur]。

    实测教训：`-read_intervals` 的 seek 落在更早的关键帧，两侧文件落点不同
    （同一 start，源从 start-0.6s 读起、成片从 start-4.5s 读起）。不过滤直接
    比较会得出「成片补帧、帧数不同」这种完全错误的结论。
    """
    data = json.loads(text or "{}")
    lo, hi = start - tol, start + dur + tol
    vals = sorted(_to_float(p.get("pts_time"))
                  for p in (data.get("packets") or [])
                  if p.get("pts_time") is not None)
    return [v for v in vals if lo <= v <= hi]


def parse_pts_json(text: str) -> list[float]:
    """解析 ffprobe `packet=pts_time` 的 JSON 输出，返回升序时间戳（跳过缺失项）。"""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    vals = [_to_float(p.get("pts_time"))
            for p in (data.get("packets") or [])
            if isinstance(p, dict) and p.get("pts_time") is not None]
    return sorted(vals)


def timeline_duration_from_last_pts(spec: VideoSpec, pts: list[float]) -> float:
    """由末段逐帧 pts 求帧时间轴跨度 = 末帧 pts + 一帧时长 − 首帧起点。

    取 ``pts[-1]`` 而不是 ``pts[0]``：末段读取（`build_tail_pts_command`）是
    seek 到关键帧后读至文件尾，``pts[0]`` 落在文件中段，不是首帧；首帧起点用
    流规格里的 ``start_time``。读不到帧、帧率未知或跨度非正时返回 0（调用方
    退回容器时长，不猜）。
    """
    if not pts or spec.fps <= 0:
        return 0.0
    interval = 1.0 / spec.fps
    span = pts[-1] + interval - max(0.0, spec.start_time or 0.0)
    return span if span > 0 else 0.0


def parse_framecrc_pts(text: str) -> list[float]:
    """解析 `build_frame_pts_command` 的 framecrc 输出，返回按秒计的时间戳（升序）。

    输出形如::

        #tb 0: 1/60
        0,          2,          2,        1,    86400, 0x7e185d4f

    字段依次是 流序号 / dts / pts / duration / size / crc；时间基取 `#tb` 行。
    读不到时间基时返回空列表（调用方按「无法验证」处理，不猜）。
    """
    tb_num = tb_den = 0
    pts: list[float] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("#tb"):
            m = re.match(r"#tb\s+\d+:\s*(-?\d+)/(-?\d+)", line)
            if m:
                tb_num, tb_den = int(m.group(1)), int(m.group(2))
            continue
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            pts.append(int(parts[2]))
        except ValueError:
            continue
    if not tb_num or not tb_den:
        return []
    return sorted(p * tb_num / tb_den for p in pts)


def load_vmaf_frames(path: str) -> list[tuple[int, float]]:
    """按需读取逐帧 (frameNum, vmaf)。仅供曲线/低分区间使用，不放进结果对象。

    经 `quality_report` 安全解析：语法完整但缺 pooled 的 partial 仍返回已解析
    帧；无法救援的 invalid 按旧行为抛 ValueError。
    """
    return qr.load_vmaf_frames_safe(path)


def parse_vmaf_json(path: str, model: str = DEFAULT_MODEL,
                    n_subsample: int = DEFAULT_N_SUBSAMPLE
                    ) -> tuple[VmafSummary, list[tuple[int, float]]]:
    """解析 libvmaf 的 JSON：汇总 + 逐帧 (frameNum, vmaf)。

    注意：JSON 顶层的 `fps` 是 libvmaf 内部处理速率，**不是视频帧率**，
    时间点换算必须用参考流规格里的帧率。窗口模式下 `frameNum` 是窗口内局部序号。

    安全解析：完整 JSON 为 complete；截断可救援或缺/损 `pooled_metrics`
    为 partial（汇总带 `partial=True` 元数据，调用方不得纳入全局统计）；
    完全不可解析抛 ValueError。
    """
    log = qr.parse_vmaf_file(path)
    if log.status == qr.STATUS_INVALID:
        raise ValueError("；".join(log.warnings) or "VMAF JSON 无法解析")
    frames = [(fr.frame_num, fr.canonical["vmaf"])
              for fr in log.frames if fr.has_vmaf]
    if not frames:
        raise ValueError("VMAF JSON 中没有有效的 vmaf 评分点")
    values = [v for _, v in frames]
    pooled = log.pooled_metrics if isinstance(log.pooled_metrics, dict) else {}
    vmaf_pool = pooled.get("vmaf") if isinstance(pooled.get("vmaf"), dict) else {}
    psnr_pool = pooled.get("psnr_y") if isinstance(pooled.get("psnr_y"), dict) else {}
    frame_mean = sum(values) / len(values)
    hmean, _n_pos, _n_nonpos = qr.harmonic_mean_rules(values)
    frame_psnr = [fr.canonical["psnr_y"] for fr in log.frames
                  if "psnr_y" in fr.canonical]
    summary = VmafSummary(
        model=model,
        n_subsample=int(n_subsample),
        frames_scored=len(frames),
        mean=_to_float(vmaf_pool.get("mean"), frame_mean)
        if vmaf_pool.get("mean") is not None else frame_mean,
        minimum=_to_float(vmaf_pool.get("min"), min(values))
        if vmaf_pool.get("min") is not None else min(values),
        maximum=_to_float(vmaf_pool.get("max"), max(values))
        if vmaf_pool.get("max") is not None else max(values),
        harmonic_mean=(
            _to_float(vmaf_pool.get("harmonic_mean"),
                      _to_float(vmaf_pool.get("mean"), frame_mean))
            if vmaf_pool else (hmean if hmean is not None else 0.0)),
        p5=percentile(values, 0.05),
        psnr_y_mean=(
            _to_float(psnr_pool.get("mean"))
            if psnr_pool.get("mean") is not None
            else (sum(frame_psnr) / len(frame_psnr) if frame_psnr else None)),
        libvmaf_version=str(log.version or ""),
        partial=(log.status == qr.STATUS_PARTIAL),
        parse_status=log.status,
        frame_num_first=log.first_frame_num,
        frame_num_last=log.last_frame_num,
        rescued_frames=len(frames) if log.rescued else 0,
        duplicate_frames=log.duplicate_count,
        nonfinite_values=log.nonfinite_count,
        libvmaf_fps=log.libvmaf_fps,
        available_fields=list(log.available_fields),
        parse_warnings=list(log.warnings),
    )
    return summary, frames


def parse_ssim_log(path: str) -> SsimSummary:
    """解析 ssim 的 stats_file（每行 `n:1 Y:.. U:.. V:.. All:.. (..)`）。"""
    log = qr.parse_ssim_file(path)
    rows = log.rows
    if not rows:
        raise ValueError("SSIM 日志中没有可解析的帧数据")
    ys = [r.y for r in rows if r.y is not None]
    alls = [r.all for r in rows]
    return SsimSummary(frames=len(alls),
                       mean_all=sum(alls) / len(alls),
                       mean_y=sum(ys) / len(ys) if ys else 0.0,
                       minimum_all=min(alls))


def parse_probe_score(path: str | Path) -> float | None:
    """读取探针/基线日志里的第一条 All 值；没有则返回 None。"""
    p = Path(path)
    if not p.is_file():
        return None
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.search(r"All:([0-9.]+)", line)
        if m:
            return float(m.group(1))
    return None


# ---------------------------------------------------------------- 统计
def percentile(values: list[float], q: float) -> float:
    """最近秩分位数（q=0.05 即 5% 分位）。"""
    if not values:
        return 0.0
    s = sorted(values)
    k = max(1, math.ceil(q * len(s)))
    return s[min(k, len(s)) - 1]


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def pick_worst_frames(frames: list[tuple[int, float]], fps: float,
                      count: int = WORST_FRAME_COUNT) -> list[WorstFrame]:
    """取分数最低的若干帧；时间点 = frameNum / fps（frames 没有 pts）。"""
    ranked = sorted(frames, key=lambda it: it[1])[:max(0, int(count))]
    return [WorstFrame(time_s=(num / fps if fps > 0 else 0.0),
                       frame_num=num, score=score)
            for num, score in ranked]


def probe_times(spec: VideoSpec) -> list[float]:
    """在时长上均匀取几个时间点（避开首尾各两帧）。"""
    if spec.duration <= 0:
        return []
    step = _frame_interval(spec)
    limit = max(0.0, spec.duration - 2 * step)
    return [min(limit, max(0.0, spec.duration * f))
            for f in PROBE_FRACTIONS]


def build_activity_scan_command(path: str) -> list[str]:
    """画面活动度预扫命令：只解关键帧（`-skip_frame nokey`，长视频 1~2s），
    缩到 320×180 灰度，相邻采样帧做差取 signalstats 的 YAVG 均值作为活动度
    （越大 = 画面变化越大 = 越容易分辨相邻源帧）。metadata=print 输出在 stderr。
    """
    vf = (f"scale={ACTIVITY_SCAN_WIDTH}:{ACTIVITY_SCAN_HEIGHT}:flags=bilinear,"
          "format=gray,tblend=all_mode=difference,signalstats,"
          "metadata=print:key=lavfi.signalstats.YAVG")
    return [FFMPEG, "-hide_banner", "-nostats", "-skip_frame", "nokey",
            "-i", str(path), "-an", "-sn", "-dn", "-vf", vf,
            "-f", "null", "-"]


def parse_activity_output(text: str) -> list[tuple[float, float]]:
    """解析 metadata=print 输出为 [(pts_time, YAVG)]（按输出顺序）。"""
    out: list[tuple[float, float]] = []
    cur: float | None = None
    for line in (text or "").splitlines():
        m = re.search(r"pts_time:\s*([-+0-9.eE]+)", line)
        if m:
            try:
                cur = float(m.group(1))
            except ValueError:
                cur = None
            continue
        if cur is not None and "lavfi.signalstats.YAVG=" in line:
            try:
                val = float(line.split("YAVG=", 1)[1].strip())
            except ValueError:
                val = None
            if val is not None and math.isfinite(val) and math.isfinite(cur):
                out.append((cur, val))
            cur = None
    return out


def plan_probe_times(samples: list[tuple[float, float]], duration: float,
                     count: int = len(PROBE_FRACTIONS),
                     margin: float | None = None) -> list[float]:
    """从活动度采样里挑探针时间点：把时间轴等分成 count 段，每段取活动度
    最高的采样点（并列取最早）。既覆盖全片，又尽量落在画面变化大的时刻。

    探针点避开首尾 margin；任一段没有采样时返回 []（调用方退回等间距
    `probe_times`，不猜）。
    """
    if duration <= 0 or count <= 0 or not samples:
        return []
    if margin is None:
        margin = min(ACTIVITY_EDGE_MARGIN_S, duration * 0.05)
    lo = max(0.0, float(margin))
    hi = duration - lo
    if hi <= lo:
        return []
    span = (hi - lo) / count
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(count)]
    for t, a in samples:
        try:
            tf, af = float(t), float(a)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(tf) and math.isfinite(af)) or af < 0:
            continue
        if tf < lo or tf > hi:
            continue
        b = int((tf - lo) / span)
        if b >= count:
            b = count - 1
        buckets[b].append((tf, af))
    if any(not bucket for bucket in buckets):
        return []
    picks: list[float] = []
    for bucket in buckets:
        best_t, best_a = bucket[0]
        for t, a in bucket[1:]:
            if a > best_a + 1e-12:
                best_t, best_a = t, a
        picks.append(round(best_t, 3))
    return sorted(picks)


def scan_activity(path: str, spec: VideoSpec,
                  workdir: str | Path | None = None,
                  timeout: float = ACTIVITY_SCAN_TIMEOUT_S
                  ) -> tuple[list[tuple[float, float]], dict]:
    """跑活动度预扫并解析。任何失败（ffmpeg 不支持 skip_frame / 超时 / 无样本）
    都不抛异常：返回 ([], {"reason": ...})，调用方退回等间距探针点。"""
    meta: dict = {"points": 0, "reason": "", "elapsed_s": 0.0}
    if not FFMPEG:
        meta["reason"] = "未找到 ffmpeg"
        return [], meta
    t0 = time.time()
    try:
        code, _out, err = _run(build_activity_scan_command(path), cwd=workdir,
                               timeout=timeout)
    except Exception as e:  # noqa: BLE001
        meta["reason"] = f"预扫未完成：{e}"
        return [], meta
    meta["elapsed_s"] = round(time.time() - t0, 2)
    if code != 0:
        meta["reason"] = f"预扫退出码 {code}"
        return [], meta
    shift = float(spec.format_start_time or 0.0)
    hi = (spec.duration + 0.5) if spec.duration > 0 else math.inf
    samples = [(round(t + shift, 3), a) for t, a in parse_activity_output(err)]
    samples = sorted(((t, a) for t, a in samples if -0.5 <= t <= hi),
                     key=lambda it: it[0])
    meta["points"] = len(samples)
    if not samples:
        meta["reason"] = "预扫没有有效采样"
    return samples, meta


# ---------------------------------------------------------------- 时间轴配对
def match_timestamps(ref_pts: list[float], dist_pts: list[float],
                     tol: float) -> dict:
    """把两侧时间戳按顺序配对（容差 tol）。

    返回 ``{"matched", "only_ref", "only_dist", "max_delta"}``。
    """
    i = j = 0
    matched = only_ref = only_dist = 0
    max_delta = 0.0
    while i < len(ref_pts) and j < len(dist_pts):
        delta = dist_pts[j] - ref_pts[i]
        if abs(delta) <= tol:
            matched += 1
            max_delta = max(max_delta, abs(delta))
            i += 1
            j += 1
        elif delta < 0:
            only_dist += 1
            j += 1
        else:
            only_ref += 1
            i += 1
    only_ref += len(ref_pts) - i
    only_dist += len(dist_pts) - j
    return {"matched": matched, "only_ref": only_ref, "only_dist": only_dist,
            "max_delta": max_delta}


def unmatched_limit(frames: int) -> int:
    """允许的未配对帧数上限：max(2, 0.5% × 帧数)。"""
    return max(PAIR_ABS_LIMIT, int(frames * PAIR_RATIO_LIMIT))


def pair_decimated(ref_pts: list[float], dist_pts: list[float], tol: float,
                   allow_unmatched: bool = True) -> dict:
    """抽帧后的逐帧配对判定（帧率对齐评价用）。

    容差必须取**半个源帧间隔**：相位错一档时整体偏移正好一个源帧间隔，
    若用「半个成片帧间隔」当容差，k=2 的错误相位会被放过。
    """
    frames = max(len(ref_pts), len(dist_pts))
    pairing = match_timestamps(ref_pts, dist_pts, tol)
    unmatched = pairing["only_ref"] + pairing["only_dist"]
    limit = unmatched_limit(frames) if allow_unmatched else 0
    ok = (bool(pairing["matched"]) and unmatched <= limit
          and pairing["max_delta"] <= tol)
    return {"ok": ok, "pairing": pairing, "limit": limit, "frames": frames,
            "ref_frames": len(ref_pts), "dist_frames": len(dist_pts)}


def gap_summary(pts: list[float], interval: float) -> dict:
    """统计丢帧缺口（间隔 > 1.5×帧间隔）。只用于备注，不参与判定。"""
    if len(pts) < 2 or interval <= 0:
        return {"count": 0, "max_gap": 0.0}
    count = 0
    max_gap = 0.0
    for a, b in zip(pts, pts[1:]):
        gap = b - a
        if gap > interval * GAP_FACTOR:
            count += 1
            max_gap = max(max_gap, gap)
    return {"count": count, "max_gap": max_gap}


# ---------------------------------------------------------------- L3 判定
def judge_probe(times: list[float], probe_scores: list[float],
                baseline_scores: list[float]) -> ProbeResult:
    """L3 结论：是**风险探测**，不是对齐证明。

    无法确认（画面过于静态）或疑似错位时都返回非 pass，由预检拒绝出分。
    """
    if (not probe_scores or not baseline_scores
            or len(probe_scores) != len(baseline_scores)):
        return ProbeResult(times, probe_scores, baseline_scores, "failed",
                           "探针未取得有效分数")
    p = _median(probe_scores)
    b = _median(baseline_scores)
    if p >= STATIC_LEVEL and b >= STATIC_LEVEL:
        return ProbeResult(
            times, probe_scores, baseline_scores, "inconclusive",
            f"画面过于静态（探针 {p:.3f} / 错位基线 {b:.3f}），"
            f"无法验证时间轴对齐")
    if p - b >= PROBE_MARGIN:
        return ProbeResult(
            times, probe_scores, baseline_scores, "pass",
            f"探针中位数 {p:.3f} 明显高于错位基线 {b:.3f}")
    return ProbeResult(
        times, probe_scores, baseline_scores, "suspect",
        f"探针中位数 {p:.3f} 接近错位基线 {b:.3f}，疑似时间轴错位")


def judge_probe_strict(times: list[float],
                       scores: dict[int, list[float]]) -> ProbeResult:
    """严格模式（同帧率）的 L3：三方向内容比对（风险探测）。

    每个探针点拿成片的同一帧去对参考的三个方向：``scores[-1]`` 参考前一帧、
    ``scores[0]`` 同时间帧、``scores[1]`` 参考后一帧（严格模式成片帧率与
    参考相同，不存在抽帧相位自由度，内容对应只该落在偏移 0）。

    判定看排名不看绝对分：

    * 每点取与最好方向相差 ≤ ``NEIGHBOR_TIE_EPS`` 的方向为候选（相邻帧几乎
      一样 / 静态画面各方向相同，属「分辨不出」而非「对不上」）；
    * 各点候选求交集：含 0 → pass（按时间网格同帧评分）；
    * 交集不含 0（稳定指向 ±1，或各点指向互相矛盾）→ suspect：成片帧内容
      相对时间戳错了一帧，或没有稳定的逐帧对应关系；
    * 全部点三个方向都分辨不出 → pass + ``ambiguous=True``（画面过于静态，
      时间轴已由 L2 验证）；
    * 任一方向缺分 → failed。
    """
    offsets = STRICT_PROBE_OFFSETS
    n = len(times)
    res = ProbeResult(times=list(times), probe_scores=list(scores.get(0) or []),
                      baseline_scores=[], verdict="failed", detail="",
                      neighbor_prev=list(scores.get(-1) or []),
                      neighbor_next=list(scores.get(1) or []))
    if n == 0 or any(len(scores.get(off) or []) != n for off in offsets):
        res.detail = "三方向探针未取得有效分数"
        return res

    medians = {off: _median(scores[off]) for off in offsets}
    summary = " / ".join(
        f"{STRICT_PROBE_LABELS[off]} {medians[off]:.3f}" for off in offsets)
    candidates: list[set[int]] = []
    for i in range(n):
        vals = {off: scores[off][i] for off in offsets}
        top = max(vals.values())
        candidates.append({off for off, v in vals.items()
                           if top - v <= NEIGHBOR_TIE_EPS})
    common = set(offsets)
    for cand in candidates:
        common &= cand
    blind_all = all(len(c) == len(offsets) for c in candidates)
    any_tie = any(len(c) > 1 for c in candidates)

    if 0 in common:
        res.verdict = "pass"
        res.content_offset = 0
        if blind_all:
            res.ambiguous = True
            res.detail = (
                f"三方向比对（{summary}）：每个点三个方向之差都在 "
                f"{NEIGHBOR_TIE_EPS:.3f} 以内（画面过于静态，分不出相邻帧），"
                f"按时间网格同帧评分")
        else:
            res.ambiguous = any_tie
            extra = "" if common == {0} else f"，候选交集 {_offsets_text(common)}"
            res.detail = (
                f"三方向比对（{summary}）：成片帧对应参考同帧"
                f"（偏移 +0{extra}）")
        return res

    res.verdict = "suspect"
    if not common:
        res.detail = (
            f"三方向比对（{summary}）：各探针点最匹配的参考帧方向互相矛盾"
            f"（候选交集为空）—— 成片帧与参考帧没有稳定的逐帧对应关系")
        return res
    if len(common) == 1:
        off = next(iter(common))
        res.detail = (
            f"三方向比对（{summary}）：成片帧更像是"
            f"{STRICT_PROBE_LABELS[off]}（偏移 {off:+d}），而不是同时间帧 —— "
            f"成片帧内容相对时间戳错位")
    else:
        res.detail = (
            f"三方向比对（{summary}）：候选方向交集 {_offsets_text(common)} "
            f"排除了同时间帧（0）—— 成片帧与参考帧没有稳定的逐帧对应关系")
    return res


def _neighbor_medians_text(medians: dict[int, float]) -> str:
    return " / ".join(f"{off:+d} 源帧 {medians[off]:.3f}" for off in NEIGHBOR_OFFSETS)


def _offsets_text(offsets) -> str:
    return " / ".join(f"{int(o):+d}" for o in sorted(offsets))


def judge_probe_neighbors(times: list[float],
                          scores: dict[int, list[float]]) -> ProbeResult:
    """帧率对齐评价的 L3：五方向内容比对（同样是**风险探测**）。

    时间戳配对只能证明「抽帧后的参考帧落在成片时间网格上」，证明不了
    「成片这一帧的内容就是那个时间点的参考帧」——把参考前一帧的内容
    重新打上当前时间戳，时间戳照样对得上，但内容错位一个源帧。
    所以每个探针点都拿成片的**同一帧**去对参考的五个方向
    （``NEIGHBOR_OFFSETS`` = -2 / -1 / 0 / +1 / +2 个源帧，0 即第一层时间
    相位实际选中的那一帧，见 `neighbor_base_index`）。

    判定用「候选集交集」而不是「中位数差阈值」：

    * 每点取与这一点最好方向相差 ≤ ``NEIGHBOR_TIE_EPS`` 的方向作为候选 ——
      这些方向的画面在该点分辨不出来（60fps 录屏相邻源帧本来就几乎一样、
      静态画面各方向完全相同，不能把「分不出来」当成「对不上」）；
    * 各点候选集求交集：含 0 → pass，按时间网格相位评分（其余候选可能是
      静态画面或相邻源帧几乎相同，记 ``ambiguous``）；
    * 交集不含 0、但唯一命中 {-1, +1} → pass 并记 ``content_offset``
      （成片这一帧实际对应源帧偏移，评分阶段按内容相位换抽帧相位）；
    * 交集为空（各点指向互相矛盾）→ suspect：没有稳定的逐帧对应关系；
    * 交集只落在 ±2 或同时含 -1 与 +1（无法唯一确定）→ suspect：拒绝出分；
    * 每一点都分辨不出方向 → pass、``content_offset=0``、``ambiguous=True``，
      按时间网格同帧评分（画面过于静态，但时间轴已由 L2 验证）；
    * 任一方向缺分 → failed。
    """
    n = len(times)
    aligned = list(scores.get(0) or [])
    res = ProbeResult(times=list(times), probe_scores=aligned,
                      baseline_scores=[], verdict="failed", detail="",
                      neighbor_prev=list(scores.get(-1) or []),
                      neighbor_next=list(scores.get(1) or []),
                      neighbor_prev2=list(scores.get(-2) or []),
                      neighbor_next2=list(scores.get(2) or []))
    if n == 0 or any(len(scores.get(off) or []) != n for off in NEIGHBOR_OFFSETS):
        res.detail = "邻帧探针未取得有效分数"
        return res

    medians = {off: _median(scores[off]) for off in NEIGHBOR_OFFSETS}
    summary = _neighbor_medians_text(medians)

    candidates: list[set[int]] = []
    for i in range(n):
        vals = {off: scores[off][i] for off in NEIGHBOR_OFFSETS}
        top = max(vals.values())
        candidates.append({off for off, v in vals.items()
                           if top - v <= NEIGHBOR_TIE_EPS})
    common = set(NEIGHBOR_OFFSETS)
    for cand in candidates:
        common &= cand
    blind_all = all(len(c) == len(NEIGHBOR_OFFSETS) for c in candidates)
    any_tie = any(len(c) > 1 for c in candidates)

    if not common:
        ranked = sorted(NEIGHBOR_OFFSETS, key=lambda off: (-medians[off], abs(off)))
        best = ranked[0]
        res.verdict = "suspect"
        if best in NEIGHBOR_ACCEPT_OFFSETS:
            res.detail = (
                f"五方向比对（{summary}）：各探针点能对上的源帧方向互相矛盾"
                f"（候选集交集为空）—— 成片帧与参考帧没有稳定的逐帧对应关系")
        else:
            res.detail = (
                f"五方向比对（{summary}）：成片帧最好地匹配参考「{NEIGHBOR_LABELS[best]}」"
                f"（偏移 {best:+d}），错开不止 1 个源帧 —— "
                f"成片帧与参考帧没有稳定的逐帧对应关系")
        return res

    if 0 in common:
        res.verdict = "pass"
        res.content_offset = 0
        if blind_all:
            res.ambiguous = True
            res.detail = (
                f"五方向比对（{summary}）：每个点的五个方向之差都在 "
                f"{NEIGHBOR_TIE_EPS:.3f} 以内（画面过于静态，分不出相邻源帧），"
                f"按时间网格同帧评分")
        elif common == {0}:
            res.ambiguous = any_tie
            res.detail = (
                f"五方向比对（{summary}）：成片帧对应参考「{NEIGHBOR_LABELS[0]}」"
                f"（偏移 +0，候选集交集 {_offsets_text(common)}）")
        else:
            res.ambiguous = True
            res.detail = (
                f"五方向比对（{summary}）：候选方向交集 {_offsets_text(common)}，"
                f"含时间网格同帧（0），按时间网格同帧评分")
        return res

    accepted = [o for o in sorted(common) if o in NEIGHBOR_ACCEPT_OFFSETS]
    if len(accepted) == 1:
        off = int(accepted[0])
        res.verdict = "pass"
        res.content_offset = off
        res.detail = (
            f"五方向比对（{summary}）：成片帧对应参考「{NEIGHBOR_LABELS[off]}」"
            f"（偏移 {off:+d}，候选集交集 {_offsets_text(common)}），"
            f"评分按内容相位对齐")
        return res

    ranked = sorted(NEIGHBOR_OFFSETS, key=lambda off: (-medians[off], abs(off)))
    best = ranked[0]
    res.verdict = "suspect"
    if best in NEIGHBOR_ACCEPT_OFFSETS:
        res.detail = (
            f"五方向比对（{summary}）：候选方向交集 {_offsets_text(common)} "
            f"无法唯一确定对应帧 —— 成片帧与参考帧没有稳定的逐帧对应关系")
    else:
        res.detail = (
            f"五方向比对（{summary}）：成片帧最好地匹配参考「{NEIGHBOR_LABELS[best]}」"
            f"（偏移 {best:+d}），错开不止 1 个源帧 —— "
            f"成片帧与参考帧没有稳定的逐帧对应关系")
    return res


# ---------------------------------------------------------------- 预检判定
def evaluate_precheck(ref: VideoSpec, dist: VideoSpec,
                      ref_pts: list[float], dist_pts: list[float],
                      probe: ProbeResult | None = None,
                      require_probe: bool = True,
                      allow_unmatched: bool = True,
                      skip_l1: bool = False,
                      skip_timeline: bool = False,
                      compare: str = COMPARE_STRICT) -> PrecheckResult:
    """纯判定逻辑（不跑命令）：三层检查全通过才允许出分。

    * `allow_unmatched`：允许少量未配对帧（录制丢帧 / 补帧），超限才拒绝。
    * `skip_l1` / `skip_timeline`：流水线里分层调用时跳过已判过的层。
    * `compare`：严格模式要求分辨率一致；缩放评价允许分辨率不同，
      但宽高比必须一致（拉伸会引入与压缩无关的损失）。
    """
    checks: list[CheckItem] = []
    reasons: list[str] = []
    notes: list[str] = []
    pairing: dict = {}

    def add(layer: str, name: str, title: str, ok: bool, detail: str = ""):
        checks.append(CheckItem(layer, name, title, ok, detail))
        if not ok:
            reasons.append(f"{title}：{detail}" if detail else title)

    tol = _time_tolerance(ref)
    interval = _frame_interval(ref)
    dist_interval = _frame_interval(dist)
    start_tol = tol
    dur_tol = tol
    if compare == COMPARE_FRAME_MATCH:
        # 帧率不同：起始时间容差取两侧半个帧间隔的较大者；
        # 时长容差再放宽到 2 个成片帧 —— 容器时长口径不同（是否计入首帧起点 /
        # 末帧时长 / 尾部缺口），同一批帧在 mkv 里读出 11.633s、mp4 里 11.600s，
        # 与原片 11.583s 差 17~50ms，都远小于 2 个成片帧（30fps → 66.7ms）
        start_tol = max(tol, _time_tolerance(dist))
        dur_tol = max(tol, 2.0 * dist_interval)
    else:
        # 严格模式：时长的附加容差与 L2「允许的未配对帧数」同一预算，
        # 尾部补帧 / 多一两帧（如 60fps 成片 697 帧 vs 原片 695 帧）不在 L1 拦截
        frames_est = (int(round((ref.timeline_duration or ref.duration) * ref.fps))
                      if ref.fps > 0 else 0)
        if frames_est > 0:
            dur_tol = max(tol, unmatched_limit(frames_est) * interval)

    # ---- L1 流级
    if not skip_l1:
        same_res = (ref.width, ref.height) == (dist.width, dist.height)
        if compare == COMPARE_STRICT:
            add("L1", "resolution", "分辨率一致", same_res,
                f"原始 {ref.width}×{ref.height}，成片 {dist.width}×{dist.height}"
                + ("" if same_res else
                   "（可在「评价模式」里改用缩放评价）"))
        elif compare == COMPARE_FRAME_MATCH:
            add("L1", "resolution", "分辨率一致（帧率对齐评价）", same_res,
                f"原始 {ref.width}×{ref.height}，成片 {dist.width}×{dist.height}"
                + ("" if same_res else
                   "；帧率对齐评价暂不支持同时缩放，请先统一分辨率"))
        else:
            ratio_ok = same_res or _aspect_ok(ref, dist)
            add("L1", "resolution", "分辨率（缩放评价）", ratio_ok,
                f"原始 {ref.width}×{ref.height}，成片 {dist.width}×{dist.height}"
                + ("；两侧一致，无需缩放" if same_res else
                   f"；按「{COMPARE_LABELS.get(compare, compare)}」缩放后评价")
                + ("" if ratio_ok else "；宽高比不一致，拒绝出分"))
            if not same_res and ratio_ok:
                notes.append(
                    f"本次为缩放评价（{COMPARE_LABELS.get(compare, compare)}），"
                    f"分数不可与严格模式的结果直接比较")
        ref_pf, dist_pf = _pix_fmt_key(ref), _pix_fmt_key(dist)
        pix_ok = ref_pf == dist_pf
        pix_detail = f"原始 {ref.pix_fmt or '未知'}，成片 {dist.pix_fmt or '未知'}"
        if (ref.pix_fmt or "").strip().lower() != (dist.pix_fmt or "").strip().lower():
            if pix_ok:
                pix_detail += ("（yuvj 前缀只表示全范围，与同布局的 yuv 写法等价："
                               f"基础格式 {ref_pf[0]}，范围 {ref_pf[1] or '未知'}）")
            elif ref_pf[0] == dist_pf[0]:
                pix_detail += (f"（基础格式相同，但色彩范围不同：原始 "
                               f"{ref_pf[1] or '未知'}，成片 {dist_pf[1] or '未知'}）")
        add("L1", "pix_fmt", "像素格式一致", pix_ok, pix_detail)
        if compare == COMPARE_FRAME_MATCH:
            fm = plan_frame_match(compare, ref, dist) or {}
            add("L1", "fps", "帧率可对齐", bool(fm.get("ok")),
                str(fm.get("detail", "")))
            if fm.get("ok") and fm.get("needed"):
                notes.append(
                    "本次为帧率对齐评价：参考先按绝对时间抽帧到成片帧率再比较")
        else:
            ref_fps = parse_rate(ref.avg_frame_rate)
            dist_fps = parse_rate(dist.avg_frame_rate)
            fps_ok = abs(ref_fps - dist_fps) <= FPS_SAME_TOLERANCE * max(
                ref_fps, dist_fps, 1e-9)
            add("L1", "fps", "帧率一致", fps_ok,
                f"原始 {ref.avg_frame_rate or '未知'}，成片 {dist.avg_frame_rate or '未知'}"
                + ("" if fps_ok else
                   "（原片帧率为成片整数倍且更高时，可改用帧率对齐评价）"))
        vfr_ok = not (ref.is_vfr or dist.is_vfr)
        add("L1", "vfr", "非可变帧率", vfr_ok,
            "" if vfr_ok else
            ("原始为可变帧率" if ref.is_vfr else "成片为可变帧率"))
        # 时长判定优先用「帧时间轴跨度」（逐帧 pts 实测）：容器时长字段口径因容器
        # 而异 —— MP4 的 stts 样本和不含合成时间空档，MKV 的 DURATION 计入末帧
        # 时长并按毫秒取整，同一批帧两边能差好几帧（实测 11.583s vs 11.650s）。
        # 两侧都有实测跨度时以跨度为唯一判据；否则（未测）退回容器时长。
        use_span = bool(ref.timeline_duration > 0 and dist.timeline_duration > 0)
        ref_dur = ref.timeline_duration if use_span else ref.duration
        dist_dur = dist.timeline_duration if use_span else dist.duration
        dur_diff = abs(ref_dur - dist_dur)
        if use_span:
            detail = (f"原始 {ref_dur:.3f}s（容器报告 {ref.duration:.3f}s），"
                      f"成片 {dist_dur:.3f}s（容器报告 {dist.duration:.3f}s）"
                      f"（帧时间轴跨度，容差 {dur_tol:.4f}s）")
        else:
            detail = (f"原始 {ref.duration:.3f}s，成片 {dist.duration:.3f}s"
                      f"（容差 {dur_tol:.4f}s）")
        add("L1", "duration", "时长一致", dur_diff <= dur_tol, detail)
        if use_span and abs(ref.duration - dist.duration) > dur_tol:
            notes.append(
                f"容器报告时长不同（原始 {ref.duration:.3f}s，成片 "
                f"{dist.duration:.3f}s，差 "
                f"{abs(ref.duration - dist.duration) * 1000:.0f}ms）：MP4 等容器按"
                f"样本表求和、不计帧间合成时间空档，MKV 的时长计入末帧时长并按毫秒"
                f"取整，口径不同不能直接相减；按逐帧 pts 实测的帧时间轴跨度一致"
                f"（{ref.timeline_duration:.3f}s / {dist.timeline_duration:.3f}s），"
                f"时长以帧时间轴为准")
        if tol < dur_diff <= dur_tol:
            notes.append(
                f"两侧时长相差 {dur_diff * 1000:.0f}ms，在容差范围内"
                f"（容器时长口径差异 / 少量补帧），将按逐帧时间戳与内容探针验证对应关系")
        add("L1", "start_time", "起始时间一致",
            abs(ref.start_time - dist.start_time) <= start_tol,
            f"原始 {ref.start_time:.4f}s，成片 {dist.start_time:.4f}s")
        color_ok = all(_norm_color(getattr(ref, f)) == _norm_color(getattr(dist, f))
                       for f in ("color_range", "color_space", "color_transfer",
                                 "color_primaries"))
        add("L1", "color", "色彩参数一致", color_ok,
            f"原始 range={ref.color_range or '未知'} space={ref.color_space or '未知'}"
            f" transfer={ref.color_transfer or '未知'}；"
            f"成片 range={dist.color_range or '未知'} space={dist.color_space or '未知'}"
            f" transfer={dist.color_transfer or '未知'}")
        hdr_ok = not (ref.is_hdr or dist.is_hdr)
        add("L1", "hdr", "非 HDR", hdr_ok,
            "两侧均非 HDR" if hdr_ok else "阶段 0 不支持 HDR（无内置模型）")

    # ---- L2 时间轴（逐帧配对）
    if not skip_timeline:
        if not ref_pts or not dist_pts:
            add("L2", "pts", "逐帧时间戳可读取", False, "未能读取逐帧时间戳")
        else:
            frames = max(len(ref_pts), len(dist_pts))
            limit = unmatched_limit(frames) if allow_unmatched else 0
            delta_count = len(dist_pts) - len(ref_pts)
            count_ok = abs(delta_count) <= limit
            add("L2", "frame_count", "帧数一致", count_ok,
                f"原始 {len(ref_pts)}，成片 {len(dist_pts)}"
                + ("" if count_ok else f"（允许差 {limit} 帧以内）"))

            pairing = match_timestamps(ref_pts, dist_pts, tol)
            unmatched = pairing["only_ref"] + pairing["only_dist"]
            pair_ok = unmatched <= limit and pairing["max_delta"] <= tol
            add("L2", "pts_pair", "逐帧时间戳一一对应", pair_ok,
                f"配对 {pairing['matched']} 帧，未配对 {unmatched} 帧"
                f"（允许 {limit}），配对最大偏差 {pairing['max_delta'] * 1000:.1f}ms"
                f"（容差 {tol * 1000:.1f}ms）")
            if pair_ok and unmatched:
                notes.append(
                    f"两侧有 {unmatched} 帧时间戳未能一一对应"
                    f"（成片多 {pairing['only_dist']} 帧、原始多 "
                    f"{pairing['only_ref']} 帧），已按时间戳配对，"
                    f"未配对帧不计入评分")

            ref_gap = gap_summary(ref_pts, interval)
            dist_gap = gap_summary(dist_pts, interval)
            if ref_gap["count"] or dist_gap["count"]:
                notes.append(
                    f"原始有 {ref_gap['count']} 处丢帧缺口"
                    f"（最大 {ref_gap['max_gap'] * 1000:.0f}ms），"
                    f"成片有 {dist_gap['count']} 处"
                    f"（最大 {dist_gap['max_gap'] * 1000:.0f}ms）；"
                    f"缺口本身不影响配对，间隔是否均匀不再作为拒绝理由")

    # ---- L3 内容探针（风险探测）
    if probe is None:
        if require_probe:
            add("L3", "probe", "内容探针", False, "未执行探针")
    else:
        add("L3", "probe", "内容探针（风险探测）", probe.verdict == "pass",
            probe.detail)

    ok = all(c.ok for c in checks)
    code = next((c.name for c in checks if not c.ok), "")
    return PrecheckResult(ok=ok, mode=(compare if ok else "rejected"),
                          code=code, reasons=reasons, checks=checks,
                          ref=ref, dist=dist, probe=probe,
                          pairing=pairing, notes=notes)


# ---------------------------------------------------------------- 同步执行
def _run(argv: list[str], cwd: str | Path | None = None,
         timeout: float | None = 600) -> tuple[int, str, str]:
    proc = subprocess.run(argv, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True,
                          creationflags=CREATE_NO_WINDOW, encoding="utf-8",
                          errors="replace", timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _run_parallel(argv_list: list[list[str]], cwd: str | Path | None = None,
                  timeout: float | None = 600
                  ) -> list[tuple[int, str, str]]:
    """同时启动多条命令并分别等它们结束（同步入口的并行步骤用）。"""
    def _one(argv: list[str]) -> tuple[int, str, str]:
        try:
            proc = subprocess.Popen(
                argv, cwd=str(cwd) if cwd else None,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                creationflags=CREATE_NO_WINDOW, encoding="utf-8",
                errors="replace")
        except OSError as e:
            return 127, "", str(e)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            return 124, out or "", f"{err or ''}\n超时（{timeout:.0f}s）".strip()
        return proc.returncode, out or "", err or ""

    if not argv_list:
        return []
    with ThreadPoolExecutor(max_workers=len(argv_list)) as pool:
        return list(pool.map(_one, argv_list))


def probe_spec(path: str, cwd: str | Path | None = None
               ) -> tuple[VideoSpec, list[float]]:
    """读规格 + 全片逐帧 pts（长视频请改用窗口读取，见 QualityPipeline）。"""
    code, out, err = _run(build_probe_spec_command(path), cwd=cwd, timeout=600)
    if code != 0:
        raise RuntimeError(err.strip() or "ffprobe 读取失败")
    return parse_probe_output(path, out)


def quick_spec(path: str) -> VideoSpec | None:
    """只读容器头的轻量规格（不 count_packets、不解码），用于开始前的预估。"""
    try:
        code, out, _err = _run(build_spec_command(path), timeout=60)
        if code != 0:
            return None
        spec, _pts = parse_probe_output(path, out)
        return spec
    except Exception:  # noqa: BLE001
        return None


def plan_preview(dist_path: str, ref_path: str, *, mode: str = "auto",
                 compare: str = COMPARE_STRICT,
                 window_count: int = qs.DEFAULT_WINDOW_COUNT,
                 window_dur: float = qs.DEFAULT_WINDOW_DUR,
                 n_subsample: int = DEFAULT_N_SUBSAMPLE) -> dict:
    """开始前的轻量预估：会走抽样还是全量、评多少秒、大概多久。

    只读两个文件的容器头，不解码、不 count_packets，10GB 文件也能秒回。
    """
    ref = quick_spec(ref_path)
    dist = quick_spec(dist_path)
    if ref is None or dist is None:
        return {"ok": False, "error": "无法读取视频规格（文件不可读或不含视频流）"}

    size = 0
    for p in (dist_path, ref_path):
        try:
            size = max(size, os.path.getsize(p))
        except OSError:
            pass

    sampled, reason = qs.should_sample(ref.duration, size, mode)
    if sampled:
        windows = qs.plan_windows(ref.duration, window_count, window_dur)
    else:
        windows = [qs.WindowSpec(index=0, start_s=0.0, dur_s=ref.duration)]
    scored = sum(w.dur_s for w in windows)
    scale = plan_scale(compare, ref, dist)
    fm = plan_frame_match(COMPARE_FRAME_MATCH, ref, dist) or {}
    # 帧率对齐评价下参与评分的是**成片**帧（参考已抽帧），耗时按成片帧率估
    est_fps = dist.fps if (compare == COMPARE_FRAME_MATCH and fm.get("needed")
                           and dist.fps > 0) else ref.fps
    return {
        "ok": True,
        "sampled": sampled,
        "reason": reason,
        "compare": compare,
        "scale": (dict(scale) if scale else {}),
        "duration": ref.duration,
        "size": size,
        "windows": len(windows),
        "window_dur": (windows[0].dur_s if windows else 0.0),
        "coverage": (scored / ref.duration if ref.duration else 0.0),
        "fps_hint": {
            "mismatch": bool(fm.get("needed")),
            "supported": bool(fm.get("ok") and fm.get("needed")),
            "ref_fps": ref.fps,
            "dist_fps": dist.fps,
            "k": int(fm.get("k", 1) or 1),
            "detail": str(fm.get("detail", "")),
        },
        "estimate_s": qs.estimate_seconds(
            ref.duration, ref.width, ref.height, est_fps,
            scored_seconds=(scored if sampled else None),
            n_subsample=n_subsample),
    }


def run_probe(dist: str, ref: str, spec: VideoSpec,
              workdir: str | Path, decim: dict | None = None) -> ProbeResult:
    """跑完 L3 探针并返回判定结果。

    默认走严格模式的三方向内容比对（成片帧对参考前一帧 / 同帧 / 后一帧，
    按排名判定）；传入 `decim` 的旧退化路径仍走单帧 + 错位基线。
    """
    workdir = Path(workdir)
    times = probe_times(spec)
    if decim:
        probe_scores: list[float] = []
        baseline_scores: list[float] = []
        for i, t in enumerate(times):
            pname, bname = f"probe_{i}.log", f"baseline_{i}.log"
            code, _, _ = _run(build_probe_command(dist, ref, t, pname,
                                                  decim=decim),
                              cwd=workdir, timeout=120)
            score = parse_probe_score(workdir / pname) if code == 0 else None
            if score is not None:
                probe_scores.append(score)
            code, _, _ = _run(build_baseline_command(ref, t, bname, decim=decim),
                              cwd=workdir, timeout=120)
            bscore = parse_probe_score(workdir / bname) if code == 0 else None
            if bscore is not None:
                baseline_scores.append(bscore)
        return judge_probe(times, probe_scores, baseline_scores)

    scores: dict[int, list[float]] = {off: [] for off in STRICT_PROBE_OFFSETS}
    fps = spec.fps if spec.fps > 0 else 0.0
    for i, t in enumerate(times):
        for off in STRICT_PROBE_OFFSETS:
            tag = STRICT_PROBE_FILE_TAG[off]
            name = f"probe_{tag}_{i}.log"
            code, _, _ = _run(
                build_probe_command(dist, ref, t, name,
                                    ref_offset=off, ref_fps=fps),
                cwd=workdir, timeout=120)
            score = parse_probe_score(workdir / name) if code == 0 else None
            if score is not None:
                scores[off].append(score)
    return judge_probe_strict(times, scores)


def run_probe_neighbors(dist: str, ref: str, ref_spec: VideoSpec,
                        dist_fps: float, workdir: str | Path,
                        decim: dict | None = None,
                        dist_spec: VideoSpec | None = None) -> ProbeResult:
    """跑完帧率对齐评价的 L3（五方向邻帧探针），返回判定结果。

    与 `QualityPipeline` 的步骤一致：每个探针点先跑校准步拿到成片落点帧 j，
    再对该点参考的 k×j+offset（offset ∈ NEIGHBOR_OFFSETS）各算一次 SSIM。
    `dist_spec` 缺省时首帧偏移按 0 处理（不推荐：无音轨 mkv 会偏 1 帧）。
    """
    workdir = Path(workdir)
    k = int((decim or {}).get("k", 1) or 1)
    ts_phase = int((decim or {}).get("phase", 0) or 0)
    times = probe_times(ref_spec)
    samples, _scan_meta = scan_activity(ref, ref_spec, workdir)
    active = plan_probe_times(samples, ref_spec.duration)
    if active:
        times = active
    if dist_fps > 0:
        # 对齐到成片帧率网格：否则可能取到参考里被抽掉的那一帧
        times = [round(t * dist_fps) / dist_fps for t in times]
    first = first_frame_offset(dist_spec) if dist_spec is not None else 0.0
    scores: dict[int, list[float]] = {off: [] for off in NEIGHBOR_OFFSETS}
    for i, t in enumerate(times):
        d_seek = max(0.0, round(t - 0.5 / dist_fps, 6)) if dist_fps > 0 else t
        code, out, _ = _run(build_probe_calib_command(dist, d_seek),
                            cwd=workdir, timeout=120)
        j_land = calibration_frame(out, d_seek, first, dist_fps) if code == 0 else None
        if j_land is None:
            continue                      # 缺分 → judge 返回 failed
        base_idx = neighbor_base_index(ref_spec, k, j_land, dist_spec, ts_phase)
        for off in NEIGHBOR_OFFSETS:
            name = f"neighbor_{NEIGHBOR_FILE_TAG[off]}_{i}.log"
            r_seek = neighbor_ref_seek(ref_spec, base_idx, off)
            code, _, _ = _run(
                build_neighbor_probe_command(dist, ref, d_seek, r_seek, name),
                cwd=workdir, timeout=120)
            score = parse_probe_score(workdir / name) if code == 0 else None
            if score is not None:
                scores[off].append(score)
    return judge_probe_neighbors(times, scores)


def fill_sizes(result: QualityResult, dist_path: str, ref_path: str) -> None:
    """填充收益区（原始/成片体积与码率）；失败只记备注，不影响主流程。"""
    try:
        ref_info = probe_media(ref_path)
        dist_info = probe_media(dist_path)
        result.in_size = ref_info.size
        result.out_size = dist_info.size
        result.in_bitrate = ref_info.bit_rate
        result.out_bitrate = dist_info.bit_rate
        result.saved_ratio = ((1 - dist_info.size / ref_info.size) * 100
                              if ref_info.size else 0.0)
    except Exception as e:  # noqa: BLE001
        result.notes.append(f"读取文件体积失败：{e}")


# ---------------------------------------------------------------- 低分区间
def low_threshold(values: list[float], margin: float = LOW_MARGIN) -> float:
    """相对偏低阈值：本片中位数 − margin。

    用「相对本片」而不是固定分数，原因是不同片源的合理分数区间差别很大；
    绝对偏低（< `ABS_LOW_VMAF`）只作为标注，不参与区间划分。
    """
    if not values:
        return 0.0
    return _median(values) - margin


def _range_dict(items: list[tuple[float, float]]) -> dict:
    ts = [t for t, _ in items]
    ss = [s for _, s in items]
    return {"start_s": min(ts), "end_s": max(ts), "frames": len(items),
            "min": min(ss), "mean": sum(ss) / len(ss),
            "below_abs": min(ss) < ABS_LOW_VMAF}


def aggregate_low_ranges(frames: list[tuple[float, float]], threshold: float,
                         *, gap_s: float | None = None) -> list[dict]:
    """把连续低分帧合并成时间区间（纯函数）。

    `frames` 为 ``[(绝对时间, 分数)]``，按时间升序；只处理低于 `threshold` 的帧。
    相邻低分帧的时间间隔超过 `gap_s` 就断开，避免把「隔了很远的两个低分帧」
    并成一段；`gap_s` 缺省时取 2.5×相邻评分帧间隔的中位数。
    """
    low = [(t, s) for t, s in frames if s < threshold]
    if not low:
        return []
    if gap_s is None:
        deltas = [b[0] - a[0] for a, b in zip(frames, frames[1:])
                  if b[0] > a[0]]
        med = _median(deltas) if deltas else 0.0
        gap_s = max(0.05, med * 2.5)

    ranges: list[dict] = []
    cur = [low[0]]
    for item in low[1:]:
        if item[0] - cur[-1][0] <= gap_s:
            cur.append(item)
        else:
            ranges.append(_range_dict(cur))
            cur = [item]
    ranges.append(_range_dict(cur))
    return ranges


def low_stats(values: list[float], ranges: list[dict],
              threshold: float) -> dict:
    """低分区间统计（写进报告口径区）。"""
    return {
        "threshold": threshold,
        "median": (_median(values) if values else 0.0),
        "margin": LOW_MARGIN,
        "total_frames": len(values),
        "low_frames": sum(1 for v in values if v < threshold),
        "ranges": len(ranges),
        "abs_threshold": ABS_LOW_VMAF,
        "abs_low_frames": sum(1 for v in values if v < ABS_LOW_VMAF),
    }


# ---------------------------------------------------------------- 窗口聚合
def aggregate_windows(windows: list[WindowResult], fps: float, *,
                      n_subsample: int, model: str
                      ) -> tuple[VmafSummary | None, SsimSummary | None,
                                 list[WorstFrame], list[dict], dict]:
    """把各窗口的汇总与逐帧数据合成一次总体结论。

    VMAF 逐帧数据从各窗口的原始 JSON 现读现算（不常驻内存），
    时间点换算成**绝对时间**（窗口起点 + 窗口内 frameNum / fps）。

    **全局统计资格**：只纳入状态为 complete、非 refine、无重复 frameNum 的
    窗口（按安全解析结果判定，partial / invalid / refine 窗口均排除）。
    SSIM 全局摘要使用与 VMAF 同一组 eligible 窗口。全局最差帧排除窗口首尾
    边界帧；低分区间仍不跨窗口合并。

    返回 ``(vmaf, ssim, worst_frames, low_intervals, low_stats)``。
    """
    eligible: list[tuple[WindowResult, qr.WindowLog, list[tuple[int, float]]]] = []
    for w in windows:
        if w.vmaf is None or not w.raw_vmaf_path or w.refine:
            continue
        if getattr(w.vmaf, "partial", False) or getattr(
                w.vmaf, "parse_status", "complete") != qr.STATUS_COMPLETE:
            continue
        try:
            log = qr.parse_vmaf_file(w.raw_vmaf_path)
        except OSError:
            continue
        if log.status != qr.STATUS_COMPLETE or log.anomalous:
            continue
        frames = [(fr.frame_num, fr.canonical["vmaf"], fr.is_boundary)
                  for fr in log.frames if fr.has_vmaf]
        if not frames:
            continue
        eligible.append((w, log, frames))

    if not eligible:
        return None, None, [], [], {}

    values: list[float] = []
    pooled: list[tuple[float, int, float, bool]] = []
    per_window: list[list[tuple[float, float]]] = []
    psnr_values: list[float] = []
    psnr_fallback_num = 0.0
    psnr_fallback_den = 0
    version = ""
    field_counts: dict[str, int] = {}
    for w, log, frames in eligible:
        win_frames: list[tuple[float, float]] = []
        for num, score, is_boundary in frames:
            values.append(score)
            abs_t = w.start_s + (num / fps if fps > 0 else 0.0)
            pooled.append((abs_t, num, score, is_boundary))
            win_frames.append((abs_t, score))
        psnr_values.extend(fr.canonical["psnr_y"] for fr in log.frames
                           if "psnr_y" in fr.canonical)
        for key in log.available_fields:
            field_counts[key] = field_counts.get(key, 0) + 1
        per_window.append(win_frames)
        if w.vmaf is not None:
            version = version or w.vmaf.libvmaf_version
            if w.vmaf.psnr_y_mean is not None:
                weight = max(1, w.vmaf.frames_scored)
                psnr_fallback_num += w.vmaf.psnr_y_mean * weight
                psnr_fallback_den += weight

    if not values:
        return None, None, [], [], {}

    positives = [v for v in values if v > 0]
    harmonic = (len(positives) / sum(1.0 / v for v in positives)
                if positives else 0.0)
    psnr_mean: float | None
    if psnr_values:
        psnr_mean = sum(psnr_values) / len(psnr_values)
    elif psnr_fallback_den:
        psnr_mean = psnr_fallback_num / psnr_fallback_den
    else:
        psnr_mean = None
    available_fields = [k for k in qr.CANONICAL_ORDER if k in field_counts]
    available_fields += sorted(k for k in field_counts
                               if k not in qr.CANONICAL_ORDER)
    vmaf = VmafSummary(
        model=model,
        n_subsample=int(n_subsample),
        frames_scored=len(values),
        mean=sum(values) / len(values),
        minimum=min(values),
        maximum=max(values),
        harmonic_mean=harmonic,
        p5=percentile(values, 0.05),
        psnr_y_mean=psnr_mean,
        libvmaf_version=version,
        partial=False,
        parse_status=qr.STATUS_COMPLETE,
        available_fields=available_fields,
    )

    ssim_windows = [w for w, _log, _frames in eligible if w.ssim is not None]
    ssim: SsimSummary | None = None
    if ssim_windows:
        total = sum(max(1, w.ssim.frames) for w in ssim_windows)
        ssim = SsimSummary(
            frames=total,
            mean_all=sum(w.ssim.mean_all * max(1, w.ssim.frames)
                         for w in ssim_windows) / total,
            mean_y=sum(w.ssim.mean_y * max(1, w.ssim.frames)
                       for w in ssim_windows) / total,
            minimum_all=min(w.ssim.minimum_all for w in ssim_windows),
        )

    # 全局最差帧：排除窗口首尾边界帧（边界效应会误导归因）
    interior = [it for it in pooled if not it[3]]
    ranked = sorted(interior, key=lambda it: it[2])[:WORST_FRAME_COUNT]
    worst = [WorstFrame(time_s=t, frame_num=n, score=s) for t, n, s, _ in ranked]

    # 低分区间：阈值取全片中位数（跨窗口统一），区间不跨窗口
    threshold = low_threshold(values)
    all_ranges: list[dict] = []
    for win_frames in per_window:
        if not win_frames:
            continue
        all_ranges.extend(aggregate_low_ranges(win_frames, threshold))
    all_ranges.sort(key=lambda r: r["start_s"])
    stats = low_stats(values, all_ranges, threshold)
    low = all_ranges[:LOW_RANGE_MAX]
    return vmaf, ssim, worst, low, stats


# ---------------------------------------------------------------- 流水线
class QualityPipeline:
    """一次分析的步骤流水线（`quality_worker` 与同步 `analyze` 共用）。

    步骤结构：``{"title", "argv", "progress", "handler"}``，
    ``handler(stdout) -> bool`` 返回 False 表示流程结束（拒绝或完成）。
    执行器负责跑进程、把 stdout 交给 handler，并在失败时调用 `fail()`。
    """

    def __init__(self, dist_path: str, ref_path: str, workdir: str | Path,
                 *, n_subsample: int = DEFAULT_N_SUBSAMPLE,
                 model: str = DEFAULT_MODEL, mode: str = "auto",
                 compare: str = COMPARE_STRICT,
                 window_count: int = qs.DEFAULT_WINDOW_COUNT,
                 window_dur: float = qs.DEFAULT_WINDOW_DUR,
                 resume: bool = False, allow_unmatched: bool = True,
                 on_progress=None):
        self.dist = str(dist_path)
        self.ref = str(ref_path)
        self.workdir = Path(workdir)
        self.n = int(n_subsample)
        self.model = model
        self.mode = mode
        self.compare = (compare if compare in COMPARE_MODES
                        else COMPARE_STRICT)
        self.window_count = int(window_count)
        self.window_dur = float(window_dur)
        self.resume = bool(resume)
        self.allow_unmatched = bool(allow_unmatched)
        self.on_progress = on_progress

        self.steps: list[dict] = []
        self.idx = 0
        self.done = False
        self.error = ""
        self.result = QualityResult(ok=False, workdir=str(self.workdir),
                                    ref_path=self.ref, dist_path=self.dist,
                                    ffmpeg_version=ffmpeg_version(),
                                    mode="rejected", compare=self.compare)
        self._scale: dict | None = None
        self._data: dict = {}
        self._windows: list[qs.WindowSpec] = []
        self._verify: list[qs.WindowSpec] = []
        self._verify_done = 0
        self._results: dict[int, WindowResult] = {}
        self._scored: list[WindowResult] = []
        self._pending_windows: list[qs.WindowSpec] = []
        self._window_t0: dict[int, float] = {}
        self._window_costs: list[float] = []
        self._resumed = 0
        self._refined = False
        self._full = False
        self._plan_inputs: list[dict] = []
        self._plan_ok = False
        self._plan_data: dict = {}
        # 帧率对齐评价：方案、选定相位、逐窗口时间戳
        self._fm: dict | None = None
        self._decim: dict | None = None
        self._fm_tried: list[int] = []
        self._fm_pts: dict[int, dict] = {}
        self._fm_pos = 0
        # 线程/并发能力按本机核数自适应：libvmaf 加线程；多核设备把同一窗口的
        # VMAF 与 SSIM 并行跑，低配设备维持串行
        self._vmaf_threads = (default_vmaf_threads()
                              if libvmaf_threads_supported() else 0)
        self.parallel_score = score_parallel_enabled()
        self._t0 = time.time()
        self._build()

    # -------------------------------------------------- 执行器接口
    def advance(self) -> dict | None:
        """取下一个待执行步骤；流程结束或没有步骤时返回 None。"""
        if self.done:
            return None
        if self.idx >= len(self.steps):
            self._finish_if_needed()
            return None
        return self.steps[self.idx]

    def complete(self, step: dict, stdout: str | list[str] = "") -> bool:
        """步骤进程正常结束后调用：跑 handler，返回是否还有下一步。

        并行步骤（`step["parallel"]`）的 stdout 是各子命令输出组成的列表，
        按子步骤顺序逐个调用 handler。
        """
        if self.done:
            return False
        try:
            subs = step.get("parallel")
            if subs:
                outputs = (list(stdout) if isinstance(stdout, (list, tuple))
                           else [stdout] * len(subs))
                cont = True
                for sub, out in zip(subs, outputs):
                    if not sub["handler"](out):
                        cont = False
            else:
                cont = step["handler"](stdout)
        except Exception as e:  # noqa: BLE001
            self.fail(f"{step['title']}：{e}")
            return False
        self.idx += 1
        if not cont:
            self.done = True
            return False
        if self.idx >= len(self.steps):
            self._finish_if_needed()
            return False
        return True

    def fail(self, message: str) -> None:
        """执行器发现进程失败时调用。"""
        self.error = message
        self.done = True
        self.result.ok = False
        self.result.notes.append(f"分析失败：{message}")
        runlog.log("quality", f"失败：{message}")
        self._emit("失败", 0.0, None)

    # -------------------------------------------------- 构建
    def _append(self, title: str, argv: list[str], progress: bool,
                handler, expect_s: float = 0.0) -> None:
        self.steps.append({"title": title, "argv": argv,
                           "progress": progress, "handler": handler,
                           "expect_s": float(expect_s)})

    def _append_parallel(self, title: str, subs: list[dict]) -> None:
        """把若干互不依赖的子命令合成一个并行步骤。

        子步骤字段与单步相同（title / argv / progress / handler / expect_s）；
        执行器同时启动它们，全部结束后按顺序把各自 stdout 交给 handler。
        """
        self.steps.append({"title": title, "parallel": subs,
                           "argv": subs[0]["argv"],
                           "progress": subs[0].get("progress", False),
                           "handler": None,
                           "expect_s": float(subs[0].get("expect_s", 0.0))})

    def _build(self) -> None:
        try:
            self.workdir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.fail(f"无法创建分析目录：{e}")
            return
        fill_sizes(self.result, self.dist, self.ref)
        self._append("读取规格（原始）", build_spec_command(self.ref), False,
                     lambda out: self._on_spec(self.ref, "ref", out))
        self._append("读取规格（成片）", build_spec_command(self.dist), False,
                     lambda out: self._on_spec(self.dist, "dist", out))

    def _emit(self, stage: str, pct: float, eta_s: float | None) -> None:
        if self.on_progress is None:
            return
        try:
            self.on_progress(stage, max(0.0, min(1.0, float(pct))), eta_s)
        except Exception:  # noqa: BLE001
            pass

    def _score_fps(self) -> float:
        """参与评分的帧率：帧率对齐评价下是**成片**帧率（参考已抽帧到该帧率）。"""
        ref: VideoSpec | None = self._data.get("ref_spec")
        dist: VideoSpec | None = self._data.get("dist_spec")
        if self._decim and dist is not None and dist.fps > 0:
            return dist.fps
        return ref.fps if ref is not None else 0.0

    # -------------------------------------------------- L1 与计划
    def _on_spec(self, path: str, key: str, stdout: str) -> bool:
        spec, _pts = parse_probe_output(path, stdout)
        self._data[f"{key}_spec"] = spec
        if "ref_spec" in self._data and "dist_spec" in self._data:
            return self._after_specs()
        return True

    def _after_specs(self) -> bool:
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        pre = evaluate_precheck(ref, dist, [], [], probe=None,
                                require_probe=False,
                                allow_unmatched=self.allow_unmatched,
                                skip_timeline=True, compare=self.compare)
        if not pre.ok:
            if self._needs_tail_probe(pre):
                return self._append_tail_probe(ref, dist)
            self._reject(pre)
            return False
        return self._after_l1(pre)

    def _needs_tail_probe(self, pre: PrecheckResult) -> bool:
        """L1 只有「时长一致」一项没过时，先别拒绝：容器时长口径不同（MP4 按样本表
        求和、不计合成时间空档；MKV 计入末帧时长并按毫秒取整），同一批帧两边能
        差出好几帧。改读末段逐帧 pts 求帧时间轴跨度再判一次。

        帧率对齐评价（`COMPARE_FRAME_MATCH`）不走这条路：该模式下容差已按成片帧
        放宽到 2 帧，且它的时长口径问题另有逐帧抽帧核对兜底。
        """
        if self.compare == COMPARE_FRAME_MATCH:
            return False
        failed = [c.name for c in pre.checks if not c.ok]
        return failed == ["duration"]

    def _append_tail_probe(self, ref: VideoSpec, dist: VideoSpec) -> bool:
        self._append("读取末段帧时间戳（原始）",
                     build_tail_pts_command(self.ref, ref.duration), False,
                     lambda out: self._on_tail("ref", out))
        self._append("读取末段帧时间戳（成片）",
                     build_tail_pts_command(self.dist, dist.duration), False,
                     lambda out: self._on_tail("dist", out))
        return True

    def _on_tail(self, side: str, stdout: str) -> bool:
        """末段 pts 回来：写回该侧的帧时间轴跨度，两侧齐了就重新判 L1。"""
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        spec = ref if side == "ref" else dist
        spec.timeline_duration = timeline_duration_from_last_pts(
            spec, parse_pts_json(stdout))
        if side != "dist":
            return True
        pre = evaluate_precheck(ref, dist, [], [], probe=None,
                                require_probe=False,
                                allow_unmatched=self.allow_unmatched,
                                skip_timeline=True, compare=self.compare)
        if not pre.ok:
            self._reject(pre)
            return False
        return self._after_l1(pre)

    def _after_l1(self, pre: PrecheckResult) -> bool:
        """L1 通过后的主流程：确定缩放 / 抽帧方案、规划窗口、排时间轴核对步骤。"""
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        self._data["l1_checks"] = pre.checks
        self._data["l1_notes"] = list(pre.notes)

        # 缩放评价：决定要缩放哪一侧、缩到多大（严格模式或分辨率一致时为 None）
        self._scale = plan_scale(self.compare, ref, dist)
        self.result.scaling = dict(self._scale) if self._scale else {}
        # 帧率对齐评价：抽帧方案（相位在时间轴核对阶段搜索确定）
        self._fm = plan_frame_match(self.compare, ref, dist)
        self._decim = None
        self._fm_tried = []
        self._fm_pts = {}
        self._fm_pos = 0
        self._verify_done = 0

        size = max(self.result.in_size, self.result.out_size)
        sampled, reason = qs.should_sample(ref.duration, size, self.mode)
        if sampled:
            self._windows = qs.plan_windows(ref.duration, self.window_count,
                                            self.window_dur)
            self._verify = list(self._windows)
            self._full = False
        else:
            self._windows = [qs.WindowSpec(index=0, start_s=0.0,
                                           dur_s=ref.duration)]
            self._verify = qs.plan_windows(ref.duration,
                                           VERIFY_WINDOW_COUNT,
                                           VERIFY_WINDOW_DUR)
            self._full = True

        scored_seconds = sum(w.dur_s for w in self._windows)
        est_fps = (dist.fps if (self._fm and self._fm.get("needed")
                                and dist.fps > 0) else ref.fps)
        self.result.sampling = {
            "mode": "sampled" if not self._full else "full",
            "reason": reason,
            "window_count": len(self._windows),
            "window_dur": (self._windows[0].dur_s if self._windows else 0.0),
            "coverage": (scored_seconds / ref.duration if ref.duration else 0.0),
            "estimate_s": qs.estimate_seconds(
                ref.duration, ref.width, ref.height, est_fps,
                scored_seconds=(None if self._full else scored_seconds),
                n_subsample=self.n),
        }
        self._emit("预检：时间轴核对", 0.0,
                   self.result.sampling.get("estimate_s"))

        # 续跑：计划一致且窗口结论已落盘时跳过
        self._plan_inputs = qs.inputs_fingerprint([self.ref, self.dist])
        self._plan_ok = False
        if self.resume:
            saved = qs.load_plan(self.workdir)
            self._plan_ok = qs.plan_matches(
                saved, inputs=self._plan_inputs, n_subsample=self.n,
                model=self.model, windows=self._windows, compare=self.compare)
        self._plan_data = {
            "inputs": self._plan_inputs, "n_subsample": self.n,
            "model": self.model, "mode": self.result.sampling["mode"],
            "compare": self.compare,
            "scale": (dict(self._scale) if self._scale else {}),
            "frame_match": (dict(self._fm) if self._fm else {}),
            "windows": [w.to_dict() for w in self._windows],
        }
        qs.save_plan(self.workdir, self._plan_data)

        if not self._verify:
            return self._after_verify()
        if self._fm and self._fm.get("needed"):
            # 帧率对齐：逐窗口读「实际输出」的时间戳，并在首个窗口搜索相位
            self._append_fm_verify(self._verify[0])
            return True
        for i, w in enumerate(self._verify):
            self._append(f"时间轴核对 {i + 1}/{len(self._verify)}（原始）",
                         build_window_pts_command(self.ref, w.start_s, w.dur_s),
                         False,
                         lambda out, w=w: self._on_verify(w, "ref", out))
            self._append(f"时间轴核对 {i + 1}/{len(self._verify)}（成片）",
                         build_window_pts_command(self.dist, w.start_s, w.dur_s),
                         False,
                         lambda out, w=w: self._on_verify(w, "dist", out))
        return True

    # -------------------------------------------------- L2 时间轴
    def _on_verify(self, w: qs.WindowSpec, side: str, stdout: str) -> bool:
        ref: VideoSpec = self._data["ref_spec"]
        tol = _time_tolerance(ref)
        pts = parse_window_pts(stdout, w.start_s, w.dur_s, tol)
        store = self._data.setdefault("verify", {})
        store[f"{w.index}_{side}"] = pts
        if side == "ref":
            return True

        ref_pts = store[f"{w.index}_ref"]
        pre = evaluate_precheck(ref, self._data["dist_spec"], ref_pts, pts,
                                probe=None, require_probe=False,
                                allow_unmatched=self.allow_unmatched,
                                skip_l1=True, compare=self.compare)
        label = f"时间轴核对窗口 {w.start_s:.1f}s 起 {w.dur_s:.0f}s"
        if not pre.ok:
            # 报告里要能看到完整的预检明细：把 L1 的结论并回来
            pre.checks = list(self._data.get("l1_checks", [])) + pre.checks
            pre.reasons.insert(0, f"{label} 未通过")
            self._reject(pre)
            return False

        self._data.setdefault("verify_notes", []).extend(pre.notes)
        self._data.setdefault("verify_by_index", {})[w.index] = {
            "pairing": pre.pairing, "ref_frames": len(ref_pts),
            "dist_frames": len(pts), "notes": list(pre.notes)}
        self._data.setdefault("pairings", []).append(pre.pairing)
        self._verify_done += 1
        if self._verify_done >= len(self._verify):
            return self._after_verify()
        return True

    # -------------------------------------------------- 帧率对齐：相位搜索与核对
    def _append_fm_verify(self, w: qs.WindowSpec) -> None:
        """先读成片在该窗口**实际输出**的时间戳（与评分命令同 seek / 同 -t）。"""
        self._append(f"读取成片时间戳（窗口 {w.index + 1}）",
                     build_frame_pts_command(self.dist, w.start_s, w.dur_s),
                     False, lambda out, w=w: self._on_fm_dist_pts(w, out))

    def _on_fm_dist_pts(self, w: qs.WindowSpec, stdout: str) -> bool:
        pts = parse_framecrc_pts(stdout)
        self._fm_pts[w.index] = {"dist": pts}
        if not pts:
            return self._reject_fm(w, None, "未能读取成片逐帧时间戳")
        if self._decim is None:
            self._fm_tried = []
            self._append_fm_candidate(w, 0)
        else:
            self._append_fm_check(w)
        return True

    def _append_fm_candidate(self, w: qs.WindowSpec, phase: int) -> None:
        plan = dict(self._fm or {})
        plan["phase"] = phase
        vf = decimate_filter(plan, w.start_s, phase)
        self._append(f"试抽帧方案（相位 {phase}，窗口 {w.index + 1}）",
                     build_frame_pts_command(self.ref, w.start_s, w.dur_s, vf),
                     False,
                     lambda out, w=w, p=phase: self._on_fm_candidate(w, p, out))

    def _on_fm_candidate(self, w: qs.WindowSpec, phase: int,
                         stdout: str) -> bool:
        ref_pts = parse_framecrc_pts(stdout)
        res = pair_decimated(ref_pts, self._fm_pts[w.index]["dist"],
                             _time_tolerance(self._data["ref_spec"]),
                             self.allow_unmatched)
        self._fm_tried.append(phase)
        if res["ok"]:
            self._decim = dict(self._fm or {})
            self._decim["phase"] = phase
            self._plan_data["frame_match"] = dict(self._decim)
            try:
                qs.save_plan(self.workdir, self._plan_data)
            except OSError:
                pass
            runlog.log("quality", f"帧率对齐：选定相位 {phase}（k="
                                  f"{(self._fm or {}).get('k')}）")
            return self._after_fm_window(w, res, ref_pts)
        if phase + 1 < int((self._fm or {}).get("k", 1) or 1):
            self._append_fm_candidate(w, phase + 1)
            return True
        return self._reject_fm(w, res, "")

    def _append_fm_check(self, w: qs.WindowSpec) -> None:
        vf = decimate_filter(self._decim or {}, w.start_s,
                             int((self._decim or {}).get("phase", 0)))
        self._append(f"抽帧对齐核对（窗口 {w.index + 1}）",
                     build_frame_pts_command(self.ref, w.start_s, w.dur_s, vf),
                     False, lambda out, w=w: self._on_fm_check(w, out))

    def _on_fm_check(self, w: qs.WindowSpec, stdout: str) -> bool:
        ref_pts = parse_framecrc_pts(stdout)
        res = pair_decimated(ref_pts, self._fm_pts[w.index]["dist"],
                             _time_tolerance(self._data["ref_spec"]),
                             self.allow_unmatched)
        if not res["ok"]:
            return self._reject_fm(w, res, "")
        return self._after_fm_window(w, res, ref_pts)

    def _after_fm_window(self, w: qs.WindowSpec, res: dict,
                         ref_pts: list[float]) -> bool:
        pairing = res["pairing"]
        dist_pts = self._fm_pts[w.index]["dist"]
        self._fm_pts[w.index]["ref"] = ref_pts
        self._data.setdefault("verify_by_index", {})[w.index] = {
            "pairing": pairing, "ref_frames": len(ref_pts),
            "dist_frames": len(dist_pts), "notes": []}
        self._data.setdefault("pairings", []).append(pairing)
        self._verify_done += 1
        self._fm_pos += 1
        if self._verify_done >= len(self._verify):
            return self._after_verify()
        self._append_fm_verify(self._verify[self._fm_pos])
        return True

    def _reject_fm(self, w: qs.WindowSpec, res: dict | None,
                   note: str) -> bool:
        """抽帧后无法与成片逐帧对应：拒绝出分（不猜、不放行）。"""
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        tol = _time_tolerance(ref)
        if res is None:
            detail = note or "未能读取逐帧时间戳"
        else:
            p = res["pairing"]
            detail = (f"抽帧后配对 {p['matched']} 帧，未配对 "
                      f"{p['only_ref'] + p['only_dist']} 帧"
                      f"（允许 {res['limit']}），最大偏差 "
                      f"{p['max_delta'] * 1000:.1f}ms（容差 {tol * 1000:.1f}ms）")
            if self._decim is None and self._fm_tried:
                detail += f"；已试相位 {self._fm_tried}，均无法与成片时间戳对应"
        label = f"时间轴核对窗口 {w.start_s:.1f}s 起 {w.dur_s:.0f}s"
        checks = list(self._data.get("l1_checks", []))
        checks.append(CheckItem("L2", "decim_pair", "抽帧后逐帧时间戳一一对应",
                                False, detail))
        pre = PrecheckResult(
            ok=False, mode="rejected", code="decim_pair",
            reasons=[f"{label} 未通过", f"抽帧后逐帧时间戳一一对应：{detail}"],
            checks=checks, ref=ref, dist=dist, probe=None,
            pairing=(res["pairing"] if res else {}),
            notes=list(self._data.get("l1_notes", [])))
        self._reject(pre)
        return False

    def _activity_probe_times(self, ref: VideoSpec) -> list[float]:
        """帧率对齐评价：按画面活动度自适应选探针时间点。

        预扫只解参考的关键帧（长视频 1~2s），每段取活动度最高的时刻。
        预扫失败/超时/样本不足返回 []，调用方退回等间距 `probe_times`。
        """
        samples, meta = scan_activity(self.ref, ref, self.workdir)
        plan = plan_probe_times(samples, ref.duration)
        acts = {round(t, 3): a for t, a in samples}
        self._data["probe_scan"] = dict(meta, used=bool(plan), plan=list(plan),
                                        activity=[acts.get(t) for t in plan])
        if not plan:
            runlog.log("quality",
                       f"画面活动度预扫不可用（{meta.get('reason') or '样本不足'}），"
                       f"探针点退回等间距")
            return []
        runlog.log("quality",
                   f"画面活动度预扫：{meta.get('points')} 个采样点，"
                   f"{meta.get('elapsed_s', 0)}s，探针点 {plan}")
        self._data["probe_scan_note"] = (
            f"内容探针：按画面活动度自适应选取 {len(plan)} 个高变化时刻"
            f"（预扫 {meta.get('points', 0)} 点 / {meta.get('elapsed_s', 0):.1f}s），"
            f"尽量避开静态片段")
        return plan

    def _after_verify(self) -> bool:
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        checks = list(self._data.get("l1_checks", []))
        pairings = self._data.get("pairings", [])
        if pairings:
            matched = sum(p.get("matched", 0) for p in pairings)
            unmatched = sum(p.get("only_ref", 0) + p.get("only_dist", 0)
                            for p in pairings)
            max_delta = max((p.get("max_delta", 0.0) for p in pairings),
                            default=0.0)
            checks.append(CheckItem(
                "L2", "pts_pair", "逐帧时间戳一一对应", True,
                f"{len(pairings)} 个窗口共配对 {matched} 帧，未配对 {unmatched} 帧，"
                f"最大偏差 {max_delta * 1000:.1f}ms"))
        self._data["l1l2"] = PrecheckResult(
            ok=True, mode=self.compare, code="", reasons=[], checks=checks,
            ref=ref, dist=dist, probe=None,
            pairing=({"matched": sum(p.get("matched", 0) for p in pairings),
                      "only_ref": sum(p.get("only_ref", 0) for p in pairings),
                      "only_dist": sum(p.get("only_dist", 0) for p in pairings),
                      "max_delta": max((p.get("max_delta", 0.0)
                                        for p in pairings), default=0.0)}
            if pairings else {}),
            notes=list(dict.fromkeys(
                list(self._data.get("l1_notes", []))
                + list(self._data.get("verify_notes", [])))))

        # L3 探针（绝对时间点，与窗口无关）
        times = probe_times(ref)
        neighbors = bool(self._decim and dist.fps > 0 and ref.fps > 0)
        if neighbors:
            # 帧率对齐评价：先按画面活动度自适应选探针时刻（静态/慢画面分辨不出
            # 相邻源帧）；预扫不可用时退回等间距时间点
            times = self._activity_probe_times(ref) or times
            # 对齐到成片帧率网格：否则可能取到参考里被丢弃的那一帧
            times = [round(t * dist.fps) / dist.fps for t in times]
        self._data["probe_times"] = times
        self._data["probe_scores"] = []
        self._data["baseline_scores"] = []
        self._data["probe_offset_scores"] = {off: [] for off in NEIGHBOR_OFFSETS}
        self._data["probe_calib"] = {}
        total = len(times)
        for i, t in enumerate(times):
            if neighbors:
                # 帧率对齐评价：五方向内容比对（-2 / -1 / 0 / +1 / +2 源帧）。
                # 先校准「成片在探针时间实际落到第几帧」，再拿参考的对应相邻
                # 源帧来比 —— 两侧不能用同一个 t，容器起始偏移不同会错一帧。
                d_seek = max(0.0, round(t - 0.5 / dist.fps, 6))
                self._data["probe_calib"][i] = {"t": t, "d_seek": d_seek,
                                                "j": None}
                self._append(
                    f"内容探针定位 {i + 1}/{total}",
                    build_probe_calib_command(self.dist, d_seek),
                    False,
                    lambda out, i=i: self._on_probe_calib(i, out))
            else:
                # 严格模式（同帧率）：三方向内容比对 —— 成片同一帧分别对
                # 参考的前一帧 / 同帧 / 后一帧（参考侧 seek 平移 ±1 帧）。
                # 判定看排名（同帧最高）而不是绝对分：重压缩会把三方向的
                # SSIM 一起拉低，旧的固定差阈值会把重压缩成片误判成错位。
                ref_fps = ref.fps
                for off in STRICT_PROBE_OFFSETS:
                    tag = STRICT_PROBE_FILE_TAG[off]
                    log_name = f"probe_{tag}_{i}.log"
                    self._append(
                        f"内容探针（{STRICT_PROBE_LABELS[off]}）{i + 1}/{total}",
                        build_probe_command(self.dist, self.ref, t,
                                            log_name, scale=self._scale,
                                            decim=self._decim,
                                            ref_offset=off, ref_fps=ref_fps),
                        False,
                        lambda out, off=off, log_name=log_name:
                        self._on_probe_offset(log_name, off))
        if total == 0:
            return self._after_probes()
        return True

    # -------------------------------------------------- L3 探针
    def _on_probe_calib(self, i: int, stdout: str) -> bool:
        """校准步回来：算出成片落点帧 j，追加该点的 5 个邻帧方向探针。"""
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        cal = self._data["probe_calib"][i]
        j_land = calibration_frame(stdout, cal["d_seek"],
                                   first_frame_offset(dist), dist.fps)
        cal["j"] = j_land
        total = len(self._data["probe_times"])
        k = int((self._decim or {}).get("k", 1) or 1)
        ts_phase = int((self._decim or {}).get("phase", 0) or 0)
        if j_land is not None:
            base_idx = neighbor_base_index(ref, k, j_land, dist, ts_phase)
            cal["base_idx"] = base_idx
            for off in NEIGHBOR_OFFSETS:
                tag = NEIGHBOR_FILE_TAG[off]
                log_name = f"neighbor_{tag}_{i}.log"
                r_seek = neighbor_ref_seek(ref, base_idx, off)
                self._append(
                    f"邻帧探针（{NEIGHBOR_LABELS[off]}）{i + 1}/{total}",
                    build_neighbor_probe_command(self.dist, self.ref,
                                                 cal["d_seek"], r_seek, log_name),
                    False,
                    lambda out, i=i, off=off, log_name=log_name:
                    self._on_probe_offset(log_name, off))
        elif self.idx >= len(self.steps) - 1:
            # 最后一个探针点也没校准出来：没有后续步骤了，直接走判定（缺分 → failed）
            return self._after_probes()
        return True

    def _on_probe_offset(self, log: str, off: int) -> bool:
        score = parse_probe_score(self.workdir / log)
        if score is not None:
            self._data["probe_offset_scores"][off].append(score)
        if self.idx >= len(self.steps) - 1:
            return self._after_probes()
        return True

    def _on_probe(self, log: str, key: str) -> bool:
        score = parse_probe_score(self.workdir / log)
        if score is not None:
            self._data[key].append(score)
        if self.idx >= len(self.steps) - 1:
            return self._after_probes()
        return True

    def _after_probes(self) -> bool:
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        neighbors = bool(self._decim and dist.fps > 0 and ref.fps > 0)
        if neighbors:
            probe = judge_probe_neighbors(
                self._data.get("probe_times", []),
                self._data.get("probe_offset_scores", {}))
            title = "内容探针（邻帧五方向比对）"
        else:
            probe = judge_probe_strict(
                self._data.get("probe_times", []),
                self._data.get("probe_offset_scores", {}))
            title = "内容探针（三方向比对）"
        base: PrecheckResult = self._data["l1l2"]
        checks = list(base.checks)
        checks.append(CheckItem("L3", "probe", title,
                                probe.verdict == "pass", probe.detail))
        ok = probe.verdict == "pass"
        notes = list(base.notes)
        if ok and probe.ambiguous:
            if neighbors:
                notes.append(
                    "内容探针：部分/全部探针点相邻源帧得分接近（分辨不出"
                    "方向），已按候选集交集判定、按时间网格相位评分；详见预检明细")
            else:
                notes.append(
                    "内容探针：部分/全部探针点相邻参考帧得分接近（分辨不出"
                    "方向），已按三方向排名判定为对应同帧；详见预检明细")
        pre = PrecheckResult(
            ok=ok, mode=(self.compare if ok else "rejected"),
            code="" if ok else "probe",
            reasons=[] if ok else [f"{title}：{probe.detail}"],
            checks=checks, ref=ref, dist=dist, probe=probe,
            pairing=base.pairing, notes=notes)
        if not ok:
            self._reject(pre)
            return False
        self._apply_content_phase(probe)
        self.result.precheck = pre
        return self._append_window_steps(self._windows)

    def _apply_content_phase(self, probe: ProbeResult) -> None:
        """内容探针判定的源帧偏移 → 抽帧相位，供后续评分命令使用。

        时间戳配对只能确定一个「时间网格相位」；成片若固定取的是网格后一
        源帧（ffmpeg fps 滤镜在源首帧非 0 时的行为），内容相位 = 时间相位 +
        内容偏移。评分的抽帧必须按**内容相位**抽，否则配到的全是错一帧的参考帧
        （实测相位 1 时 SSIM 0.889 / VMAF 68，内容相位下 0.974 / 96）。

        偏移的坐标系已经由 `neighbor_base_index` 锚定在时间相位实际选中的
        源帧上：0 = 该相位选中的帧，±1 = 它前/后一个源帧，所以
        `(ts_phase + off) % k` 就是内容相位，直接换相位即可。
        """
        off = probe.content_offset
        if not self._decim or off in (None, 0):
            return
        k = int(self._decim.get("k", 1) or 1)
        ts_phase = int(self._decim.get("phase", 0))
        new_phase = (ts_phase + int(off)) % k
        if new_phase == ts_phase:
            return
        self._decim["ts_phase"] = ts_phase
        self._decim["content_offset"] = int(off)
        self._decim["phase"] = new_phase
        self._plan_data["frame_match"] = dict(self._decim)
        try:
            qs.save_plan(self.workdir, self._plan_data)
        except OSError:
            pass
        runlog.log("quality", f"帧率对齐：内容探针判定成片对应参考偏移 "
                              f"{int(off):+d} 源帧，抽帧相位 {ts_phase} → {new_phase}")

    # -------------------------------------------------- 窗口评分
    def _append_window_steps(self, windows: list[qs.WindowSpec]) -> bool:
        ref: VideoSpec = self._data["ref_spec"]
        for w in windows:
            if w.index in self._results:
                continue
            meta = (qs.load_window_meta(self.workdir, w.index)
                    if (self.resume and self._plan_ok) else None)
            if meta and meta.get("start_s") is not None:
                restored = self._restore_window(w, meta)
                if restored is not None:
                    self._results[w.index] = restored
                    self._resumed += 1
                    continue
            self._pending_windows.append(w)
            vmaf_name, ssim_name = self._log_names(w)
            if self._full:
                vmaf_cmd = build_vmaf_command(self.dist, self.ref, vmaf_name,
                                              self.n, self.model,
                                              with_progress=True,
                                              scale=self._scale,
                                              decim=self._decim,
                                              threads=self._vmaf_threads)
                ssim_cmd = build_ssim_command(self.dist, self.ref, ssim_name,
                                              with_progress=True,
                                              scale=self._scale,
                                              decim=self._decim)
            else:
                vmaf_cmd = build_window_vmaf_command(
                    self.dist, self.ref, w.start_s, w.dur_s, vmaf_name,
                    self.n, self.model, with_progress=True, scale=self._scale,
                    decim=self._decim, threads=self._vmaf_threads)
                ssim_cmd = build_window_ssim_command(
                    self.dist, self.ref, w.start_s, w.dur_s, ssim_name,
                    with_progress=True, scale=self._scale, decim=self._decim)
            title = (f"窗口 {w.index + 1}/{len(self._windows)}"
                     f"（{w.start_s:.0f}s 起 {w.dur_s:.0f}s）"
                     + ("·加密采样" if w.refine else ""))
            self._window_t0[w.index] = time.time()
            expect = (ref.duration if self._full else w.dur_s)
            vmaf_sub = {
                "title": f"{title} VMAF", "argv": vmaf_cmd, "progress": True,
                "expect_s": expect,
                "handler": lambda out, w=w, n=vmaf_name:
                self._on_window_vmaf(w, n),
            }
            ssim_sub = {
                "title": f"{title} SSIM", "argv": ssim_cmd, "progress": True,
                "expect_s": expect,
                "handler": lambda out, w=w, n=ssim_name:
                self._on_window_ssim(w, n),
            }
            if self.parallel_score:
                # 多核设备：VMAF 与 SSIM 互相独立，同时跑（各写各的日志）
                self._append_parallel(title, [vmaf_sub, ssim_sub])
            else:
                self._append(vmaf_sub["title"], vmaf_cmd, True,
                             vmaf_sub["handler"], expect_s=expect)
                self._append(ssim_sub["title"], ssim_cmd, True,
                             ssim_sub["handler"], expect_s=expect)
            self._emit(f"评分：{title}",
                       self.progress_pct(), self.eta_s())
        if not self._pending_windows:
            return self._after_windows()
        return True

    def _log_names(self, w: qs.WindowSpec) -> tuple[str, str]:
        if self._full:
            return "vmaf.json", "ssim.log"
        return qs.window_vmaf_name(w.index), qs.window_ssim_name(w.index)

    def _window_result(self, w: qs.WindowSpec) -> WindowResult:
        win = self._results.get(w.index)
        if win is None:
            win = WindowResult(index=w.index, start_s=w.start_s,
                               dur_s=w.dur_s, refine=w.refine)
            info = self._data.get("verify_by_index", {}).get(w.index, {})
            win.pairing = dict(info.get("pairing", {}) or {})
            win.ref_frames = int(info.get("ref_frames", 0) or 0)
            win.dist_frames = int(info.get("dist_frames", 0) or 0)
            self._results[w.index] = win
        return win

    def _on_window_vmaf(self, w: qs.WindowSpec, log_name: str) -> bool:
        win = self._window_result(w)
        if win.verdict == "rejected":
            return True                    # 该窗口已判失败，跳过评分
        try:
            summary, frames = parse_vmaf_json(self.workdir / log_name,
                                              model=self.model,
                                              n_subsample=self.n)
        except (OSError, ValueError, KeyError) as e:
            win.verdict = "rejected"
            win.vmaf = None
            win.note = f"VMAF 解析失败：{e}"
            warn_msg = f"窗口 {w.index} VMAF 解析失败（invalid）：{e}"
            if warn_msg not in self.result.warnings:
                self.result.warnings.append(warn_msg)
            runlog.log("quality", f"窗口 {w.index} VMAF 解析失败：{e}")
            return True
        ref: VideoSpec = self._data["ref_spec"]
        win.vmaf = summary
        win.raw_vmaf_path = str(self.workdir / log_name)
        win.worst_frames = pick_worst_frames(frames, self._score_fps())
        return True

    def _on_window_ssim(self, w: qs.WindowSpec, log_name: str) -> bool:
        win = self._window_result(w)
        ssim_error = ""
        if win.verdict != "rejected":
            try:
                win.ssim = parse_ssim_log(self.workdir / log_name)
                win.raw_ssim_path = str(self.workdir / log_name)
                win.verdict = "ok"
            except (OSError, ValueError) as e:
                ssim_error = f"SSIM 解析失败：{e}"
                win.verdict = "ok"          # VMAF 仍有效，只是缺 SSIM
                runlog.log("quality", f"窗口 {w.index} {ssim_error}")
        win.elapsed_s = time.time() - self._window_t0.get(w.index, time.time())
        win.note = "；".join(x for x in (self._window_note(win), ssim_error)
                            if x)
        self._window_costs.append(win.elapsed_s)
        self._pending_windows = [x for x in self._pending_windows
                                 if x.index != w.index]
        self._scored.append(win)
        self._save_window(win)
        self._emit(f"窗口 {w.index + 1} 完成", self.progress_pct(), self.eta_s())
        if not self._pending_windows:
            return self._after_windows()
        return True

    def _window_note(self, win: WindowResult) -> str:
        parts: list[str] = []
        if win.pairing.get("only_ref") or win.pairing.get("only_dist"):
            parts.append(f"未配对 {win.pairing.get('only_ref', 0) + win.pairing.get('only_dist', 0)} 帧")
        if win.refine:
            parts.append("加密采样")
        if win.vmaf is not None and getattr(win.vmaf, "partial", False):
            parts.append("VMAF 日志 partial（不进入全局统计）")
        return "；".join(parts)

    def _save_window(self, win: WindowResult) -> None:
        try:
            qs.save_window_meta(self.workdir, win.index, {
                "index": win.index, "start_s": win.start_s,
                "dur_s": win.dur_s, "refine": win.refine,
                "verdict": win.verdict, "note": win.note,
                "ref_frames": win.ref_frames, "dist_frames": win.dist_frames,
                "pairing": win.pairing,
                "vmaf": (asdict(win.vmaf) if win.vmaf else None),
                "ssim": (asdict(win.ssim) if win.ssim else None),
                "worst_frames": [asdict(x) for x in win.worst_frames],
                "raw_vmaf_path": win.raw_vmaf_path,
                "raw_ssim_path": win.raw_ssim_path,
                "elapsed_s": win.elapsed_s,
                "decim_phase": ((self._decim or {}).get("phase")
                                if self._decim else None),
            })
        except Exception as e:  # noqa: BLE001
            runlog.log("quality", f"保存窗口结论失败：{e}")

    def _restore_window(self, w: qs.WindowSpec, meta: dict
                        ) -> WindowResult | None:
        try:
            # 抽帧相位变了就不能复用旧结论（旧分数是按另一套抽帧规则算的）
            want = (self._decim or {}).get("phase") if self._decim else None
            if meta.get("decim_phase") != want:
                return None
            win = WindowResult(
                index=w.index, start_s=w.start_s, dur_s=w.dur_s,
                refine=w.refine, verdict=meta.get("verdict", "ok"),
                note=meta.get("note", ""),
                ref_frames=int(meta.get("ref_frames", 0)),
                dist_frames=int(meta.get("dist_frames", 0)),
                pairing=meta.get("pairing", {}) or {},
                raw_vmaf_path=meta.get("raw_vmaf_path", ""),
                raw_ssim_path=meta.get("raw_ssim_path", ""),
                elapsed_s=float(meta.get("elapsed_s", 0.0)))
            if meta.get("vmaf"):
                win.vmaf = VmafSummary(**meta["vmaf"])
            if meta.get("ssim"):
                win.ssim = SsimSummary(**meta["ssim"])
            win.worst_frames = [WorstFrame(**x)
                                for x in meta.get("worst_frames", [])]
            if win.vmaf is None or not Path(win.raw_vmaf_path).is_file():
                return None
            if win.ssim is not None and not Path(win.raw_ssim_path).is_file():
                win.ssim = None
            return win
        except (TypeError, ValueError, OSError):
            return None

    # -------------------------------------------------- 汇总与收尾
    def _after_windows(self) -> bool:
        scored = [self._results[k] for k in sorted(self._results)
                  if self._results[k].vmaf is not None]
        if not scored:
            self._reject_no_score()
            return False

        # 分级检测：低分窗口前后加密采样（只做一轮）
        if not self._refined and not self._full:
            means = [self._results.get(w.index).vmaf.mean
                     if self._results.get(w.index)
                     and self._results[w.index].vmaf else None
                     for w in self._windows]
            extra = qs.refine_windows(self._windows, means,
                                      self._data["ref_spec"].duration)
            if extra:
                self._refined = True
                base = len(self._windows)
                for i, w in enumerate(extra):
                    w.index = base + i
                    self._windows.append(w)
                self.result.sampling["refine_windows"] = len(extra)
                return self._append_window_steps(extra)

        self._finish_ok()
        return False

    def progress_pct(self) -> float:
        """整体进度（按步骤数粗估，执行器可叠加当前步骤内的细分进度）。"""
        total = max(1, len(self.steps))
        return min(0.99, self.idx / total)

    def eta_s(self) -> float | None:
        """剩余耗时估算：按已完成窗口的平均耗时 × 未完成窗口数。"""
        if not self._window_costs or not self._pending_windows:
            return None
        avg = sum(self._window_costs) / len(self._window_costs)
        return avg * len(self._pending_windows)

    def _finish_ok(self) -> None:
        ref: VideoSpec = self._data["ref_spec"]
        dist: VideoSpec = self._data["dist_spec"]
        windows = [self._results[k] for k in sorted(self._results)]
        vmaf, ssim, worst, low, low_stats = aggregate_windows(
            windows, self._score_fps(), n_subsample=self.n, model=self.model)
        result = self.result
        result.windows = windows
        result.vmaf = vmaf
        result.ssim = ssim
        result.worst_frames = worst
        result.low_intervals = low
        result.low_stats = low_stats
        result.raw_vmaf_path = next((w.raw_vmaf_path for w in windows
                                     if w.raw_vmaf_path), "")
        result.raw_ssim_path = next((w.raw_ssim_path for w in windows
                                     if w.raw_ssim_path), "")
        result.mode = self.compare
        result.compare = self.compare
        result.scaling = dict(self._scale) if self._scale else {}
        result.fps_align = (dict(self._decim) if self._decim else {})
        result.ok = vmaf is not None
        result.sampling["resumed_windows"] = self._resumed
        result.elapsed_s = time.time() - self._t0
        if result.ok:
            result.warnings.extend(self._data.get("verify_notes", []))
            result.warnings.extend(self._data.get("l1_notes", []))
            for win in windows:
                v = win.vmaf
                if v is None:
                    continue
                for msg in (getattr(v, "parse_warnings", None) or []):
                    if msg not in result.warnings:
                        result.warnings.append(msg)
            if result.scaling:
                side = ("成片上采样" if result.scaling["side"] == "dist"
                        else "原始下采样")
                result.warnings.append(
                    f"本次为缩放评价：{side} {result.scaling['from']} → "
                    f"{result.scaling['to']}（{result.scaling['flags']}），"
                    f"分数不可与严格模式的结果直接比较")
            if result.fps_align:
                fa = result.fps_align
                extra = ""
                if fa.get("content_offset") not in (None, 0):
                    extra = (f"；内容探针判定成片帧对应参考偏移 "
                             f"{int(fa['content_offset']):+d} 源帧，"
                             f"抽帧相位按内容对齐到 {fa.get('phase')}")
                result.warnings.append(
                    f"本次为帧率对齐评价：原始 {fa.get('ref_fps', 0):.3f} fps → "
                    f"成片 {fa.get('dist_fps', 0):.3f} fps"
                    f"（整数倍 {fa.get('k')}，相位 {fa.get('phase')}{extra}），"
                    f"参考已抽帧到成片帧率后再比较；分数只反映编码损失，"
                    f"不含降帧率本身的损失，不可与严格模式或缩放评价的结果直接比较")
                probe_res = (result.precheck.probe
                             if result.precheck is not None else None)
                if probe_res is not None and getattr(probe_res, "ambiguous", False):
                    result.warnings.append(
                        "内容探针：部分/全部探针点相邻源帧得分接近（分辨不出方向），"
                        "已按候选集交集判定，按时间网格相位评分")
                scan_note = self._data.get("probe_scan_note")
                if scan_note:
                    result.warnings.append(scan_note)
            if self._resumed:
                result.warnings.append(
                    f"本次续跑复用了 {self._resumed} 个已完成窗口的结果")
            runlog.log("quality",
                       f"分析完成：compare={self.compare} "
                       f"mode={result.sampling.get('mode')} "
                       f"windows={len(windows)} vmaf_mean="
                       f"{vmaf.mean:.2f} ssim={ssim.mean_all if ssim else 0:.4f}")
        self.done = True
        self._emit("完成", 1.0, 0.0)

    def _reject(self, pre: PrecheckResult) -> None:
        self.result.precheck = pre
        self.result.notes.append("未满足比较条件，未给出画质分数")
        self.result.elapsed_s = time.time() - self._t0
        self.done = True
        runlog.log("quality", f"预检未通过：{pre.code} {pre.reasons}")
        self._emit("不可比，未出分", 0.0, None)

    def _reject_no_score(self) -> None:
        pre = self.result.precheck
        if pre is None:
            pre = PrecheckResult(ok=False, mode="rejected", code="no_window",
                                 reasons=["没有任何窗口完成评分"])
        self._reject(pre)

    def _finish_if_needed(self) -> None:
        if self.done:
            return
        if self._results:
            self._finish_ok()
        else:
            self._reject_no_score()


# ---------------------------------------------------------------- 同步入口
def analyze(dist_path: str, ref_path: str, workdir: str | Path,
            n_subsample: int = DEFAULT_N_SUBSAMPLE,
            model: str = DEFAULT_MODEL, progress=None, *,
            mode: str = "auto", compare: str = COMPARE_STRICT,
            window_count: int = qs.DEFAULT_WINDOW_COUNT,
            window_dur: float = qs.DEFAULT_WINDOW_DUR,
            resume: bool = False,
            allow_unmatched: bool = True) -> QualityResult:
    """同步跑完整流程（测试与演示用；UI 走 quality_worker.QualityWorker）。

    progress: 可选回调 progress(stage: str, pct: float)。
    """
    def _cb(stage: str, pct: float, _eta: float | None):
        if progress is None:
            return
        try:
            progress(stage, pct)
        except Exception:  # noqa: BLE001
            pass

    pipe = QualityPipeline(dist_path, ref_path, workdir,
                           n_subsample=n_subsample, model=model, mode=mode,
                           compare=compare,
                           window_count=window_count, window_dur=window_dur,
                           resume=resume, allow_unmatched=allow_unmatched,
                           on_progress=_cb)
    while True:
        step = pipe.advance()
        if step is None:
            break
        subs = step.get("parallel")
        if subs:
            results = _run_parallel([s["argv"] for s in subs],
                                    cwd=pipe.workdir, timeout=None)
            failed = next(((s, r) for s, r in zip(subs, results)
                           if r[0] != 0), None)
            if failed is not None:
                sub, (code, _out, err) = failed
                tail = err.strip()[-300:]
                pipe.fail(f"{sub['title']} 失败（退出码 {code}）"
                          + (f"：{tail}" if tail else ""))
                break
            if not pipe.complete(step, [r[1] for r in results]):
                break
            continue
        code, out, err = _run(step["argv"], cwd=pipe.workdir, timeout=None)
        if code != 0:
            tail = err.strip()[-300:]
            pipe.fail(f"{step['title']} 失败（退出码 {code}）"
                      + (f"：{tail}" if tail else ""))
            break
        if not pipe.complete(step, out):
            break
    return pipe.result


def result_to_dict(result: QualityResult) -> dict:
    """结果转成可 JSON 序列化的 dict（只含汇总，用于报告落盘）。"""
    return asdict(result)


# ---------------------------------------------------------------- 报告
def _plain_fps(value: float) -> str:
    """摘要里的帧率写法：59.998 这类测量抖动直接写成 60，非整数保留两位。"""
    if abs(value - round(value)) < 0.01:
        return str(int(round(value)))
    return f"{value:.2f}"


def _plain_time_points(intervals: list[dict], limit: int = 4) -> str:
    points: list[str] = []
    for r in intervals[:limit]:
        start, end = r.get("start_s", 0.0), r.get("end_s", 0.0)
        if abs(end - start) < 0.005:
            points.append(f"{start:.2f}s")
        else:
            points.append(f"{start:.2f}–{end:.2f}s")
    text = "、".join(points)
    if len(intervals) > limit:
        text += f" 等 {len(intervals)} 处"
    return text


def _plain_summary_lines(result: QualityResult) -> list[str]:
    """报告开头的白话摘要：只解释测量结果与口径，不下合格/不合格结论。"""
    from .util import fmt_size

    lines = ["【先看这里】"]
    size_line = (f"体积从 {fmt_size(result.in_size)} 变成 "
                 f"{fmt_size(result.out_size)}，节省了 {result.saved_ratio:.2f}%")
    if result.in_bitrate and result.out_bitrate:
        size_line += (f"；码率从 {result.in_bitrate / 1000:.0f} 降到 "
                      f"{result.out_bitrate / 1000:.0f} kbps")
    lines.append(f"  · 省了多少：{size_line}")

    pre = result.precheck
    if pre is not None and not pre.ok:
        lines.append("  · 为什么没有分数：两侧画面没能确认一一对应，直接打分容易失真，"
                     "所以这次主动不出分（不代表画质一定差）。")
        if pre.reasons:
            lines.append("  · 卡在哪里：")
            for reason in pre.reasons[:3]:
                lines.append(f"      - {reason}")
        lines.append("  · 怎么办：如果是帧率或分辨率不一致，可以在面板换用对应的"
                     "评价模式重试；每项检查为什么没过，见下方明细。")
        return lines

    v = result.vmaf
    s = result.ssim
    if v is not None:
        quality_line = (f"VMAF 平均 {v.mean:.2f} / 100，最低 {v.minimum:.2f}")
        if s is not None:
            quality_line += f"；SSIM 平均 {s.mean_all:.4f}"
        lines.append(f"  · 有多接近原片：{quality_line}")
        lines.append("    （VMAF 越接近 100、SSIM 越接近 1，画面就越接近原片）")

        stats = result.low_stats or {}
        if result.low_intervals:
            points = _plain_time_points(result.low_intervals)
            weak = f"{points} 相对本片略低（最低 {v.minimum:.2f} 分）"
        elif result.worst_frames:
            worst_t = result.worst_frames[0].time_s
            weak = f"最低分在约 {worst_t:.2f}s（{v.minimum:.2f} 分）"
        else:
            weak = f"最低分为 {v.minimum:.2f} 分"
        lines.append(f"  · 哪里弱一点：{weak}")
        if stats.get("total_frames"):
            abs_frames = int(stats.get("abs_low_frames", 0) or 0)
            abs_limit = float(stats.get("abs_threshold", ABS_LOW_VMAF))
            if abs_frames:
                lines.append(f"    其中有 {abs_frames} 个评分帧低于 {abs_limit:.0f} 分"
                             "（绝对偏低），可重点回看这些位置。")
            else:
                lines.append(f"    评分帧里没有低于 {abs_limit:.0f} 分的画面。")

    compare = result.compare or COMPARE_STRICT
    if compare == COMPARE_FRAME_MATCH:
        fa = result.fps_align or {}
        ref_fps = float(fa.get("ref_fps") or (pre.ref.fps if pre and pre.ref else 0))
        dist_fps = float(fa.get("dist_fps") or (pre.dist.fps if pre and pre.dist else 0))
        fps_txt = (f"{_plain_fps(ref_fps)} → {_plain_fps(dist_fps)} fps"
                   if ref_fps > 0 and dist_fps > 0 else "降低帧率")
        lines.append(
            f"  · 这次怎么比：原片帧率更高（{fps_txt}），已把原片抽帧对齐成片，"
            "并按画面内容校准了取帧位置。")
        lines.append("    注意：分数只反映压缩本身的损失，不包含降帧率的损失，"
                     "不能直接拿去和严格模式的分数比。")
    elif result.scaling:
        sc = result.scaling
        side = "把成片放大" if sc.get("side") == "dist" else "把原片缩小"
        lines.append(f"  · 这次怎么比：两侧分辨率不同，先{side}到同一尺寸再比；"
                     "分数不能直接和严格模式比。")
    else:
        lines.append("  · 这次怎么比：分辨率、帧率一致，原片和成片按同一时间点直接对比"
                     "（严格模式）。")

    sampling = result.sampling or {}
    if sampling.get("mode") == "sampled":
        scope = (f"抽样窗口（{sampling.get('window_count', 0)} 个窗口，覆盖 "
                 f"{sampling.get('coverage', 0) * 100:.1f}% 时长，只代表抽到的片段）")
    else:
        scope = "全片范围"
    detail_parts: list[str] = []
    if v is not None:
        detail_parts.append(f"VMAF 每 {v.n_subsample} 帧抽 1 帧评（共 {v.frames_scored} 帧）")
    if s is not None:
        detail_parts.append(f"SSIM 评了全部 {s.frames} 帧")
    lines.append(f"  · 测了多少：{scope}" +
                 ("；" + "，".join(detail_parts) if detail_parts else ""))

    stats = result.low_stats or {}
    if stats.get("total_frames"):
        lines.append(
            f"  · 阅读提示：下文的低分线（{stats.get('threshold', 0):.2f} 分）只是"
            f"「比本片自己中位数低 {stats.get('margin', LOW_MARGIN):.0f} 分以上」，"
            "不是合格线；「注意」主要是测量口径说明，不是报错。")
    return lines


def render_report(result: QualityResult) -> str:
    """把结果渲染成纯文本报告（UI 与演示共用）。不给任何合格判定。"""
    from .util import fmt_size

    lines: list[str] = ["视频压缩质量报告", "━" * 30, ""]
    lines.extend(_plain_summary_lines(result))
    lines.extend(["", "─" * 30, "详细数据与测量口径", "─" * 30])

    lines.append("")
    lines.append("文件信息")
    if result.ref_path:
        lines.append(f"  原始视频        {result.ref_path}")
    if result.dist_path:
        lines.append(f"  压缩后视频      {result.dist_path}")
    lines.append(f"  原始大小        {fmt_size(result.in_size)}")
    lines.append(f"  压缩后大小      {fmt_size(result.out_size)}")
    lines.append(f"  节省空间        {result.saved_ratio:.2f}%")
    if result.in_bitrate:
        lines.append(f"  原始码率        {result.in_bitrate / 1000:.0f} kbps")
    if result.out_bitrate:
        lines.append(f"  压缩后码率      {result.out_bitrate / 1000:.0f} kbps")

    pre = result.precheck
    if pre is not None and not pre.ok:
        lines.append("")
        lines.append("未给出画质分数")
        lines.append("  本次不满足比较条件，按设计拒绝出分：")
        for reason in pre.reasons:
            lines.append(f"  · {reason}")
        lines.append("")
        lines.append("  说明：分数只有在两侧画面严格对应时才有意义，"
                     "给出一个看似正常的数字比不给更危险。")
        lines.append("")
        lines.append("预检明细")
        for c in pre.checks:
            mark = "通过" if c.ok else "未通过"
            detail = f"（{c.detail}）" if c.detail else ""
            lines.append(f"  [{c.layer}] {c.title}：{mark}{detail}")
        for note in pre.notes:
            lines.append(f"  备注：{note}")
        for note in result.notes:
            lines.append(f"  备注：{note}")
        return "\n".join(lines)

    v = result.vmaf
    s = result.ssim
    if v is not None:
        lines.append("")
        lines.append("画质指标（相对原视频）")
        lines.append(f"  VMAF 平均       {v.mean:.2f} / 100")
        lines.append(f"  VMAF 调和均值   {v.harmonic_mean:.2f} / 100")
        lines.append(f"  VMAF 5% 分位    {v.p5:.2f} / 100")
        lines.append(f"  VMAF 最低       {v.minimum:.2f} / 100")
        if v.psnr_y_mean is not None:
            lines.append(f"  PSNR（Y）平均   {v.psnr_y_mean:.2f} dB")
    if s is not None:
        lines.append(f"  SSIM 平均       {s.mean_all:.4f}")

    if result.worst_frames:
        lines.append("")
        lines.append("分数最低的时间点")
        for wf in result.worst_frames:
            lines.append(f"  {wf.time_s:8.2f}s   VMAF {wf.score:.2f}")

    stats = result.low_stats or {}
    if stats.get("total_frames"):
        lines.append("")
        lines.append("低分区间（损失集中的时间段）")
        lines.append(f"  阈值            低于本片中位数 {stats.get('median', 0):.2f} "
                     f"分 {stats.get('margin', LOW_MARGIN):.0f} 分以上"
                     f"（即 < {stats.get('threshold', 0):.2f}）")
        lines.append(f"  命中            {stats.get('low_frames', 0)} / "
                     f"{stats.get('total_frames', 0)} 个评分帧，"
                     f"合并为 {stats.get('ranges', 0)} 个区间")
        if stats.get("abs_low_frames"):
            lines.append(f"  绝对偏低        {stats['abs_low_frames']} 帧低于 "
                         f"{stats.get('abs_threshold', ABS_LOW_VMAF):.0f} 分")
        for r in result.low_intervals:
            lines.append(
                f"  {r['start_s']:8.2f}s – {r['end_s']:8.2f}s  "
                f"{r['frames']:>4d} 帧  最低 {r['min']:6.2f}  "
                f"均值 {r['mean']:6.2f}"
                + ("  绝对偏低" if r.get("below_abs") else ""))
        if stats.get("ranges", 0) > len(result.low_intervals):
            lines.append(f"  ……另有 "
                         f"{stats['ranges'] - len(result.low_intervals)} 个区间未列出")
        if not result.low_intervals:
            lines.append("  未发现明显偏低的时间段")
        lines.append("  说明            时间为按帧序号换算的近似值；"
                     "抽样模式下相邻评分帧间隔较大，区间边界偏粗")

    if result.windows:
        lines.append("")
        lines.append("窗口明细")
        for w in result.windows:
            if w.vmaf is None:
                lines.append(f"  #{w.index + 1:<2d} {w.start_s:9.1f}s "
                             f"+{w.dur_s:.0f}s  未评分"
                             + (f"（{w.note}）" if w.note else ""))
                continue
            ssim_txt = f"SSIM {w.ssim.mean_all:.4f}" if w.ssim else "SSIM —"
            extra = f"  {w.note}" if w.note else ""
            lines.append(f"  #{w.index + 1:<2d} {w.start_s:9.1f}s "
                         f"+{w.dur_s:.0f}s  VMAF 均值 {w.vmaf.mean:6.2f} "
                         f"最低 {w.vmaf.minimum:6.2f}  {ssim_txt}{extra}")

    for warn in result.warnings:
        lines.append("")
        lines.append(f"注意：{warn}")

    lines.append("")
    lines.append("测量口径")
    sampling = result.sampling or {}
    mode_txt = ("抽样窗口" if sampling.get("mode") == "sampled" else "全片")
    compare = result.compare or COMPARE_STRICT
    lines.append(f"  评价模式        {COMPARE_LABELS.get(compare, compare)} / {mode_txt}")
    if result.scaling:
        sc = result.scaling
        side = "成片上采样" if sc.get("side") == "dist" else "原始下采样"
        lines.append(f"  缩放            {side} {sc.get('from', '')} → "
                     f"{sc.get('to', '')}（{sc.get('flags', SCALE_FLAGS)}）")
        lines.append("  说明            缩放评价的分数不可与严格模式的结果直接比较")
    if result.fps_align:
        fa = result.fps_align
        lines.append(f"  帧率对齐        原始 {fa.get('ref_fps', 0):.3f} fps → "
                     f"成片 {fa.get('dist_fps', 0):.3f} fps"
                     f"（整数倍 {fa.get('k')}，相位 {fa.get('phase')}）")
        co = fa.get("content_offset")
        if co not in (None, 0):
            lines.append(f"  内容相位        成片帧对应参考偏移 {int(co):+d} 源帧"
                         f"（内容探针判定，抽帧相位按内容对齐到 {fa.get('phase')}）")
        lines.append("  抽帧规则        参考只保留绝对时间落在成片帧率网格上的帧"
                     "（按内容探针校准的相位锚定，两端时间基归零后按帧序配对）")
        lines.append("  说明            分数只反映编码损失，不含降帧率本身的损失；"
                     "不可与严格模式或缩放评价的结果直接比较")
    if sampling.get("mode") == "sampled":
        lines.append(f"  抽样            {sampling.get('window_count', 0)} 个窗口 × "
                     f"{sampling.get('window_dur', 0):.0f}s，"
                     f"覆盖 {sampling.get('coverage', 0) * 100:.1f}% 时长")
        lines.append("  说明            抽样结果只代表这些窗口，"
                     "不可与全片结果直接比较")
    if sampling.get("refine_windows"):
        lines.append(f"  加密采样        追加 {sampling['refine_windows']} 个窗口")
    if sampling.get("resumed_windows"):
        lines.append(f"  续跑            复用 {sampling['resumed_windows']} 个已完成窗口")
    if v is not None:
        lines.append(f"  VMAF 模型       {v.model}")
        lines.append(f"  libvmaf 版本    {v.libvmaf_version or '未知'}")
        lines.append(f"  抽样            每 {v.n_subsample} 帧取 1 帧"
                     f"（共 {v.frames_scored} 帧参与评分）")
    if s is not None:
        lines.append(f"  SSIM            全量 {s.frames} 帧")
    if pre is not None and pre.ref is not None and pre.dist is not None:
        lines.append(f"  原始规格        {pre.ref.brief()}")
        lines.append(f"  成片规格        {pre.dist.brief()}")
    if result.ffmpeg_version:
        lines.append(f"  ffmpeg          {result.ffmpeg_version}")
    lines.append(f"  耗时            {result.elapsed_s:.1f}s")

    lines.append("")
    lines.append("原始数据")
    lines.append(f"  VMAF 逐帧       {result.raw_vmaf_path or '—'}")
    lines.append(f"  SSIM 逐帧       {result.raw_ssim_path or '—'}")

    lines.append("")
    lines.append("说明：以上为相对原视频的测量结果，仅提供判断依据，"
                 "不构成画质是否合格的结论。")
    for note in result.notes:
        lines.append(f"备注：{note}")
    return "\n".join(lines)
