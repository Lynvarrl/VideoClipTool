# -*- coding: utf-8 -*-
"""可选的离线画质报告图表（matplotlib Agg）。

本模块只接受 CLI 已解析、已分析的数据（WindowLog / diagnostics / bucket stats），
不读取原始日志、不执行 ffmpeg。matplotlib 仅在真正绘图时延迟导入，
因此核心统计、GUI 与 CLI 参数解析都不会加载 matplotlib。
"""

from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

CHINESE_FONT_CANDIDATES: tuple[str, ...] = (
    "Microsoft YaHei",
    "SimHei",
    "Noto Sans CJK SC",
    "Noto Sans CJK JP",
    "Noto Sans CJK TC",
    "Noto Sans CJK",
)

TREND_WINDOWS: tuple[int, ...] = (15, 20, 21)


def find_chinese_font() -> str | None:
    """按计划顺序查找可用中文字体；未找到返回 None。"""
    from matplotlib import font_manager

    available: dict[str, str] = {}
    for entry in font_manager.fontManager.ttflist:
        name = getattr(entry, "name", "") or ""
        if name:
            available.setdefault(name.lower(), name)
    for candidate in CHINESE_FONT_CANDIDATES:
        if candidate.lower() in available:
            return available[candidate.lower()]
    # 兼容字体名带样式后缀（例如 Noto Sans CJK SC Regular）
    for lowered, original in available.items():
        if "noto sans cjk" in lowered:
            return original
    return None


def configure_matplotlib() -> tuple[Any, bool, str | None]:
    """配置 Agg 后端、字体与负号；返回 (pyplot, 中文字体可用, 告警)。"""
    import matplotlib

    matplotlib.use("Agg", force=True)
    import matplotlib.pyplot as plt

    font = find_chinese_font()
    if font:
        plt.rcParams["font.sans-serif"] = [font, "DejaVu Sans"]
        warning = None
        chinese_ok = True
    else:
        plt.rcParams["font.sans-serif"] = ["DejaVu Sans"]
        warning = (
            "未找到中文字体（依次尝试 Microsoft YaHei / SimHei / "
            "Noto Sans CJK），图表改用英文图例")
        chinese_ok = False
    plt.rcParams["axes.unicode_minus"] = False
    return plt, chinese_ok, warning


def _tr(zh: str, en: str, chinese_ok: bool) -> str:
    return zh if chinese_ok else en


def _save_figure(plt: Any, fig: Any, out_path: Path) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".png", dir=str(out_path.parent))
    os.close(fd)
    try:
        fig.savefig(tmp_name, format="png", dpi=130, bbox_inches="tight")
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    finally:
        plt.close(fig)


def _base_entry(status: str, *, reason: str | None = None,
                font_warning: str | None = None,
                notes: Sequence[str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status}
    if reason:
        out["reason"] = reason
    if font_warning:
        out["font_warning"] = font_warning
    if notes:
        out["notes"] = list(notes)
    return out


def _fps(log: Any) -> float:
    value = float(getattr(log, "video_fps", 60.0) or 0.0)
    return value if value > 0 else 60.0


def _rolling_mean(values: Sequence[float], window_points: int
                  ) -> list[float | None]:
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
        window = values[start:end]
        out.append(sum(window) / len(window) if window else None)
    return out


def _static_spans(log: Any) -> list[tuple[float, float]]:
    """把连续静帧点映射为近似全片时间区间。"""
    frames = list(getattr(log, "frames", []) or [])
    if not frames:
        return []
    fps = _fps(log)
    subsample = max(1, int(getattr(log, "subsample", 1) or 1))
    start_s = float(getattr(log, "start_s", 0.0) or 0.0)
    spans: list[tuple[float, float]] = []
    run_start: int | None = None
    run_last: int | None = None
    for fr in frames:
        if fr.static_or_black:
            if run_start is None:
                run_start = fr.frame_num
            run_last = fr.frame_num
        else:
            if run_start is not None and run_last is not None:
                spans.append((start_s + run_start / fps,
                              start_s + (run_last + subsample) / fps))
                run_start = run_last = None
    if run_start is not None and run_last is not None:
        spans.append((start_s + run_start / fps,
                      start_s + (run_last + subsample) / fps))
    return spans


def _trend_plot_core(
    logs: Sequence[Any],
    diagnostics_by_window: dict[int, dict[str, Any]],
    out_path: Path,
    *,
    title: str,
    title_en: str,
    thresholds: Sequence[float] = (93.0, 85.0, 72.0),
) -> dict[str, Any]:
    plt, chinese_ok, font_warning = configure_matplotlib()
    fig, (ax_top, ax_bottom) = plt.subplots(
        2, 1, figsize=(14, 7.5), sharex=True,
        gridspec_kw={"height_ratios": [2.0, 1.25]})
    ax_right = ax_bottom.twinx()

    used_legend: set[str] = set()
    notes: list[str] = []
    has_psnr = False
    has_motion = False
    has_sad = False
    has_static_span = False
    has_refine_span = False
    plotted_any = False

    def legend_once(line: Any, label: str) -> None:
        if line is None or label in used_legend:
            return
        used_legend.add(label)

    for log in sorted(logs, key=lambda x: getattr(x, "index", 0)):
        frames = list(getattr(log, "frames", []) or [])
        if not frames:
            continue
        fps = _fps(log)
        start_s = float(getattr(log, "start_s", 0.0) or 0.0)
        dur_s = float(getattr(log, "dur_s", 0.0) or 0.0)
        end_s = start_s + dur_s if dur_s > 0 else None
        if end_s is None:
            end_s = start_s + max(fr.frame_num for fr in frames) / fps
        if getattr(log, "refine", False):
            for axis in (ax_top, ax_bottom):
                span = axis.axvspan(
                    start_s, end_s, color="#f6b26b", alpha=0.18,
                    label=None if has_refine_span else _tr(
                        "refine 窗口", "refine window", chinese_ok))
                if not has_refine_span:
                    legend_once(span, _tr("refine 窗口", "refine window",
                                          chinese_ok))
            has_refine_span = True
        for a, b in _static_spans(log):
            for axis in (ax_top, ax_bottom):
                span = axis.axvspan(
                    a, b, color="#b7b7b7", alpha=0.22,
                    label=None if has_static_span else _tr(
                        "静帧段", "static span", chinese_ok))
                if not has_static_span:
                    legend_once(span, _tr("静帧段", "static span", chinese_ok))
            has_static_span = True

        pts = [fr for fr in frames if fr.canonical.get("vmaf") is not None]
        if not pts:
            continue
        xs = [start_s + fr.frame_num / fps for fr in pts]
        ys = [float(fr.canonical["vmaf"]) for fr in pts]
        line_raw, = ax_top.plot(
            xs, ys, color="#8c8c8c", lw=0.8, alpha=0.65,
            label=_tr("VMAF 原始", "raw VMAF", chinese_ok))
        legend_once(line_raw, _tr("VMAF 原始", "raw VMAF", chinese_ok))
        subsample = max(1, int(getattr(log, "subsample", 1) or 1))
        k = max(1, int(round(fps / subsample)))
        roll = _rolling_mean(ys, k)
        roll_x = [x for x, v in zip(xs, roll) if v is not None]
        roll_y = [v for v in roll if v is not None]
        line_roll, = ax_top.plot(
            roll_x, roll_y, color="#1f77b4", lw=1.5,
            label=_tr("VMAF 1 秒居中滑動均值", "VMAF 1s centered rolling mean",
                      chinese_ok))
        legend_once(line_roll, _tr(
            "VMAF 1 秒居中滑動均值", "VMAF 1s centered rolling mean",
            chinese_ok))
        plotted_any = True

        # 前向/后向疑似重复帧与首尾边界的独立 marker
        diag = diagnostics_by_window.get(int(getattr(log, "index", 0)), {})
        diag_by_frame = {e.get("frame_num"): e
                         for e in diag.get("frames", [])}
        marker_groups = {
            "forward": ([], [], _tr("前向疑似重复帧(SAD 与 motion2 同步近零)",
                                    "forward repeat suspect", chinese_ok),
                        "^", "#d62728", 34),
            "backward": ([], [], _tr("后向疑似重复帧(motion2 近零、SAD 偏高)",
                                     "backward repeat suspect", chinese_ok),
                         "v", "#9467bd", 34),
            "boundary_start": ([], [], _tr("首边界", "window start boundary",
                                           chinese_ok),
                               "D", "#2ca02c", 46),
            "boundary_end": ([], [], _tr("尾边界", "window end boundary",
                                         chinese_ok),
                             "X", "#17becf", 46),
        }
        for fr in pts:
            rec = diag_by_frame.get(fr.frame_num, {})
            x = start_s + fr.frame_num / fps
            y = float(fr.canonical["vmaf"])
            repeat = rec.get("repeat_label") or ""
            if repeat == "forward_repeat_suspect":
                marker_groups["forward"][0].append(x)
                marker_groups["forward"][1].append(y)
            elif repeat == "backward_repeat_suspect":
                marker_groups["backward"][0].append(x)
                marker_groups["backward"][1].append(y)
            if "start" in fr.boundary_flags:
                marker_groups["boundary_start"][0].append(x)
                marker_groups["boundary_start"][1].append(y)
            if "end" in fr.boundary_flags:
                marker_groups["boundary_end"][0].append(x)
                marker_groups["boundary_end"][1].append(y)
        for _key, (mx, my, label, marker, color, size) in marker_groups.items():
            if not mx:
                continue
            sc = ax_top.scatter(mx, my, marker=marker, s=size, color=color,
                                label=label, zorder=5, alpha=0.9)
            legend_once(sc, label)

        # 下层：PSNR-Y（左轴）与 motion2 / SAD（右轴）
        psnr_x, psnr_y = [], []
        mot_x, mot_y = [], []
        sad_x, sad_y = [], []
        for fr in frames:
            x = start_s + fr.frame_num / fps
            if fr.canonical.get("psnr_y") is not None:
                psnr_x.append(x)
                psnr_y.append(float(fr.canonical["psnr_y"]))
            if fr.canonical.get("integer_motion2") is not None:
                mot_x.append(x)
                mot_y.append(float(fr.canonical["integer_motion2"]))
            if fr.canonical.get("motion_sad_score") is not None:
                sad_x.append(x)
                sad_y.append(float(fr.canonical["motion_sad_score"]))
        if psnr_y:
            has_psnr = True
            line_p, = ax_bottom.plot(
                psnr_x, psnr_y, color="#2ca02c", lw=1.0, alpha=0.9,
                label=_tr("PSNR-Y (dB, 左轴)", "PSNR-Y (dB, left axis)",
                          chinese_ok))
            legend_once(line_p, _tr("PSNR-Y (dB, 左轴)",
                                    "PSNR-Y (dB, left axis)", chinese_ok))
        if mot_y:
            has_motion = True
            line_m, = ax_right.plot(
                mot_x, mot_y, color="#ff7f0e", lw=1.0, alpha=0.85,
                label=_tr("motion2 (右轴)", "motion2 (right axis)",
                          chinese_ok))
            legend_once(line_m, _tr("motion2 (右轴)", "motion2 (right axis)",
                                    chinese_ok))
        if sad_y:
            has_sad = True
            line_s, = ax_right.plot(
                sad_x, sad_y, color="#e377c2", lw=1.0, alpha=0.8,
                label=_tr("SAD (右轴)", "SAD (right axis)", chinese_ok))
            legend_once(line_s, _tr("SAD (右轴)", "SAD (right axis)",
                                    chinese_ok))

    for threshold in thresholds:
        ax_top.axhline(
            float(threshold), color="#c44e52", linestyle="--", lw=0.9,
            alpha=0.55)
    ax_top.text(
        1.0, 1.0, _tr("参考线: " + "/".join(f"{float(t):g}" for t in thresholds),
                      "reference: " + "/".join(f"{float(t):g}"
                                               for t in thresholds),
                      chinese_ok),
        transform=ax_top.transAxes, ha="right", va="bottom", fontsize=8,
        color="#c44e52")
    ax_top.set_ylabel(_tr("VMAF", "VMAF", chinese_ok))
    ax_top.grid(True, alpha=0.25)
    ax_top.set_title(_tr(title, title_en, chinese_ok))
    ax_bottom.set_xlabel(_tr("全片近似时间 (s)",
                             "approximate full-video time (s)", chinese_ok))
    if has_psnr:
        ax_bottom.set_ylabel(_tr("PSNR-Y (dB)", "PSNR-Y (dB)", chinese_ok))
    if has_motion or has_sad:
        ax_right.set_ylabel(_tr("motion2 / SAD 特征值",
                                "motion2 / SAD feature value", chinese_ok))
    else:
        ax_right.set_visible(False)
    ax_bottom.grid(True, alpha=0.25)
    if not (has_psnr or has_motion or has_sad):
        notes.append("缺少 PSNR-Y / integer_motion2 / motion_sad_score，"
                     "下层未绘制曲线")
        ax_bottom.text(
            0.5, 0.5,
            _tr("PSNR-Y / motion2 / SAD 字段缺失",
                "PSNR-Y / motion2 / SAD fields missing", chinese_ok),
            transform=ax_bottom.transAxes, ha="center", va="center",
            color="#777777")

    # 合并上下/左右轴图例
    handles, labels = [], []
    for axis in (ax_top, ax_bottom, ax_right):
        h, l = axis.get_legend_handles_labels()
        for hh, ll in zip(h, l):
            if ll not in labels:
                handles.append(hh)
                labels.append(ll)
    if handles:
        ax_top.legend(handles, labels, loc="lower left", fontsize=7,
                      ncol=2, framealpha=0.85)
    if not plotted_any:
        plt.close(fig)
        return _base_entry("skipped", reason="no VMAF points to plot",
                           font_warning=font_warning)
    _save_figure(plt, fig, out_path)
    return _base_entry("generated", font_warning=font_warning, notes=notes)


def plot_trend_overview(
    logs: Sequence[Any],
    diagnostics_by_window: dict[int, dict[str, Any]],
    out_path: str | Path,
    *,
    title: str = "VMAF / PSNR-Y / motion2 / SAD 双层趋势总览",
    title_en: str = "VMAF / PSNR-Y / motion2 / SAD dual-level overview",
    thresholds: Sequence[float] = (93.0, 85.0, 72.0),
) -> dict[str, Any]:
    return _trend_plot_core(
        logs, diagnostics_by_window, Path(out_path),
        title=title, title_en=title_en, thresholds=thresholds)


def plot_trend_window(
    log: Any,
    diagnostics: dict[str, Any] | None,
    out_path: str | Path,
    *,
    title: str | None = None,
    title_en: str | None = None,
    thresholds: Sequence[float] = (93.0, 85.0, 72.0),
) -> dict[str, Any]:
    index = int(getattr(log, "index", 0))
    zh = title or f"窗口 win_{index} 双层趋势"
    en = title_en or f"Window win_{index} dual-level trend"
    diag_map = {index: diagnostics or {}}
    return _trend_plot_core(
        [log], diag_map, Path(out_path), title=zh, title_en=en,
        thresholds=thresholds)


def plot_ecdf(
    series: Sequence[dict[str, Any]],
    out_path: str | Path,
    *,
    title: str = "VMAF ECDF",
    title_en: str | None = None,
    notes: Sequence[str] | None = None,
) -> dict[str, Any]:
    plt, chinese_ok, font_warning = configure_matplotlib()
    valid = [s for s in series if s.get("values")]
    if not valid:
        plt.close("all")
        return _base_entry("skipped", reason="no ECDF series with values",
                           font_warning=font_warning)
    fig, ax = plt.subplots(figsize=(9.5, 5.8))
    for item in valid:
        vals = sorted(float(v) for v in item["values"])
        n = len(vals)
        ys = [(i + 1) / n for i in range(n)]
        label = item.get("label") if chinese_ok else (
            item.get("label_en") or item.get("label"))
        ax.step(vals, ys, where="post", lw=float(item.get("lw", 1.5)),
                alpha=float(item.get("alpha", 1.0)),
                linestyle=item.get("linestyle", "-"),
                color=item.get("color"),
                label=f"{label} (N={n})")
    ax.set_xlabel("VMAF")
    ax.set_ylabel(_tr("ECDF", "ECDF", chinese_ok))
    ax.set_title(_tr(title, title_en or title, chinese_ok))
    ax.set_xlim(0.0, 100.0)
    ax.set_ylim(0.0, 1.02)
    ax.grid(True, alpha=0.25)
    ax.legend(loc="lower right", fontsize=8)
    _save_figure(plt, fig, Path(out_path))
    return _base_entry("generated", font_warning=font_warning, notes=notes)


def plot_motion_buckets(
    bucket_stats: dict[str, Any],
    out_path: str | Path,
    *,
    title: str = "运动分桶",
    title_en: str | None = None,
    subtitle: str = "",
    subtitle_en: str = "",
) -> dict[str, Any]:
    plt, chinese_ok, font_warning = configure_matplotlib()
    n_total = int(bucket_stats.get("n_total") or 0)
    fine = list(bucket_stats.get("fine") or [])
    present = list(bucket_stats.get("metrics_present") or [])
    if n_total <= 0 or not fine:
        plt.close("all")
        return _base_entry(
            "skipped",
            reason="缺少 integer_motion2 字段或没有可用的运动分桶帧",
            font_warning=font_warning)
    if "vmaf" not in present:
        plt.close("all")
        return _base_entry(
            "skipped", reason="缺少 vmaf 字段，无法绘制运动分桶 VMAF 面板",
            font_warning=font_warning)
    has_psnr = "psnr_y" in present
    n_panels = 3 if has_psnr else 2
    fig, axes = plt.subplots(1, n_panels, figsize=(5.2 * n_panels, 4.8))
    if n_panels == 1:
        axes = [axes]
    labels = [b["label"] for b in fine]
    xs = list(range(len(fine)))
    counts = [b["n"] for b in fine]
    shares = [b["share"] * 100.0 for b in fine]

    ax0 = axes[0]
    bars = ax0.bar(xs, counts, color="#4c78a8", alpha=0.85)
    ax0.set_xticks(xs)
    ax0.set_xticklabels(labels, rotation=15, ha="right")
    ax0.set_ylabel("N")
    ax0.set_title(_tr("各桶 N / 占比", "bucket N / share", chinese_ok))
    for idx, (bar, share) in enumerate(zip(bars, shares)):
        ax0.text(bar.get_x() + bar.get_width() / 2,
                 bar.get_height(), f"{share:.1f}%",
                 ha="center", va="bottom", fontsize=8)
    ax0.grid(True, axis="y", alpha=0.25)

    def plot_mean_p5(ax: Any, metric: str, ylabel: str) -> None:
        means, p5s = [], []
        for b in fine:
            ms = (b.get("metrics") or {}).get(metric) or {}
            means.append(ms.get("mean"))
            p5s.append(ms.get("p5"))
        plot_x = [x for x, m in zip(xs, means) if m is not None]
        plot_mean = [m for m in means if m is not None]
        ax.bar(plot_x, plot_mean, color="#f58518", alpha=0.78,
               label=_tr("均值", "mean", chinese_ok))
        p5_x = [x for x, p in zip(xs, p5s) if p is not None]
        p5_y = [p for p in p5s if p is not None]
        if p5_y:
            ax.scatter(p5_x, p5_y, color="#54a24b", marker="D", s=34,
                       zorder=5, label="P5")
        ax.set_xticks(xs)
        ax.set_xticklabels(labels, rotation=15, ha="right")
        ax.set_ylabel(ylabel)
        ax.grid(True, axis="y", alpha=0.25)
        ax.legend(fontsize=8)

    plot_mean_p5(axes[1], "vmaf", "VMAF")
    axes[1].set_title(_tr("VMAF 均值 / P5", "VMAF mean / P5", chinese_ok))
    notes: list[str] = []
    if has_psnr:
        plot_mean_p5(axes[2], "psnr_y", "PSNR-Y (dB)")
        axes[2].set_title(_tr("PSNR-Y 均值 / P5", "PSNR-Y mean / P5",
                              chinese_ok))
    else:
        notes.append("缺少 psnr_y 字段，未生成 PSNR-Y 子图（不预留空白子图）")
    fig.suptitle(_tr(title, title_en or title, chinese_ok))
    if subtitle or subtitle_en:
        fig.text(0.5, 0.005,
                 subtitle if chinese_ok else (subtitle_en or subtitle),
                 ha="center", va="bottom", fontsize=9, color="#555555")
    _save_figure(plt, fig, Path(out_path))
    return _base_entry("generated", font_warning=font_warning, notes=notes)


def plot_motion_buckets_compare(
    batches: Sequence[dict[str, Any]],
    out_path: str | Path,
    *,
    title: str = "多 CQ 运动分桶对比",
    title_en: str | None = None,
) -> dict[str, Any]:
    plt, chinese_ok, font_warning = configure_matplotlib()
    usable = []
    for item in batches:
        stats = item.get("stats") or {}
        fine = list(stats.get("fine") or [])
        if int(stats.get("n_total") or 0) > 0 and fine:
            usable.append(item)
    if not usable:
        plt.close("all")
        return _base_entry(
            "skipped", reason="所有批次均缺少 integer_motion2 / 运动分桶数据",
            font_warning=font_warning)
    first_stats = usable[0]["stats"]
    first_fine = list(first_stats.get("fine") or [])
    bucket_keys = [b["key"] for b in first_fine]
    bucket_labels = [b["label"] for b in first_fine]

    any_psnr = any(
        "psnr_y" in (item["stats"].get("metrics_present") or [])
        and any(((b.get("metrics") or {}).get("psnr_y") or {}).get("mean")
                is not None for b in (item["stats"].get("fine") or []))
        for item in usable)
    n_panels = 2 if any_psnr else 1
    fig, axes = plt.subplots(1, n_panels, figsize=(5.6 * n_panels, 5.2))
    if n_panels == 1:
        axes = [axes]
    width = 0.8 / max(1, len(usable))
    colors = plt.cm.tab10.colors

    def means_for(item: dict[str, Any], metric: str) -> list[float | None]:
        by_key = {b["key"]: b for b in (item["stats"].get("fine") or [])}
        out = []
        for key in bucket_keys:
            b = by_key.get(key) or {}
            ms = (b.get("metrics") or {}).get(metric) or {}
            out.append(ms.get("mean"))
        return out

    for bidx, item in enumerate(usable):
        label = str(item.get("label", f"batch{bidx}"))
        offsets = [i + (bidx - (len(usable) - 1) / 2.0) * width
                   for i in range(len(bucket_keys))]
        vals = means_for(item, "vmaf")
        xs = [x for x, v in zip(offsets, vals) if v is not None]
        ys = [v for v in vals if v is not None]
        if ys:
            axes[0].bar(xs, ys, width=width, color=colors[bidx % len(colors)],
                        alpha=0.82, label=label)
        if any_psnr:
            pvals = means_for(item, "psnr_y")
            pxs = [x for x, v in zip(offsets, pvals) if v is not None]
            pys = [v for v in pvals if v is not None]
            if pys:
                axes[1].bar(pxs, pys, width=width,
                            color=colors[bidx % len(colors)], alpha=0.82,
                            label=label)
    axes[0].set_xticks(range(len(bucket_keys)))
    axes[0].set_xticklabels(bucket_labels, rotation=15, ha="right")
    axes[0].set_ylabel("VMAF mean")
    axes[0].set_title(_tr("各桶 VMAF 均值", "VMAF mean by bucket",
                          chinese_ok))
    axes[0].grid(True, axis="y", alpha=0.25)
    axes[0].legend(fontsize=8)
    if any_psnr:
        axes[1].set_xticks(range(len(bucket_keys)))
        axes[1].set_xticklabels(bucket_labels, rotation=15, ha="right")
        axes[1].set_ylabel("PSNR-Y mean (dB)")
        axes[1].set_title(_tr("各桶 PSNR-Y 均值", "PSNR-Y mean by bucket",
                              chinese_ok))
        axes[1].grid(True, axis="y", alpha=0.25)
        axes[1].legend(fontsize=8)
    fig.suptitle(_tr(title, title_en or title, chinese_ok))
    _save_figure(plt, fig, Path(out_path))
    return _base_entry("generated", font_warning=font_warning)
