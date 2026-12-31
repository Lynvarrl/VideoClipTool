# -*- coding: utf-8 -*-
"""VideoClipTool 离线画质诊断报告 CLI。

用法：
    python -m compressor.quality_report_cli --batch "CQ32=.../batch"

本模块只使用标准库做解析/统计/报告/CSV/JSON；matplotlib 仅在真正渲染图表时
由 quality_charts 延迟导入，不执行 ffmpeg，也不修改原始输入日志。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import statistics
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import quality_report as qr

SCHEMA_VERSION = "2.0"
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NO_USABLE_DATA = 3
EXIT_INTEGRITY_MISMATCH = 4
EXIT_OUTPUT_FAILURE = 5

EXIT_DESCRIPTIONS = {
    EXIT_OK: "成功",
    EXIT_USAGE: "参数或路径错误",
    EXIT_NO_USABLE_DATA: "完全无可用数据",
    EXIT_INTEGRITY_MISMATCH: "原始输入完整性核对失败",
    EXIT_OUTPUT_FAILURE: "输出写入失败",
}

WINDOW_JSON_RE = re.compile(r"^win_(\d+)\.json$")
REGRESSION_TREND_WINDOWS = (15, 20, 21)
EVENT_CSV_EMPTY_COLUMNS = [
    "event_id", "scope", "window_index", "is_refine", "global_eligible",
    "current_sort_by", "current_sort_rule", "start_s", "end_s", "span_s",
    "duration_s", "frame_start", "frame_end", "sample_count", "min_vmaf",
    "worst_frame_num", "rolling_1s_at_min", "rolling_1s_min",
    "primary_label", "secondary_flags", "normal_motion_min",
    "normal_motion_median", "observed_min", "motion_penalty_delta",
    "insufficient_neighbor_evidence", "boundary_only", "static_only",
    "forward_repeat_suspect_count", "forward_repeat_suspect_frames",
    "backward_repeat_suspect_count", "backward_repeat_suspect_frames",
    "sad_spike_frames", "comparator_frames", "evidence_frames",
]


# ---------------------------------------------------------------- 基础 IO
def atomic_write_text(path: str | Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2,
                      allow_nan=False) + "\n"
    atomic_write_text(path, text)


def atomic_write_csv(path: str | Path, fieldnames: Sequence[str],
                     rows: Sequence[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(fieldnames),
                                    extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _safe_error_file(output_dir: Path, exit_code: int, message: str,
                     detail: dict[str, Any] | None = None) -> None:
    try:
        if output_dir.exists() and not output_dir.is_dir():
            return
        output_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "exit_code": int(exit_code),
            "exit_meaning": EXIT_DESCRIPTIONS.get(exit_code, "error"),
            "error": message,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        if detail:
            payload["detail"] = detail
        atomic_write_json(output_dir / "quality_report_error.json", payload)
    except Exception:
        pass


# ---------------------------------------------------------------- 参数解析工具
def parse_batch_spec(spec: str) -> tuple[str, Path]:
    """解析 LABEL=PATH；纯 PATH 以目录名为 label。只按第一个 '=' 分隔。"""
    if "=" in spec:
        label, path_text = spec.split("=", 1)
        label = label.strip()
        path_text = path_text.strip()
        if not label or not path_text:
            raise ValueError(f"无效的 --batch 参数：{spec!r}")
        path = Path(path_text)
    else:
        path = Path(spec)
        label = path.name.rstrip("/\\") or str(path)
    return label, path


def _safe_label_dir(label: str) -> str:
    if not label or label in (".", ".."):
        raise ValueError(f"无效的批次 label：{label!r}")
    if any(ch in label for ch in '/\\:*?"<>|'):
        raise ValueError(f"批次 label 含路径非法字符：{label!r}")
    return label


def _parse_int_list(text: str) -> list[int]:
    if not text.strip():
        return []
    out: list[int] = []
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        value = int(token)
        if value < 0:
            raise ValueError(f"refine index 必须为非负整数：{token!r}")
        if value not in out:
            out.append(value)
    return out


def parse_refine_option(raw: str | None, labels: Sequence[str]
                        ) -> tuple[list[int], dict[str, list[int]]]:
    """支持全局 '20,21' 或 'LABEL=20,21'（可用 ';' 连接多项）。"""
    if raw is None or not str(raw).strip():
        return [], {}
    global_indices: list[int] = []
    by_label: dict[str, list[int]] = {}
    parts = [p.strip() for p in re.split(r"[;]", str(raw)) if p.strip()]
    label_set = set(labels)
    for part in parts:
        if "=" in part:
            label, nums = part.split("=", 1)
            label = label.strip()
            if label not in label_set:
                raise ValueError(f"--refine-indices 指定的 label 不存在：{label!r}")
            by_label[label] = _parse_int_list(nums)
        else:
            global_indices.extend(_parse_int_list(part))
    return sorted(set(global_indices)), by_label


def _parse_qbve(raw: str) -> tuple[float, ...]:
    values = []
    for token in str(raw).split(","):
        token = token.strip()
        if not token:
            continue
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("QBVE 阈值必须为有限数值")
        values.append(value)
    if not values:
        raise ValueError("QBVE 阈值不能为空")
    return tuple(values)


def _parse_fps_arg(raw: str | None) -> Any:
    if raw is None:
        return None
    frac = qr.parse_rational(raw)
    if frac is None or frac <= 0:
        raise ValueError(f"无效的 --video-fps：{raw!r}")
    return raw


class _UsageError(Exception):
    pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m compressor.quality_report_cli",
        description="离线画质日志诊断、统计、图表与复核命令报告 CLI")
    parser.add_argument("--batch", action="append", required=True,
                        metavar="LABEL=PATH",
                        help="批次；可重复。纯 PATH 时以目录名为 label。")
    parser.add_argument("--output-dir", default=None,
                        help="输出目录；单批次缺省 <batch>/report_v2，多批次必填")
    parser.add_argument("--video-fps", default=None,
                        help="片源 fps（有理数，如 60/1）；优先级高于旧 report")
    parser.add_argument("--subsample", type=int, default=None)
    parser.add_argument("--refine-indices", default=None,
                        help="全局 '20,21' 或 'LABEL=20,21'")
    parser.add_argument("--static-psnr", type=float, default=55.0)
    parser.add_argument("--normal-motion2", type=float, default=1.0)
    parser.add_argument("--repeat-motion2", type=float, default=0.3)
    parser.add_argument("--repeat-sad-near-zero", type=float, default=0.3)
    parser.add_argument("--repeat-sad-high", type=float, default=1.0)
    parser.add_argument("--qbve-thresholds", default="93,85,72")
    parser.add_argument("--event-threshold", type=float, default=93.0)
    parser.add_argument("--event-sort", choices=list(qr.EVENT_SORT_MODES),
                        default=qr.DEFAULT_EVENT_SORT)
    parser.add_argument("--top-n", type=int, default=qr.DEFAULT_EVENT_TOP_N)
    parser.add_argument("--recheck-count", type=int,
                        default=qr.DEFAULT_RECHECK_COUNT)
    parser.add_argument("--recheck-pad-s", type=float,
                        default=qr.DEFAULT_RECHECK_PAD_S)
    return parser


# ---------------------------------------------------------------- 输入快照
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tracked_input_files(batch: Path) -> list[Path]:
    if not batch.is_dir():
        return []
    files: list[Path] = []
    for entry in batch.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        if (re.fullmatch(r"win_.*\.json", name)
                or re.fullmatch(r"win_.*_ssim\.log", name)
                or name == "plan.json"
                or name.startswith("report.")):
            files.append(entry)
    return sorted(files, key=lambda p: p.name)


def snapshot_inputs(batch: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in tracked_input_files(batch):
        st = path.stat()
        out[path.name] = {
            "size": int(st.st_size),
            "mtime": float(st.st_mtime),
            "mtime_ns": int(st.st_mtime_ns),
            "sha256": _sha256_file(path),
        }
    return out


def compare_snapshots(before: dict[str, dict[str, Any]],
                      after: dict[str, dict[str, Any]]) -> dict[str, Any]:
    names = sorted(set(before) | set(after))
    changed: list[dict[str, Any]] = []
    added: list[str] = []
    removed: list[str] = []
    unchanged = 0
    for name in names:
        b = before.get(name)
        a = after.get(name)
        if b is None:
            added.append(name)
            continue
        if a is None:
            removed.append(name)
            continue
        fields = []
        for key in ("size", "mtime_ns", "sha256"):
            if b.get(key) != a.get(key):
                fields.append(key)
        if fields:
            changed.append({
                "name": name,
                "fields": fields,
                "before": {k: b.get(k) for k in ("size", "mtime", "sha256")},
                "after": {k: a.get(k) for k in ("size", "mtime", "sha256")},
            })
        else:
            unchanged += 1
    ok = not changed and not added and not removed
    return {
        "schema_version": 1,
        "algorithm": "sha256",
        "compared_fields": ["size", "mtime_ns", "sha256"],
        "before": before,
        "after": after,
        "before_count": len(before),
        "after_count": len(after),
        "unchanged_count": unchanged,
        "changed": changed,
        "added": added,
        "removed": removed,
        "ok": ok,
    }


# ---------------------------------------------------------------- 批次读取
def _read_json_optional(path: Path
                        ) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"{path.name} 读取失败：{exc}"
    if not isinstance(data, dict):
        return None, f"{path.name} 顶层不是对象"
    return data, None


def _entries_by_index(data: dict[str, Any] | None
                      ) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    if not isinstance(data, dict):
        return out
    windows = data.get("windows")
    if not isinstance(windows, list):
        return out
    for pos, entry in enumerate(windows):
        if not isinstance(entry, dict):
            continue
        idx = entry.get("index", pos)
        try:
            out[int(idx)] = entry
        except (TypeError, ValueError):
            continue
    return out


def _scope_for_log(log: qr.WindowLog) -> str:
    if log.global_eligible:
        return "global_uniform"
    if log.status == qr.STATUS_COMPLETE and log.refine:
        return "refine_local"
    if log.status == qr.STATUS_PARTIAL:
        return "partial_local"
    if log.status == qr.STATUS_COMPLETE and log.anomalous:
        return "excluded_anomalous"
    return "invalid"


def _report_video_fps(report: dict[str, Any] | None) -> Any:
    if not isinstance(report, dict):
        return None
    pre = report.get("precheck")
    if isinstance(pre, dict):
        for side in ("ref", "dist"):
            obj = pre.get(side)
            if isinstance(obj, dict):
                rate = obj.get("avg_frame_rate") or obj.get("r_frame_rate")
                if rate:
                    return rate
    return None


def _report_video_duration(report: dict[str, Any] | None) -> float | None:
    if not isinstance(report, dict):
        return None
    pre = report.get("precheck")
    if isinstance(pre, dict):
        for side in ("ref", "dist"):
            obj = pre.get(side)
            if isinstance(obj, dict):
                dur = obj.get("duration")
                if isinstance(dur, (int, float)) and math.isfinite(dur) and dur > 0:
                    return float(dur)
    dur = report.get("duration")
    if isinstance(dur, (int, float)) and math.isfinite(dur) and dur > 0:
        return float(dur)
    return None


def _report_paths(report: dict[str, Any] | None,
                  plan: dict[str, Any] | None
                  ) -> tuple[str, str, list[str], bool, bool]:
    warnings: list[str] = []
    dist_path = None
    ref_path = None
    dist_placeholder = False
    ref_placeholder = False
    if isinstance(report, dict):
        if report.get("dist_path"):
            dist_path = str(report["dist_path"])
        if report.get("ref_path"):
            ref_path = str(report["ref_path"])
    if (not dist_path or not ref_path) and isinstance(plan, dict):
        inputs = plan.get("inputs")
        if isinstance(inputs, list):
            paths = []
            for item in inputs:
                if isinstance(item, dict) and item.get("path"):
                    paths.append(str(item["path"]))
            if paths:
                # 旧 plan inputs 通常为 [参考, 成片]；仅在 report 缺失时兜底。
                if not ref_path:
                    ref_path = paths[0]
                if not dist_path:
                    dist_path = paths[1] if len(paths) > 1 else paths[0]
    if not dist_path:
        dist_path = "dist.mp4"
        dist_placeholder = True
        warnings.append("未找到旧 report/plan 的 dist_path，复核命令使用占位文件名 dist.mp4")
    if not ref_path:
        ref_path = "ref.mp4"
        ref_placeholder = True
        warnings.append("未找到旧 report/plan 的 ref_path，复核命令使用占位文件名 ref.mp4")
    return dist_path, ref_path, warnings, dist_placeholder, ref_placeholder


def _recheck_placeholder_warning(dist_placeholder: bool,
                                 ref_placeholder: bool) -> str | None:
    names = []
    if dist_placeholder:
        names.append("dist.mp4")
    if ref_placeholder:
        names.append("ref.mp4")
    if not names:
        return None
    return (
        f"缺少真实 {' / '.join(names)} 路径，以下复核命令使用占位文件名"
        f" {' / '.join(names)}；执行前必须替换为真实路径（仅生成与校验字符串，未执行 ffmpeg）"
    )


def _stamp_recheck_metadata(recheck: dict[str, Any],
                            candidates: Sequence[dict[str, Any]],
                            dist_placeholder: bool,
                            ref_placeholder: bool) -> None:
    recheck["candidate_pool_size"] = len(candidates)
    warning = _recheck_placeholder_warning(dist_placeholder, ref_placeholder)
    if warning:
        recheck["placeholder_warning"] = warning


def load_batch(batch: Path, *, label: str, opts: argparse.Namespace,
               refine_indices: Sequence[int]) -> dict[str, Any]:
    warnings: list[str] = []
    report, err = _read_json_optional(batch / "report.json")
    if err:
        warnings.append(err)
    plan, err = _read_json_optional(batch / "plan.json")
    if err:
        warnings.append(err)
    if report is None and not (batch / "report.json").is_file():
        warnings.append("未找到旧 report.json，按可用窗口日志继续")
    if plan is None and not (batch / "plan.json").is_file():
        warnings.append("未找到 plan.json，按可用窗口日志继续")
    report_by_index = _entries_by_index(report)
    plan_by_index = _entries_by_index(plan)
    report_fps = _report_video_fps(report)
    plan_subsample = None
    if isinstance(plan, dict) and plan.get("n_subsample") is not None:
        try:
            plan_subsample = int(plan.get("n_subsample"))
        except (TypeError, ValueError):
            warnings.append("plan.json 的 n_subsample 无效，忽略")

    indices: list[int] = []
    if batch.is_dir():
        for entry in batch.iterdir():
            if not entry.is_file():
                continue
            m = WINDOW_JSON_RE.fullmatch(entry.name)
            if m:
                indices.append(int(m.group(1)))
    indices = sorted(set(indices))

    logs: list[qr.WindowLog] = []
    for idx in indices:
        json_path = batch / f"win_{idx}.json"
        meta, meta_err = _read_json_optional(batch / f"win_{idx}.meta.json")
        if meta_err:
            warnings.append(meta_err)
        log = qr.parse_vmaf_file(json_path)
        qr.merge_window_metadata(
            log, index=idx, meta=meta or {},
            report_entry=report_by_index.get(idx),
            plan_entry=plan_by_index.get(idx),
            cli_refine_indices=list(refine_indices),
            cli_video_fps=_parse_fps_arg(opts.video_fps),
            report_video_fps=report_fps,
            plan_subsample=plan_subsample,
            cli_subsample=opts.subsample,
            static_psnr=opts.static_psnr,
            normal_motion2=opts.normal_motion2)
        ssim_path = batch / f"win_{idx}_ssim.log"
        if ssim_path.is_file():
            ssim_log = qr.parse_ssim_file(ssim_path)
            qr.attach_ssim(log, ssim_log)
        logs.append(log)

    missing_ssim = qr.missing_ssim_warnings(logs)
    warnings.extend(missing_ssim)
    for log in logs:
        for w in log.warnings:
            if w not in warnings:
                warnings.append(w)
        if log.status == qr.STATUS_PARTIAL:
            warnings.append(f"win_{log.index}: 状态 partial，仅进入局部输入诊断，不进入主排名")
        elif log.status == qr.STATUS_INVALID:
            warnings.append(f"win_{log.index}: 状态 invalid，不进入统计")
        if log.anomalous:
            warnings.append(
                f"win_{log.index}: 重复 frameNum 异常，默认不进入全局统计")

    dist_path, ref_path, path_warnings, dist_placeholder, ref_placeholder = \
        _report_paths(report, plan)
    warnings.extend(path_warnings)
    duration = _report_video_duration(report)
    if duration is None:
        starts = []
        for log in logs:
            if log.dur_s and log.dur_s > 0:
                starts.append(log.start_s + log.dur_s)
            else:
                for fr in log.frames:
                    starts.append(log.start_s + fr.frame_num / max(1e-9, float(log.video_fps)))
        duration = max(starts) if starts else 0.0
        if duration > 0:
            warnings.append(
                "旧 report 未提供全片时长，复核区间按窗口/帧时间最大值 clamp")
    model = None
    if isinstance(plan, dict) and plan.get("model"):
        model = str(plan.get("model"))
    elif isinstance(report, dict) and isinstance(report.get("vmaf"), dict):
        model = report["vmaf"].get("model")
    if not model:
        model = qr.DEFAULT_VMAF_MODEL
    return {
        "label": label,
        "path": batch,
        "logs": logs,
        "indices": indices,
        "warnings": warnings,
        "dist_path": dist_path,
        "ref_path": ref_path,
        "dist_path_placeholder": dist_placeholder,
        "ref_path_placeholder": ref_placeholder,
        "video_duration_s": float(duration or 0.0),
        "model": str(model),
        "report_present": isinstance(report, dict),
        "plan_present": isinstance(plan, dict),
    }


# ---------------------------------------------------------------- 分析
def _json_safe_quadrants(stats: dict[str, Any]) -> dict[str, Any]:
    # stats 已由 quality_report 构造成 JSON-friendly 结构，直接保留
    return stats


def _window_summary(log: qr.WindowLog) -> dict[str, Any]:
    frames = log.frames
    frame_count = len(frames)
    static_count = sum(1 for fr in frames if fr.static_or_black)
    boundary_count = sum(1 for fr in frames if fr.is_boundary)
    ssim_join = None
    if log.ssim_join is not None:
        j = log.ssim_join
        ssim_join = {
            "n_base": j.n_base,
            "total_ssim_rows": j.total_ssim_rows,
            "total_lines": j.total_lines,
            "bad_lines": j.bad_lines,
            "duplicate_rows": j.duplicate_rows,
            "matched": j.matched,
            "only_ssim": j.only_ssim,
            "only_vmaf": j.only_vmaf,
        }
    basic = qr.window_basic_stats(log, include_rolling=False)
    return {
        "index": log.index,
        "status": log.status,
        "scope": _scope_for_log(log),
        "refine": bool(log.refine),
        "refine_source": log.refine_source,
        "global_eligible": bool(log.global_eligible),
        "start_s": log.start_s,
        "dur_s": log.dur_s,
        "elapsed_s": log.elapsed_s,
        "video_fps": float(log.video_fps),
        "video_fps_rational": str(log.video_fps),
        "video_fps_source": log.video_fps_source,
        "libvmaf_fps": log.libvmaf_fps,
        "subsample": log.subsample,
        "subsample_source": log.subsample_source,
        "subsample_regular": log.subsample_regular,
        "points_per_second_1s": log.points_per_second_1s,
        "frame_count": frame_count,
        "frame_first": log.first_frame_num,
        "frame_last": log.last_frame_num,
        "parse_tail": log.parse_tail,
        "boundary_count": boundary_count,
        "static_count": static_count,
        "static_percent": ((static_count / frame_count * 100.0)
                           if frame_count else None),
        "valid_n": frame_count - static_count,
        "ssim_join": ssim_join,
        "parse": {
            "syntax_ok": log.syntax_ok,
            "rescued": log.rescued,
            "json_error": log.json_error,
            "missing_pooled": log.missing_pooled,
            "version": log.version,
            "invalid_frame_count": log.invalid_frame_count,
            "duplicate_count": log.duplicate_count,
            "duplicate_frame_nums": list(log.duplicate_frame_nums),
            "nonfinite_count": log.nonfinite_count,
            "nonfinite_fields": dict(log.nonfinite_fields),
            "raw_field_counts": dict(log.raw_field_counts),
            "canonical_field_counts": dict(log.canonical_field_counts),
        },
        "available_fields": list(log.available_fields),
        "warnings": list(log.warnings),
        "basic": {
            "counts": basic["counts"],
            "quadrants": basic["quadrants"],
            "qbve": basic["qbve"],
            "fields": basic["fields"],
        },
    }


def _diag_summary(log: qr.WindowLog,
                  diag: dict[str, Any]) -> dict[str, Any]:
    repeat = diag.get("repeat_direction") or {}
    sad = diag.get("sad_spikes") or {}
    periodic = diag.get("periodicity") or {}
    return {
        "window_index": log.index,
        "status": log.status,
        "refine": bool(log.refine),
        "scope": _scope_for_log(log),
        "repeat_thresholds": repeat.get("thresholds"),
        "repeat_counts": repeat.get("counts"),
        "repeat_details": repeat.get("details", []),
        "sad_spikes": {
            "n": sad.get("n"),
            "q1": sad.get("q1"),
            "q3": sad.get("q3"),
            "iqr": sad.get("iqr"),
            "threshold": sad.get("threshold"),
            "spike_frame_nums": sad.get("spike_frame_nums", []),
            "spikes": sad.get("spikes", []),
        },
        "periodicity": periodic,
    }


def _forward_double_groups(
    events: Sequence[dict[str, Any]],
    diagnostics_by_window: dict[int, dict[str, Any]],
    *,
    neighbor_radius_s: float = qr.DEFAULT_NEIGHBOR_RADIUS_S,
) -> list[dict[str, Any]]:
    """把同窗相邻的 forward_repeat + double_overlay 事件组成并集对照群组。"""
    candidates = [
        ev for ev in events
        if ev.get("primary_label") == "double_overlay"
        and "forward_repeat_suspect" in (ev.get("secondary_flags") or [])
    ]
    if len(candidates) < 2:
        return []
    candidates = sorted(candidates, key=lambda e: (
        e.get("window_index", 0), e.get("worst_frame_num", 0),
        e.get("event_id", "")))
    groups: list[list[dict[str, Any]]] = []
    for ev in candidates:
        if not groups:
            groups.append([ev])
            continue
        prev = groups[-1][-1]
        same_window = ev.get("window_index") == prev.get("window_index")
        window_idx = ev.get("window_index", 0)
        diag = diagnostics_by_window.get(window_idx, {})
        fps = float(diag.get("video_fps") or 60.0)
        radius_frames = neighbor_radius_s * fps
        gap = abs(int(ev.get("worst_frame_num", 0))
                  - int(prev.get("worst_frame_num", 0)))
        if same_window and gap <= radius_frames:
            groups[-1].append(ev)
        else:
            groups.append([ev])
    out: list[dict[str, Any]] = []
    for group in groups:
        if len(group) < 2:
            continue
        window_idx = group[0].get("window_index")
        diag = diagnostics_by_window.get(window_idx, {})
        diag_frames = {e.get("frame_num"): e for e in diag.get("frames", [])}
        comparator_map: dict[int, dict[str, Any]] = {}
        points: list[dict[str, Any]] = []
        for ev in group:
            worst = ev.get("worst_frame_num")
            points.append({
                "event_id": ev.get("event_id"),
                "worst_frame_num": worst,
                "observed_min": ev.get("observed_min"),
                "local_normal_motion_min": ev.get("normal_motion_min"),
                "local_normal_motion_median": ev.get("normal_motion_median"),
                "primary_label": ev.get("primary_label"),
                "secondary_flags": list(ev.get("secondary_flags") or []),
            })
            entry = diag_frames.get(worst) or {}
            attr = entry.get("attribution") or {}
            neighbors = attr.get("neighbors") or {}
            for comp in neighbors.get("comparators", []) or []:
                fnum = comp.get("frame_num")
                if fnum is not None and fnum not in comparator_map:
                    comparator_map[int(fnum)] = comp
        comps = [comparator_map[k] for k in sorted(comparator_map)]
        vmafs = [float(c["vmaf"]) for c in comps
                 if c.get("vmaf") is not None]
        out.append({
            "window_index": window_idx,
            "scope": group[0].get("scope"),
            "event_ids": [ev.get("event_id") for ev in group],
            "worst_frames": [ev.get("worst_frame_num") for ev in group],
            "points": points,
            "observed_min": min(
                (float(ev.get("observed_min"))
                 for ev in group if ev.get("observed_min") is not None),
                default=None),
            "union_comparator_frames": [int(c["frame_num"]) for c in comps],
            "union_comparators": comps,
            "union_normal_motion_min": min(vmafs) if vmafs else None,
            "union_normal_motion_median": (
                float(statistics.median(vmafs)) if vmafs else None),
            "note": "群组并集正常运动底线仅作汇总；各事件的局部底线字段保持不变。",
        })
    return out


def _worst_and_boundary_records(
    logs: Sequence[qr.WindowLog],
    diagnostics_by_window: dict[int, dict[str, Any]],
    top_n: int = 10,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    worst: list[dict[str, Any]] = []
    boundaries: list[dict[str, Any]] = []
    boundary_excluded_count = 0
    for log in sorted(qr.select_global_windows(logs), key=lambda x: x.index):
        fps = max(1e-9, float(log.video_fps))
        diag = diagnostics_by_window.get(log.index, {})
        d_by_num = {e.get("frame_num"): e for e in diag.get("frames", [])}
        for fr in log.frames:
            vmaf = fr.canonical.get("vmaf")
            if vmaf is None:
                continue
            rec = {
                "window_index": log.index,
                "frame_num": fr.frame_num,
                "time_s": log.start_s + fr.frame_num / fps,
                "vmaf": float(vmaf),
                "psnr_y": fr.canonical.get("psnr_y"),
                "integer_adm2": fr.canonical.get("integer_adm2"),
                "integer_vif_scale0": fr.canonical.get("integer_vif_scale0"),
                "integer_motion2": fr.canonical.get("integer_motion2"),
                "motion_sad_score": fr.canonical.get("motion_sad_score"),
                "boundary": fr.boundary,
                "static_or_black": bool(fr.static_or_black),
                "normal_motion": bool(fr.normal_motion),
            }
            if fr.is_boundary:
                boundary_excluded_count += 1
                continue
            entry = d_by_num.get(fr.frame_num) or {}
            attr = entry.get("attribution") or {}
            if attr:
                rec["primary_label"] = attr.get("primary_label")
                rec["secondary_flags"] = list(attr.get("secondary_flags") or [])
            worst.append(rec)
    for log in sorted(logs, key=lambda x: x.index):
        fps = max(1e-9, float(log.video_fps))
        for fr in log.frames:
            if not fr.is_boundary or fr.canonical.get("vmaf") is None:
                continue
            boundaries.append({
                "window_index": log.index,
                "scope": _scope_for_log(log),
                "refine": bool(log.refine),
                "status": log.status,
                "frame_num": fr.frame_num,
                "time_s": log.start_s + fr.frame_num / fps,
                "vmaf": float(fr.canonical["vmaf"]),
                "boundary": fr.boundary,
            })
    worst.sort(key=lambda r: (r["vmaf"], r["window_index"], r["frame_num"]))
    return worst[:top_n], boundaries, boundary_excluded_count


def analyze_batch(
    batch: Path,
    *,
    label: str,
    opts: argparse.Namespace,
    refine_indices: Sequence[int],
    diag_cfg: qr.DiagConfig,
) -> dict[str, Any]:
    loaded = load_batch(batch, label=label, opts=opts,
                        refine_indices=refine_indices)
    logs: list[qr.WindowLog] = loaded["logs"]
    warnings = list(loaded["warnings"])

    usable = any(
        fr.canonical.get("vmaf") is not None
        for log in logs for fr in log.frames)
    diagnostics_by_window: dict[int, dict[str, Any]] = {}
    for log in logs:
        if log.frames:
            diagnostics_by_window[log.index] = qr.analyze_window_diagnostics(
                log, diag_cfg)

    windows = [_window_summary(log) for log in logs]
    global_stats = qr.global_basic_stats(
        logs, thresholds=diag_cfg.qbve_thresholds)
    global_frames = qr.global_frames(logs)
    global_stats_json = {
        "eligible_window_indices": global_stats["eligible_window_indices"],
        "excluded": global_stats["excluded"],
        "counts": global_stats["counts"],
        "metrics": global_stats["metrics"],
        "quadrants": global_stats["quadrants"],
        "qbve_by_quadrant": global_stats["qbve_by_quadrant"],
        "rolling_1s": {
            "summary": global_stats["rolling_1s"]["summary"],
            "windows": global_stats["rolling_1s"]["windows"],
            "series_omitted_in_json": True,
        },
    }
    motion_buckets = qr.global_motion_buckets(logs, diag_cfg)
    diagnostics_summary = [
        _diag_summary(log, diagnostics_by_window[log.index])
        for log in logs if log.index in diagnostics_by_window
    ]

    events_result = qr.build_low_events(
        logs, diag_cfg, diagnostics_by_window=diagnostics_by_window)
    events_result["global_forward_double_groups"] = _forward_double_groups(
        events_result.get("global_events", []), diagnostics_by_window,
        neighbor_radius_s=diag_cfg.neighbor_radius_s)
    for block in events_result.get("refine_local", []):
        widx = block.get("window_index")
        events_result.setdefault("_refine_groups", {})[widx] = \
            _forward_double_groups(
                block.get("events", []), diagnostics_by_window,
                neighbor_radius_s=diag_cfg.neighbor_radius_s)
    # 把 group 放进 refine block，并移除私有临时键
    refine_groups = events_result.pop("_refine_groups", {})
    for block in events_result.get("refine_local", []):
        block["forward_double_groups"] = refine_groups.get(
            block.get("window_index"), [])
    events_all_count = events_result.get("global_event_count", 0) + sum(
        b.get("event_count", 0) for b in events_result.get("refine_local", []))

    worst_frames, boundary_frames, boundary_excluded = \
        _worst_and_boundary_records(logs, diagnostics_by_window)

    refine_blocks_json = []
    for block in events_result.get("refine_local", []):
        widx = block.get("window_index")
        log = next((x for x in logs if x.index == widx), None)
        item = dict(block)
        if log is not None:
            item["basic"] = qr.window_basic_stats(log,
                                                  include_rolling=False)
            item["diagnostics_summary"] = _diag_summary(
                log, diagnostics_by_window.get(widx, {}))
        refine_blocks_json.append(item)

    partial_local = [
        {
            "window_index": w["index"],
            "status": w["status"],
            "frame_count": w["frame_count"],
            "frame_first": w["frame_first"],
            "frame_last": w["frame_last"],
            "rescued": w["parse"]["rescued"],
            "available_fields": w["available_fields"],
            "warnings": w["warnings"],
        }
        for w in windows
        if w["status"] == qr.STATUS_PARTIAL
    ]
    invalid_windows = [
        {"window_index": w["index"], "status": w["status"],
         "frame_count": w["frame_count"], "warnings": w["warnings"]}
        for w in windows if w["status"] == qr.STATUS_INVALID
    ]

    # 复核命令：候选池使用完整事件集（不受 --top-n 榜单截断影响），
    # 按当前排序规则合并后由 build_recheck_commands 剔除 boundary/static 并取段。
    candidates: list[dict[str, Any]] = list(
        events_result.get("global_events", []))
    for block in events_result.get("refine_local", []):
        candidates.extend(block.get("events", []))
    candidates = qr.sort_low_events(
        candidates, diag_cfg.event_sort,
        qbve_threshold=qr.QBVE_SORT_THRESHOLD)
    recheck_dir = Path("recheck")  # 占位，实际输出路径由 process 阶段替换
    recheck = qr.build_recheck_commands(
        events_result, video_duration_s=loaded["video_duration_s"],
        dist_path=loaded["dist_path"], ref_path=loaded["ref_path"],
        output_dir=recheck_dir, model=loaded["model"], config=diag_cfg,
        events=candidates)
    _stamp_recheck_metadata(
        recheck, candidates,
        bool(loaded.get("dist_path_placeholder")),
        bool(loaded.get("ref_path_placeholder")))

    analysis = {
        "schema_version": SCHEMA_VERSION,
        "generator": "compressor.quality_report_cli",
        "label": label,
        "batch_path": str(batch),
        "usable": usable,
        "windows": windows,
        "global": global_stats_json,
        "global_frames": global_frames,
        "motion_buckets": motion_buckets,
        "diagnostics_by_window": diagnostics_by_window,
        "diagnostics_summary": diagnostics_summary,
        "events": events_result,
        "events_all_count": events_all_count,
        "refine_blocks": refine_blocks_json,
        "partial_local": partial_local,
        "invalid_windows": invalid_windows,
        "worst_frames": worst_frames,
        "boundary_frames": boundary_frames,
        "boundary_excluded_count": boundary_excluded,
        "warnings": warnings,
        "loaded": loaded,
        "recheck": recheck,
        "recheck_candidates": candidates,
        "dist_path": loaded["dist_path"],
        "ref_path": loaded["ref_path"],
        "dist_path_placeholder": bool(loaded.get("dist_path_placeholder")),
        "ref_path_placeholder": bool(loaded.get("ref_path_placeholder")),
        "video_duration_s": loaded["video_duration_s"],
        "model": loaded["model"],
    }
    analysis["config"] = _config_dict(opts, diag_cfg, refine_indices)
    analysis["deferred_warnings"] = []
    return analysis


def _config_dict(opts: argparse.Namespace, diag_cfg: qr.DiagConfig,
                 refine_indices: Sequence[int]) -> dict[str, Any]:
    return {
        "video_fps_cli": opts.video_fps,
        "subsample_cli": opts.subsample,
        "refine_indices_cli": list(refine_indices),
        "static_psnr": diag_cfg.static_psnr,
        "normal_motion2": diag_cfg.normal_motion2,
        "repeat_motion2": diag_cfg.repeat_motion2,
        "repeat_sad_near_zero": diag_cfg.repeat_sad_near_zero,
        "repeat_sad_high": diag_cfg.repeat_sad_high,
        "spike_min_sad": diag_cfg.spike_min_sad,
        "spike_iqr_mult": diag_cfg.spike_iqr_mult,
        "periodic_min_hits": diag_cfg.periodic_min_hits,
        "periodic_min_mode_count": diag_cfg.periodic_min_mode_count,
        "periodic_min_ratio": diag_cfg.periodic_min_ratio,
        "periodic_top_k": diag_cfg.periodic_top_k,
        "event_threshold": diag_cfg.event_threshold,
        "event_gap_factor": diag_cfg.event_gap_factor,
        "event_sort": diag_cfg.event_sort,
        "event_sort_rule": qr.EVENT_SORT_RULES[diag_cfg.event_sort],
        "event_top_n": diag_cfg.event_top_n,
        "qbve_thresholds": list(diag_cfg.qbve_thresholds),
        "neighbor_radius_s": diag_cfg.neighbor_radius_s,
        "neighbor_max": diag_cfg.neighbor_max,
        "neighbor_min_similarity": diag_cfg.neighbor_min_similarity,
        "neighbor_tolerances": dict(diag_cfg.neighbor_tolerances),
        "robust_sigma": diag_cfg.robust_sigma,
        "mad_scale": diag_cfg.mad_scale,
        "recheck_count": diag_cfg.recheck_count,
        "recheck_pad_s": diag_cfg.recheck_pad_s,
        "pixel_reference_rule": {
            "reference_sample": "同窗 非边界 && 非静帧 && integer_motion2>=normal_motion2",
            "below_reference": "value < P5 或 value < median - robust_sigma*mad_scale*MAD",
            "marked_drop": "同时满足 value < P5 且 value < median - robust_sigma*mad_scale*MAD",
        },
    }


# ---------------------------------------------------------------- CSV 生成
def frame_diagnostics_rows(
    logs: Sequence[qr.WindowLog],
    diagnostics_by_window: dict[int, dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    raw_keys: set[str] = set()
    canonical_keys: set[str] = set()
    for log in logs:
        for fr in log.frames:
            raw_keys.update(fr.raw_metrics.keys())
            canonical_keys.update(fr.canonical.keys())
    canon_order = [k for k in qr.CANONICAL_ORDER if k in canonical_keys]
    canon_order += sorted(k for k in canonical_keys if k not in canon_order)
    raw_order = sorted(raw_keys)

    fixed = [
        "window_index", "label_scope", "status", "refine", "global_eligible",
        "frame_num", "abs_time_s", "boundary", "boundary_flags",
        "static_or_black", "normal_motion", "repeat_label", "scene_change",
        "is_low_score", "primary_label", "secondary_flags", "reasons",
        "pixel_below_reference", "pixel_marked_drop", "comparator_pixel_drop",
        "comparator_count", "comparator_frames", "comparators_json",
        "normal_motion_min", "normal_motion_median", "observed_min",
        "motion_penalty_delta", "insufficient_neighbor_evidence",
    ]
    headers = fixed + [f"raw.{k}" for k in raw_order] + \
        [f"canonical.{k}" for k in canon_order]
    rows: list[dict[str, Any]] = []
    for log in sorted(logs, key=lambda x: x.index):
        diag = diagnostics_by_window.get(log.index, {})
        entries = {e.get("frame_num"): e
                   for e in diag.get("frames", [])}
        fps = max(1e-9, float(log.video_fps))
        for fr in log.frames:
            entry = entries.get(fr.frame_num) or {}
            attr = entry.get("attribution") or {}
            neighbors = attr.get("neighbors") or {}
            row: dict[str, Any] = {
                "window_index": log.index,
                "label_scope": _scope_for_log(log),
                "status": log.status,
                "refine": bool(log.refine),
                "global_eligible": bool(log.global_eligible),
                "frame_num": fr.frame_num,
                "abs_time_s": log.start_s + fr.frame_num / fps,
                "boundary": fr.boundary,
                "boundary_flags": "+".join(fr.boundary_flags),
                "static_or_black": bool(fr.static_or_black),
                "normal_motion": bool(fr.normal_motion),
                "repeat_label": entry.get("repeat_label", ""),
                "scene_change": entry.get("scene_change", False),
                "is_low_score": entry.get("is_low_score", False),
                "primary_label": attr.get("primary_label", ""),
                "secondary_flags": ";".join(attr.get("secondary_flags") or []),
                "reasons": "; ".join(attr.get("reasons") or []),
                "pixel_below_reference": ";".join(
                    (attr.get("pixel_flags") or {}).get("below_reference") or []),
                "pixel_marked_drop": ";".join(
                    (attr.get("pixel_flags") or {}).get("marked_drop") or []),
                "comparator_pixel_drop": ";".join(
                    attr.get("comparator_pixel_drop") or []),
                "comparator_count": neighbors.get("comparator_count", ""),
                "comparator_frames": ";".join(
                    str(x) for x in neighbors.get("comparator_frames") or []),
                "comparators_json": (
                    json.dumps(neighbors.get("comparators", []),
                               ensure_ascii=False, separators=(",", ":"))
                    if attr else ""),
                "normal_motion_min": neighbors.get("normal_motion_min", ""),
                "normal_motion_median": neighbors.get(
                    "normal_motion_median", ""),
                "observed_min": neighbors.get("observed_min", ""),
                "motion_penalty_delta": neighbors.get(
                    "motion_penalty_delta", ""),
                "insufficient_neighbor_evidence": neighbors.get(
                    "insufficient_neighbor_evidence", ""),
            }
            for key in raw_order:
                value = fr.raw_metrics.get(key)
                row[f"raw.{key}"] = "" if value is None else value
            for key in canon_order:
                value = fr.canonical.get(key)
                row[f"canonical.{key}"] = "" if value is None else value
            rows.append(row)
    return headers, rows


def events_csv(events_result: dict[str, Any],
               thresholds: Sequence[float],
               present_fields: Sequence[str] | set[str] | None = None
               ) -> tuple[list[str], list[dict[str, Any]]]:
    rows = qr.events_csv_rows(events_result)
    if rows:
        headers = list(rows[0].keys())
        for row in rows[1:]:
            for key in row:
                if key not in headers:
                    headers.append(key)
        return headers, rows
    headers = list(EVENT_CSV_EMPTY_COLUMNS)
    for t in thresholds:
        col = qr._qbve_column_name(float(t))
        if col not in headers:
            headers.append(col)
    present = None if present_fields is None else set(present_fields)
    for metric in qr.EVENT_METRIC_KEYS:
        if present is not None and metric not in present:
            continue
        for suffix in ("mean", "min"):
            col = f"{metric}_{suffix}"
            if col not in headers:
                headers.append(col)
    for stat_name, field in (("motion2", "integer_motion2"),
                             ("motion_sad", "motion_sad_score")):
        if present is not None and field not in present:
            continue
        for suffix in ("mean", "min", "max"):
            col = f"{stat_name}_{suffix}"
            if col not in headers:
                headers.append(col)
    return headers, rows


# ---------------------------------------------------------------- 图表渲染
def render_batch_charts(analysis: dict[str, Any], charts_dir: Path,
                        diag_cfg: qr.DiagConfig) -> dict[str, Any]:
    """延迟导入 quality_charts 并生成单批次图表；返回 manifest 数据。"""
    from . import quality_charts as qc

    charts_dir = Path(charts_dir)
    entries: list[dict[str, Any]] = []
    notes: list[str] = []

    def record(name: str, filename: str, result: dict[str, Any]) -> None:
        entry = {
            "name": name,
            "file": f"charts/{filename}",
            **result,
        }
        entries.append(entry)
        if result.get("reason"):
            notes.append(f"{name}: skipped - {result['reason']}")
        for note in result.get("notes") or []:
            notes.append(f"{name}: {note}")

    logs: list[qr.WindowLog] = analysis["loaded"]["logs"]
    diagnostics = analysis["diagnostics_by_window"]
    thresholds = diag_cfg.qbve_thresholds
    logs_with_vmaf = [log for log in logs
                      if any(fr.canonical.get("vmaf") is not None
                             for fr in log.frames)]

    # 1) 总览趋势
    if logs_with_vmaf:
        res = qc.plot_trend_overview(
            logs, diagnostics, charts_dir / "trend_overview.png",
            thresholds=thresholds)
        record("trend_overview", "trend_overview.png", res)
    else:
        record("trend_overview", "trend_overview.png",
               {"status": "skipped", "reason": "no VMAF points in any window"})

    # 2) Top 事件所在窗 + 指定回归窗 15/20/21
    window_indices: set[int] = set()
    for ev in analysis["events"].get("global_top_events", []):
        idx = ev.get("window_index")
        if idx is not None:
            window_indices.add(int(idx))
    for block in analysis["events"].get("refine_local", []):
        for ev in block.get("top_events", []):
            idx = ev.get("window_index")
            if idx is not None:
                window_indices.add(int(idx))
    all_indexes = {log.index: log for log in logs}
    for idx in REGRESSION_TREND_WINDOWS:
        if idx in all_indexes:
            window_indices.add(idx)
        else:
            record(f"trend_win_{idx}", f"trend_win_{idx}.png",
                   {"status": "skipped",
                    "reason": f"窗口 win_{idx} 不存在于本批次"})
    for idx in sorted(window_indices):
        log = all_indexes.get(idx)
        if log is None:
            record(f"trend_win_{idx}", f"trend_win_{idx}.png",
                   {"status": "skipped", "reason": f"窗口 win_{idx} 不存在于本批次"})
            continue
        if not any(fr.canonical.get("vmaf") is not None for fr in log.frames):
            record(f"trend_win_{idx}", f"trend_win_{idx}.png",
                   {"status": "skipped", "reason": "该窗口没有 VMAF 评分点"})
            continue
        res = qc.plot_trend_window(
            log, diagnostics.get(idx), charts_dir / f"trend_win_{idx}.png",
            thresholds=thresholds)
        record(f"trend_win_{idx}", f"trend_win_{idx}.png", res)

    # 3) ECDF（只使用 uniform complete 全局帧，不混 refine/partial）
    global_logs = qr.select_global_windows(logs)
    global_all = [fr for log in global_logs for fr in log.frames]
    global_valid = [fr for fr in global_all if not fr.static_or_black]
    global_valid_normal = [
        fr for fr in global_valid
        if fr.normal_motion and not fr.is_boundary
    ]
    all_vals = [float(fr.canonical["vmaf"]) for fr in global_all
                if fr.canonical.get("vmaf") is not None]
    valid_vals = [float(fr.canonical["vmaf"]) for fr in global_valid
                  if fr.canonical.get("vmaf") is not None]
    normal_vals = [float(fr.canonical["vmaf"])
                   for fr in global_valid_normal
                   if fr.canonical.get("vmaf") is not None]
    if valid_vals:
        series = []
        if all_vals:
            series.append({
                "label": "全量（含静帧/边界，参考）",
                "label_en": "all frames (ref)",
                "values": all_vals, "alpha": 0.45, "lw": 1.1,
                "color": "#9e9e9e",
            })
        series.extend([
            {
                "label": "uniform complete 原始有效（剔静帧）",
                "label_en": "uniform complete valid (no static)",
                "values": valid_vals, "color": "#1f77b4", "lw": 1.7,
            },
            {
                "label": "再剔低 motion2/边界（保留正常运动）",
                "label_en": "valid + normal motion, no boundary",
                "values": normal_vals, "color": "#ff7f0e", "lw": 1.7,
            },
        ])
        res = qc.plot_ecdf(
            series, charts_dir / "ecdf.png",
            title=f"{analysis['label']} uniform complete VMAF ECDF",
            title_en=f"{analysis['label']} uniform complete VMAF ECDF")
        record("ecdf", "ecdf.png", res)
    else:
        record("ecdf", "ecdf.png",
               {"status": "skipped",
                "reason": "没有 uniform complete 全局有效 VMAF 数据"})

    # 4) 运动分桶
    buckets = analysis["motion_buckets"].get("global") or {}
    if buckets.get("n_total", 0) > 0:
        res = qc.plot_motion_buckets(
            buckets, charts_dir / "motion_buckets.png",
            title=f"{analysis['label']} 运动分桶（uniform complete）",
            title_en=f"{analysis['label']} motion buckets (uniform complete)",
            subtitle="全局仅 uniform complete；refine 分窗局部见报告",
            subtitle_en="global = uniform complete only; refine local tables in report")
        record("motion_buckets", "motion_buckets.png", res)
    else:
        record("motion_buckets", "motion_buckets.png",
               {"status": "skipped",
                "reason": "缺少 integer_motion2 字段或没有 uniform complete 运动分桶数据"})

    font_warnings = []
    for entry in entries:
        fw = entry.get("font_warning")
        if fw and fw not in font_warnings:
            font_warnings.append(fw)
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries,
        "font_warnings": font_warnings,
        "notes": notes,
    }
    try:
        atomic_write_json(charts_dir / "chart_manifest.json", manifest)
    except OSError:
        raise
    return manifest


# ---------------------------------------------------------------- Markdown 工具
def _fmt(value: Any, nd: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "—"
        return f"{value:.{nd}f}"
    return str(value)


def _fmt6(value: Any) -> str:
    return _fmt(value, 6)


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "（无）\n"
    lines = ["| " + " | ".join(str(h).replace("|", "\\|") for h in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        cells = []
        for cell in row:
            text = str(cell).replace("|", "\\|").replace("\n", " ")
            cells.append(text)
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def _window_scope_text(scope: str) -> str:
    return {
        "global_uniform": "global_uniform（进全局）",
        "refine_local": "refine_local（局部）",
        "partial_local": "partial_local（救援诊断）",
        "excluded_anomalous": "excluded（重复帧异常）",
        "invalid": "invalid（无有效数据）",
    }.get(scope, scope)


def _metric_cell(metric_stats: dict[str, Any] | None,
                 metric: str | None = None) -> str:
    if not metric_stats or metric_stats.get("n", 0) == 0:
        return "—"
    text = (
        f"N={metric_stats.get('n')} "
        f"mean={_fmt(metric_stats.get('mean'), 4)} "
        f"min={_fmt(metric_stats.get('min'), 4)} "
        f"P1={_fmt(metric_stats.get('p1'), 4)} "
        f"P5={_fmt(metric_stats.get('p5'), 4)}")
    if metric == "vmaf":
        nonpos = metric_stats.get("harmonic_nonpositive")
        text += (
            f" harmonic_mean={_fmt(metric_stats.get('harmonic_mean'), 4)}"
            f" harmonic_nonpositive={nonpos if nonpos is not None else '—'}")
    return text


def _quadrant_table(stats: dict[str, Any], thresholds: Sequence[float]
                    ) -> str:
    metrics = list((stats.get("metrics") or {}).keys())
    if not metrics:
        for q in (stats.get("quadrants") or {}).values():
            keys = list((q.get("metrics") or {}).keys())
            if keys:
                metrics = keys
                break
    qrows = []
    for key, q in (stats.get("quadrants") or {}).items():
        row = [q.get("label", key), q.get("n_frames", 0)]
        for metric in metrics:
            row.append(_metric_cell((q.get("metrics") or {}).get(metric), metric))
        qbve = (stats.get("qbve_by_quadrant") or {}).get(key) or {}
        for t in thresholds:
            row.append(_fmt(qbve.get(float(t)), 4))
        qrows.append(row)
    headers = ["象限", "N"] + [
        f"{m}（N / mean / min / P1 / P5"
        + (" / harmonic_mean / harmonic_nonpositive" if m == "vmaf" else "")
        + "）"
        for m in metrics
    ] + [f"QBVE({float(t):g})" for t in thresholds]
    return _md_table(headers, qrows)


def _bucket_table(bucket_stats: dict[str, Any]) -> str:
    headers = ["桶", "N", "占比"]
    present = list(bucket_stats.get("metrics_present") or [])
    for metric in present:
        headers.append(
            f"{metric} mean / min / P5 / 调和均值" if metric == "vmaf"
            else f"{metric} mean / min / P5")
    rows = []
    for bucket in bucket_stats.get("fine") or []:
        row: list[Any] = [
            bucket.get("label"),
            bucket.get("n"),
            f"{_fmt((bucket.get('share') or 0) * 100.0, 2)}%",
        ]
        for metric in present:
            ms = (bucket.get("metrics") or {}).get(metric) or {}
            if metric == "vmaf":
                row.append(
                    f"{_fmt(ms.get('mean'), 4)} / {_fmt(ms.get('min'), 4)} / "
                    f"{_fmt(ms.get('p5'), 4)} / {_fmt(ms.get('harmonic_mean'), 4)}")
            else:
                row.append(
                    f"{_fmt(ms.get('mean'), 4)} / {_fmt(ms.get('min'), 4)} / "
                    f"{_fmt(ms.get('p5'), 4)}")
        rows.append(row)
    coarse_rows = []
    for bucket in bucket_stats.get("coarse") or []:
        coarse_rows.append([
            bucket.get("label"), bucket.get("n"),
            f"{_fmt((bucket.get('share') or 0) * 100.0, 2)}%"])
    text = "粗桶：\n\n" + _md_table(["粗桶", "N", "占比"], coarse_rows)
    text += "\n细桶：\n\n" + _md_table(headers, rows)
    return text


def _event_table(events: Sequence[dict[str, Any]],
                 thresholds: Sequence[float]) -> str:
    headers = [
        "排名", "event_id", "win", "start_s", "end_s", "duration_s", "N",
        "min VMAF", "worst #", "primary_label", "secondary_flags",
        "局部正常运动底线", "叠加后最低分 observed_min",
        "motion_penalty_delta",
    ]
    headers += [f"QBVE({float(t):g})" for t in thresholds]
    rows = []
    for rank, ev in enumerate(events, start=1):
        qrow = ev.get("qbve") or {}
        row = [
            rank, ev.get("event_id"), ev.get("window_index"),
            _fmt(ev.get("start_s"), 3), _fmt(ev.get("end_s"), 3),
            _fmt(ev.get("duration_s"), 6), ev.get("sample_count"),
            _fmt6(ev.get("min_vmaf")), ev.get("worst_frame_num"),
            ev.get("primary_label"),
            ",".join(ev.get("secondary_flags") or []) or "—",
            _fmt6(ev.get("normal_motion_min")),
            _fmt6(ev.get("observed_min")),
            _fmt6(ev.get("motion_penalty_delta")),
        ]
        for t in thresholds:
            row.append(_fmt(qrow.get(float(t)), 4))
        rows.append(row)
    return _md_table(headers, rows)


def _event_evidence_lines(
    events: Sequence[dict[str, Any]],
    diagnostics_by_window: dict[int, dict[str, Any]],
) -> list[str]:
    lines: list[str] = []
    for ev in events:
        widx = ev.get("window_index")
        diag = diagnostics_by_window.get(widx, {})
        entries = {e.get("frame_num"): e
                   for e in diag.get("frames", [])}
        worst = ev.get("worst_frame_num")
        entry = entries.get(worst) or {}
        attr = entry.get("attribution") or {}
        canonical = entry.get("canonical") or {}
        neighbors = attr.get("neighbors") or {}
        metric_pairs = []
        for metric in ("vmaf", "psnr_y", "integer_adm2",
                       "integer_vif_scale0", "integer_motion2",
                       "motion_sad_score", "ssim_all"):
            if canonical.get(metric) is not None:
                metric_pairs.append(f"{metric}={_fmt6(canonical[metric])}")
        comps = neighbors.get("comparators") or []
        comp_text = []
        for comp in comps:
            bits = [f"#{comp.get('frame_num')}"]
            for key in ("vmaf", "psnr_y", "integer_adm2",
                        "integer_vif_scale0"):
                if comp.get(key) is not None:
                    bits.append(f"{key}={_fmt6(comp[key])}")
            comp_text.append("(" + " ".join(bits) + ")")
        insufficient = bool(neighbors.get("insufficient_neighbor_evidence"))
        if insufficient:
            evidence_note = "无法仅凭目前日志区分（无有效邻帧对照）"
        else:
            evidence_note = (
                f"对照 N={neighbors.get('comparator_count', len(comps))}，"
                f"normal_motion_min={_fmt6(neighbors.get('normal_motion_min'))}，"
                f"observed_min={_fmt6(neighbors.get('observed_min'))}；"
                "以上为日志对照证据，复核命令仅生成、未执行")
        lines.append(
            f"- `{ev.get('event_id')}` / win_{widx} #{worst}："
            + ", ".join(metric_pairs)
            + f"；primary=`{ev.get('primary_label')}`；"
            + f"secondary={','.join(ev.get('secondary_flags') or []) or '无'}；"
            + f"start={_fmt(ev.get('start_s'), 3)}s end={_fmt(ev.get('end_s'), 3)}s "
            + f"duration={_fmt(ev.get('duration_s'), 6)}s；"
            + ("对照帧: " + " ".join(comp_text) if comp_text else "对照帧: 无")
            + f"；{evidence_note}。")
    return lines


def _bucket_time_window(log: qr.WindowLog) -> tuple[float, float]:
    return log.start_s, log.start_s + log.dur_s


def build_report_markdown(analysis: dict[str, Any],
                          integrity: dict[str, Any],
                          chart_manifest: dict[str, Any],
                          output_dir: Path) -> str:
    label = analysis["label"]
    cfg = analysis["config"]
    thresholds = cfg["qbve_thresholds"]
    windows = analysis["windows"]
    warnings = analysis["warnings"]
    events = analysis["events"]
    lines: list[str] = []
    lines.append(f"# 画质日志诊断报告（v2）— {label}\n")
    lines.append(
        f"> schema_version={analysis['schema_version']}；batch={analysis['batch_path']}；"
        f"输出目录={output_dir}\n")

    # 1 输入、配置与告警
    lines.append("\n## 1. 输入、配置与告警\n")
    lines.append(
        f"- 批次：`{label}`，路径：`{analysis['batch_path']}`，发现窗口数：{len(windows)}；"
        f"window files：{', '.join('win_' + str(w['index']) for w in windows) or '无'}。\n")
    lines.append(
        f"- 配置：video_fps_cli={cfg.get('video_fps_cli') or '未指定(用_report/默认)'}；"
        f"subsample_cli={cfg.get('subsample_cli')}；"
        f"refine_indices_cli={cfg.get('refine_indices_cli')}；"
        f"static_psnr={cfg.get('static_psnr')}；"
        f"normal_motion2={cfg.get('normal_motion2')}；"
        f"repeat_motion2={cfg.get('repeat_motion2')}；"
        f"repeat_sad_near_zero={cfg.get('repeat_sad_near_zero')}；"
        f"repeat_sad_high={cfg.get('repeat_sad_high')}；"
        f"event_threshold={cfg.get('event_threshold')}；"
        f"qbve_thresholds={thresholds}；"
        f"top_n={cfg.get('event_top_n')}；"
        f"recheck_count={cfg.get('recheck_count')}；"
        f"recheck_pad_s={cfg.get('recheck_pad_s')}。\n")
    lines.append(
        f"- 当前事件排序规则：`{cfg.get('event_sort')}` — "
        f"{cfg.get('event_sort_rule')}。\n")
    lines.append(
        "- 像素参考/下跌规则（同窗非边界、非静帧、正常运动样本）："
        + cfg["pixel_reference_rule"]["below_reference"]
        + "；marked_drop = "
        + cfg["pixel_reference_rule"]["marked_drop"] + "。\n")
    if warnings:
        lines.append("\n告警：\n\n")
        for w in warnings:
            lines.append(f"- {w}\n")
    else:
        lines.append("\n告警：无。\n")

    # 2 窗口资格表
    lines.append("\n## 2. 窗口资格表\n\n")
    rows = []
    for w in windows:
        rows.append([
            w["index"], w["status"], _window_scope_text(w["scope"]),
            f"{'是' if w['refine'] else '否'}（{w['refine_source']}）",
            "是" if w["global_eligible"] else "否",
            _fmt(w["start_s"], 3), _fmt(w["dur_s"], 3),
            f"{w['frame_first']}..{w['frame_last']}（N={w['frame_count']}）",
            w["subsample"], _fmt(w["libvmaf_fps"], 2),
            _fmt(w["video_fps"], 2), w["valid_n"],
            f"{w['static_count']}（{_fmt(w['static_percent'], 3)}%）",
            len(w["warnings"]),
        ])
    lines.append(_md_table(
        ["win", "status", "范围/资格", "refine（来源）", "进全局",
         "start_s", "dur_s", "frame 范围", "subsample", "libvmaf_fps(原JSON)",
         "video_fps", "有效 N", "静帧数(占比)", "告警数"], rows))
    if analysis["partial_local"]:
        lines.append("\n局部救援输入（partial，仅诊断，不进主排名）：\n\n")
        prows = []
        for p in analysis["partial_local"]:
            prows.append([
                p["window_index"], p["status"], p["frame_first"],
                p["frame_last"], p["frame_count"], p["rescued"],
                ",".join(p["available_fields"]),
            ])
        lines.append(_md_table(
            ["win", "status", "首 frame", "末 frame", "救援 N", "rescued",
             "可用字段"], prows))
    if analysis["invalid_windows"]:
        lines.append("\ninvalid 窗口（无有效数据，不进入统计）：\n\n")
        lines.append(_md_table(
            ["win", "status", "N", "告警"],
            [[i["window_index"], i["status"], i["frame_count"],
              "; ".join(i["warnings"])] for i in analysis["invalid_windows"]]))

    # 3 全局四象限
    lines.append("\n## 3. 均匀全局四象限矩阵（uniform complete）\n\n")
    lines.append(
        f"- 进入全局窗口：{analysis['global']['eligible_window_indices']}；"
        f"N={sum(q.get('n_frames', 0) for q in analysis['global']['quadrants'].values() if q.get('key') == 'all_all')}"
        f"（全量四象限 N 见下表；边界帧保留在四象限口径，另报边界数）。\n")
    lines.append(_quadrant_table(analysis["global"], thresholds))

    # 4 refine 局部四象限
    lines.append("\n## 4. 每个 refine 的局部四象限（refine/local）\n\n")
    refine_blocks = analysis["refine_blocks"]
    if not refine_blocks:
        lines.append("本批次没有 complete 的 refine 窗口。\n")
    else:
        lines.append(
            "以下为 refine/local 局部口径，不与 uniform complete 合并成全局。\n\n")
        for block in refine_blocks:
            basic = block.get("basic") or {}
            stats = {
                "quadrants": basic.get("quadrants", {}),
                "qbve_by_quadrant": {},
                "metrics": {},
            }
            # window_basic_stats 不含 qbve_by_quadrant，按象限重算供表格
            log = next((x for x in analysis["loaded"]["logs"]
                        if x.index == block.get("window_index")), None)
            if log is not None:
                quadrants = basic.get("quadrants", {})
                q_frames = qr.quadrant_frames(log.frames)
                for qkey, q in quadrants.items():
                    qvals = [float(fr.canonical["vmaf"])
                             for fr in q_frames.get(qkey, [])
                             if fr.canonical.get("vmaf") is not None]
                    stats["qbve_by_quadrant"][qkey] = qr.qbve_table(
                        qvals, thresholds)
            lines.append(
                f"### win_{block.get('window_index')}（refine/local，"
                f"events={block.get('event_count', 0)}）\n\n")
            lines.append(_quadrant_table(stats, thresholds))

    # 5 运动分桶、重复方向、间距
    lines.append("\n## 5. 运动分桶、重复帧方向、间距分布\n\n")
    lines.append("### 5.1 全局运动分桶（仅 uniform complete）\n\n")
    if analysis["motion_buckets"]["global"]["n_total"] > 0:
        lines.append(_bucket_table(analysis["motion_buckets"]["global"]))
    else:
        lines.append("（缺少 integer_motion2 字段或没有 uniform complete 数据，跳过全局运动分桶表）\n")
    if analysis["motion_buckets"]["refine_local"]:
        lines.append("\n### 5.2 refine 分窗局部运动分桶（不参与全局桶）\n\n")
        for item in analysis["motion_buckets"]["refine_local"]:
            lines.append(f"#### win_{item['window_index']}（refine/local）\n\n")
            if item["stats"]["n_total"] > 0:
                lines.append(_bucket_table(item["stats"]))
            else:
                lines.append("（该 refine 窗口缺少 integer_motion2 字段）\n")

    lines.append("\n### 5.3 重复帧方向、SAD spike 与间距周期\n\n")
    d_rows = []
    for d in analysis["diagnostics_summary"]:
        counts = d.get("repeat_counts") or {}
        sad = d.get("sad_spikes") or {}
        per = d.get("periodicity") or {}
        top_dist = ", ".join(
            f"{x['interval']}:{x['count']}"
            for x in (per.get("distribution") or [])[:5]) or "—"
        candidate = "是（候选规律）" if per.get("periodic_candidate") else "否（只列分布）"
        d_rows.append([
            d["window_index"], d["status"], d["scope"],
            counts.get("forward_repeat_suspect", 0),
            counts.get("backward_repeat_suspect", 0),
            counts.get("low_motion_unclassified", 0),
            ",".join(str(x) for x in sad.get("spike_frame_nums", [])) or "—",
            f"{sad.get('threshold') if sad.get('threshold') is not None else '—'}",
            per.get("hit_count", 0),
            per.get("mode_interval") if per.get("mode_interval") is not None else "—",
            f"{per.get('mode_count', 0)}/{per.get('interval_total', 0)}"
            f"（{_fmt((per.get('mode_ratio') or 0) * 100, 2) if per.get('mode_ratio') is not None else '—'}%）",
            top_dist, candidate,
        ])
    lines.append(_md_table(
        ["win", "status", "范围", "前向疑似", "后向疑似", "未分类低 motion",
         "SAD spike frames", "spike 阈值", "低 motion 命中 N",
         "主众数间隔(源帧)", "众数次数/总间隔(占比)", "Top 分布(间隔:次数)",
         "periodic_candidate"], d_rows))
    lines.append(
        "\n> 间隔周期仅描述日志中源帧间隔的候选规律，不据此推断游戏实际帧率或采集端原因。\n")

    # 6 Top-N 事件
    lines.append("\n## 6. Top-N 连续低分事件（明示排序）\n\n")
    lines.append(
        f"当前排序规则：`{events.get('global_sort_by') or events.get('sort_by')}` — "
        f"{events.get('sort_rule')}；事件阈值 VMAF < {cfg.get('event_threshold')}；"
        f"全局事件总数 {events.get('global_event_count', 0)}，"
        f"全部全局+refine/local 事件数 {analysis['events_all_count']}（完整明细见 low_events.csv）。\n")
    lines.append("\n### 6.1 uniform complete 全局 Top-N\n\n")
    global_top = events.get("global_top_events", [])
    if global_top:
        lines.append(_event_table(global_top, thresholds))
        lines.append("证据：\n\n")
        for line in _event_evidence_lines(
                global_top, analysis["diagnostics_by_window"]):
            lines.append(line + "\n")
    else:
        lines.append("没有 uniform complete 全局低分事件（或全局数据不足）。\n")
    if events.get("global_forward_double_groups"):
        lines.append("\n全局 forward/double 邻近群组：\n\n")
        for gi, group in enumerate(events["global_forward_double_groups"], 1):
            lines.append(
                f"- 群组 {gi}：worst frames="
                f"{', '.join('#' + str(x) for x in group['worst_frames'])}；"
                f"叠加后 observed_min={_fmt6(group['observed_min'])}；"
                f"并集正常运动底线={_fmt6(group['union_normal_motion_min'])}；"
                f"并集对照帧="
                f"{', '.join('#' + str(x) for x in group['union_comparator_frames'])}。\n")

    if refine_blocks:
        lines.append("\n### 6.2 refine/local 局部 Top-N（不参与全局主榜）\n\n")
        for block in refine_blocks:
            lines.append(
                f"#### win_{block.get('window_index')}（refine/local，"
                f"排序 `{block.get('sort_by')}`）\n\n")
            top = block.get("top_events", [])
            if top:
                lines.append(_event_table(top, thresholds))
                lines.append("证据：\n\n")
                for line in _event_evidence_lines(
                        top, analysis["diagnostics_by_window"]):
                    lines.append(line + "\n")
            else:
                lines.append("该 refine 窗口没有满足阈值的事件。\n")
            for group in block.get("forward_double_groups", []):
                lines.append("\n**邻近低运动低分并集对照（保留每笔事件局部底线）**\n\n")
                lines.append(
                    f"- 群组事件：{', '.join(group['event_ids'])}；"
                    f"worst frames：{', '.join('#' + str(x) for x in group['worst_frames'])}；"
                    f"三点邻帧对照并集正常运动底线（union_normal_motion_min）="
                    f"**{_fmt6(group['union_normal_motion_min'])}**；"
                    f"并集对照帧="
                    f"{', '.join('#' + str(x) for x in group['union_comparator_frames'])}。\n")
                prow = []
                for p in group["points"]:
                    prow.append([
                        f"#{p['worst_frame_num']}", p["event_id"],
                        _fmt6(p.get("observed_min")),
                        _fmt6(p.get("local_normal_motion_min")),
                        p.get("primary_label"),
                        ",".join(p.get("secondary_flags") or []),
                    ])
                lines.append(_md_table(
                    ["frame", "event", "叠加后最低分 observed_min",
                     "该事件局部 normal_motion_min", "primary", "secondary"],
                    prow))
                lines.append(
                    "> 并集底线仅用于该邻近群组的汇总对照；每笔事件仍保留自身的 "
                    "`normal_motion_min`，两者不混为一个字段。\n")
                lines.append(
                    "> 上述为日志观测与邻帧对照，尚需按第 9 节 subsample=1 / "
                    "mpdecimate 命令复核；现有日志不足以单独归因。\n")

    # 7 最差帧与边界
    lines.append("\n## 7. 最差帧与边界排除说明\n\n")
    lines.append(
        f"全局最差帧仅在 uniform complete 且排除首尾边界帧后排序；"
        f"已排除边界帧数={analysis['boundary_excluded_count']}。\n\n")
    wrows = []
    for rec in analysis["worst_frames"]:
        wrows.append([
            rec["window_index"], rec["frame_num"], _fmt(rec["time_s"], 3),
            _fmt6(rec["vmaf"]), _fmt(rec["psnr_y"], 4),
            _fmt(rec["integer_adm2"], 4), _fmt(rec["integer_vif_scale0"], 4),
            _fmt(rec["integer_motion2"], 4), _fmt(rec["motion_sad_score"], 4),
            rec.get("primary_label") or "—",
            ",".join(rec.get("secondary_flags") or []) or "—",
        ])
    lines.append(_md_table(
        ["win", "frame", "time_s", "VMAF", "PSNR-Y", "ADM2", "VIF0",
         "motion2", "SAD", "primary", "secondary"], wrows))
    if analysis["boundary_frames"]:
        lines.append("\n边界帧（不参与重复方向/周期/全局最差排行）：\n\n")
        brows = [[b["window_index"], b["scope"], b["frame_num"],
                  b["boundary"], _fmt(b["time_s"], 3), _fmt6(b["vmaf"])]
                 for b in analysis["boundary_frames"]]
        lines.append(_md_table(
            ["win", "范围", "frame", "boundary", "time_s", "VMAF"], brows))

    # 8 throughput + 静帧占比
    lines.append("\n## 8. Throughput 与静帧占比对照\n\n")
    trows = []
    for w in windows:
        trows.append([
            w["index"], w["scope"], _fmt(w["libvmaf_fps"], 2),
            _fmt(w["elapsed_s"], 2),
            f"{w['static_count']}/{w['frame_count']}（{_fmt(w['static_percent'], 3)}%）",
            w["valid_n"], w["frame_count"],
        ])
    lines.append(_md_table(
        ["win", "范围", "libvmaf_fps(原日志处理速率)", "elapsed_s",
         "静帧数/占比", "有效 N", "全部 N"], trows))
    lines.append(
        "\n> libvmaf_fps 是原日志顶层的整次处理吞吐记录，不因剔除静帧而重算或改写；"
        "静帧剔除只改动画质统计。速度比较已附各窗静帧比例，现有日志不足以单独归因吞吐差异。\n")

    # 9 复核命令
    lines.append("\n## 9. 复核命令（仅生成与校验，未执行 ffmpeg）\n\n")
    lines.extend(_review_command_lines(analysis["recheck"],
                                       markdown=True))
    if analysis.get("recheck_candidates"):
        candidates_all = analysis["recheck_candidates"]
        lines.append(
            f"\n候选事件依据（完整事件池共 {len(candidates_all)} 个，按当前排序；"
            "不受 `--top-n` 榜单截断限制，按此顺序跳过 `boundary_only`/`static_only` "
            "后取 `recheck_count` 段，以下列前 5 个）：\n\n")
        for ev in candidates_all[:5]:
            lines.append(
                f"- {ev.get('event_id')} win_{ev.get('window_index')} "
                f"primary={ev.get('primary_label')} "
                f"boundary_only={ev.get('boundary_only')} "
                f"static_only={ev.get('static_only')} "
                f"min_vmaf={_fmt6(ev.get('min_vmaf'))} "
                f"start={_fmt(ev.get('start_s'), 3)} end={_fmt(ev.get('end_s'), 3)}\n")

    # 10 输出与完整性
    lines.append("\n## 10. 输出档与原始输入 Hash 核对\n\n")
    lines.append(
        f"- 输出目录：`{output_dir}`\n"
        f"- 主要输出：quality_report.md、quality_metrics.json、"
        "frame_diagnostics.csv、low_events.csv、review_commands.txt、"
        "input_integrity.json、charts/。\n")
    lines.append("\n图表 manifest：\n\n")
    crow = []
    for entry in chart_manifest.get("entries", []):
        crow.append([entry.get("name"), entry.get("file"), entry.get("status"),
                     entry.get("reason") or "—",
                     "; ".join(entry.get("notes") or []) or "—"])
    lines.append(_md_table(
        ["chart", "file", "status", "skipped reason", "notes"], crow))
    lines.append(
        f"\n原始输入完整性：ok={integrity.get('ok')}；"
        f"before={integrity.get('before_count')} 个文件，"
        f"after={integrity.get('after_count')} 个文件，"
        f"unchanged={integrity.get('unchanged_count')} 个；"
        f"changed={[c['name'] for c in integrity.get('changed', [])]}，"
        f"added={integrity.get('added', [])}，removed={integrity.get('removed', [])}。"
        "核对字段：size / mtime_ns / SHA-256；旧 report.json 与 report.txt 也在核对集合内。\n")
    if not integrity.get("ok"):
        lines.append(
            "\n**警告：原始输入完整性核对失败，输出不能视为有效回归产物，退出码非零。**\n")
    return "".join(lines)


def _review_command_lines(recheck: dict[str, Any],
                          *, markdown: bool = False) -> list[str]:
    lines: list[str] = []
    placeholder = recheck.get("placeholder_warning")
    if markdown:
        lines.append(
            f"- 建议工作目录（独立 recheck 输出目录）：`{recheck.get('recommended_cwd')}`\n")
        lines.append(
            "- 复核命令仅生成与校验字符串；不自动执行 ffmpeg，不覆写原始 win_N.json；"
            "新 log 使用相对文件名。\n")
        if placeholder:
            lines.append(
                f"- **占位路径提示**：{placeholder}。\n")
    else:
        lines.append(
            f"# 建议工作目录（独立 recheck 输出目录）：{recheck.get('recommended_cwd')}")
        lines.append(
            "# 复核命令仅生成与校验字符串；不自动执行 ffmpeg，不覆写原始 win_N.json。")
        if placeholder:
            lines.append(f"# 占位路径提示：{placeholder}")
        lines.append("")
    commands = recheck.get("commands") or []
    if not commands:
        if markdown:
            lines.append("\n- 没有选出可生成复核命令的事件（可能无可用低分事件或事件全为边界/静帧）。\n")
        else:
            lines.append("# 没有选出可生成复核命令的事件")
        for skipped in recheck.get("skipped_events") or []:
            lines.append(
                f"- 跳过 {skipped.get('event_id')}: {skipped.get('reason')}\n"
                if markdown else
                f"# skipped {skipped.get('event_id')}: {skipped.get('reason')}")
        return lines
    if markdown:
        lines.append(f"- 生成 {len(commands)} 组复核命令；pad_s={recheck.get('pad_s')}；"
                     f"recheck_count={recheck.get('recheck_count')}；"
                     f"model={recheck.get('model')}。\n")
    for cmd in commands:
        scope_label = (
            "refine/local" if cmd.get("scope") == "refine_local"
            else ("global/uniform" if cmd.get("scope") == "global_uniform"
                  else str(cmd.get("scope"))))
        if markdown:
            lines.append(
                f"\n### 9.{cmd['index']} 事件 {cmd['event_id']} "
                f"（win_{cmd.get('window_index')}，范围 {scope_label}，区间 "
                f"{_fmt(cmd.get('start_s'), 3)}–{_fmt(cmd.get('end_s'), 3)}s）\n\n")
            lines.append(
                f"- 事件依据：event_id={cmd['event_id']}，"
                f"scope={cmd.get('scope')}，"
                f"min_vmaf={_fmt6(cmd.get('event_min_vmaf'))}，"
                f"primary={cmd.get('event_primary_label')}，"
                f"event_start={_fmt(cmd.get('event_start_s'), 3)}s，"
                f"event_end={_fmt(cmd.get('event_end_s'), 3)}s。\n")
            if placeholder:
                lines.append(f"- **占位路径提示**：{placeholder}。\n")
            lines.append(
                f"- 建议 cwd：`{recheck.get('recommended_cwd')}`；"
                f"相对 VMAF log：`{cmd.get('vmaf_log_name')}`。\n\n")
            lines.append("A. `subsample=1` VMAF 复核（dist 在前、ref 在后）：\n\n")
            lines.append(f"```powershell\n{cmd.get('vmaf_command')}\n```\n\n")
            lines.append("B. 原片相邻帧差筛查（mpdecimate + showinfo，stderr 导新 log；"
                         "仅为筛查，不是精确复制证明）：\n\n")
            lines.append(f"```powershell\n{cmd.get('mpdecimate_command')}\n```\n\n")
            lines.append("辅助 ffprobe 时间网格核对：\n\n")
            lines.append(f"```powershell\n{cmd.get('ffprobe_command')}\n```\n")
        else:
            lines.append(
                f"## {cmd['index']}. {cmd['event_id']} "
                f"win_{cmd.get('window_index')} [{scope_label}]")
            lines.append(
                f"# 事件依据: scope={cmd.get('scope')} "
                f"min_vmaf={_fmt6(cmd.get('event_min_vmaf'))} "
                f"primary={cmd.get('event_primary_label')} "
                f"start={_fmt(cmd.get('start_s'), 3)} end={_fmt(cmd.get('end_s'), 3)}")
            if placeholder:
                lines.append(f"# 占位路径提示: {placeholder}")
            lines.append(f"cwd: {recheck.get('recommended_cwd')}")
            lines.append(f"A: {cmd.get('vmaf_command')}")
            lines.append(f"B: {cmd.get('mpdecimate_command')}")
            lines.append(f"ffprobe: {cmd.get('ffprobe_command')}")
            lines.append("")
    return lines


# ---------------------------------------------------------------- 批次处理
def _prepare_diag_cfg(opts: argparse.Namespace) -> qr.DiagConfig:
    thresholds = _parse_qbve(opts.qbve_thresholds)
    if opts.subsample is not None and opts.subsample < 1:
        raise ValueError("--subsample 必须 >= 1")
    if opts.top_n < 1:
        raise ValueError("--top-n 必须 >= 1")
    if opts.recheck_count < 0:
        raise ValueError("--recheck-count 必须 >= 0")
    if opts.recheck_pad_s < 0:
        raise ValueError("--recheck-pad-s 必须 >= 0")
    return qr.DiagConfig(
        static_psnr=opts.static_psnr,
        normal_motion2=opts.normal_motion2,
        repeat_motion2=opts.repeat_motion2,
        repeat_sad_near_zero=opts.repeat_sad_near_zero,
        repeat_sad_high=opts.repeat_sad_high,
        event_threshold=opts.event_threshold,
        event_sort=opts.event_sort,
        event_top_n=opts.top_n,
        qbve_thresholds=thresholds,
        recheck_count=opts.recheck_count,
        recheck_pad_s=opts.recheck_pad_s,
    )


def _write_metrics_json(analysis: dict[str, Any], out_dir: Path,
                        chart_manifest: dict[str, Any]) -> None:
    cfg = analysis["config"]
    events = analysis["events"]
    events_json = {
        "sort_by": events.get("sort_by"),
        "sort_rule": events.get("sort_rule"),
        "global_sort_by": events.get("global_sort_by"),
        "global_sort_rule": events.get("global_sort_rule"),
        "refine_sort_by": events.get("refine_sort_by"),
        "refine_sort_rule": events.get("refine_sort_rule"),
        "event_threshold": events.get("event_threshold"),
        "qbve_thresholds": events.get("qbve_thresholds"),
        "quadrant_thresholds": cfg.get("qbve_thresholds"),
        "global_window_indices": events.get("global_window_indices"),
        "refine_window_indices": events.get("refine_window_indices"),
        "excluded_windows": events.get("excluded_windows"),
        "global_event_count": events.get("global_event_count"),
        "global_events": events.get("global_events"),
        "global_top_events": events.get("global_top_events"),
        "global_forward_double_groups": events.get(
            "global_forward_double_groups", []),
        "refine_local": analysis["refine_blocks"],
        "top_n": events.get("top_n"),
    }
    planned_outputs = [
        "quality_report.md", "quality_metrics.json",
        "frame_diagnostics.csv", "low_events.csv",
        "review_commands.txt", "input_integrity.json",
        "charts/chart_manifest.json",
    ] + [e["file"] for e in chart_manifest.get("entries", [])
         if e.get("status") == "generated"]
    payload = {
        "schema_version": analysis["schema_version"],
        "generator": analysis["generator"],
        "batch": {
            "label": analysis["label"],
            "path": analysis["batch_path"],
            "window_indices": [w["index"] for w in analysis["windows"]],
            "window_count": len(analysis["windows"]),
            "report_present": analysis["loaded"]["report_present"],
            "plan_present": analysis["loaded"]["plan_present"],
            "dist_path": analysis["dist_path"],
            "ref_path": analysis["ref_path"],
            "dist_path_placeholder": bool(
                analysis.get("dist_path_placeholder")),
            "ref_path_placeholder": bool(
                analysis.get("ref_path_placeholder")),
            "video_duration_s": analysis["video_duration_s"],
            "vmaf_model": analysis["model"],
        },
        "config": cfg,
        "windows": analysis["windows"],
        "global": analysis["global"],
        "quadrants": analysis["global"]["quadrants"],
        "motion_buckets": analysis["motion_buckets"],
        "window_diagnostics": analysis["diagnostics_summary"],
        "events": events_json,
        "events_all_count": analysis["events_all_count"],
        "worst_frames": analysis["worst_frames"],
        "boundary_frames": analysis["boundary_frames"],
        "boundary_excluded_count": analysis["boundary_excluded_count"],
        "partial_local": analysis["partial_local"],
        "invalid_windows": analysis["invalid_windows"],
        "warnings": analysis["warnings"],
        "charts_manifest": chart_manifest,
        "recheck_commands": analysis["recheck"],
        "output_dir": str(out_dir),
        "output_files": planned_outputs,
    }
    atomic_write_json(out_dir / "quality_metrics.json", payload)


def _attach_recheck_dir(analysis: dict[str, Any], out_dir: Path,
                        diag_cfg: qr.DiagConfig) -> None:
    """把复核命令的独立 recheck 目录替换为本次输出目录下的绝对/实际路径。"""
    recheck_dir = out_dir / "recheck"
    candidates = analysis.get("recheck_candidates") or []
    analysis["recheck"] = qr.build_recheck_commands(
        analysis["events"],
        video_duration_s=analysis["video_duration_s"],
        dist_path=analysis["dist_path"], ref_path=analysis["ref_path"],
        output_dir=recheck_dir, model=analysis["model"],
        config=diag_cfg, events=candidates)
    _stamp_recheck_metadata(
        analysis["recheck"], candidates,
        bool(analysis.get("dist_path_placeholder")),
        bool(analysis.get("ref_path_placeholder")))


def process_single_batch(
    *,
    label: str,
    batch_path: Path,
    out_dir: Path,
    opts: argparse.Namespace,
    diag_cfg: qr.DiagConfig,
    refine_indices: Sequence[int],
    labels: Sequence[str],
    write_comparison_context: bool = True,
) -> tuple[dict[str, Any], int]:
    """处理一个批次并写单批次输出；返回 (analysis, 退出码建议)。"""
    out_dir = Path(out_dir)
    raw_out_dir = out_dir  # 用于异常时错误文件定位
    before = snapshot_inputs(batch_path)
    analysis = analyze_batch(batch_path, label=label, opts=opts,
                             refine_indices=refine_indices, diag_cfg=diag_cfg)
    if not analysis["usable"]:
        _write_no_data_outputs(analysis, out_dir, before, batch_path)
        return analysis, EXIT_NO_USABLE_DATA

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        _attach_recheck_dir(analysis, out_dir, diag_cfg)
        # 复核命令输出目录仅创建空目录，不自动执行任何命令
        (out_dir / "recheck").mkdir(parents=True, exist_ok=True)
        chart_manifest = render_batch_charts(
            analysis, out_dir / "charts", diag_cfg)
        # 合并图表告警/notes 到 warnings
        for fw in chart_manifest.get("font_warnings", []):
            if fw not in analysis["warnings"]:
                analysis["warnings"].append(fw)
        for note in chart_manifest.get("notes", []):
            if note not in analysis["warnings"]:
                analysis["warnings"].append(f"图表: {note}")

        frame_headers, frame_rows = frame_diagnostics_rows(
            analysis["loaded"]["logs"], analysis["diagnostics_by_window"])
        atomic_write_csv(out_dir / "frame_diagnostics.csv",
                         frame_headers, frame_rows)
        present_fields: set[str] = set()
        for log in analysis["loaded"]["logs"]:
            for fr in log.frames:
                present_fields.update(fr.canonical.keys())
        ev_headers, ev_rows = events_csv(analysis["events"],
                                         diag_cfg.qbve_thresholds,
                                         present_fields=present_fields)
        atomic_write_csv(out_dir / "low_events.csv", ev_headers, ev_rows)
        atomic_write_text(
            out_dir / "review_commands.txt",
            "\n".join(_review_command_lines(analysis["recheck"],
                                             markdown=False)) + "\n")
        _write_metrics_json(analysis, out_dir, chart_manifest)

        after = snapshot_inputs(batch_path)
        integrity = compare_snapshots(before, after)
        atomic_write_json(out_dir / "input_integrity.json", integrity)
        report_text = build_report_markdown(
            analysis, integrity, chart_manifest, out_dir)
        atomic_write_text(out_dir / "quality_report.md", report_text)
        analysis["integrity"] = integrity
        analysis["chart_manifest"] = chart_manifest
        code = EXIT_OK if integrity.get("ok") else EXIT_INTEGRITY_MISMATCH
        return analysis, code
    except OSError as exc:
        _safe_error_file(raw_out_dir, EXIT_OUTPUT_FAILURE,
                         f"写入输出失败：{exc}",
                         {"batch": label, "path": str(batch_path)})
        raise


def _write_no_data_outputs(analysis: dict[str, Any], out_dir: Path,
                           before: dict[str, dict[str, Any]],
                           batch_path: Path) -> None:
    analysis_updated = analysis
    after = snapshot_inputs(batch_path)
    integrity = compare_snapshots(before, after)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        _safe_error_file(
            out_dir, EXIT_NO_USABLE_DATA,
            "批次中没有任何含 vmaf 的有效评分点（完全无可用数据）",
            {"batch": analysis["label"], "path": analysis["batch_path"],
             "window_count": len(analysis["windows"])})
        atomic_write_text(
            out_dir / "quality_report.md",
            f"# 画质日志诊断报告（v2）— {analysis['label']}\n\n"
            "**错误：批次中没有任何含 vmaf 的有效评分点（完全无可用数据），退出码 "
            f"{EXIT_NO_USABLE_DATA}。**\n\n"
            f"- 批次路径：`{analysis['batch_path']}`\n"
            f"- 发现窗口数：{len(analysis['windows'])}\n"
            f"- 告警：{'；'.join(analysis['warnings']) or '无'}\n")
        atomic_write_json(out_dir / "input_integrity.json", integrity)
    except OSError as exc:
        _safe_error_file(out_dir, EXIT_OUTPUT_FAILURE,
                         f"写入无数据错误文件失败：{exc}")
        raise


# ---------------------------------------------------------------- 多批次比较
def _batch_summary_for_compare(analysis: dict[str, Any]) -> dict[str, Any]:
    global_stats = analysis["global"]
    all_quad = (global_stats.get("quadrants") or {}).get("all_all") or {}
    vmaf_stats = (all_quad.get("metrics") or {}).get("vmaf") or {}
    psnr_stats = (all_quad.get("metrics") or {}).get("psnr_y") or {}
    global_logs = qr.select_global_windows(analysis["loaded"]["logs"])
    global_frames = [fr for log in global_logs for fr in log.frames]
    static_count = sum(1 for fr in global_frames if fr.static_or_black)
    static_pct = (static_count / len(global_frames) * 100.0
                  if global_frames else None)
    return {
        "label": analysis["label"],
        "path": analysis["batch_path"],
        "usable": analysis["usable"],
        "window_count": len(analysis["windows"]),
        "global_eligible_window_indices": global_stats.get(
            "eligible_window_indices", []),
        "global_frames": len(global_frames),
        "valid_frames": len(global_frames) - static_count,
        "static_count": static_count,
        "static_percent": static_pct,
        "vmaf": vmaf_stats,
        "psnr_y": psnr_stats,
        "global_event_count": analysis["events"].get("global_event_count"),
        "refine_event_count": sum(
            b.get("event_count", 0) for b in analysis["refine_blocks"]),
        "warnings_count": len(analysis["warnings"]),
        "integrity": {
            "ok": (analysis.get("integrity") or {}).get("ok"),
            "changed": (analysis.get("integrity") or {}).get("changed", []),
            "added": (analysis.get("integrity") or {}).get("added", []),
            "removed": (analysis.get("integrity") or {}).get("removed", []),
        },
    }


def write_comparison(
    analyses: Sequence[dict[str, Any]],
    root_dir: Path,
    diag_cfg: qr.DiagConfig,
) -> tuple[dict[str, Any], int]:
    root_dir = Path(root_dir)
    charts_dir = root_dir / "charts"
    chart_entries: list[dict[str, Any]] = []

    def record(name: str, filename: str, result: dict[str, Any]) -> None:
        chart_entries.append({
            "name": name,
            "file": f"charts/{filename}",
            **result,
        })

    try:
        root_dir.mkdir(parents=True, exist_ok=True)
        charts_dir.mkdir(parents=True, exist_ok=True)
        from . import quality_charts as qc
        palette = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728",
                   "#9467bd", "#8c564b", "#17becf", "#bcbd22"]
        ecdf_series: list[dict[str, Any]] = []
        usable_analyses = [a for a in analyses if a.get("usable")]
        for idx, analysis in enumerate(usable_analyses):
            logs = analysis["loaded"]["logs"]
            global_logs = qr.select_global_windows(logs)
            frames = [fr for log in global_logs for fr in log.frames]
            valid_vals = [float(fr.canonical["vmaf"]) for fr in frames
                          if not fr.static_or_black
                          and fr.canonical.get("vmaf") is not None]
            normal_vals = [
                float(fr.canonical["vmaf"]) for fr in frames
                if not fr.static_or_black and fr.normal_motion
                and not fr.is_boundary
                and fr.canonical.get("vmaf") is not None]
            color = palette[idx % len(palette)]
            label = analysis["label"]
            if valid_vals:
                ecdf_series.append({
                    "label": f"{label} 原始有效（剔静帧）",
                    "label_en": f"{label} valid (no static)",
                    "values": valid_vals,
                    "color": color,
                    "linestyle": "-",
                    "lw": 1.6,
                })
            if normal_vals:
                ecdf_series.append({
                    "label": f"{label} 再剔低 motion2/边界",
                    "label_en": f"{label} normal motion, no boundary",
                    "values": normal_vals,
                    "color": color,
                    "linestyle": "--",
                    "lw": 1.5,
                })
        if ecdf_series:
            res = qc.plot_ecdf(
                ecdf_series, charts_dir / "ecdf_compare.png",
                title="多 CQ VMAF ECDF 对比（各批次独立，不混池）",
                title_en="Multi-CQ VMAF ECDF (independent batches, not pooled)")
            record("ecdf_compare", "ecdf_compare.png", res)
        else:
            record("ecdf_compare", "ecdf_compare.png",
                   {"status": "skipped",
                    "reason": "各批次均没有 uniform complete 全局有效 VMAF 数据"})

        bucket_items = [
            {
                "label": a["label"],
                "stats": (a.get("motion_buckets") or {}).get("global") or {},
            }
            for a in usable_analyses
        ]
        if any((item["stats"].get("n_total") or 0) > 0
               for item in bucket_items):
            res = qc.plot_motion_buckets_compare(
                bucket_items, charts_dir / "motion_buckets_compare.png",
                title="多 CQ 运动分桶对比（uniform complete 全局）",
                title_en="Multi-CQ motion bucket comparison (uniform complete)")
            record("motion_buckets_compare", "motion_buckets_compare.png", res)
        else:
            record("motion_buckets_compare", "motion_buckets_compare.png",
                   {"status": "skipped",
                    "reason": "各批次均缺少 integer_motion2 运动分桶数据"})
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "entries": chart_entries,
            "font_warnings": sorted({
                e["font_warning"] for e in chart_entries
                if e.get("font_warning")}),
        }
        atomic_write_json(charts_dir / "chart_manifest.json", manifest)

        summaries = [_batch_summary_for_compare(a)
                     for a in analyses]
        comparison = {
            "schema_version": SCHEMA_VERSION,
            "generator": "compressor.quality_report_cli",
            "mode": "multi_batch_comparison",
            "output_dir": str(root_dir),
            "config": {
                "event_sort": diag_cfg.event_sort,
                "event_sort_rule": qr.EVENT_SORT_RULES[diag_cfg.event_sort],
                "event_threshold": diag_cfg.event_threshold,
                "qbve_thresholds": list(diag_cfg.qbve_thresholds),
                "static_psnr": diag_cfg.static_psnr,
                "normal_motion2": diag_cfg.normal_motion2,
                "note": "各批次独立统计，不把不同 batch 的样本混池计算 N 或分位。",
            },
            "batches": summaries,
            "charts_manifest": manifest,
        }
        atomic_write_json(root_dir / "comparison.json", comparison)

        md: list[str] = []
        md.append("# 多 CQ 画质日志对比报告\n\n")
        md.append(
            f"输出目录：`{root_dir}`；schema_version={SCHEMA_VERSION}；"
            f"事件阈值 VMAF<{diag_cfg.event_threshold}；当前排序规则 "
            f"`{diag_cfg.event_sort}` — {qr.EVENT_SORT_RULES[diag_cfg.event_sort]}。\n\n")
        md.append(
            "> 各批次独立读取各自日志并独立计算 N / 分位 / ECDF / 分桶；"
            "对比图同轴展示但不混合样本池化计算。\n\n")
        rows = []
        for s in summaries:
            v = s.get("vmaf") or {}
            p = s.get("psnr_y") or {}
            rows.append([
                s["label"], s["path"], "是" if s["usable"] else "否",
                s["window_count"], s["global_eligible_window_indices"],
                s["global_frames"], s["valid_frames"],
                _fmt(s.get("static_percent"), 3),
                _fmt(v.get("mean"), 4), _fmt(v.get("min"), 4),
                _fmt(v.get("p5"), 4), _fmt(p.get("mean"), 4),
                s.get("global_event_count"), s.get("refine_event_count"),
                "ok" if s["integrity"].get("ok") else "FAILED",
            ])
        md.append(_md_table(
            ["label", "路径", "可用", "窗口数", "全局窗口", "全局 N",
             "有效 N", "静帧%", "VMAF mean", "VMAF min", "VMAF P5",
             "PSNR-Y mean", "全局事件", "refine事件", "完整性"], rows))
        md.append("\n## 各批次子报告\n\n")
        for s in summaries:
            md.append(
                f"- `{s['label']}`：`{root_dir / s['label']}/quality_report.md`"
                f"（quality_metrics.json / frame_diagnostics.csv / low_events.csv / "
                f"review_commands.txt / input_integrity.json）\n")
        md.append("\n## 对比图表\n\n")
        crows = [[e.get("name"), e.get("file"), e.get("status"),
                  e.get("reason") or "—"] for e in chart_entries]
        md.append(_md_table(["chart", "file", "status", "skipped reason"], crows))
        if any(not s["usable"] for s in summaries):
            md.append("\n不可用批次：\n\n")
            for s in summaries:
                if not s["usable"]:
                    md.append(f"- {s['label']}：完全无可用数据（见该 label 目录错误文件）。\n")
        atomic_write_text(root_dir / "comparison.md", "".join(md))
        return comparison, EXIT_OK
    except OSError:
        raise


# ---------------------------------------------------------------- CLI 主流程
def run_cli(args: argparse.Namespace) -> int:
    # 1) 解析 --batch（只按第一个 '='，不拆 Windows 盘符冒号）
    try:
        specs = [parse_batch_spec(s) for s in args.batch]
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_USAGE
    labels = [label for label, _path in specs]
    if len(set(labels)) != len(labels):
        print("参数错误：--batch label 不能重复", file=sys.stderr)
        return EXIT_USAGE
    for label in labels:
        try:
            _safe_label_dir(label)
        except ValueError as exc:
            print(f"参数错误：{exc}", file=sys.stderr)
            return EXIT_USAGE
    if len(specs) > 1 and not args.output_dir:
        print("参数错误：多批次比较必须指定 --output-dir", file=sys.stderr)
        return EXIT_USAGE
    try:
        global_refine, refine_by_label = parse_refine_option(
            args.refine_indices, labels)
        _parse_fps_arg(args.video_fps)
        diag_cfg = _prepare_diag_cfg(args)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return EXIT_USAGE

    if len(specs) == 1:
        label, batch_path = specs[0]
        out_dir = (Path(args.output_dir) if args.output_dir
                   else batch_path / "report_v2")
        refine_indices = refine_by_label.get(label, global_refine)
        try:
            analysis, code = process_single_batch(
                label=label, batch_path=batch_path, out_dir=out_dir,
                opts=args, diag_cfg=diag_cfg,
                refine_indices=refine_indices, labels=labels)
        except OSError as exc:
            print(f"输出写入失败：{exc}（exit_code={EXIT_OUTPUT_FAILURE}）",
                  file=sys.stderr)
            _safe_error_file(Path(out_dir), EXIT_OUTPUT_FAILURE,
                             f"输出写入失败：{exc}")
            return EXIT_OUTPUT_FAILURE
        if code == EXIT_NO_USABLE_DATA:
            print(
                f"错误：批次 {label} 完全无可用数据（exit_code={code}）；"
                f"错误文件已写入 {out_dir}",
                file=sys.stderr)
            return code
        if code == EXIT_INTEGRITY_MISMATCH:
            print(
                "错误：原始输入完整性核对失败（changed="
                f"{[c['name'] for c in analysis.get('integrity', {}).get('changed', [])]}，"
                f"added={analysis.get('integrity', {}).get('added', [])}，"
                f"removed={analysis.get('integrity', {}).get('removed', [])}）；"
                f"exit_code={EXIT_INTEGRITY_MISMATCH}",
                file=sys.stderr)
        _print_batch_terminal_summary(analysis, out_dir)
        print(f"exit_code={code}")
        return code

    # 多批次
    root_dir = Path(args.output_dir)
    analyses: list[dict[str, Any]] = []
    overall_code = EXIT_OK
    for label, batch_path in specs:
        out_dir = root_dir / label
        refine_indices = refine_by_label.get(label, global_refine)
        try:
            analysis, code = process_single_batch(
                label=label, batch_path=batch_path, out_dir=out_dir,
                opts=args, diag_cfg=diag_cfg,
                refine_indices=refine_indices, labels=labels)
        except OSError as exc:
            print(f"输出写入失败：{exc}（exit_code={EXIT_OUTPUT_FAILURE}）",
                  file=sys.stderr)
            _safe_error_file(root_dir, EXIT_OUTPUT_FAILURE,
                             f"输出写入失败：{exc}")
            return EXIT_OUTPUT_FAILURE
        analyses.append(analysis)
        if code == EXIT_NO_USABLE_DATA:
            print(f"错误：批次 {label} 完全无可用数据（exit_code={code}）",
                  file=sys.stderr)
            if overall_code == EXIT_OK:
                overall_code = code
        elif code == EXIT_INTEGRITY_MISMATCH:
            print(f"错误：批次 {label} 原始输入完整性核对失败"
                  f"（exit_code={code}）", file=sys.stderr)
            if overall_code == EXIT_OK:
                overall_code = code
        _print_batch_terminal_summary(analysis, out_dir)
    try:
        comparison, comp_code = write_comparison(analyses, root_dir, diag_cfg)
    except OSError as exc:
        print(f"输出写入失败：{exc}（exit_code={EXIT_OUTPUT_FAILURE}）",
              file=sys.stderr)
        _safe_error_file(root_dir, EXIT_OUTPUT_FAILURE,
                         f"写入对比输出失败：{exc}")
        return EXIT_OUTPUT_FAILURE
    print(f"对比报告：{root_dir / 'comparison.md'}")
    print(f"对比 JSON：{root_dir / 'comparison.json'}")
    print(f"图表：{root_dir / 'charts'}")
    print(f"exit_code={overall_code}")
    return overall_code


def _print_batch_terminal_summary(analysis: dict[str, Any],
                                  out_dir: Path) -> None:
    print(f"=== 批次 {analysis['label']} ===")
    print(f"路径: {analysis['batch_path']}")
    print(f"输出: {out_dir}")
    print(f"可用数据: {'是' if analysis.get('usable') else '否'}")
    windows = analysis.get("windows") or []
    print(f"窗口: {len(windows)}；全局窗口: "
          f"{analysis['global'].get('eligible_window_indices')}")
    all_quad = (analysis["global"].get("quadrants") or {}).get("all_all") or {}
    vmaf = (all_quad.get("metrics") or {}).get("vmaf") or {}
    psnr = (all_quad.get("metrics") or {}).get("psnr_y") or {}
    print(f"全局 N={all_quad.get('n_frames')}；"
          f"VMAF mean={_fmt6(vmaf.get('mean'))}；"
          f"PSNR-Y mean={_fmt6(psnr.get('mean'))}")
    events = analysis.get("events") or {}
    print(f"事件: 全局 {events.get('global_event_count', 0)}，"
          f"refine/local "
          f"{sum(b.get('event_count', 0) for b in analysis.get('refine_blocks', []))}；"
          f"排序={events.get('sort_by')}（{events.get('sort_rule')}）")
    if analysis.get("warnings"):
        print(f"告警: {len(analysis['warnings'])} 条")
        for w in analysis["warnings"][:12]:
            print(f"  - {w}")
        if len(analysis["warnings"]) > 12:
            print(f"  ... 其余 {len(analysis['warnings']) - 12} 条见报告/JSON")
    manifest = analysis.get("chart_manifest") or {}
    if manifest:
        print(f"图表: {len(manifest.get('entries', []))} 项")
        for entry in manifest.get("entries", []):
            status = entry.get("status")
            if status == "skipped":
                print(f"  - {entry.get('name')} skipped: {entry.get('reason')}")
    print("复核命令（仅生成/校验，不执行 ffmpeg；完整见 review_commands.txt）:")
    recheck = analysis.get("recheck") or {}
    if recheck.get("placeholder_warning"):
        print(f"  ⚠ 占位路径提示: {recheck['placeholder_warning']}")
    for cmd in recheck.get("commands") or []:
        print(f"  [{cmd['index']}] {cmd['event_id']} "
              f"cwd={recheck.get('recommended_cwd')}")
        print(f"      A: {cmd['vmaf_command']}")
        print(f"      B: {cmd['mpdecimate_command']}")
        print(f"      ffprobe: {cmd['ffprobe_command']}")
    integrity = analysis.get("integrity") or {}
    if integrity:
        print(f"输入完整性: ok={integrity.get('ok')} "
              f"unchanged={integrity.get('unchanged_count')}/"
              f"{integrity.get('before_count')}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else EXIT_USAGE
    try:
        return run_cli(args)
    except OSError as exc:
        print(f"输出写入失败：{exc}（exit_code={EXIT_OUTPUT_FAILURE}）",
              file=sys.stderr)
        out_dir = getattr(args, "output_dir", None)
        if out_dir:
            _safe_error_file(Path(out_dir), EXIT_OUTPUT_FAILURE,
                             f"输出写入失败：{exc}")
        return EXIT_OUTPUT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
