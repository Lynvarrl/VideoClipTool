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
from dataclasses import asdict
from pathlib import Path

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

# 低分区间聚合
LOW_MARGIN = 3.0            # 低于本片中位数这么多分才算「相对偏低」
ABS_LOW_VMAF = 80.0         # 绝对偏低阈值（仅作标注，不参与区间划分）
LOW_RANGE_MAX = 10          # 报告最多列出的区间数

# L3 探针
PROBE_FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)
PROBE_MARGIN = 0.02        # 探针中位数 − 错位基线中位数 的最小可接受差
STATIC_LEVEL = 0.98        # 两者都 ≥ 该值 → 画面过于静态，无法验证对齐
# 帧率对齐评价的邻帧探针：成片同一帧对「参考前一/后一源帧」
NEIGHBOR_MARGIN = 0.005    # 对齐方向中位数 − 邻帧方向中位数 的最小可接受差
NEIGHBOR_BEST_RATIO = 0.6  # 至少这个比例的探针点上「对齐方向」要最好

# L2 时间轴配对
PAIR_RATIO_LIMIT = 0.005   # 允许的未配对比例（0.5%）
PAIR_ABS_LIMIT = 2         # 与比例取较大者
GAP_FACTOR = 1.5           # 间隔 > 1.5×帧间隔 记为丢帧缺口（只做备注）
PTS_MARGIN_BACK = 12.0     # 区间读取向前余量：seek 会落在更早的关键帧
PTS_MARGIN_FWD = 25.0      # 向后余量
VERIFY_WINDOW_COUNT = 5    # 全量模式下的时间轴核对窗口数
VERIFY_WINDOW_DUR = 30.0

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
HDR_SPACES = {"bt2020", "bt2020nc", "bt2020c"}

_FFMPEG_VERSION: str | None = None
_LIBVMAF: bool | None = None


# ---------------------------------------------------------------- 工具
def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _norm_color(value: str) -> str:
    v = (value or "").strip().lower()
    return "" if v in ("unknown", "unspecified", "n/a") else v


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


def pair_graph(main: str, scale: dict | None = None, decim: str = "") -> str:
    """拼 `[0:v][1:v]<main>` 滤镜图；需要时先缩放 / 抽帧对应一侧。

    顺序锁死不变：输入 0 = 失真（成片），输入 1 = 参考（原始）。
    """
    if not scale and not decim:
        return f"[0:v][1:v]{main}"
    parts: list[str] = []
    dist_label, ref_label = "0:v", "1:v"
    if scale and scale["side"] == "dist":
        w, h, flags = scale["width"], scale["height"], scale["flags"]
        parts.append(f"[0:v]scale={w}:{h}:flags={flags}[s0]")
        dist_label = "s0"
    if decim:
        parts.append(f"[1:v]{decim}[d1]")
        ref_label = "d1"
    if scale and scale["side"] == "ref":
        w, h, flags = scale["width"], scale["height"], scale["flags"]
        parts.append(f"[{ref_label}]scale={w}:{h}:flags={flags}[s1]")
        ref_label = "s1"
    parts.append(f"[{dist_label}][{ref_label}]{main}")
    return ";".join(parts)


# ---------------------------------------------------------------- 命令构建
def build_probe_spec_command(path: str) -> list[str]:
    """读一侧规格 + 全片逐帧 pts（`-count_packets` 不解码，但长视频要整文件读）。"""
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries",
        "stream=width,height,pix_fmt,color_range,color_space,color_transfer,"
        "color_primaries,avg_frame_rate,r_frame_rate,start_time,duration,"
        "nb_read_packets:packet=pts_time",
        "-of", "json", str(path),
    ]


def build_spec_command(path: str) -> list[str]:
    """只读流规格（不 count_packets、不导 pts）：长视频也能秒回。"""
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=width,height,pix_fmt,color_range,color_space,color_transfer,"
        "color_primaries,avg_frame_rate,r_frame_rate,start_time,duration",
        "-of", "json", str(path),
    ]


def build_window_pts_command(path: str, start: float, dur: float) -> list[str]:
    """读取窗口附近的逐帧 pts（带余量，调用方必须按绝对时间过滤）。"""
    lo = max(0.0, float(start) - PTS_MARGIN_BACK)
    span = float(dur) + PTS_MARGIN_BACK + PTS_MARGIN_FWD
    return [
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-read_intervals", f"{lo:.3f}%+{span:.3f}",
        "-show_entries", "packet=pts_time", "-of", "json", str(path),
    ]


def build_vmaf_command(dist: str, ref: str, log_name: str = "vmaf.json",
                       n_subsample: int = DEFAULT_N_SUBSAMPLE,
                       model: str = DEFAULT_MODEL,
                       with_progress: bool = False,
                       scale: dict | None = None,
                       decim: dict | None = None) -> list[str]:
    """全片 VMAF + PSNR 一次跑完。

    顺序锁死：第一个输入是失真（成片），第二个是参考（原始）。
    """
    log_name = _check_log_name(log_name)
    main = (f"libvmaf=log_fmt=json:log_path={log_name}"
            f":n_subsample={int(n_subsample)}:model={model}"
            f":feature=name=psnr")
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
                              decim: dict | None = None) -> list[str]:
    """窗口 VMAF：两侧 accurate seek 到同一时间点，只评 `dur` 秒。"""
    log_name = _check_log_name(log_name)
    main = (f"libvmaf=log_fmt=json:log_path={log_name}"
            f":n_subsample={int(n_subsample)}:model={model}"
            f":feature=name=psnr")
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
                        decim: dict | None = None) -> list[str]:
    """L3 探针：两边 seek 到同一时间点，各取一帧算 SSIM。"""
    log_name = _check_log_name(log_name)
    ts = f"{max(0.0, float(t)):.4f}"
    cmd = [FFMPEG, "-hide_banner", "-nostats",
           "-ss", ts, "-i", str(dist), "-ss", ts, "-i", str(ref),
           "-lavfi", pair_graph(f"ssim=stats_file={log_name}", scale,
                                _decim_vf(decim, t)),
           "-frames:v", "1"]
    if decim:
        cmd += ["-fps_mode", "passthrough"]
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


def build_neighbor_probe_command(dist: str, ref: str, t: float, offset: int,
                                 dist_fps: float, ref_fps: float,
                                 log_name: str) -> list[str]:
    """L3 邻帧探针（帧率对齐评价专用）：成片在 t 的一帧 vs 参考在
    t + offset × 源帧间隔 的一帧，offset 取 -1 / +1。

    * 两侧都用**中点 seek**（目标帧时间 − 半个帧间隔）。直接 seek 到目标帧
      时间会因为四舍五入把目标帧跳过（实测 1.5167 > 91/60 会落到下一帧）。
    * 两侧各自 `setpts=PTS-STARTPTS`，强制 framesync 按帧序配对第一帧，
      不受两侧 seek 后相对时间戳不一致的影响。
    * 不加抽帧滤镜：要的就是参考的原始相邻源帧。
    """
    log_name = _check_log_name(log_name)
    d_int = (1.0 / dist_fps) if dist_fps > 0 else 0.0
    r_int = (1.0 / ref_fps) if ref_fps > 0 else 0.0
    d_seek = max(0.0, float(t) - d_int / 2.0)
    r_seek = max(0.0, float(t) + offset * r_int - r_int / 2.0)
    lavfi = (f"[0:v]setpts=PTS-STARTPTS[d];[1:v]setpts=PTS-STARTPTS[r];"
             f"[d][r]ssim=stats_file={log_name}")
    return [FFMPEG, "-hide_banner", "-nostats",
            "-ss", f"{d_seek:.6f}", "-i", str(dist),
            "-ss", f"{r_seek:.6f}", "-i", str(ref),
            "-lavfi", lavfi, "-frames:v", "1", "-f", "null", "-"]


def build_frame_pts_command(path: str, start: float = 0.0,
                            dur: float | None = None,
                            vf: str = "") -> list[str]:
    """读取一侧在窗口内**实际输出**的逐帧时间戳（framecrc，写 stdout）。

    与评分命令用同样的 `-ss` / `-t` / 抽帧滤镜，因此验证的就是评分时真正会被
    配对的帧；两侧都走这条命令，时间戳同为「相对 seek 点」，配对不依赖任何
    关于容器时间基或偏移的假设。
    """
    cmd = [FFMPEG, "-hide_banner", "-nostats"]
    if float(start) > 0:
        cmd += ["-ss", f"{max(0.0, float(start)):.3f}"]
    cmd += ["-i", str(path)]
    if vf:
        cmd += ["-vf", vf]
    if dur is not None:
        cmd += ["-t", f"{max(0.0, float(dur)):.3f}"]
    cmd += ["-fps_mode", "passthrough", "-an", "-f", "framecrc", "-"]
    return cmd


# ---------------------------------------------------------------- 解析
def parse_probe_output(path: str, text: str) -> tuple[VideoSpec, list[float]]:
    """解析规格命令（`build_probe_spec_command` / `build_spec_command`）的输出。"""
    data = json.loads(text or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise ValueError("未找到视频流")
    st = streams[0]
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
        start_time=_to_float(st.get("start_time")),
        duration=_to_float(st.get("duration")),
        frame_count=int(st.get("nb_read_packets", 0) or 0),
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
    """按需读取逐帧 (frameNum, vmaf)。仅供曲线/低分区间使用，不放进结果对象。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    frames: list[tuple[int, float]] = []
    for fr in data.get("frames") or []:
        metrics = fr.get("metrics") or {}
        if "vmaf" not in metrics:
            continue
        frames.append((int(fr.get("frameNum", len(frames))),
                       float(metrics["vmaf"])))
    return frames


def parse_vmaf_json(path: str, model: str = DEFAULT_MODEL,
                    n_subsample: int = DEFAULT_N_SUBSAMPLE
                    ) -> tuple[VmafSummary, list[tuple[int, float]]]:
    """解析 libvmaf 的 JSON：汇总 + 逐帧 (frameNum, vmaf)。

    注意：JSON 顶层的 `fps` 是 libvmaf 内部处理速率，**不是视频帧率**，
    时间点换算必须用参考流规格里的帧率。窗口模式下 `frameNum` 是窗口内局部序号。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    frames = load_vmaf_frames(path)
    pooled = (data.get("pooled_metrics") or {})
    vmaf_pool = pooled.get("vmaf") or {}
    psnr_pool = pooled.get("psnr_y") or {}
    values = [v for _, v in frames]
    summary = VmafSummary(
        model=model,
        n_subsample=int(n_subsample),
        frames_scored=len(frames),
        mean=_to_float(vmaf_pool.get("mean"),
                       sum(values) / len(values) if values else 0.0),
        minimum=_to_float(vmaf_pool.get("min"), min(values) if values else 0.0),
        maximum=_to_float(vmaf_pool.get("max"), max(values) if values else 0.0),
        harmonic_mean=_to_float(vmaf_pool.get("harmonic_mean"),
                                _to_float(vmaf_pool.get("mean"))),
        p5=percentile(values, 0.05),
        psnr_y_mean=(_to_float(psnr_pool.get("mean"))
                     if psnr_pool else None),
        libvmaf_version=str(data.get("version", "") or ""),
    )
    return summary, frames


def parse_ssim_log(path: str) -> SsimSummary:
    """解析 ssim 的 stats_file（每行 `n:1 Y:.. U:.. V:.. All:.. (..)`）。"""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    ys: list[float] = []
    alls: list[float] = []
    for line in text.splitlines():
        m_all = re.search(r"All:([0-9.]+)", line)
        if not m_all:
            continue
        alls.append(float(m_all.group(1)))
        m_y = re.search(r"Y:([0-9.]+)", line)
        if m_y:
            ys.append(float(m_y.group(1)))
    if not alls:
        raise ValueError("SSIM 日志中没有可解析的帧数据")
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


def judge_probe_neighbors(times: list[float], aligned: list[float],
                          prev: list[float], next_: list[float]) -> ProbeResult:
    """帧率对齐评价的 L3：三方向内容比对（同样是**风险探测**）。

    时间戳配对只能证明「抽帧后的参考帧落在成片时间网格上」，证明不了
    「成片这一帧的内容就是那个时间点的参考帧」——把参考前一帧的内容
    重新打上当前时间戳，时间戳照样对得上，但内容错位一个源帧。
    所以要求：对齐方向的 SSIM 明显高于「前一 / 后一源帧」两个方向。

    无法确认（画面过于静态）或疑似错位时都返回非 pass，由预检拒绝出分。
    """
    n = len(times)
    res = ProbeResult(times=list(times), probe_scores=list(aligned),
                      baseline_scores=[], verdict="failed", detail="",
                      neighbor_prev=list(prev), neighbor_next=list(next_))
    if (n == 0 or len(aligned) != n or len(prev) != n or len(next_) != n):
        res.detail = "邻帧探针未取得有效分数"
        return res

    a = _median(aligned)
    m = _median(prev)
    x = _median(next_)
    worst = max(m, x)
    if a >= STATIC_LEVEL and worst >= STATIC_LEVEL:
        res.verdict = "inconclusive"
        res.detail = (f"画面过于静态（对齐 {a:.3f} / 邻帧 {worst:.3f}），"
                      f"无法验证时间轴对齐")
        return res

    gaps = [al - max(p, q) for al, p, q in zip(aligned, prev, next_)]
    best = sum(1 for g in gaps if g > 0) / n
    med_gap = _median(gaps)
    if med_gap >= NEIGHBOR_MARGIN and best >= NEIGHBOR_BEST_RATIO:
        res.verdict = "pass"
        res.detail = (f"对齐方向中位数 {a:.3f} 高于邻帧"
                      f"（前一源帧 {m:.3f} / 后一源帧 {x:.3f}），"
                      f"{best * 100:.0f}% 的探针点对齐方向最好")
        return res
    res.verdict = "suspect"
    res.detail = (f"对齐方向中位数 {a:.3f} 未明显高于邻帧"
                  f"（前一源帧 {m:.3f} / 后一源帧 {x:.3f}，差 {med_gap:+.3f}，"
                  f"仅 {best * 100:.0f}% 的探针点对齐方向最好）："
                  f"成片内容可能相对时间戳错位一个源帧")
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
    if compare == COMPARE_FRAME_MATCH:
        # 帧率不同：时长/起始时间的容差放宽到两侧半个帧间隔的较大者
        tol = max(tol, _time_tolerance(dist))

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
        add("L1", "pix_fmt", "像素格式一致", ref.pix_fmt == dist.pix_fmt,
            f"原始 {ref.pix_fmt or '未知'}，成片 {dist.pix_fmt or '未知'}")
        if compare == COMPARE_FRAME_MATCH:
            fm = plan_frame_match(compare, ref, dist) or {}
            add("L1", "fps", "帧率可对齐", bool(fm.get("ok")),
                str(fm.get("detail", "")))
            if fm.get("ok") and fm.get("needed"):
                notes.append(
                    "本次为帧率对齐评价：参考先按绝对时间抽帧到成片帧率再比较")
        else:
            add("L1", "fps", "帧率一致",
                abs(parse_rate(ref.avg_frame_rate)
                    - parse_rate(dist.avg_frame_rate)) <= 1e-6,
                f"原始 {ref.avg_frame_rate or '未知'}，成片 {dist.avg_frame_rate or '未知'}"
                + ("" if abs(parse_rate(ref.avg_frame_rate)
                             - parse_rate(dist.avg_frame_rate)) <= 1e-6 else
                   "（原片帧率为成片整数倍且更高时，可改用帧率对齐评价）"))
        vfr_ok = not (ref.is_vfr or dist.is_vfr)
        add("L1", "vfr", "非可变帧率", vfr_ok,
            "" if vfr_ok else
            ("原始为可变帧率" if ref.is_vfr else "成片为可变帧率"))
        add("L1", "duration", "时长一致",
            abs(ref.duration - dist.duration) <= tol,
            f"原始 {ref.duration:.3f}s，成片 {dist.duration:.3f}s"
            f"（容差 {tol:.4f}s）")
        add("L1", "start_time", "起始时间一致",
            abs(ref.start_time - dist.start_time) <= tol,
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
    """跑完 L3 探针与基线，返回判定结果。"""
    workdir = Path(workdir)
    times = probe_times(spec)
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


def run_probe_neighbors(dist: str, ref: str, ref_spec: VideoSpec,
                        dist_fps: float, workdir: str | Path,
                        decim: dict | None = None) -> ProbeResult:
    """跑完帧率对齐评价的 L3（三方向邻帧探针），返回判定结果。"""
    workdir = Path(workdir)
    times = probe_times(ref_spec)
    if dist_fps > 0:
        # 对齐到成片帧率网格：否则可能取到参考里被抽掉的那一帧
        times = [round(t * dist_fps) / dist_fps for t in times]
    aligned: list[float] = []
    prev: list[float] = []
    next_: list[float] = []
    for i, t in enumerate(times):
        jobs = (
            (f"probe_{i}.log", aligned,
             build_probe_command(dist, ref, t, f"probe_{i}.log", decim=decim)),
            (f"neighbor_prev_{i}.log", prev,
             build_neighbor_probe_command(dist, ref, t, -1, dist_fps,
                                          ref_spec.fps,
                                          f"neighbor_prev_{i}.log")),
            (f"neighbor_next_{i}.log", next_,
             build_neighbor_probe_command(dist, ref, t, 1, dist_fps,
                                          ref_spec.fps,
                                          f"neighbor_next_{i}.log")),
        )
        for name, bucket, cmd in jobs:
            code, _, _ = _run(cmd, cwd=workdir, timeout=120)
            score = parse_probe_score(workdir / name) if code == 0 else None
            if score is not None:
                bucket.append(score)
    return judge_probe_neighbors(times, aligned, prev, next_)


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

    返回 ``(vmaf, ssim, worst_frames, low_intervals, low_stats)``。
    低分区间**不跨窗口合并**——两个窗口之间没被评价的时间不能算进同一段。
    """
    scored = [w for w in windows if w.vmaf is not None and w.raw_vmaf_path]
    if not scored:
        return None, None, [], [], {}

    values: list[float] = []
    pooled: list[tuple[float, int, float]] = []
    per_window: list[list[tuple[float, float]]] = []
    psnr_num = 0.0
    psnr_den = 0
    version = ""
    for w in scored:
        try:
            frames = load_vmaf_frames(w.raw_vmaf_path)
        except (OSError, ValueError):
            continue
        win_frames: list[tuple[float, float]] = []
        for num, score in frames:
            values.append(score)
            abs_t = w.start_s + (num / fps if fps > 0 else 0.0)
            pooled.append((abs_t, num, score))
            win_frames.append((abs_t, score))
        per_window.append(win_frames)
        if w.vmaf is not None:
            version = version or w.vmaf.libvmaf_version
            if w.vmaf.psnr_y_mean is not None:
                weight = max(1, w.vmaf.frames_scored)
                psnr_num += w.vmaf.psnr_y_mean * weight
                psnr_den += weight

    if not values:
        return None, None, [], [], {}

    positives = [v for v in values if v > 0]
    harmonic = (len(positives) / sum(1.0 / v for v in positives)
                if positives else 0.0)
    vmaf = VmafSummary(
        model=model,
        n_subsample=int(n_subsample),
        frames_scored=len(values),
        mean=sum(values) / len(values),
        minimum=min(values),
        maximum=max(values),
        harmonic_mean=harmonic,
        p5=percentile(values, 0.05),
        psnr_y_mean=(psnr_num / psnr_den if psnr_den else None),
        libvmaf_version=version,
    )

    ssim_windows = [w for w in windows if w.ssim is not None]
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

    ranked = sorted(pooled, key=lambda it: it[2])[:WORST_FRAME_COUNT]
    worst = [WorstFrame(time_s=t, frame_num=n, score=s) for t, n, s in ranked]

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

    def complete(self, step: dict, stdout: str = "") -> bool:
        """步骤进程正常结束后调用：跑 handler，返回是否还有下一步。"""
        if self.done:
            return False
        try:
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
            self._reject(pre)
            return False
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
            # 对齐到成片帧率网格：否则可能取到参考里被丢弃的那一帧
            times = [round(t * dist.fps) / dist.fps for t in times]
        self._data["probe_times"] = times
        self._data["probe_scores"] = []
        self._data["baseline_scores"] = []
        self._data["probe_prev_scores"] = []
        self._data["probe_next_scores"] = []
        total = len(times)
        for i, t in enumerate(times):
            self._append(f"内容探针 {i + 1}/{total}",
                         build_probe_command(self.dist, self.ref, t,
                                             f"probe_{i}.log",
                                             scale=self._scale,
                                             decim=self._decim),
                         False,
                         lambda out, i=i: self._on_probe(f"probe_{i}.log",
                                                         "probe_scores"))
            if neighbors:
                # 帧率对齐评价：改成「前一 / 后一源帧」三方向比对，
                # 时间戳配对证明不了内容没错位一个源帧
                for tag, off, key, label in (
                        ("prev", -1, "probe_prev_scores", "前一源帧"),
                        ("next", 1, "probe_next_scores", "后一源帧")):
                    self._append(
                        f"邻帧探针（{label}）{i + 1}/{total}",
                        build_neighbor_probe_command(
                            self.dist, self.ref, t, off, dist.fps, ref.fps,
                            f"neighbor_{tag}_{i}.log"),
                        False,
                        lambda out, i=i, key=key, tag=tag: self._on_probe(
                            f"neighbor_{tag}_{i}.log", key))
            else:
                self._append(f"错位基线 {i + 1}/{total}",
                             build_baseline_command(self.ref, t,
                                                    f"baseline_{i}.log",
                                                    decim=self._decim),
                             False,
                             lambda out, i=i: self._on_probe(f"baseline_{i}.log",
                                                             "baseline_scores"))
        if total == 0:
            return self._after_probes()
        return True

    # -------------------------------------------------- L3 探针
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
                self._data.get("probe_scores", []),
                self._data.get("probe_prev_scores", []),
                self._data.get("probe_next_scores", []))
            title = "内容探针（邻帧三方向比对）"
        else:
            probe = judge_probe(self._data.get("probe_times", []),
                                self._data.get("probe_scores", []),
                                self._data.get("baseline_scores", []))
            title = "内容探针（风险探测）"
        base: PrecheckResult = self._data["l1l2"]
        checks = list(base.checks)
        checks.append(CheckItem("L3", "probe", title,
                                probe.verdict == "pass", probe.detail))
        ok = probe.verdict == "pass"
        pre = PrecheckResult(
            ok=ok, mode=(self.compare if ok else "rejected"),
            code="" if ok else "probe",
            reasons=[] if ok else [f"{title}：{probe.detail}"],
            checks=checks, ref=ref, dist=dist, probe=probe,
            pairing=base.pairing, notes=list(base.notes))
        if not ok:
            self._reject(pre)
            return False
        self.result.precheck = pre
        return self._append_window_steps(self._windows)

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
                                              decim=self._decim)
                ssim_cmd = build_ssim_command(self.dist, self.ref, ssim_name,
                                              with_progress=True,
                                              scale=self._scale,
                                              decim=self._decim)
            else:
                vmaf_cmd = build_window_vmaf_command(
                    self.dist, self.ref, w.start_s, w.dur_s, vmaf_name,
                    self.n, self.model, with_progress=True, scale=self._scale,
                    decim=self._decim)
                ssim_cmd = build_window_ssim_command(
                    self.dist, self.ref, w.start_s, w.dur_s, ssim_name,
                    with_progress=True, scale=self._scale, decim=self._decim)
            title = (f"窗口 {w.index + 1}/{len(self._windows)}"
                     f"（{w.start_s:.0f}s 起 {w.dur_s:.0f}s）"
                     + ("·加密采样" if w.refine else ""))
            self._window_t0[w.index] = time.time()
            expect = (ref.duration if self._full else w.dur_s)
            self._append(f"{title} VMAF", vmaf_cmd, True,
                         lambda out, w=w, n=vmaf_name:
                         self._on_window_vmaf(w, n), expect_s=expect)
            self._append(f"{title} SSIM", ssim_cmd, True,
                         lambda out, w=w, n=ssim_name:
                         self._on_window_ssim(w, n), expect_s=expect)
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
            if result.scaling:
                side = ("成片上采样" if result.scaling["side"] == "dist"
                        else "原始下采样")
                result.warnings.append(
                    f"本次为缩放评价：{side} {result.scaling['from']} → "
                    f"{result.scaling['to']}（{result.scaling['flags']}），"
                    f"分数不可与严格模式的结果直接比较")
            if result.fps_align:
                fa = result.fps_align
                result.warnings.append(
                    f"本次为帧率对齐评价：原始 {fa.get('ref_fps', 0):.3f} fps → "
                    f"成片 {fa.get('dist_fps', 0):.3f} fps"
                    f"（整数倍 {fa.get('k')}，相位 {fa.get('phase')}），"
                    f"参考已抽帧到成片帧率后再比较；分数只反映编码损失，"
                    f"不含降帧率本身的损失，不可与严格模式或缩放评价的结果直接比较")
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
def render_report(result: QualityResult) -> str:
    """把结果渲染成纯文本报告（UI 与演示共用）。不给任何合格判定。"""
    from .util import fmt_size

    lines: list[str] = ["视频压缩质量报告", "━" * 30]

    lines.append("")
    lines.append("文件信息")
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
        lines.append("  抽帧规则        参考只保留绝对时间落在成片帧率网格上的帧"
                     "（按时间锚定，源有丢帧缺口仍对齐）")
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
