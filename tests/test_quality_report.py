# -*- coding: utf-8 -*-
"""阶段 A：quality_report 安全解析、元数据合并、SSIM 对齐与基础统计测试。

所有截断 / 缺字段 / 缺 SSIM / 重复帧场景都在 tmp_path 用合成 fixture；
唯一读取真实样本批次的用例只读不写，批次不存在时跳过。
"""

from __future__ import annotations

import json
import math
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
    assert qr.missing_ssim_warnings(logs) == []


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
