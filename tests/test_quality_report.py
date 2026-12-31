# -*- coding: utf-8 -*-
"""阶段 A：quality_report 安全解析、元数据合并、SSIM 对齐与基础统计测试。

所有截断 / 缺字段 / 缺 SSIM / 重复帧场景都在 tmp_path 用合成 fixture；
唯一读取真实样本批次的用例只读不写，批次不存在时跳过。
"""

from __future__ import annotations

import json
import math
import re
from fractions import Fraction
from pathlib import Path

import pytest

from compressor import quality
from compressor import quality_report as qr
from compressor import quality_sampling as qs
from compressor.quality_result import (SsimSummary, VmafSummary, WindowResult)


def _metric(vmaf=90.0, psnr_y=None, motion2=None, sad=None, adm2=None,
            vif0=None, **extra):
    m = {"vmaf": vmaf}
    if psnr_y is not None:
        m["psnr_y"] = psnr_y
    if motion2 is not None:
        m["integer_motion2"] = motion2
    if sad is not None:
        m["VMAF_integer_feature_motion_sad_score"] = sad
    if adm2 is not None:
        m["integer_adm2"] = adm2
    if vif0 is not None:
        m["integer_vif_scale0"] = vif0
    m.update(extra)
    return m


def _json_text(frames, *, pooled="default", fps=110.25, version="vtest"):
    data = {"version": version, "fps": fps,
            "frames": [{"frameNum": n, "metrics": m} for n, m in frames]}
    if pooled == "default":
        vals = [m["vmaf"] for _n, m in frames if "vmaf" in m]
        data["pooled_metrics"] = {
            "vmaf": {"min": min(vals) if vals else 0.0,
                     "max": max(vals) if vals else 0.0,
                     "mean": sum(vals) / len(vals) if vals else 0.0,
                     "harmonic_mean": sum(vals) / len(vals) if vals else 0.0},
        }
    elif pooled is not None:
        data["pooled_metrics"] = pooled
    return json.dumps(data, ensure_ascii=False)


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _window_result(index, start_s, dur_s, log_path, *, refine=False,
                   vmaf=None, ssim=None, model="m", n_sub=5):
    if vmaf is None:
        vmaf = VmafSummary(model=model, n_subsample=n_sub, frames_scored=1,
                           mean=1.0)
    return WindowResult(index=index, start_s=start_s, dur_s=dur_s,
                        refine=refine, verdict="ok", raw_vmaf_path=str(log_path),
                        vmaf=vmaf, ssim=ssim)


# ============================================================ 解析与状态机
def test_parse_complete_json_and_canonical_mapping(tmp_path):
    text = _json_text([
        (0, _metric(90.0, 42.0, 12.0, sad=0.5)),
        (5, _metric(80.0, 40.0, 2.0, sad=1.5)),
        (10, _metric(100.0, 45.0, 0.0, sad=0.0)),
    ], fps=110.25, version="abc")
    p = _write(tmp_path, "win_0.json", text)
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_COMPLETE
    assert log.syntax_ok is True and log.rescued is False
    assert log.missing_pooled is False
    assert log.version == "abc"
    assert log.libvmaf_fps == pytest.approx(110.25)
    assert [fr.frame_num for fr in log.frames] == [0, 5, 10]
    # raw key 保留，同时 canonical 映射到 motion_sad_score
    assert "VMAF_integer_feature_motion_sad_score" in log.frames[0].raw_metrics
    assert log.frames[0].canonical["motion_sad_score"] == pytest.approx(0.5)
    # 不存在的 integer_motion 不得被虚构
    assert "integer_motion" not in log.frames[0].canonical
    assert "integer_motion" not in log.available_fields
    assert log.raw_field_counts["vmaf"] == 3
    assert log.canonical_field_counts["motion_sad_score"] == 3
    assert log.frames[0].boundary == "start"
    assert log.frames[-1].boundary == "end"
    assert log.frames[1].boundary == ""
    assert log.global_eligible is True
    assert log.warnings == []


def test_missing_pooled_is_partial_and_not_global(tmp_path):
    text = _json_text([
        (0, _metric(90.0, 42.0)),
        (5, _metric(80.0, 41.0)),
        (10, _metric(95.0, 40.0)),
    ], pooled=None)
    p = _write(tmp_path, "win_3.json", text)
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_PARTIAL
    assert log.missing_pooled is True
    assert len(log.frames) == 3
    assert log.frames[0].boundary == "start"
    assert log.frames[-1].boundary == "parse_tail"   # 不能冒充真正末帧
    assert log.frames[-1].boundary_flags == ["parse_tail"]
    assert log.global_eligible is False
    joined = "\n".join(log.warnings)
    assert "win_3.json" in joined and "pooled_metrics" in joined
    assert "partial" in joined


def test_truncated_mid_object_rescued_with_raw_decode(tmp_path):
    text = ('{"version":"v9","fps":88.5,"frames":['
            '{"frameNum":0,"metrics":{"vmaf":90.0,"psnr_y":42.0}},'
            '{"frameNum":5,"metrics":{"vmaf":80.0,"psnr_y":41.0}},'
            '{"frameNum":10,"metrics":{"vmaf":95.0')
    p = _write(tmp_path, "win_7.json", text)
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_PARTIAL
    assert log.syntax_ok is False and log.rescued is True
    assert [fr.frame_num for fr in log.frames] == [0, 5]
    assert log.first_frame_num == 0 and log.last_frame_num == 5
    assert log.missing_pooled is True
    assert log.json_error is not None
    assert log.json_error["line"] >= 1 and log.json_error["column"] >= 1
    assert log.version == "v9"
    assert log.libvmaf_fps == pytest.approx(88.5)
    assert log.frames[-1].boundary == "parse_tail"
    assert log.frames[-1].is_boundary is True
    warn = "\n".join(log.warnings)
    assert "win_7.json" in warn
    assert "第" in warn and "行" in warn and "列" in warn
    assert "救援成功 2 帧" in warn
    assert "首 frameNum=0" in warn and "末 frameNum=5" in warn
    assert "缺 pooled_metrics=True" in warn
    assert "不代表窗口真正末帧" in warn


def test_truncated_in_pooled_section_keeps_all_rescued_frames(tmp_path):
    full = _json_text([(0, _metric(90.0)), (5, _metric(80.0))], pooled=None)
    text = full[:-1] + ', "pooled_metrics": {"vmaf": {"mean": 85.0'
    p = _write(tmp_path, "win_8.json", text)
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_PARTIAL
    assert [fr.frame_num for fr in log.frames] == [0, 5]
    assert log.missing_pooled is True
    assert "救援成功 2 帧" in "\n".join(log.warnings)


def test_syntax_error_after_complete_pooled_still_partial(tmp_path):
    full = _json_text([(0, _metric(90.0)), (5, _metric(80.0))])
    p = _write(tmp_path, "win_9.json", full + " trailing-garbage")
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_PARTIAL
    assert log.rescued is True
    assert [fr.frame_num for fr in log.frames] == [0, 5]
    assert log.missing_pooled is False
    assert "缺 pooled_metrics=False" in "\n".join(log.warnings)


def test_completely_corrupt_and_empty_frames_are_invalid(tmp_path):
    p = _write(tmp_path, "bad.json", "definitely not json")
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_INVALID
    assert log.frames == []
    assert "bad.json" in "\n".join(log.warnings)
    assert "invalid" in "\n".join(log.warnings)
    with pytest.raises(ValueError):
        qr.load_vmaf_frames_safe(p)

    p2 = _write(tmp_path, "empty.json", json.dumps(
        {"version": "v", "frames": [], "pooled_metrics": {"vmaf": {"mean": 0}}}))
    log2 = qr.parse_vmaf_file(p2)
    assert log2.status == qr.STATUS_INVALID
    assert "frames 为空" in "\n".join(log2.warnings)

    p3 = _write(tmp_path, "novmaf.json", json.dumps(
        {"version": "v", "fps": 1.0,
         "frames": [{"frameNum": 0, "metrics": {"psnr_y": 40.0}}],
         "pooled_metrics": {"vmaf": {"mean": 1.0}}}))
    log3 = qr.parse_vmaf_file(p3)
    assert log3.status == qr.STATUS_INVALID
    assert "vmaf" in "\n".join(log3.warnings)


def test_duplicate_frame_and_nonfinite_values(tmp_path):
    data = {
        "version": "v", "fps": 50.0,
        "frames": [
            {"frameNum": 0, "metrics": {"vmaf": 90.0, "psnr_y": 42.0}},
            {"frameNum": 0, "metrics": {"vmaf": 10.0, "psnr_y": 20.0}},
            {"frameNum": 5, "metrics": {"vmaf": 80.0,
                                        "psnr_y": float("nan"),
                                        "integer_motion2": float("inf"),
                                        "note": "bad"}},
            {"frameNum": "bad", "metrics": {"vmaf": 1.0}},
            {"frameNum": 10, "metrics": "not-dict"},
            {"frameNum": 15, "metrics": {"vmaf": 70.0}},
        ],
        "pooled_metrics": {"vmaf": {"mean": 80.0}},
    }
    p = _write(tmp_path, "dup.json", json.dumps(data))
    log = qr.parse_vmaf_file(p)
    # 重复 frameNum 标异常；无效条目使窗口为 partial，均不进入全局
    assert log.duplicate_count == 1
    assert log.duplicate_frame_nums == [0]
    assert log.anomalous is True
    assert log.global_eligible is False
    assert log.invalid_frame_count == 2
    assert log.status == qr.STATUS_PARTIAL
    assert [fr.frame_num for fr in log.frames] == [0, 5, 15]
    # 重复时保留第一笔
    assert log.frames[0].canonical["vmaf"] == pytest.approx(90.0)
    # NaN / Inf / 非数值字段按缺失处理并计数
    assert log.nonfinite_count == 3
    assert set(log.nonfinite_fields) == {"psnr_y", "integer_motion2", "note"}
    assert "psnr_y" not in log.frames[1].canonical
    assert "integer_motion2" not in log.frames[1].canonical
    warn = "\n".join(log.warnings)
    assert "NaN/Inf" in warn and "重复 frameNum" in warn and "无效 frame" in warn


def test_duplicate_only_window_is_complete_but_anomalous(tmp_path):
    data = {
        "version": "v", "fps": 50.0,
        "frames": [
            {"frameNum": 0, "metrics": {"vmaf": 90.0}},
            {"frameNum": 0, "metrics": {"vmaf": 10.0}},
            {"frameNum": 5, "metrics": {"vmaf": 80.0}},
        ],
        "pooled_metrics": {"vmaf": {"mean": 85.0}},
    }
    p = _write(tmp_path, "dup_only.json", json.dumps(data))
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_COMPLETE
    assert log.anomalous is True
    assert log.global_eligible is False


# ============================================================ 动态字段
def test_dynamic_fields_do_not_fabricate_missing_metrics(tmp_path):
    p = _write(tmp_path, "minimal.json", _json_text([
        (0, {"vmaf": 90.0, "psnr_y": 40.0}),
        (5, {"vmaf": 80.0}),
    ]))
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_COMPLETE
    assert log.available_fields == ["vmaf", "psnr_y"]
    for absent in ("integer_motion", "integer_motion2", "motion_sad_score",
                   "integer_adm2", "integer_vif_scale0", "psnr_cb", "ssim_all"):
        assert absent not in log.available_fields
        for fr in log.frames:
            assert absent not in fr.canonical
    stats = qr.summarize_frames(log.frames)
    assert set(stats) == {"vmaf", "psnr_y"}
    assert stats["psnr_y"]["n"] == 1
    assert "harmonic_mean" in stats["vmaf"]
    assert "harmonic_mean" not in stats["psnr_y"]
    # 没有 motion 字段时正常运动帧为 0，且空分位输出 null 而非 0
    quads = qr.quadrant_stats(log.frames)
    norm = quads["all_normal_motion"]
    assert norm["n_frames"] == 0
    assert norm["metrics"]["vmaf"]["n"] == 0
    assert norm["metrics"]["vmaf"]["mean"] is None
    assert norm["metrics"]["vmaf"]["p1"] is None
    assert norm["metrics"]["vmaf"]["harmonic_mean"] is None


# ============================================================ SSIM
def test_ssim_join_one_based_and_partial_match(tmp_path):
    log = qr.parse_vmaf_file(_write(tmp_path, "w.json", _json_text([
        (0, _metric(90.0)), (1, _metric(85.0)), (5, _metric(80.0)),
    ])))
    ssim_text = ("n:1 Y:0.98 U:0.99 V:0.99 All:0.9850 (18.2)\n"
                 "n:2 Y:0.96 U:0.97 V:0.97 All:0.9650 (14.6)\n"
                 "n:3 Y:0.95 U:0.96 V:0.96 All:0.9550\n")
    ssim = qr.parse_ssim_text(ssim_text)
    assert ssim.n_base == 1
    assert ssim.frames == 3 and ssim.bad_lines == 0
    join = qr.attach_ssim(log, ssim)
    assert join.n_base == 1
    assert join.matched == 2            # n:1→0, n:2→1；n:3→2 无 VMAF
    assert join.only_ssim == 1
    assert join.only_vmaf == 1          # frameNum 5 无 SSIM
    assert log.frames[0].canonical["ssim_all"] == pytest.approx(0.985)
    assert log.frames[0].canonical["ssim_y"] == pytest.approx(0.98)
    assert log.frames[1].canonical["ssim_u"] == pytest.approx(0.97)
    assert "ssim_all" not in log.frames[2].canonical
    assert log.canonical_field_counts["ssim_all"] == 2
    assert "ssim_all" in log.available_fields


def test_ssim_join_zero_based_and_duplicate_and_bad_lines(tmp_path):
    log = qr.parse_vmaf_file(_write(tmp_path, "w.json", _json_text([
        (0, _metric(90.0)), (1, _metric(85.0)), (2, _metric(80.0)),
    ])))
    ssim_text = ("n:0 Y:0.90 U:0.91 V:0.92 All:0.9000 (10.0)\n"
                 "n:1 Y:0.80 U:0.81 V:0.82 All:0.8000 (8.0)\n"
                 "n:1 Y:0.10 U:0.11 V:0.12 All:0.1000 (1.0)\n"
                 "garbage line without fields\n"
                 "n:2 Y:0.70 U:0.71 V:0.72 All:0.7000\n")
    ssim = qr.parse_ssim_text(ssim_text)
    assert ssim.n_base == 0
    assert ssim.n_min == 0
    assert ssim.duplicate_rows == 1
    assert ssim.duplicate_ns == [1]
    assert ssim.bad_lines == 1
    join = qr.attach_ssim(log, ssim)
    assert join.matched == 3 and join.only_ssim == 0 and join.only_vmaf == 0
    # 重复 n 保留首行
    assert log.frames[1].canonical["ssim_all"] == pytest.approx(0.8)
    assert log.frames[2].canonical["ssim_all"] == pytest.approx(0.7)
    assert any("重复 n" in w for w in log.warnings)


def test_missing_ssim_warns_once_and_adds_no_ssim_fields(tmp_path):
    logs = [qr.parse_vmaf_file(_write(tmp_path, f"w{i}.json", _json_text([
        (0, _metric(90.0)), (5, _metric(80.0)),
    ]))) for i in range(2)]
    assert qr.missing_ssim_warnings(logs) == [qr.NO_SSIM_WARNING]
    for log in logs:
        assert "ssim_all" not in log.available_fields
        assert all("ssim_all" not in fr.canonical for fr in log.frames)
    ssim = qr.parse_ssim_text("n:1 Y:0.9 U:0.9 V:0.9 All:0.9\n")
    qr.attach_ssim(logs[0], ssim)
    # 部分窗口缺 SSIM：明确告警覆盖范围与子集池化
    partial = qr.missing_ssim_warnings(logs)
    assert len(partial) == 1
    assert "部分窗口" in partial[0]
    assert "w0(1/2)" in partial[0] and "w1" in partial[0]
    assert "1/4" in partial[0]
    qr.attach_ssim(logs[1], ssim)
    assert qr.missing_ssim_warnings(logs) == []


def test_pooled_metrics_empty_object_is_complete_not_partial(tmp_path):
    text = _json_text([
        (0, _metric(95.0)), (5, _metric(85.0)),
    ], pooled={})
    log = qr.parse_vmaf_text(text, source_name="win_0.json")
    assert log.status == qr.STATUS_COMPLETE
    assert log.missing_pooled is False
    assert log.pooled_metrics == {}
    stats = qr.window_basic_stats(log, include_rolling=False)
    assert stats["quadrants"]["all_all"]["n_frames"] == 2
    assert "vmaf" in stats["fields"]


def test_qbve_sort_fixed_93_and_rule_text_mentions_93():
    frames = [
        (0, _metric(96.0, psnr_y=42.0, motion2=8.0, sad=1.0)),
        (5, _metric(80.0, psnr_y=30.0, motion2=8.0, sad=1.0)),
        (10, _metric(96.0, psnr_y=42.0, motion2=8.0, sad=1.0)),
        (15, _metric(90.0, psnr_y=30.0, motion2=8.0, sad=1.0)),
        (20, _metric(90.0, psnr_y=30.0, motion2=8.0, sad=1.0)),
        (25, _metric(90.0, psnr_y=30.0, motion2=8.0, sad=1.0)),
        (30, _metric(70.0, psnr_y=30.0, motion2=8.0, sad=1.0)),
        (35, _metric(96.0, psnr_y=42.0, motion2=8.0, sad=1.0)),
    ]
    log = qr.parse_vmaf_text(_json_text(frames), source_name="win_0.json")
    # 阈值列表不含 93：仍按 QBVE(93) 排序，规则文本写明 QBVE(93)。
    cfg = qr.DiagConfig(qbve_thresholds=(72.0, 85.0), event_sort="qbve",
                        event_threshold=93.0)
    res = qr.build_low_events([log], cfg, video_fps=60.0)
    events = res["global_events"]
    assert len(events) == 2
    for ev in events:
        assert 93.0 in ev["qbve"]
    # QBVE(93): frame5 单点=169 > 15..30 事件=139 → frame5 在前
    # 若按 qbve_thresholds[0]=72 则相反（0 < 1），此断言可捕获回归。
    assert events[0]["frame_start"] == 5
    assert events[0]["qbve"][93.0] == pytest.approx(169.0)
    assert events[1]["qbve"][93.0] == pytest.approx(139.0)
    assert "QBVE(93)" in res["sort_rule"]


# ============================================================ metadata
def test_window_spec_from_dict_accepts_refine_and_is_refine():
    assert qs.WindowSpec.from_dict({"index": 1, "refine": True}).refine is True
    assert qs.WindowSpec.from_dict({"index": 1, "is_refine": True}).refine is True
    assert qs.WindowSpec.from_dict({"index": 1, "refine": False,
                                    "is_refine": True}).refine is False
    assert qs.WindowSpec.from_dict({"index": 1, "refine": None,
                                    "is_refine": True}).refine is True
    assert qs.WindowSpec.from_dict({"index": 1}).refine is False


def test_refine_priority_meta_report_plan_cli():
    meta = {"refine": True}
    assert qr.resolve_refine(0, meta=meta,
                             report_entry={"refine": False},
                             plan_entry={"refine": False},
                             cli_refine_indices=[0]) == (True, "meta.refine")
    assert qr.resolve_refine(0, meta={"is_refine": True},
                             report_entry={"refine": False}) == (
        True, "meta.is_refine")
    assert qr.resolve_refine(0, meta={},
                             report_entry={"is_refine": True},
                             plan_entry={"refine": False},
                             cli_refine_indices=[0]) == (
        True, "report.is_refine")
    assert qr.resolve_refine(2, plan_entry={"refine": True},
                             cli_refine_indices=[]) == (True, "plan.refine")
    assert qr.resolve_refine(2, cli_refine_indices=[2]) == (
        True, "cli_refine_indices")
    assert qr.resolve_refine(3, cli_refine_indices=[2]) == (
        False, "cli_refine_indices")
    assert qr.resolve_refine(3) == (False, "default_false")


def test_rational_and_video_fps_priority():
    assert qr.parse_rational("60/1") == 60
    assert qr.parse_rational("30000/1001") == qr.Fraction(30000, 1001)
    assert qr.parse_rational(30) == 30
    assert qr.parse_rational("abc") is None
    assert qr.parse_rational("0/1") is None
    assert qr.parse_rational("60/-1") is None
    assert qr.resolve_video_fps(cli_video_fps="30000/1001",
                                report_video_fps="60/1") == (
        qr.Fraction(30000, 1001), "cli_video_fps")
    assert qr.resolve_video_fps(report_video_fps="60/1") == (
        qr.Fraction(60, 1), "report.ref_stream_rate")
    assert qr.resolve_video_fps() == (qr.DEFAULT_VIDEO_FPS, "default")


def test_merge_metadata_keeps_libvmaf_fps_separate(tmp_path):
    log = qr.parse_vmaf_file(_write(tmp_path, "win_4.json", _json_text([
        (0, _metric(90.0)), (5, _metric(80.0)), (10, _metric(70.0)),
    ], fps=70.81)))
    meta = {"index": 4, "start_s": 12.5, "dur_s": 20.0, "refine": True,
            "elapsed_s": 3.25}
    qr.merge_window_metadata(
        log, index=4, meta=meta, report_entry={"refine": False},
        plan_entry={"refine": False, "start_s": 1.0},
        cli_refine_indices=[], cli_video_fps="60/1",
        report_video_fps="30/1", plan_subsample=5)
    assert log.refine is True and log.refine_source == "meta.refine"
    assert log.start_s == pytest.approx(12.5)
    assert log.dur_s == pytest.approx(20.0)
    assert log.elapsed_s == pytest.approx(3.25)
    assert log.video_fps == qr.Fraction(60, 1)
    assert log.video_fps_source == "cli_video_fps"
    # libvmaf_fps 是 JSON 顶层处理速率，与片源 fps 分离
    assert log.libvmaf_fps == pytest.approx(70.81)
    assert float(log.video_fps) == pytest.approx(60.0)
    assert log.subsample == 5
    assert log.subsample_source == "observed_interval"
    assert log.points_per_second_1s == 12


def test_report_video_fps_and_default_fallback(tmp_path):
    log = qr.parse_vmaf_file(_write(tmp_path, "win_0.json", _json_text([
        (0, _metric(90.0)), (5, _metric(80.0)),
    ])))
    qr.merge_window_metadata(log, index=0, report_video_fps="60/1")
    assert log.video_fps == qr.Fraction(60, 1)
    assert log.video_fps_source == "report.ref_stream_rate"
    log2 = qr.parse_vmaf_file(_write(tmp_path, "win_1.json", _json_text([
        (0, _metric(90.0)), (5, _metric(80.0)),
    ])))
    qr.merge_window_metadata(log2, index=1)
    assert log2.video_fps == qr.Fraction(60, 1)
    assert log2.video_fps_source == "default"


def test_subsample_inference_regular_irregular_and_fallbacks():
    reg = qr.infer_subsample([0, 5, 10, 15], plan_subsample=5)
    assert reg.value == 5 and reg.regular is True
    assert reg.source == "observed_interval" and reg.warnings == []
    mismatch = qr.infer_subsample([0, 5, 10], plan_subsample=4)
    assert mismatch.value == 5 and mismatch.regular is True
    assert any("不一致" in w for w in mismatch.warnings)
    irregular = qr.infer_subsample([0, 5, 10, 13], plan_subsample=5)
    assert irregular.value == 5 and irregular.regular is False
    assert irregular.source == "plan_fallback"
    assert any("不规则" in w for w in irregular.warnings)
    irregular_no_plan = qr.infer_subsample([0, 5, 10, 13])
    assert irregular_no_plan.value == 1
    assert irregular_no_plan.source == "default_fallback"
    no_interval = qr.infer_subsample([0], plan_subsample=5)
    assert no_interval.value == 5 and no_interval.source == "plan_fallback"
    assert any("没有可用" in w for w in no_interval.warnings)
    no_plan = qr.infer_subsample([])
    assert no_plan.value == 1 and no_plan.source == "default_fallback"
    cli = qr.infer_subsample([0, 5, 10, 13], plan_subsample=5, cli_subsample=2)
    assert cli.value == 2 and cli.source == "cli_subsample"
    assert cli.warnings == []


# ============================================================ 边界 / 静帧 / 四象限
def test_boundary_static_and_normal_motion_flags(tmp_path):
    p = _write(tmp_path, "flags.json", _json_text([
        (0, _metric(90.0, psnr_y=54.99, motion2=0.999)),
        (5, _metric(91.0, psnr_y=55.0, motion2=1.0)),
        (10, _metric(92.0, psnr_y=60.0, motion2=5.0)),
        (15, _metric(93.0)),
    ]))
    log = qr.parse_vmaf_file(p)
    assert log.status == qr.STATUS_COMPLETE
    f0, f1, f2, f3 = log.frames
    # psnr_y 恰好 55 / 60 都标静帧，54.99 不标
    assert f0.static_or_black is False
    assert f1.static_or_black is True
    assert f2.static_or_black is True
    assert f3.static_or_black is False
    assert "static_or_black_psnr" in f1.flags
    # motion2 恰好 1.0 算正常运动，0.999 不算，缺失不虚构
    assert f0.normal_motion is False
    assert f1.normal_motion is True
    assert f2.normal_motion is True
    assert f3.normal_motion is False
    # complete 首尾边界
    assert f0.boundary == "start" and f0.flags == ["window_boundary_start"]
    assert f3.boundary == "end"
    assert "window_boundary_end" in f3.flags
    assert f1.boundary == "" and f2.boundary == ""


def test_partial_tail_and_single_frame_boundary_flags():
    partial = qr.parse_vmaf_text(
        '{"version":"v","frames":[{"frameNum":0,"metrics":{"vmaf":90}},'
        '{"frameNum":5,"metrics":{"vmaf":80}},'
        '{"frameNum":10,"metrics":{"vmaf":70}}')
    assert partial.status == qr.STATUS_PARTIAL
    assert partial.frames[0].boundary == "start"
    assert partial.frames[-1].boundary == "parse_tail"
    assert partial.parse_tail is True
    single_partial = qr.parse_vmaf_text(
        '{"frames":[{"frameNum":0,"metrics":{"vmaf":90}}')
    assert single_partial.status == qr.STATUS_PARTIAL
    assert single_partial.frames[0].boundary == "start+parse_tail"
    single_complete = qr.parse_vmaf_text(_json_text([(0, _metric(90.0))]))
    assert single_complete.status == qr.STATUS_COMPLETE
    assert single_complete.frames[0].boundary == "start+end"
    counts = qr.boundary_and_static_counts(single_complete.frames)
    assert counts["n_boundary"] == 1 and counts["n_start"] == 1
    assert counts["n_end"] == 1


def test_quadrants_filter_static_and_normal_motion(tmp_path):
    p = _write(tmp_path, "quad.json", _json_text([
        (0, _metric(90.0, psnr_y=56.0, motion2=0.0)),   # 静帧 + 低运动
        (5, _metric(95.0, psnr_y=40.0, motion2=0.5)),   # 非静帧 + 低运动
        (10, _metric(80.0, psnr_y=39.0, motion2=2.0)),  # 非静帧 + 正常运动
        (15, _metric(100.0, psnr_y=38.0, motion2=1.0)), # 边界值 1.0
    ]))
    log = qr.parse_vmaf_file(p)
    quads = qr.quadrant_stats(log.frames)
    assert quads["all_all"]["n_frames"] == 4
    assert quads["all_normal_motion"]["n_frames"] == 2
    assert quads["valid_all"]["n_frames"] == 3
    assert quads["valid_normal_motion"]["n_frames"] == 2
    assert quads["all_all"]["metrics"]["vmaf"]["n"] == 4
    assert quads["all_all"]["metrics"]["vmaf"]["mean"] == pytest.approx(91.25)
    assert quads["all_all"]["metrics"]["vmaf"]["min"] == pytest.approx(80.0)
    assert quads["all_all"]["metrics"]["vmaf"]["p1"] == pytest.approx(80.0)
    assert quads["all_normal_motion"]["metrics"]["vmaf"]["mean"] == pytest.approx(90.0)
    assert quads["valid_all"]["metrics"]["vmaf"]["mean"] == pytest.approx(275.0 / 3.0)
    assert quads["valid_normal_motion"]["metrics"]["vmaf"]["mean"] == pytest.approx(90.0)
    assert quads["all_all"]["n_static"] == 1
    assert quads["all_all"]["n_boundary"] == 2


# ============================================================ 统计口径
def test_percentile_nearest_rank_and_empty_null():
    assert qr.nearest_rank_percentile([], 0.05) is None
    vals = list(range(1, 101))
    assert qr.nearest_rank_percentile(vals, 0.01) == 1
    assert qr.nearest_rank_percentile(vals, 0.05) == 5
    assert qr.nearest_rank_percentile([10, 20, 30], 0.01) == 10
    empty = qr.summary_stats([])
    assert empty == {"n": 0, "mean": None, "min": None, "max": None,
                     "p1": None, "p5": None}


def test_harmonic_mean_nonpositive_rule():
    h, n_pos, n_nonpos = qr.harmonic_mean_rules([95.0, 90.0, 80.0])
    assert n_pos == 3 and n_nonpos == 0
    assert h == pytest.approx(3.0 / (1 / 95.0 + 1 / 90.0 + 1 / 80.0))
    h2, n_pos2, n_nonpos2 = qr.harmonic_mean_rules([0.0, -5.0, 90.0, 100.0])
    assert h2 == pytest.approx(2.0 / (1 / 90.0 + 1 / 100.0))
    assert n_pos2 == 2 and n_nonpos2 == 2
    assert qr.harmonic_mean_rules([0.0, -1.0]) == (None, 0, 2)
    assert qr.harmonic_mean_rules([]) == (None, 0, 0)


def test_qbve_hand_example_and_multiple_thresholds():
    vals = [95.0, 90.0, 80.0]
    assert qr.qbve(vals, 93.0) == pytest.approx((0 + 9 + 169) / 3.0)
    assert qr.qbve(vals, 85.0) == pytest.approx((0 + 0 + 25) / 3.0)
    assert qr.qbve(vals, 72.0) == pytest.approx(0.0)
    assert qr.qbve([], 93.0) is None
    table = qr.qbve_table(vals)
    assert set(table) == {93.0, 85.0, 72.0}
    assert table[93.0] == pytest.approx((0 + 9 + 169) / 3.0)


def test_rolling_1s_uses_twelve_points_when_60fps_subsample_5():
    assert qr.rolling_points_per_second(qr.Fraction(60, 1), 5) == 12
    assert qr.rolling_points_per_second(30.0, 5) == 6
    assert qr.rolling_points_per_second(60.0, 100) == 1
    values = [float(i) for i in range(1, 25)]     # 24 点
    r = qr.rolling_1s_stats(values, qr.Fraction(60, 1), 5)
    assert r["points_per_second"] == 12
    assert r["centered"] is True and r["min_periods"] == 1
    assert r["edge_truncated"] is True
    series_mean = r["series"]["mean"]
    assert len(series_mean) == 24
    # 起点边界缩短：[0:6] → 1..6 均值 3.5
    assert series_mean[0] == pytest.approx(3.5)
    # 内部点 i=11：[5:17) → 6..17 共 12 点，均值 11.5
    assert series_mean[11] == pytest.approx(11.5)
    # 末尾边界缩短：[17:24) → 18..24 共 7 点，均值 21
    assert series_mean[23] == pytest.approx(21.0)
    assert len(r["series"]["min"]) == 24
    assert r["series"]["min"][0] == pytest.approx(1.0)
    assert len(r["series"]["p1"]) == 24 and len(r["series"]["p5"]) == 24
    assert r["summary"]["mean"]["n"] == 24
    assert r["summary"]["mean"]["min"] == pytest.approx(3.5)
    empty = qr.rolling_1s_stats([], 60.0, 5)
    assert empty["series"]["mean"] == []
    assert empty["summary"]["mean"]["n"] == 0


def test_window_and_global_basic_stats_exclude_refine_partial(tmp_path):
    complete = qr.parse_vmaf_file(_write(tmp_path, "w0.json", _json_text([
        (0, _metric(96.0, psnr_y=45.0, motion2=2.0)),
        (5, _metric(90.0, psnr_y=44.0, motion2=2.0)),
        (10, _metric(84.0, psnr_y=56.0, motion2=0.5)),
    ])))
    qr.merge_window_metadata(complete, index=0,
                             meta={"start_s": 0.0, "dur_s": 20.0})
    refine = qr.parse_vmaf_file(_write(tmp_path, "w1.json", _json_text([
        (0, _metric(10.0)), (5, _metric(20.0)),
    ])))
    qr.merge_window_metadata(refine, index=1, meta={"refine": True})
    partial = qr.parse_vmaf_file(_write(tmp_path, "w2.json", _json_text([
        (0, _metric(30.0)), (5, _metric(40.0)),
    ], pooled=None)))
    qr.merge_window_metadata(partial, index=2)
    logs = [complete, refine, partial]
    assert qr.select_global_windows(logs) == [complete]
    assert qr.select_refine_windows(logs) == [refine]
    assert qr.select_partial_windows(logs) == [partial]
    g = qr.global_basic_stats(logs)
    assert g["eligible_window_indices"] == [0]
    assert g["metrics"]["vmaf"]["n"] == 3
    assert g["metrics"]["vmaf"]["mean"] == pytest.approx(90.0)
    assert g["counts"]["n_static_or_black"] == 1
    assert g["counts"]["n_boundary"] == 2
    reasons = {item["index"]: item["reason"] for item in g["excluded"]}
    assert reasons[1] == "refine" and reasons[2] == "partial"
    local = qr.window_basic_stats(refine)
    assert local["status"] == qr.STATUS_COMPLETE
    assert local["refine"] is True
    assert local["global_eligible"] is False
    assert local["rolling_1s"]["points_per_second"] == 12


# ============================================================ quality.py 兼容层
def test_parse_vmaf_json_wrapper_partial_metadata(tmp_path):
    p = _write(tmp_path, "trunc.json",
               '{"version":"v7","fps":91.5,"frames":['
               '{"frameNum":0,"metrics":{"vmaf":90.0,"psnr_y":42.0}},'
               '{"frameNum":5,"metrics":{"vmaf":80.0,"psnr_y":40.0}},'
               '{"frameNum":10,"metrics":{"vmaf":70.0')
    summary, frames = quality.parse_vmaf_json(str(p), model="m", n_subsample=5)
    assert frames == [(0, 90.0), (5, 80.0)]
    assert summary.partial is True
    assert summary.parse_status == qr.STATUS_PARTIAL
    assert summary.frame_num_first == 0
    assert summary.frame_num_last == 5
    assert summary.rescued_frames == 2
    assert summary.libvmaf_fps == pytest.approx(91.5)
    assert summary.available_fields == ["vmaf", "psnr_y"]
    assert summary.parse_warnings
    # 缺 pooled 时回退逐帧统计
    assert summary.mean == pytest.approx(85.0)
    assert summary.minimum == pytest.approx(80.0)
    assert summary.maximum == pytest.approx(90.0)
    assert summary.psnr_y_mean == pytest.approx(41.0)
    assert summary.harmonic_mean == pytest.approx(
        2.0 / (1 / 90.0 + 1 / 80.0))


def test_parse_vmaf_json_missing_pooled_partial_and_invalid(tmp_path):
    p = _write(tmp_path, "nopool.json", _json_text([
        (0, _metric(90.0, psnr_y=42.0)), (5, _metric(80.0, psnr_y=40.0)),
    ], pooled=None))
    summary, frames = quality.parse_vmaf_json(str(p))
    assert summary.partial is True
    assert frames == [(0, 90.0), (5, 80.0)]
    assert summary.mean == pytest.approx(85.0)
    assert summary.psnr_y_mean == pytest.approx(41.0)
    bad = _write(tmp_path, "bad.json", "not-json")
    with pytest.raises(ValueError):
        quality.parse_vmaf_json(str(bad))
    with pytest.raises(ValueError):
        quality.load_vmaf_frames(str(bad))


def test_parse_ssim_log_wrapper_still_works(tmp_path):
    p = _write(tmp_path, "ssim.log",
               "n:1 Y:0.98 U:0.99 V:0.99 All:0.9850 (18.2)\n"
               "n:2 Y:0.96 U:0.97 V:0.97 All:0.9650 (14.6)\n")
    s = quality.parse_ssim_log(str(p))
    assert s.frames == 2
    assert s.mean_all == pytest.approx(0.975)
    assert s.mean_y == pytest.approx(0.97)
    assert s.minimum_all == pytest.approx(0.965)
    with pytest.raises(ValueError):
        quality.parse_ssim_log(str(_write(tmp_path, "empty_ssim.log", "junk")))


def test_aggregate_windows_excludes_refine_partial_and_boundaries(tmp_path):
    p0 = _write(tmp_path, "win_0.json", _json_text([
        (0, _metric(90.0, psnr_y=40.0)),
        (15, _metric(80.0, psnr_y=38.0)),
        (30, _metric(70.0, psnr_y=36.0)),
    ]))
    p1 = _write(tmp_path, "win_1.json", _json_text([
        (0, _metric(10.0, psnr_y=10.0)),
        (15, _metric(20.0, psnr_y=10.0)),
        (30, _metric(30.0, psnr_y=10.0)),
    ]))
    p2 = _write(tmp_path, "win_2.json",
                '{"version":"v","fps":1.0,"frames":['
                '{"frameNum":0,"metrics":{"vmaf":5.0,"psnr_y":5.0}},'
                '{"frameNum":15,"metrics":{"vmaf":6.0,"psnr_y":5.0}},'
                '{"frameNum":30,"metrics":{"vmaf":7.0')
    p3 = _write(tmp_path, "win_3.json", _json_text([
        (0, _metric(1.0, psnr_y=1.0)), (15, _metric(2.0, psnr_y=1.0)),
        (30, _metric(3.0, psnr_y=1.0)),
    ], pooled=None))
    w0 = _window_result(0, 100.0, 10.0, p0, ssim=SsimSummary(
        frames=3, mean_all=0.9, mean_y=0.91, minimum_all=0.85))
    w1 = _window_result(1, 200.0, 10.0, p1, refine=True,
                        ssim=SsimSummary(frames=3, mean_all=0.1,
                                         mean_y=0.1, minimum_all=0.1))
    summary2, _ = quality.parse_vmaf_json(str(p2))
    w2 = _window_result(2, 300.0, 10.0, p2, vmaf=summary2,
                        ssim=SsimSummary(frames=3, mean_all=0.2,
                                         mean_y=0.2, minimum_all=0.2))
    w3 = _window_result(3, 400.0, 10.0, p3, refine=False,
                        ssim=SsimSummary(frames=3, mean_all=0.3,
                                         mean_y=0.3, minimum_all=0.3))
    vmaf, ssim, worst, low, stats = quality.aggregate_windows(
        [w0, w1, w2, w3], 30.0, n_subsample=5, model="m")
    # 只有 win_0 有资格：refine / 截断 partial / 缺 pooled partial 都排除
    assert vmaf.frames_scored == 3
    assert vmaf.mean == pytest.approx(80.0)
    assert vmaf.minimum == pytest.approx(70.0)
    assert vmaf.psnr_y_mean == pytest.approx(38.0)
    assert vmaf.partial is False
    assert vmaf.parse_status == qr.STATUS_COMPLETE
    assert "psnr_y" in vmaf.available_fields
    # SSIM 与 VMAF 使用同一组 eligible 窗口，不被 refine/partial 稀释
    assert ssim is not None
    assert ssim.frames == 3
    assert ssim.mean_all == pytest.approx(0.9)
    assert ssim.minimum_all == pytest.approx(0.85)
    # 全局最差仅来自非边界帧：win_0 #15，时间 = 100 + 15/30
    assert len(worst) == 1
    assert worst[0].frame_num == 15
    assert worst[0].score == pytest.approx(80.0)
    assert worst[0].time_s == pytest.approx(100.5)
    # 低分区间统计同样只使用 eligible 窗口
    assert stats["total_frames"] == 3
    assert stats["low_frames"] == 1
    assert len(low) == 1
    assert low[0]["min"] == pytest.approx(70.0)


def test_aggregate_windows_summary_partial_flag_excludes_window(tmp_path):
    p0 = _write(tmp_path, "win_0.json", _json_text([
        (0, _metric(90.0)), (15, _metric(80.0)), (30, _metric(70.0)),
    ]))
    p1 = _write(tmp_path, "win_1.json", _json_text([
        (0, _metric(10.0)), (15, _metric(20.0)), (30, _metric(30.0)),
    ]))
    w0 = _window_result(0, 0.0, 10.0, p0)
    # 文件名完整但调用方摘要已标 partial（例如旧版恢复的 partial 元数据）
    w1 = _window_result(1, 100.0, 10.0, p1,
                        vmaf=VmafSummary(model="m", frames_scored=3,
                                         partial=True, parse_status="partial"))
    vmaf, ssim, worst, low, stats = quality.aggregate_windows(
        [w0, w1], 30.0, n_subsample=5, model="m")
    assert vmaf.frames_scored == 3
    assert vmaf.mean == pytest.approx(80.0)
    assert worst and worst[0].frame_num == 15
    # 只剩首尾边界帧时 worst 为空，不把边界效应混入全局排行
    w_only = _window_result(0, 0.0, 10.0, _write(
        tmp_path, "only_edges.json", _json_text([
            (0, _metric(90.0)), (30, _metric(70.0)),
        ])))
    vmaf2, _ssim2, worst2, _low2, _stats2 = quality.aggregate_windows(
        [w_only], 30.0, n_subsample=5, model="m")
    assert vmaf2.frames_scored == 2
    assert worst2 == []


def test_aggregate_windows_duplicate_anomaly_not_global(tmp_path):
    p_ok = _write(tmp_path, "ok.json", _json_text([
        (0, _metric(90.0)), (15, _metric(80.0)), (30, _metric(70.0)),
    ]))
    p_dup = _write(tmp_path, "dup.json", json.dumps({
        "version": "v", "fps": 10.0,
        "frames": [
            {"frameNum": 0, "metrics": {"vmaf": 90.0}},
            {"frameNum": 0, "metrics": {"vmaf": 10.0}},
            {"frameNum": 15, "metrics": {"vmaf": 20.0}},
            {"frameNum": 30, "metrics": {"vmaf": 30.0}},
        ],
        "pooled_metrics": {"vmaf": {"mean": 50.0}},
    }))
    w_ok = _window_result(0, 0.0, 10.0, p_ok)
    w_dup = _window_result(1, 100.0, 10.0, p_dup)
    vmaf, _ssim, worst, _low, stats = quality.aggregate_windows(
        [w_ok, w_dup], 30.0, n_subsample=5, model="m")
    assert vmaf.frames_scored == 3
    assert vmaf.mean == pytest.approx(80.0)
    assert stats["total_frames"] == 3
    assert worst[0].frame_num == 15


# ============================================================ 真实样本只读核对
def test_sample_batch_readonly_regression():
    batch = (Path(__file__).resolve().parent.parent
             / "data" / "quality" / "20261230-033749")
    if not (batch / "win_0.json").is_file():
        pytest.skip("指定样本批次不存在，跳过只读回归")
    report = json.loads((batch / "report.json").read_text(encoding="utf-8"))
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    logs = []
    window_results = []
    for i in range(22):
        log = qr.parse_vmaf_file(batch / f"win_{i}.json")
        assert log.status == qr.STATUS_COMPLETE
        meta = json.loads((batch / f"win_{i}.meta.json").read_text(encoding="utf-8"))
        rep_entry = (report["windows"][i]
                     if i < len(report.get("windows", [])) else None)
        plan_entry = (plan["windows"][i]
                      if i < len(plan.get("windows", [])) else None)
        qr.merge_window_metadata(
            log, index=i, meta=meta, report_entry=rep_entry,
            plan_entry=plan_entry, report_video_fps=(
                report["precheck"]["ref"].get("avg_frame_rate") or "60/1"),
            plan_subsample=plan.get("n_subsample"))
        qr.attach_ssim(log, qr.parse_ssim_file(batch / f"win_{i}_ssim.log"))
        logs.append(log)
        ssim_meta = meta.get("ssim") or {}
        window_results.append(WindowResult(
            index=i, start_s=log.start_s, dur_s=log.dur_s, refine=log.refine,
            verdict="ok", raw_vmaf_path=str(batch / f"win_{i}.json"),
            vmaf=VmafSummary(model="version=vmaf_v0.6.1", n_subsample=5,
                             frames_scored=len(log.frames), mean=0.0),
            ssim=SsimSummary(**ssim_meta) if ssim_meta else None))
    refine_indices = [log.index for log in logs if log.refine]
    assert refine_indices == [20, 21]
    assert logs[20].refine_source == "meta.refine"
    eligible = qr.select_global_windows(logs)
    assert len(eligible) == 20
    assert sum(len(log.frames) for log in eligible) == 4820
    global_stats = qr.global_basic_stats(logs)
    assert global_stats["metrics"]["vmaf"]["n"] == 4820
    assert global_stats["metrics"]["vmaf"]["mean"] == pytest.approx(
        95.91448864522822, rel=1e-12)
    assert global_stats["metrics"]["psnr_y"]["mean"] == pytest.approx(
        42.73109334439834, rel=1e-12)
    # win20 静帧 31/241，首尾边界正确
    w20 = logs[20]
    statics = [fr.frame_num for fr in w20.frames if fr.static_or_black]
    assert len(statics) == 31
    assert statics[0] == 325 and statics[-1] == 475
    assert w20.frames[0].boundary == "start"
    assert w20.frames[-1].boundary == "end"
    # libvmaf 处理 fps 与片源 fps 分离
    assert logs[0].libvmaf_fps == pytest.approx(110.27)
    assert float(logs[0].video_fps) == pytest.approx(60.0)
    assert logs[0].subsample == 5
    assert logs[0].points_per_second_1s == 12
    # SSIM 对齐：win0 n:1..241 对到 frameNum 0..240，只并抽样点
    join0 = logs[0].ssim_join
    assert join0 is not None and join0.n_base == 1
    assert join0.matched == 241
    assert join0.only_vmaf == 0
    # 兼容层输出与正确均匀全局一致，worst 排除边界与 refine
    vmaf, ssim, worst, low, stats = quality.aggregate_windows(
        window_results, 60.0, n_subsample=5, model="version=vmaf_v0.6.1")
    assert vmaf.frames_scored == 4820
    assert vmaf.mean == pytest.approx(95.91448864522822, rel=1e-12)
    assert vmaf.psnr_y_mean == pytest.approx(42.73109334439834, rel=1e-12)
    assert ssim is not None and ssim.frames == 20 * 1201
    assert stats["total_frames"] == 4820
    assert worst and (worst[0].frame_num, round(worst[0].score, 6)) == (
        505, 70.137758)


# ============================================================ B 阶段测试工具
def _make_log(tmp_path, index, frames, *, start_s=0.0, dur_s=120.0,
              video_fps="60/1", subsample=5, refine=False, pooled="default"):
    """用合成 JSON 建 complete/partial 日志并补齐 B 阶段所需 metadata。"""
    text = _json_text(frames, pooled=pooled)
    log = qr.parse_vmaf_file(_write(tmp_path, f"win_{index}.json", text))
    log.index = index
    log.start_s = float(start_s)
    log.dur_s = float(dur_s)
    log.video_fps = qr.parse_rational(video_fps) or qr.DEFAULT_VIDEO_FPS
    log.subsample = int(subsample)
    log.refine = bool(refine)
    log.refine_source = "test"
    qr.apply_frame_flags(log, static_psnr=qr.DEFAULT_STATIC_PSNR,
                         normal_motion2=qr.DEFAULT_NORMAL_MOTION2)
    return log


def _normal_frame(n, *, vmaf=96.0, psnr=36.0, adm=0.965, vif=0.54,
                  motion2=5.0, sad=0.5):
    return (n, _metric(vmaf, psnr_y=psnr, motion2=motion2, sad=sad,
                       adm2=adm, vif0=vif))


def _neighbor_window_frames(target_metric, *, target_num=300,
                            low_comparator_vmaf=None):
    """带正常运动参考分布与近邻对照的窗口；target 为低运动低分帧。"""
    frames = [_normal_frame(0, psnr=30.0)]
    far_psnr = [34.0, 34.5, 35.0, 35.5, 36.0, 36.5, 37.0, 37.5]
    far_adm = [0.940, 0.946, 0.952, 0.958, 0.964, 0.970, 0.976, 0.982]
    far_vif = [0.50, 0.51, 0.52, 0.53, 0.54, 0.55, 0.56, 0.57]
    far_sad = [0.1, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    for i, n in enumerate(range(40, 200, 20)):
        frames.append(_normal_frame(
            n, psnr=far_psnr[i], adm=far_adm[i], vif=far_vif[i],
            sad=far_sad[i]))
    near = [(280, 35.2), (290, 35.6), (295, 36.0),
            (305, 36.4), (310, 35.8), (320, 36.2)]
    for n, psnr in near:
        vmaf = 96.0
        if low_comparator_vmaf is not None and n == 305:
            vmaf = low_comparator_vmaf
        frames.append(_normal_frame(
            n, vmaf=vmaf, psnr=psnr, adm=0.965, vif=0.54))
    frames.append((target_num, target_metric))
    frames.append(_normal_frame(600, psnr=30.0))
    return frames


# ============================================================ 7.1 运动分桶
def test_motion_buckets_coarse_fine_boundary_shares_and_metrics(tmp_path):
    values = [0.0, 0.299, 0.3, 0.999, 1.0, 4.999, 5.0, 14.999, 15.0, 20.0]
    frames = []
    for i, m in enumerate(values):
        frames.append((i * 5, _metric(
            90.0 + i, psnr_y=30.0 + i, motion2=m,
            adm2=0.90 + i * 0.005, vif0=0.50 + i * 0.01)))
    log = _make_log(tmp_path, 0, frames)
    # 附加 SSIM（按 1-based n=frameNum+1 对齐）
    ssim_text = "\n".join(
        f"n:{i * 5 + 1} Y:0.9 U:0.9 V:0.9 All:{0.80 + i * 0.01:.4f}"
        for i in range(10)) + "\n"
    qr.attach_ssim(log, qr.parse_ssim_text(ssim_text))
    stats = qr.motion_bucket_stats(log.frames)
    assert stats["n_total"] == 10
    assert stats["n_missing_motion2"] == 0
    assert stats["metrics_present"] == [
        "vmaf", "psnr_y", "integer_adm2", "integer_vif_scale0", "ssim_all"]
    coarse = {b["key"]: b for b in stats["coarse"]}
    assert coarse["lt_1_0"]["n"] == 4
    assert coarse["lt_1_0"]["share"] == pytest.approx(0.4)
    assert coarse["ge_1_0"]["n"] == 6
    assert coarse["ge_1_0"]["share"] == pytest.approx(0.6)
    fine = {b["key"]: b for b in stats["fine"]}
    assert [fine[k]["n"] for k in (
        "0_0_lt_0_3", "0_3_lt_1_0", "1_0_lt_5_0",
        "5_0_lt_15_0", "ge_15_0")] == [2, 2, 2, 2, 2]
    assert all(fine[k]["share"] == pytest.approx(0.2) for k in fine)
    first = fine["0_0_lt_0_3"]["metrics"]
    assert first["vmaf"]["mean"] == pytest.approx(90.5)
    assert first["vmaf"]["min"] == pytest.approx(90.0)
    assert first["vmaf"]["p5"] == pytest.approx(90.0)
    assert first["vmaf"]["harmonic_mean"] == pytest.approx(
        2 / (1 / 90.0 + 1 / 91.0))
    assert first["ssim_all"]["mean"] == pytest.approx(0.805)
    assert fine["ge_15_0"]["metrics"]["psnr_y"]["min"] == pytest.approx(38.0)


def test_global_motion_buckets_exclude_refine_and_partial(tmp_path):
    g = _make_log(tmp_path, 0, [
        (0, _metric(90, psnr_y=30, motion2=5.0)),
        (5, _metric(91, psnr_y=31, motion2=0.1)),
    ])
    r = _make_log(tmp_path, 20, [
        (0, _metric(80, psnr_y=30, motion2=0.0)),
        (5, _metric(81, psnr_y=31, motion2=0.2)),
    ], refine=True)
    p = _make_log(tmp_path, 1, [
        (0, _metric(70, psnr_y=30, motion2=0.0)),
        (5, _metric(71, psnr_y=31, motion2=20.0)),
    ], pooled=None)
    assert p.status == qr.STATUS_PARTIAL
    out = qr.global_motion_buckets([g, r, p])
    assert out["eligible_window_indices"] == [0]
    assert out["global"]["n_total"] == 2
    coarse = {b["key"]: b["n"] for b in out["global"]["coarse"]}
    assert coarse == {"lt_1_0": 1, "ge_1_0": 1}
    assert len(out["refine_local"]) == 1
    assert out["refine_local"][0]["window_index"] == 20
    assert out["refine_local"][0]["refine"] is True
    assert out["refine_local"][0]["stats"]["n_total"] == 2
    assert any(e["window_index"] == 1 and e["status"] == "partial"
               for e in out["excluded"])
    assert any(e["window_index"] == 20 and "refine" in e["reason"]
               for e in out["excluded"])


# ============================================================ 7.2 重复方向 / 切镜
def test_repeat_direction_forward_backward_unclassified_and_config(
        tmp_path):
    frames = [
        (0, _metric(95, psnr_y=30, motion2=0.1, sad=0.1)),   # boundary
        (5, _metric(95, psnr_y=60, motion2=0.1, sad=0.1)),   # static
        (10, _metric(95, psnr_y=30, motion2=0.3, sad=0.1)),  # motion >= .3
        (15, _metric(95, psnr_y=30, motion2=0.1, sad=0.1)),  # forward
        (30, _metric(95, psnr_y=30, motion2=0.1, sad=0.3)),  # unclassified
        (45, _metric(95, psnr_y=30, motion2=0.1, sad=1.0)),  # backward
        (60, _metric(95, psnr_y=30, motion2=0.1, sad=0.9)),  # unclassified
        (75, _metric(95, psnr_y=30, motion2=0.1)),           # missing sad
        (90, _metric(95, psnr_y=30, motion2=5.0, sad=0.1)),
        (95, _metric(95, psnr_y=30, motion2=5.0, sad=0.1)),  # boundary end
    ]
    log = _make_log(tmp_path, 0, frames)
    out = qr.repeat_direction_analysis(log.frames)
    assert out["forward_repeat_suspect_frames"] == [15]
    assert out["backward_repeat_suspect_frames"] == [45]
    assert out["low_motion_unclassified_frames"] == [30, 60, 75]
    by_num = {d["frame_num"]: d for d in out["details"]}
    assert by_num[75]["reason"] == "missing_motion_sad_score"
    assert out["thresholds"]["repeat_motion2"] == pytest.approx(0.3)
    # 可配置阈值：改变 sad 高位与 near-zero 边界
    cfg = qr.DiagConfig(repeat_sad_near_zero=0.2,
                        repeat_sad_high=0.8)
    out2 = qr.repeat_direction_analysis(log.frames, cfg)
    assert out2["forward_repeat_suspect_frames"] == [15]
    assert out2["backward_repeat_suspect_frames"] == [45, 60]
    # 可配置 repeat_motion2：motion2=0.3 也进入低运动分类
    cfg3 = qr.DiagConfig(repeat_motion2=0.5)
    label, _reason = qr.classify_repeat_frame(log.frames[2], cfg3)
    assert label == "forward_repeat_suspect"


def test_sad_spike_robust_threshold_prev_next_and_config(tmp_path):
    sad_values = [0.0, 0.2, 0.1, 10.0, 0.3, 0.0, 0.2, 0.1]
    frames = [
        (5 * i, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=sad))
        for i, sad in enumerate(sad_values)
    ]
    log = _make_log(tmp_path, 0, frames)
    out = qr.sad_spike_analysis(log.frames)
    assert out["q1"] == pytest.approx(0.0)
    assert out["q3"] == pytest.approx(0.2)
    assert out["iqr"] == pytest.approx(0.2)
    assert out["threshold"] == pytest.approx(1.0)
    assert out["spike_frame_nums"] == [15]
    spike = out["spikes"][0]
    assert spike["sad"] == pytest.approx(10.0)
    assert spike["threshold"] == pytest.approx(1.0)
    assert spike["prev"]["frame_num"] == 10
    assert spike["prev"]["motion_sad_score"] == pytest.approx(0.1)
    assert spike["next"]["frame_num"] == 20
    assert spike["next"]["motion_sad_score"] == pytest.approx(0.3)
    # 可配置 robust IQR 乘数：阈值抬高后不误报
    cfg = qr.DiagConfig(spike_iqr_mult=100.0)
    out2 = qr.sad_spike_analysis(log.frames, cfg)
    assert out2["threshold"] == pytest.approx(0.2 + 100 * 0.2)
    assert out2["spike_frame_nums"] == []


# ============================================================ 7.3 间距周期
def _periodicity_frames(hit_nums, *, last_num=None):
    hits = set(hit_nums)
    if last_num is None:
        last_num = max(hit_nums) + 5
    frames = []
    for n in sorted({0, last_num, *hit_nums}):
        if n in hits:
            frames.append((n, _metric(90.0, psnr_y=30.0,
                                      motion2=0.1, sad=0.1)))
        else:
            frames.append((n, _metric(95.0, psnr_y=30.0,
                                      motion2=5.0, sad=10.0)))
    return frames


def test_periodicity_15_frame_candidate_and_insufficient_evidence(tmp_path):
    log_ok = _make_log(tmp_path, 0, _periodicity_frames([5, 20, 35, 50]))
    out = qr.periodicity_analysis(log_ok.frames)
    assert out["hit_frames"] == [5, 20, 35, 50]
    assert out["hit_count"] == 4
    assert out["intervals"] == [15, 15, 15]
    assert out["distribution"] == [
        {"interval": 15, "count": 3, "share": pytest.approx(1.0)}]
    assert out["mode_interval"] == 15
    assert out["mode_count"] == 3
    assert out["mode_ratio"] == pytest.approx(1.0)
    assert out["periodic_candidate"] is True
    assert out["thresholds"]["min_hits"] == 4

    # 命中点不足 4（即使间隔完全一致也不宣称周期）
    log_short = _make_log(tmp_path, 1, _periodicity_frames([5, 20, 35]))
    out_short = qr.periodicity_analysis(log_short.frames)
    assert out_short["hit_count"] == 3
    assert out_short["mode_interval"] == 15
    assert out_short["mode_count"] == 2
    assert out_short["periodic_candidate"] is False

    # 众数次数不足 3
    log_two = _make_log(tmp_path, 2,
                        _periodicity_frames([5, 20, 35, 45]))
    out_two = qr.periodicity_analysis(log_two.frames)
    assert out_two["hit_count"] == 4
    assert out_two["mode_interval"] == 15
    assert out_two["mode_count"] == 2
    assert out_two["periodic_candidate"] is False

    # 众数次数够 3 但占比 3/8=37.5% < 40%
    log_low_ratio = _make_log(
        tmp_path, 3,
        _periodicity_frames([5, 20, 35, 50, 60, 70, 90, 115, 145],
                            last_num=150))
    out_ratio = qr.periodicity_analysis(log_low_ratio.frames)
    assert out_ratio["intervals"] == [15, 15, 15, 10, 10, 20, 25, 30]
    assert out_ratio["mode_interval"] == 15
    assert out_ratio["mode_count"] == 3
    assert out_ratio["mode_ratio"] == pytest.approx(3 / 8)
    assert out_ratio["periodic_candidate"] is False
    assert [d["interval"] for d in out_ratio["top_k"]][0] == 15


def test_batch_periodicity_does_not_cross_windows(tmp_path):
    w0 = _make_log(tmp_path, 0, _periodicity_frames([5, 20]))
    w1 = _make_log(tmp_path, 1, _periodicity_frames([5, 20]))
    out = qr.batch_periodicity([w0, w1])
    assert [x["window_index"] for x in out] == [0, 1]
    for entry in out:
        assert entry["hit_count"] == 2
        assert entry["intervals"] == [15]
        assert entry["periodic_candidate"] is False


# ============================================================ 7.4 邻帧对照
def test_find_neighbors_limit_radius_similarity_and_sort(tmp_path):
    frames = [_normal_frame(100, vmaf=95, psnr=35, adm=0.96, vif=0.54)]
    # 12 个合法且距离递增的对照，最近 8 个应入选
    for i, n in enumerate(range(305, 365, 5)):
        frames.append(_normal_frame(
            n, vmaf=94.0 + i * 0.1, psnr=35.0, adm=0.96, vif=0.54))
    # 距离 80 源帧：60fps 下 1.25s=75 帧，超出半径，默认应排除
    frames.append(_normal_frame(
        380, vmaf=99, psnr=35.0, adm=0.96, vif=0.54))
    # 只有一个指标相似（psnr），不得作为有效对照
    frames.append(_normal_frame(
        295, vmaf=99, psnr=35.0, adm=0.70, vif=0.20))
    frames.append(_normal_frame(500, vmaf=95, psnr=35, adm=0.96, vif=0.54))
    target = (300, _metric(80, psnr_y=35.0, motion2=0.1, sad=0.1,
                           adm2=0.96, vif0=0.54))
    frames.append(target)
    log = _make_log(tmp_path, 0, frames)
    target_fr = next(fr for fr in log.frames if fr.frame_num == 300)
    out = qr.find_neighbors(target_fr, log.frames, Fraction(60, 1))
    assert out["radius_frames"] == pytest.approx(75.0)
    assert out["comparator_count"] == 8
    assert out["comparator_frames"] == [
        305, 310, 315, 320, 325, 330, 335, 340]
    assert 380 not in out["comparator_frames"]
    assert 295 not in out["comparator_frames"]
    assert all(c["similarity_count"] >= 2 for c in out["comparators"])
    assert out["insufficient_neighbor_evidence"] is False
    # 30fps 时半径 37.5 源帧，距离 40 的候选排除
    out30 = qr.find_neighbors(target_fr, log.frames, Fraction(30, 1))
    assert out30["radius_frames"] == pytest.approx(37.5)
    assert out30["comparator_frames"] == [305, 310, 315, 320, 325, 330, 335]


def test_attribution_pure_motion_zero_penalty_and_baseline_separate(
        tmp_path):
    target = _metric(80.0, psnr_y=35.5, motion2=0.1, sad=0.1,
                     adm2=0.965, vif0=0.54)
    log = _make_log(tmp_path, 0,
                    _neighbor_window_frames(target))
    diag = qr.analyze_window_diagnostics(log)
    entry = next(e for e in diag["frames"] if e["frame_num"] == 300)
    attr = entry["attribution"]
    assert attr["primary_label"] == "pure_motion_zero_penalty"
    assert "forward_repeat_suspect" in attr["secondary_flags"]
    nb = attr["neighbors"]
    assert nb["insufficient_neighbor_evidence"] is False
    assert nb["normal_motion_min"] == pytest.approx(96.0)
    assert nb["normal_motion_median"] == pytest.approx(96.0)
    assert nb["observed_min"] == pytest.approx(80.0)
    assert nb["motion_penalty_delta"] == pytest.approx(16.0)
    assert nb["normal_motion_min"] != nb["observed_min"]
    assert [c["frame_num"] for c in nb["comparators"]] == [
        295, 305, 290, 310, 280, 320]
    # 公开 robust 规则与参考分布
    rule = diag["normal_motion_reference"]["rule"]
    assert rule["mad_scale"] == pytest.approx(1.4826)
    assert rule["robust_sigma"] == pytest.approx(3.0)
    ref_psnr = diag["normal_motion_reference"]["metrics"]["psnr_y"]
    assert ref_psnr["robust_low"] == pytest.approx(
        ref_psnr["median"]
        - qr.DEFAULT_ROBUST_SIGMA * qr.DEFAULT_MAD_SCALE * ref_psnr["mad"])
    # 正常运动帧本身不命中低 motion
    assert entry["repeat_label"] == "forward_repeat_suspect"


def test_attribution_double_overlay_low_comparator_and_pixel_drop(tmp_path):
    # A：对照中已有真实低分正常运动帧（VMAF<93）→ double_overlay
    target = _metric(70.0, psnr_y=35.5, motion2=0.1, sad=0.1,
                     adm2=0.965, vif0=0.54)
    log = _make_log(tmp_path, 0, _neighbor_window_frames(
        target, low_comparator_vmaf=88.0))
    diag = qr.analyze_window_diagnostics(log)
    entry = next(e for e in diag["frames"] if e["frame_num"] == 300)
    attr = entry["attribution"]
    assert attr["primary_label"] == "double_overlay"
    assert "forward_repeat_suspect" in attr["secondary_flags"]
    nb = attr["neighbors"]
    assert nb["normal_motion_min"] == pytest.approx(88.0)
    assert nb["observed_min"] == pytest.approx(70.0)
    assert nb["normal_motion_min"] != nb["observed_min"]

    # B：对照全为高分，但像素明显低于对照中位数（psnr 容差 2.5 dB）
    target_drop = _metric(70.0, psnr_y=29.0, motion2=0.1, sad=0.1,
                          adm2=0.965, vif0=0.54)
    log2 = _make_log(tmp_path, 1, _neighbor_window_frames(target_drop))
    diag2 = qr.analyze_window_diagnostics(log2)
    entry2 = next(e for e in diag2["frames"] if e["frame_num"] == 300)
    attr2 = entry2["attribution"]
    assert attr2["primary_label"] == "double_overlay"
    assert "psnr_y" in attr2["comparator_pixel_drop"]
    assert attr2["neighbors"]["insufficient_neighbor_evidence"] is False


def test_attribution_five_labels_and_insufficient_neighbor_fallback(
        tmp_path):
    # 1) 低运动无有效对照 → low_motion_unresolved + insufficient 副标
    no_neighbor_log = _make_log(tmp_path, 0, [
        (0, _metric(95, psnr_y=30, motion2=5.0, sad=20.0)),
        (300, _metric(80, psnr_y=30, motion2=0.1, sad=0.5,
                      adm2=0.96, vif0=0.54)),
        (600, _metric(95, psnr_y=30, motion2=5.0, sad=20.0)),
    ])
    diag = qr.analyze_window_diagnostics(no_neighbor_log)
    entry = next(e for e in diag["frames"] if e["frame_num"] == 300)
    attr = entry["attribution"]
    assert attr["primary_label"] == "low_motion_unresolved"
    assert "insufficient_neighbor_evidence" in attr["secondary_flags"]
    assert "low_motion_unclassified" in attr["secondary_flags"]
    assert attr["neighbors"]["normal_motion_min"] is None
    assert attr["neighbors"]["motion_penalty_delta"] is None
    assert attr["neighbors"]["observed_min"] == pytest.approx(80.0)

    # 2) motion2 在 [0.3, 1.0) → low_motion_unresolved
    moderate_log = _make_log(tmp_path, 1, [
        (0, _metric(95, psnr_y=30, motion2=5.0, sad=20.0)),
        (300, _metric(80, psnr_y=30, motion2=0.6, sad=0.1,
                      adm2=0.96, vif0=0.54)),
        (600, _metric(95, psnr_y=30, motion2=5.0, sad=20.0)),
    ])
    diag_m = qr.analyze_window_diagnostics(moderate_log)
    attr_m = next(e for e in diag_m["frames"]
                  if e["frame_num"] == 300)["attribution"]
    assert attr_m["primary_label"] == "low_motion_unresolved"
    assert attr_m["repeat_label"] is None

    # 3) 正常运动且 >=2 项像素明显低于同窗参考 → true_compression_candidate
    comp_frames = [_normal_frame(0, psnr=30.0)]
    high_psnr = [41.0, 40.0, 41.5, 40.5, 41.0, 40.0, 40.8]
    high_adm = [0.960, 0.965, 0.962, 0.964, 0.963, 0.961, 0.966]
    high_vif = [0.550, 0.552, 0.548, 0.556, 0.550, 0.545, 0.553]
    for i, n in enumerate(range(100, 240, 20)):
        comp_frames.append(_normal_frame(
            n, vmaf=95.0, psnr=high_psnr[i],
            adm=high_adm[i], vif=high_vif[i]))
    comp_frames.append(_normal_frame(
        300, vmaf=60.0, psnr=25.0, adm=0.85, vif=0.30))
    comp_frames.append(_normal_frame(600, psnr=30.0))
    comp_log = _make_log(tmp_path, 2, comp_frames)
    diag_c = qr.analyze_window_diagnostics(comp_log)
    attr_c = next(e for e in diag_c["frames"]
                  if e["frame_num"] == 300)["attribution"]
    assert attr_c["primary_label"] == "true_compression_candidate"
    assert attr_c["pixel_flags"]["below_reference_count"] >= 2

    # 4) 正常运动但只有 1 项像素低于参考 → normal_motion_unresolved
    target_one_low = _metric(80.0, psnr_y=30.0, motion2=5.0, sad=0.5,
                             adm2=0.965, vif0=0.54)
    log_n = _make_log(tmp_path, 3, _neighbor_window_frames(
        target_one_low, target_num=300))
    diag_n = qr.analyze_window_diagnostics(log_n)
    attr_n = next(e for e in diag_n["frames"]
                  if e["frame_num"] == 300)["attribution"]
    assert attr_n["primary_label"] == "normal_motion_unresolved"

    # 5) 低运动且像素明显大幅下跌（对照仍高分）→ double_overlay
    # 已在上一个测试覆盖；这里补充纯低运动但 sad>=1 的后向副标可并存
    target_back = _metric(80.0, psnr_y=35.5, motion2=0.1, sad=1.5,
                          adm2=0.965, vif0=0.54)
    log_b = _make_log(tmp_path, 4, _neighbor_window_frames(target_back))
    diag_b = qr.analyze_window_diagnostics(log_b)
    attr_b = next(e for e in diag_b["frames"]
                  if e["frame_num"] == 300)["attribution"]
    assert attr_b["primary_label"] == "pure_motion_zero_penalty"
    assert "backward_repeat_suspect" in attr_b["secondary_flags"]


def test_attribution_boundary_and_scene_change_priority_multilabel(
        tmp_path):
    # 边界优先于切镜/低运动：frame 0 同时为边界、SAD spike、低运动低分
    frames = [
        (0, _metric(70.0, psnr_y=30.0, motion2=0.1, sad=10.0,
                    adm2=0.96, vif0=0.54)),
    ]
    for n in range(5, 40, 5):
        frames.append((n, _metric(95.0, psnr_y=30.0, motion2=5.0,
                                  sad=0.1, adm2=0.96, vif0=0.54)))
    log = _make_log(tmp_path, 0, frames)
    diag = qr.analyze_window_diagnostics(log)
    attr0 = next(e for e in diag["frames"]
                 if e["frame_num"] == 0)["attribution"]
    assert attr0["primary_label"] == "window_boundary"
    assert "window_boundary_start" in attr0["secondary_flags"]
    assert "scene_change" in attr0["secondary_flags"]
    assert "backward_repeat_suspect" not in attr0["secondary_flags"]

    # 非边界 SAD spike：primary=scene_change，同时可并存 backward_repeat_suspect
    frames2 = [(0, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=0.1,
                           adm2=0.96, vif0=0.54))]
    for n in (5, 10):
        frames2.append((n, _metric(95.0, psnr_y=30.0, motion2=5.0,
                                   sad=0.1, adm2=0.96, vif0=0.54)))
    frames2.append((15, _metric(70.0, psnr_y=30.0, motion2=0.1, sad=10.0,
                                adm2=0.96, vif0=0.54)))
    for n in (20, 25, 30, 35):
        frames2.append((n, _metric(95.0, psnr_y=30.0, motion2=5.0,
                                   sad=0.1, adm2=0.96, vif0=0.54)))
    frames2.append((40, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=0.1,
                                adm2=0.96, vif0=0.54)))
    log2 = _make_log(tmp_path, 1, frames2)
    diag2 = qr.analyze_window_diagnostics(log2)
    entry = next(e for e in diag2["frames"] if e["frame_num"] == 15)
    assert entry["scene_change"] is True
    attr = entry["attribution"]
    assert attr["primary_label"] == "scene_change"
    assert "scene_change" in attr["secondary_flags"]
    assert "backward_repeat_suspect" in attr["secondary_flags"]


# ============================================================ 8 连续低分事件
def test_low_event_single_point_duration_fields_and_csv_row(tmp_path):
    frames = [
        (0, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=20.0)),
        (30, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=20.0)),
        (60, _metric(80.0, psnr_y=30.0, motion2=5.0, sad=20.0,
                     adm2=0.96, vif0=0.54)),
        (65, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=20.0)),
        (120, _metric(95.0, psnr_y=30.0, motion2=5.0, sad=20.0)),
    ]
    log = _make_log(tmp_path, 0, frames, start_s=100.0, dur_s=10.0)
    res = qr.build_low_events([log])
    assert res["sort_by"] == "qbve"
    assert res["event_threshold"] == pytest.approx(93.0)
    assert res["global_event_count"] == 1
    ev = res["global_events"][0]
    assert ev["window_index"] == 0
    assert ev["scope"] == "global_uniform"
    assert ev["is_refine"] is False
    assert ev["global_eligible"] is True
    assert ev["start_s"] == pytest.approx(100.0 + 60 / 60.0)
    assert ev["end_s"] == pytest.approx(100.0 + 60 / 60.0)
    assert ev["span_s"] == pytest.approx(0.0)
    assert ev["duration_s"] == pytest.approx(5 / 60.0)
    assert ev["frame_start"] == 60 and ev["frame_end"] == 60
    assert ev["sample_count"] == 1
    assert ev["min_vmaf"] == pytest.approx(80.0)
    assert ev["observed_min"] == pytest.approx(80.0)
    assert ev["worst_frame_num"] == 60
    assert ev["qbve"][93.0] == pytest.approx(169.0)
    assert ev["qbve"][85.0] == pytest.approx(25.0)
    assert ev["qbve"][72.0] == pytest.approx(0.0)
    assert "rolling_1s_at_min" in ev and "rolling_1s_min" in ev
    assert ev["rolling_1s_at_min"] is not None
    assert ev["rolling_1s_min"] is not None
    assert ev["normal_motion_min"] is None or isinstance(
        ev["normal_motion_min"], float)
    assert "normal_motion_median" in ev
    assert "motion_penalty_delta" in ev
    assert "primary_label" in ev and "secondary_flags" in ev
    assert "comparator_frames" in ev and "evidence_frames" in ev
    assert "forward_repeat_suspect_count" in ev
    assert "backward_repeat_suspect_count" in ev
    assert "motion2" in ev and "motion_sad" in ev
    assert "metric_means" in ev and "metric_mins" in ev
    rows = qr.events_csv_rows(res)
    assert len(rows) == 1
    row = rows[0]
    assert row["event_id"] == ev["event_id"]
    assert row["scope"] == "global_uniform"
    assert row["current_sort_by"] == "qbve"
    assert row["qbve_93"] == pytest.approx(169.0)
    assert row["span_s"] == pytest.approx(0.0)


def test_low_event_breaks_on_nonlow_and_on_gap_not_cross_window(tmp_path):
    # 非低分点切断
    frames_break = [
        (0, _metric(95.0)), (50, _metric(90.0)), (55, _metric(91.0)),
        (60, _metric(94.0)), (65, _metric(88.0)), (70, _metric(95.0)),
        (100, _metric(95.0)),
    ]
    log_break = _make_log(tmp_path, 0, frames_break)
    evs = qr.build_low_events([log_break])["global_events"]
    assert sorted((e["frame_start"], e["frame_end"]) for e in evs) == [
        (50, 55), (65, 65)]
    assert sorted(e["min_vmaf"] for e in evs) == pytest.approx(
        [88.0, 90.0])

    # 时间间隔 > 2.5×该窗正间隔中位数（中位数 5，阈值 12.5）→ 切断
    frames_gap = [(0, _metric(95.0))]
    for n in (5, 10, 15, 20, 25, 30):
        frames_gap.append((n, _metric(95.0)))
    frames_gap.extend([(50, _metric(90.0)), (55, _metric(91.0)),
                       (100, _metric(88.0)), (105, _metric(95.0))])
    log_gap = _make_log(tmp_path, 1, frames_gap)
    evs_gap = qr.build_low_events([log_gap])["global_events"]
    assert sorted((e["frame_start"], e["frame_end"]) for e in evs_gap) == [
        (50, 55), (100, 100)]

    # 不跨窗口、不混 uniform / refine、不吃 partial（即使时间完全相邻）
    w0 = _make_log(tmp_path, 2, [
        (0, _metric(95.0)), (55, _metric(80.0)), (60, _metric(95.0)),
        (100, _metric(95.0)),
    ], start_s=0.0, dur_s=10.0)
    w1 = _make_log(tmp_path, 3, [
        (0, _metric(95.0)), (5, _metric(82.0)), (10, _metric(95.0)),
        (100, _metric(95.0)),
    ], start_s=10.0, dur_s=10.0)
    wr = _make_log(tmp_path, 20, [
        (0, _metric(95.0)), (55, _metric(70.0)), (60, _metric(95.0)),
        (100, _metric(95.0)),
    ], start_s=0.0, dur_s=10.0, refine=True)
    wp = _make_log(tmp_path, 4, [
        (0, _metric(95.0)), (55, _metric(10.0)), (60, _metric(95.0)),
        (100, _metric(95.0)),
    ], start_s=0.0, dur_s=10.0, pooled=None)
    assert wp.status == qr.STATUS_PARTIAL
    res = qr.build_low_events([w0, w1, wr, wp])
    assert res["global_window_indices"] == [2, 3]
    assert res["refine_window_indices"] == [20]
    assert res["global_event_count"] == 2
    assert [e["window_index"] for e in res["global_events"]] == [2, 3]
    assert all(e["is_refine"] is False for e in res["global_events"])
    assert res["refine_local"][0]["window_index"] == 20
    rev = res["refine_local"][0]["events"][0]
    assert rev["scope"] == "refine_local"
    assert rev["is_refine"] is True
    assert rev["global_eligible"] is False
    assert any(e["window_index"] == 4 and e["reason"] == "partial"
               for e in res["excluded_windows"])
    # refine 与全局同时间点不合并，且 CSV 同时包含两类
    rows = qr.events_csv_rows(res)
    assert len(rows) == 3
    assert {r["scope"] for r in rows} == {"global_uniform", "refine_local"}


def test_low_event_four_sorts_tiebreak_top_n_and_duration(tmp_path):
    logs = [
        _make_log(tmp_path, 0, [
            (0, _metric(95.0)), (55, _metric(70.0)),
            (60, _metric(95.0)), (100, _metric(95.0)),
        ], start_s=30.0, dur_s=10.0),  # A: min70, dur 5/60, qbve529
        _make_log(tmp_path, 1, [
            (0, _metric(95.0)), (55, _metric(92.0)), (60, _metric(91.0)),
            (65, _metric(95.0)), (100, _metric(95.0)),
        ], start_s=10.0, dur_s=10.0),  # B: min91, dur 10/60, qbve2.5
        _make_log(tmp_path, 2, [
            (0, _metric(95.0)), (55, _metric(85.0)),
            (60, _metric(95.0)), (100, _metric(95.0)),
        ], start_s=20.0, dur_s=10.0),  # C: min85, dur 5/60, qbve64
    ]
    expected = {
        "qbve": [0, 2, 1],
        "min": [0, 2, 1],
        "duration": [1, 0, 2],
        "time": [1, 2, 0],
    }
    for mode in qr.EVENT_SORT_MODES:
        cfg = qr.DiagConfig(event_sort=mode, event_top_n=2)
        res = qr.build_low_events(logs, cfg)
        assert res["sort_by"] == mode
        assert res["sort_rule"] == qr.EVENT_SORT_RULES[mode]
        assert res["global_sort_by"] == mode
        assert res["global_event_count"] == 3
        assert [e["window_index"] for e in res["global_events"]] == \
            expected[mode]
        assert len(res["global_top_events"]) == 2
        rows = qr.events_csv_rows(res)
        assert len(rows) == 3
        assert all(r["current_sort_by"] == mode for r in rows)
        assert all(r["current_sort_rule"] == qr.EVENT_SORT_RULES[mode]
                   for r in rows)
    # 单点 duration 定义：span=0 时 duration=subsample/video_fps
    a = qr.build_low_events(logs[:1])["global_events"][0]
    assert a["window_index"] == 0
    assert a["span_s"] == pytest.approx(0.0)
    assert a["duration_s"] == pytest.approx(5 / 60.0)
    b = qr.build_low_events([logs[1]])["global_events"][0]
    assert b["span_s"] == pytest.approx(5 / 60.0)
    assert b["duration_s"] == pytest.approx(10 / 60.0)
    # 手工事件验证 qbve 排序破平：最低分升序 → duration 降序 → start 升序
    e1 = {"event_id": "e1", "window_index": 0, "start_s": 5.0,
          "min_vmaf": 80.0, "duration_s": 1.0, "qbve": {93.0: 100.0}}
    e2 = {"event_id": "e2", "window_index": 0, "start_s": 9.0,
          "min_vmaf": 80.0, "duration_s": 2.0, "qbve": {93.0: 100.0}}
    e3 = {"event_id": "e3", "window_index": 0, "start_s": 1.0,
          "min_vmaf": 85.0, "duration_s": 5.0, "qbve": {93.0: 100.0}}
    ordered = qr.sort_low_events([e1, e2, e3], "qbve")
    assert [e["event_id"] for e in ordered] == ["e2", "e1", "e3"]
    # min 排序破平：duration 降序
    e4 = dict(e1, min_vmaf=70.0)
    e5 = dict(e2, min_vmaf=70.0)
    ordered_min = qr.sort_low_events([e4, e5], "min")
    assert [e["event_id"] for e in ordered_min] == ["e2", "e1"]


# ============================================================ 11.2 复核命令
def test_recheck_commands_order_pad_clamp_logs_and_no_overwrite(tmp_path):
    original = _write(tmp_path, "win_0.json", "ORIGINAL")
    out_dir = tmp_path / "recheck_out"
    events = [
        {"event_id": "ev_boundary", "start_s": 100.0, "end_s": 101.0,
         "boundary_only": True, "static_only": False},
        {"event_id": "ev_static", "start_s": 120.0, "end_s": 121.0,
         "boundary_only": False, "static_only": True},
        {"event_id": "ev_zero", "window_index": 0, "scope": "global_uniform",
         "start_s": 0.2, "end_s": 0.2, "min_vmaf": 70.0,
         "primary_label": "double_overlay", "secondary_flags": ["x"],
         "boundary_only": False, "static_only": False},
        {"event_id": "ev_end", "window_index": 1, "scope": "global_uniform",
         "start_s": 4099.8, "end_s": 4099.9, "min_vmaf": 72.0,
         "primary_label": "scene_change", "secondary_flags": [],
         "boundary_only": False, "static_only": False},
        {"event_id": "ev_mid", "window_index": 2, "scope": "global_uniform",
         "start_s": 2000.0, "end_s": 2010.0, "min_vmaf": 75.0,
         "primary_label": "normal_motion_unresolved",
         "secondary_flags": [], "boundary_only": False, "static_only": False},
        {"event_id": "ev_mid_dup", "window_index": 3,
         "scope": "global_uniform", "start_s": 2000.0, "end_s": 2010.0,
         "min_vmaf": 76.0, "primary_label": "normal_motion_unresolved",
         "secondary_flags": [], "boundary_only": False, "static_only": False},
    ]
    dist = r"C:\测试 素材\dist 成片.mp4"
    ref = r"C:\测试 素材\ref 原片.mp4"
    ffmpeg_bin = r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"
    ffprobe_bin = r"C:\Program Files\ffmpeg\bin\ffprobe.exe"
    res = qr.build_recheck_commands(
        {"global_top_events": events},
        video_duration_s=4100.0, dist_path=dist, ref_path=ref,
        output_dir=out_dir, model="version=vmaf_v0.6.1",
        ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin)
    assert res["recommended_cwd"] == str(out_dir)
    assert res["command_count"] == 3
    assert res["merged_candidates"] == 1
    reasons = {s["event_id"]: s["reason"] for s in res["skipped_events"]}
    assert reasons["ev_boundary"] == "boundary_only"
    assert reasons["ev_static"] == "static_only"
    assert reasons["ev_mid_dup"] == "fully_overlapped_merged"
    cmds = res["commands"]
    assert [c["event_id"] for c in cmds] == ["ev_zero", "ev_end", "ev_mid"]
    # pad 1.5s + 两端 clamp 到 [0, 4100]
    assert cmds[0]["start_s"] == pytest.approx(0.0)
    assert cmds[0]["end_s"] == pytest.approx(1.7)
    assert cmds[0]["duration_s"] == pytest.approx(1.7)
    assert cmds[1]["start_s"] == pytest.approx(4098.3)
    assert cmds[1]["end_s"] == pytest.approx(4100.0)
    assert cmds[1]["duration_s"] == pytest.approx(1.7)
    assert cmds[2]["start_s"] == pytest.approx(1998.5)
    assert cmds[2]["end_s"] == pytest.approx(2011.5)
    assert cmds[2]["duration_s"] == pytest.approx(13.0)
    # 每段命令：dist 在前、ref 在后，同 -ss、同 -t，保留 model/psnr/n_subsample=1
    for c in cmds:
        argv = c["vmaf_argv"]
        assert argv[0] == ffmpeg_bin
        i_positions = [i for i, x in enumerate(argv) if x == "-i"]
        assert len(i_positions) == 2
        assert argv[i_positions[0] + 1] == dist
        assert argv[i_positions[1] + 1] == ref
        ss_values = [argv[i + 1] for i, x in enumerate(argv) if x == "-ss"]
        assert len(ss_values) == 2 and ss_values[0] == ss_values[1]
        assert ss_values[0] == f"{c['start_s']:.3f}"
        t_idx = argv.index("-t")
        assert argv[t_idx + 1] == f"{c['duration_s']:.3f}"
        lavfi = argv[argv.index("-lavfi") + 1]
        assert "[0:v][1:v]libvmaf=" in lavfi
        assert ":n_subsample=1:" in lavfi
        assert "model=version=vmaf_v0.6.1" in lavfi
        assert "feature=name=psnr" in lavfi
        assert "framestep" not in c["vmaf_command"].lower()
        assert "framestep" not in lavfi.lower()
        log_name = c["vmaf_log_name"]
        qr.validate_relative_log_name(log_name)
        assert not any(sep in log_name for sep in ("/", "\\", ":"))
        assert not re.fullmatch(r"win_\d+\.json", log_name)
        assert f"log_path={log_name}" in lavfi
        assert dist in c["vmaf_command"] and ref in c["vmaf_command"]
        # Windows 可复制字符串对带空格路径加双引号
        assert f'"{dist}"' in c["vmaf_command"]
        assert f'"{ref}"' in c["vmaf_command"]
        # B 命令：mpdecimate + showinfo，stderr 导向相对新 log
        mp = c["mpdecimate_command"]
        assert "mpdecimate=" in mp and "showinfo" in mp
        assert "2> " in mp and c["mpdecimate_log_name"] in mp
        qr.validate_relative_log_name(c["mpdecimate_log_name"])
        assert c["mpdecimate_log_name"] not in (log_name, "win_0.json")
        # ffprobe 辅助命令检查时间网格，输出重定向到相对 csv log
        assert "frame=pts_time" in c["ffprobe_command"]
        assert c["ffprobe_argv"][c["ffprobe_argv"].index("-read_intervals") + 1] \
            == f"{c['start_s']:.3f}%+{c['duration_s']:.3f}"
        assert "> " in c["ffprobe_command"]
        assert c["ffprobe_pts_log_name"] in c["ffprobe_command"]
        assert c["event_basis"]["event_id"] == c["event_id"]
    # 新 log 独立文件名互不重复；原 win_0.json 内容未变；不创建任何输出文件
    all_logs = [c["vmaf_log_name"] for c in cmds] \
        + [c["mpdecimate_log_name"] for c in cmds] \
        + [c["ffprobe_pts_log_name"] for c in cmds]
    assert len(all_logs) == len(set(all_logs))
    assert original.read_text(encoding="utf-8") == "ORIGINAL"
    assert not out_dir.exists()
    # 空事件返回空命令列表
    empty = qr.build_recheck_commands(
        [], video_duration_s=100.0, dist_path=dist, ref_path=ref,
        output_dir=out_dir)
    assert empty["commands"] == []


# ============================================================ B 真实样本只读回归
def test_sample_batch_b_win20_attribution_events_readonly():
    batch = (Path(__file__).resolve().parent.parent
             / "data" / "quality" / "20261230-033749")
    if not (batch / "win_0.json").is_file():
        pytest.skip("指定样本批次不存在，跳过只读回归")
    report = json.loads((batch / "report.json").read_text(encoding="utf-8"))
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    logs = []
    for i in range(22):
        log = qr.parse_vmaf_file(batch / f"win_{i}.json")
        meta = json.loads(
            (batch / f"win_{i}.meta.json").read_text(encoding="utf-8"))
        qr.merge_window_metadata(
            log, index=i, meta=meta,
            report_entry=(report["windows"][i]
                          if i < len(report.get("windows", [])) else None),
            plan_entry=(plan["windows"][i]
                        if i < len(plan.get("windows", [])) else None),
            report_video_fps=(
                report["precheck"]["ref"].get("avg_frame_rate") or "60/1"),
            plan_subsample=plan.get("n_subsample"))
        logs.append(log)
    w20 = logs[20]
    diag = qr.analyze_window_diagnostics(w20)
    entries = {e["frame_num"]: e for e in diag["frames"]}
    # 三个低谷：double_overlay + forward_repeat_suspect，且不是 scene_change
    for n in (835, 875, 890):
        entry = entries[n]
        attr = entry["attribution"]
        assert entry["is_low_score"] is True
        assert entry["repeat_label"] == "forward_repeat_suspect"
        assert entry["scene_change"] is False
        assert attr["primary_label"] == "double_overlay"
        assert "forward_repeat_suspect" in attr["secondary_flags"]
        assert "scene_change" not in attr["secondary_flags"]
        assert attr["neighbors"]["insufficient_neighbor_evidence"] is False
        assert attr["neighbors"]["normal_motion_min"] is not None
    # 正常运动对照：#840/#870/#880/#905 三点对照并集覆盖；#890 底线 85.094450
    cmp835 = set(entries[835]["attribution"]["neighbors"]["comparator_frames"])
    cmp875 = set(entries[875]["attribution"]["neighbors"]["comparator_frames"])
    cmp890 = set(entries[890]["attribution"]["neighbors"]["comparator_frames"])
    assert 840 in cmp835
    assert 870 in cmp875 and 880 in cmp875
    assert 880 in cmp890 and 905 in cmp890 and 870 in cmp890
    assert {840, 870, 880, 905} <= (cmp835 | cmp875 | cmp890)
    nb890 = entries[890]["attribution"]["neighbors"]
    assert nb890["normal_motion_min"] == pytest.approx(
        85.094450, abs=1e-5)
    assert nb890["observed_min"] == pytest.approx(70.899383, abs=1e-5)
    assert nb890["motion_penalty_delta"] == pytest.approx(
        14.195067, abs=1e-5)
    assert nb890["normal_motion_min"] != nb890["observed_min"]
    c905 = next(c for c in nb890["comparators"] if c["frame_num"] == 905)
    assert c905["vmaf"] == pytest.approx(85.094450, abs=1e-5)
    # 正常运动参考帧 #840 / #870 / #880 / #905 均有实际值
    for n in (840, 870, 880, 905):
        fr = next(f for f in w20.frames if f.frame_num == n)
        assert fr.canonical.get("vmaf") is not None
        assert entries[n]["normal_motion"] is True
    # 周期：win20 命中 48，主众数 15 帧仅 15/47=31.9%，不宣称周期
    per20 = diag["periodicity"]
    assert per20["hit_count"] == 48
    assert per20["mode_interval"] == 15
    assert per20["mode_count"] == 15
    assert per20["mode_ratio"] == pytest.approx(15 / 47)
    assert per20["periodic_candidate"] is False
    # 事件：全局不含 refine 20/21；win20 refine 局部含三个低谷对应事件
    ev_res = qr.build_low_events(logs)
    assert ev_res["sort_by"] == "qbve"
    assert ev_res["sort_rule"] == qr.EVENT_SORT_RULES["qbve"]
    assert 20 not in ev_res["global_window_indices"]
    assert 21 not in ev_res["global_window_indices"]
    assert ev_res["refine_window_indices"] == [20, 21]
    assert all(e["window_index"] not in (20, 21)
               for e in ev_res["global_events"])
    assert all(e["is_refine"] is False and e["global_eligible"] is True
               for e in ev_res["global_events"])
    block20 = next(b for b in ev_res["refine_local"]
                   if b["window_index"] == 20)
    assert block20["is_refine"] is True
    ev835 = next(e for e in block20["events"]
                 if e["frame_start"] <= 835 <= e["frame_end"])
    ev875 = next(e for e in block20["events"]
                 if e["frame_start"] <= 875 <= e["frame_end"])
    ev890 = next(e for e in block20["events"]
                 if e["frame_start"] <= 890 <= e["frame_end"])
    assert ev835["worst_frame_num"] == 835
    assert ev835["primary_label"] == "double_overlay"
    assert "forward_repeat_suspect" in ev835["secondary_flags"]
    assert ev835["normal_motion_min"] == pytest.approx(85.271654, abs=1e-5)
    assert ev875["frame_start"] == 875 and ev875["frame_end"] == 875
    assert ev875["worst_frame_num"] == 875
    assert ev875["primary_label"] == "double_overlay"
    assert ev875["secondary_flags"] and \
        "forward_repeat_suspect" in ev875["secondary_flags"]
    assert ev890["worst_frame_num"] == 890
    assert ev890["frame_start"] == 885 and ev890["frame_end"] == 895
    assert ev890["primary_label"] == "double_overlay"
    assert "forward_repeat_suspect" in ev890["secondary_flags"]
    assert ev890["normal_motion_min"] == pytest.approx(
        85.094450, abs=1e-5)
    assert ev890["observed_min"] == pytest.approx(
        70.899383, abs=1e-5)
    assert 905 in ev890["comparator_frames"]
    assert ev890["normal_motion_min"] != ev890["observed_min"]
    assert ev890["scope"] == "refine_local"
    assert ev890["is_refine"] is True and ev890["global_eligible"] is False
    # CSV 行覆盖全部全局与 refine 事件
    rows = qr.events_csv_rows(ev_res)
    total_events = ev_res["global_event_count"] + sum(
        b["event_count"] for b in ev_res["refine_local"])
    assert len(rows) == total_events
    assert all(r["current_sort_by"] == "qbve" for r in rows)
    assert any(r["scope"] == "refine_local" and r["window_index"] == 20
               for r in rows)
