# -*- coding: utf-8 -*-
"""画质分析（阶段 0 MVP）测试。

分两类：

* **纯逻辑**（不需要 ffmpeg）：命令锁死点、解析、统计、预检判定；
* **端到端**（需要 ffmpeg + libvmaf，缺失时跳过）：错位一帧、帧率不一致、
  帧数不一致、输入顺序颠倒、Windows 日志路径、严格模式全流程。
"""

import dataclasses
import json
import os
import subprocess
from pathlib import Path

import pytest

from compressor import quality
from compressor import quality_sampling as qs
from compressor.quality_result import (QualityResult, VideoSpec, VmafSummary,
                                       WindowResult)
from compressor.tools import CREATE_NO_WINDOW, FFMPEG


def _ffmpeg_ok() -> bool:
    try:
        return subprocess.run([FFMPEG, "-version"], capture_output=True,
                              creationflags=CREATE_NO_WINDOW).returncode == 0
    except (FileNotFoundError, OSError):
        return False


def _gen(args: list, path) -> None:
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"] + args + [str(path)]
    subprocess.run(cmd, check=True, creationflags=CREATE_NO_WINDOW)


# ============================================================ 命令锁死点
def test_vmaf_command_locks_distorted_input_first():
    cmd = quality.build_vmaf_command("成片.mp4", "原始.mp4")
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["成片.mp4", "原始.mp4"]


def test_vmaf_command_uses_subsample_and_never_framestep():
    cmd = quality.build_vmaf_command("d.mp4", "r.mp4", n_subsample=5)
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert "libvmaf" in lavfi
    assert "n_subsample=5" in lavfi
    assert "framestep" not in " ".join(cmd)


def test_vmaf_command_log_path_is_relative_filename():
    cmd = quality.build_vmaf_command("d.mp4", "r.mp4")
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert "log_path=vmaf.json" in lavfi
    assert ":" not in lavfi.split("log_path=")[1].split(":")[0]


def test_log_name_rejects_windows_absolute_path():
    with pytest.raises(ValueError):
        quality.build_vmaf_command("d.mp4", "r.mp4",
                                   log_name="E:/tmp/vmaf.json")
    with pytest.raises(ValueError):
        quality.build_ssim_command("d.mp4", "r.mp4",
                                   log_name="sub/ssim.log")


def test_escape_filter_path_windows_drive():
    assert quality.escape_filter_path(r"E:\demo\x.json") == \
        "E\\\\:/demo/x.json"


def test_vmaf_threads_adapt_to_cpu_count_and_can_be_disabled():
    assert quality.default_vmaf_threads(2) == 1
    assert quality.default_vmaf_threads(4) == 2
    assert quality.default_vmaf_threads(8) == 4
    assert quality.default_vmaf_threads(16) == 8
    assert quality.default_vmaf_threads(32) == 8     # 上限 8，更多线程不再收益

    cmd = quality.build_vmaf_command("d.mp4", "r.mp4", threads=8)
    assert "n_threads=8" in cmd[cmd.index("-lavfi") + 1]
    cmd = quality.build_window_vmaf_command("d.mp4", "r.mp4", 120.0, 60.0,
                                            "w.json", threads=4)
    assert "n_threads=4" in cmd[cmd.index("-lavfi") + 1]
    # 老版本 ffmpeg 没有 n_threads 选项时传 0 → 命令里不出现该参数
    legacy = quality.build_vmaf_command("d.mp4", "r.mp4", threads=0)
    assert "n_threads" not in legacy[legacy.index("-lavfi") + 1]


def test_score_parallel_threshold():
    assert quality.score_parallel_enabled(2) is False
    assert quality.score_parallel_enabled(4) is True
    assert quality.score_parallel_enabled() == ((os.cpu_count() or 1) >= 4)


def test_run_parallel_runs_commands_concurrently(tmp_path):
    import sys
    import time

    code = "import time; time.sleep(0.6); print('ok')"
    t0 = time.time()
    res = quality._run_parallel(
        [[sys.executable, "-c", code], [sys.executable, "-c", code]],
        cwd=tmp_path)
    elapsed = time.time() - t0
    assert [r[0] for r in res] == [0, 0]
    assert all("ok" in r[1] for r in res)
    assert elapsed < 1.15        # 串行至少 1.2s + 进程启动


def test_pipeline_parallel_step_dispatches_handlers_in_order(tmp_path):
    calls: list = []
    pipe = quality.QualityPipeline("d.mkv", "r.mp4", tmp_path)
    pipe.steps, pipe.idx = [], 0
    step = {"title": "并行", "parallel": [
        {"title": "甲", "argv": ["x"], "progress": False, "expect_s": 0.0,
         "handler": lambda out: calls.append(("甲", out)) or True},
        {"title": "乙", "argv": ["y"], "progress": False, "expect_s": 0.0,
         "handler": lambda out: calls.append(("乙", out)) or True},
    ]}
    # 没有后续步骤时 complete 会走收尾（无评分 → 拒绝出分），这里只验证派发顺序
    pipe.complete(step, ["out-a", "out-b"])
    assert calls == [("甲", "out-a"), ("乙", "out-b")]


def test_probe_command_seeks_both_inputs_equally():
    cmd = quality.build_probe_command("d.mp4", "r.mp4", 1.5, "probe_0.log")
    seeks = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-ss"]
    assert seeks == ["1.5000", "1.5000"]
    # 单帧（-frames:v 1）在两侧时间基/像素格式不同时会被 framesync 吞成空日志，
    # 改为短窗口取帧；抽帧（decim）退化路径仍保留单帧
    assert "-frames:v" not in cmd
    assert cmd[cmd.index("-t") + 1] == f"{quality.PROBE_WINDOW_S:.2f}"
    dec = quality.build_probe_command("d.mp4", "r.mp4", 1.5, "probe_0.log",
                                      decim={"k": 2, "phase": 0, "ref_fps": 30.0})
    assert "-frames:v" in dec
    # 三方向比对：参考侧不单独 seek（会被 framesync 悄悄重新对齐），
    # 而是两侧同一 seek、在滤镜图里平移参考 PTS ±1 帧
    shifted = quality.build_probe_command("d.mp4", "r.mp4", 1.5,
                                          "probe_prev_0.log",
                                          ref_offset=-1, ref_fps=30.0)
    seeks = [shifted[i + 1] for i, a in enumerate(shifted) if a == "-ss"]
    assert seeks == ["1.5000", "1.5000"]
    lavfi = shifted[shifted.index("-lavfi") + 1]
    # 逻辑 offset=-1（参考前一帧）＝ 参考 PTS 延后 +1 帧
    assert "setpts=PTS+(1)/(30*TB)" in lavfi


def test_run_probe_strict_with_mixed_timebase_and_yuvj(tmp_path):
    """回归：mkv(1/1000)+yuv420p 对 mp4(1/16000)+yuvj420p，探针不再空日志。

    旧命令 `-frames:v 1` 下 framesync 来不及配对，退出码 0 但日志为空，
    5 个探针点缺分 → 整次分析被判「探针未取得有效分数」。
    """
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    ref = tmp_path / "ref.mp4"
    dist = tmp_path / "dist.mkv"
    _gen(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=2",
          "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
          "-pix_fmt", "yuvj420p", "-color_range", "pc"], ref)
    _gen(["-i", str(ref), "-vf", "scale=in_range=full:out_range=limited",
          "-c:v", "libx264", "-preset", "ultrafast",
          "-crf", "30", "-pix_fmt", "yuv420p"], dist)
    ref_spec = quality.quick_spec(str(ref))
    dist_spec = quality.quick_spec(str(dist))
    assert ref_spec.pix_fmt == "yuvj420p"
    assert dist_spec.pix_fmt == "yuv420p"
    res = quality.run_probe(str(dist), str(ref), ref_spec, tmp_path)
    n_times = len(quality.probe_times(ref_spec))
    assert len(res.probe_scores) == n_times
    assert len(res.neighbor_prev) == n_times
    assert len(res.neighbor_next) == n_times
    assert res.verdict != "failed"


def test_baseline_command_uses_single_input_and_adjacent_frames():
    cmd = quality.build_baseline_command("r.mp4", 1.5, "baseline_0.log")
    assert cmd.count("-i") == 1
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert "split" in lavfi and "trim=start_frame=1" in lavfi


# ============================================================ 解析与统计
def test_parse_vmaf_json(tmp_path):
    data = {
        "version": "abc123",
        "fps": 1304.35,          # libvmaf 内部速率，不是视频帧率
        "frames": [
            {"frameNum": 0, "metrics": {"vmaf": 90.0}},
            {"frameNum": 5, "metrics": {"vmaf": 80.0}},
            {"frameNum": 10, "metrics": {"vmaf": 100.0}},
        ],
        "pooled_metrics": {
            "vmaf": {"min": 80.0, "max": 100.0, "mean": 90.0,
                     "harmonic_mean": 89.1},
            "psnr_y": {"mean": 41.5},
        },
    }
    p = tmp_path / "vmaf.json"
    p.write_text(json.dumps(data), encoding="utf-8")

    summary, frames = quality.parse_vmaf_json(str(p),
                                              model="version=vmaf_v0.6.1",
                                              n_subsample=5)
    assert frames == [(0, 90.0), (5, 80.0), (10, 100.0)]
    assert summary.mean == 90.0
    assert summary.minimum == 80.0
    assert summary.maximum == 100.0
    assert summary.harmonic_mean == 89.1
    assert summary.p5 == 80.0          # 最近秩：ceil(0.05×3)=1 → 最小值
    assert summary.psnr_y_mean == 41.5
    assert summary.libvmaf_version == "abc123"
    assert summary.frames_scored == 3
    assert summary.n_subsample == 5


def test_parse_ssim_log(tmp_path):
    p = tmp_path / "ssim.log"
    p.write_text("n:1 Y:0.98 U:0.99 V:0.99 All:0.9850 (18.2)\n"
                 "n:2 Y:0.96 U:0.97 V:0.97 All:0.9650 (14.6)\n",
                 encoding="utf-8")
    s = quality.parse_ssim_log(str(p))
    assert s.frames == 2
    assert s.mean_all == pytest.approx(0.975)
    assert s.mean_y == pytest.approx(0.97)
    assert s.minimum_all == pytest.approx(0.965)


def test_parse_probe_score(tmp_path):
    p = tmp_path / "probe_0.log"
    p.write_text("n:1 Y:0.91 U:0.90 V:0.90 All:0.9096 (10.4)\n",
                 encoding="utf-8")
    assert quality.parse_probe_score(p) == pytest.approx(0.9096)
    assert quality.parse_probe_score(tmp_path / "缺失.log") is None


def test_percentile_nearest_rank():
    assert quality.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.05) == 1
    assert quality.percentile([], 0.05) == 0.0


def test_worst_frames_time_uses_stream_fps():
    frames = [(0, 90.0), (30, 70.0), (15, 80.0)]
    worst = quality.pick_worst_frames(frames, fps=30.0, count=2)
    assert [w.frame_num for w in worst] == [30, 15]
    assert worst[0].time_s == pytest.approx(1.0)
    assert worst[1].time_s == pytest.approx(0.5)


# ============================================================ L3 判定
def test_judge_probe_pass():
    r = quality.judge_probe([1.0], [0.97], [0.90])
    assert r.verdict == "pass"


def test_judge_probe_suspect_when_close_to_baseline():
    r = quality.judge_probe([1.0], [0.91], [0.90])
    assert r.verdict == "suspect"


def test_judge_probe_inconclusive_on_static_content():
    r = quality.judge_probe([1.0], [0.995], [0.994])
    assert r.verdict == "inconclusive"


def test_judge_probe_failed_without_scores():
    r = quality.judge_probe([1.0], [], [])
    assert r.verdict == "failed"


def _strict_scores(prev, grid, nxt):
    return {-1: list(prev), 0: list(grid), 1: list(nxt)}


def test_judge_probe_strict_aligned_passes():
    """成片帧与参考同帧最像（哪怕绝对分因重压缩很低）→ pass。"""
    # cq38 实测量级：同帧 0.97 / 0.954，相邻帧都明显更低
    r = quality.judge_probe_strict(
        [1.0, 2.0, 3.0],
        _strict_scores([0.948, 0.961, 0.932],
                       [0.971, 0.978, 0.954],
                       [0.933, 0.951, 0.932]))
    assert r.verdict == "pass"
    assert r.content_offset == 0
    assert r.probe_scores == [0.971, 0.978, 0.954]


def test_judge_probe_strict_rejects_shifted_content():
    """成片帧稳定更像参考后一帧 → suspect（严格模式没有相位自由度）。"""
    r = quality.judge_probe_strict(
        [1.0, 2.0, 3.0],
        _strict_scores([0.92, 0.93, 0.91],
                       [0.94, 0.95, 0.93],
                       [0.98, 0.99, 0.97]))
    assert r.verdict == "suspect"
    assert "参考后一帧" in r.detail


def test_judge_probe_strict_rejects_contradictory_points():
    r = quality.judge_probe_strict(
        [1.0, 2.0, 3.0],
        _strict_scores([0.99, 0.90, 0.92],
                       [0.94, 0.98, 0.92],
                       [0.92, 0.90, 0.99]))
    assert r.verdict == "suspect"


def test_judge_probe_strict_static_content_passes_ambiguous():
    vals = [0.995, 0.996]
    r = quality.judge_probe_strict(
        [1.0, 2.0], _strict_scores(vals, vals, vals))
    assert r.verdict == "pass"
    assert r.ambiguous is True


def test_judge_probe_strict_tolerates_single_frame_tie():
    """个别点相邻帧几乎一样（并列）不拒绝：候选集交集仍含 0。"""
    r = quality.judge_probe_strict(
        [1.0, 2.0],
        _strict_scores([0.99, 0.93],
                       [0.995, 0.97],
                       [0.994, 0.93]))
    assert r.verdict == "pass"
    assert r.ambiguous is True


def test_judge_probe_strict_failed_without_all_directions():
    r = quality.judge_probe_strict([1.0, 2.0], _strict_scores([0.9], [0.97], [0.9, 0.9]))
    assert r.verdict == "failed"


# ============================================================ 预检判定
def _spec(**kw) -> VideoSpec:
    base = dict(path="x.mp4", width=640, height=360, pix_fmt="yuv420p",
                color_range="", color_space="", color_transfer="",
                color_primaries="", avg_frame_rate="30/1", r_frame_rate="30/1",
                start_time=0.0, duration=4.0, frame_count=120)
    base.update(kw)
    return VideoSpec(**base)


def _pts(n: int = 120, fps: float = 30.0) -> list:
    return [i / fps for i in range(n)]


def _pass_probe() -> quality.ProbeResult:
    return quality.judge_probe([1.0], [0.97], [0.90])


def test_precheck_passes_in_strict_mode():
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), _pts(),
                                    probe=_pass_probe())
    assert pre.ok is True
    assert pre.mode == "strict"
    assert pre.reasons == []


@pytest.mark.parametrize("field,value,code", [
    ("width", 320, "resolution"),
    ("height", 180, "resolution"),
    ("pix_fmt", "yuv420p10le", "pix_fmt"),
    ("avg_frame_rate", "24/1", "fps"),
    ("duration", 4.5, "duration"),
    ("start_time", 0.5, "start_time"),
    ("color_space", "bt709", "color"),
    ("is_vfr", True, "vfr"),
    ("is_hdr", True, "hdr"),
])
def test_precheck_rejects_mismatch(field, value, code):
    pre = quality.evaluate_precheck(_spec(), _spec(**{field: value}),
                                    _pts(), _pts(), probe=_pass_probe())
    assert pre.ok is False
    assert pre.mode == "rejected"
    assert pre.code == code
    assert pre.reasons


def test_precheck_treats_yuvj_full_range_as_same_layout():
    """yuvj420p 是「yuv420p + 全范围」的写法：与 yuv420p/pc 视为同一格式。"""
    ref = _spec(pix_fmt="yuvj420p", color_range="pc")
    dist = _spec(pix_fmt="yuv420p", color_range="pc")
    pre = quality.evaluate_precheck(ref, dist, _pts(), _pts(),
                                    probe=_pass_probe())
    assert pre.ok is True
    assert pre.mode == "strict"
    pf = [c for c in pre.checks if c.name == "pix_fmt"][0]
    assert pf.ok is True
    assert "yuvj" in pf.detail and "等价" in pf.detail


def test_precheck_yuvj_vs_untagged_yuv_still_rejects():
    """写法归一不绕过范围差异：成片未标注范围（惯例按受限解读）仍判不一致。"""
    ref = _spec(pix_fmt="yuvj420p", color_range="pc")
    dist = _spec(pix_fmt="yuv420p", color_range="")
    pre = quality.evaluate_precheck(ref, dist, _pts(), _pts(),
                                    probe=_pass_probe())
    assert pre.ok is False
    assert pre.code == "pix_fmt"
    assert any("色彩范围不同" in r for r in pre.reasons)


def test_precheck_tolerates_small_count_mismatch_with_note():
    """少量未配对（录制丢帧 / 补帧）不拒绝，但必须留备注。"""
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(120), _pts(119),
                                    probe=_pass_probe())
    assert pre.ok is True
    assert pre.pairing["matched"] == 119
    assert pre.pairing["only_ref"] == 1
    assert any("未能一一对应" in n for n in pre.notes)


def test_precheck_rejects_large_count_mismatch():
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(120), _pts(60),
                                    probe=_pass_probe())
    assert pre.ok is False
    assert pre.code == "frame_count"


def test_precheck_rejects_pts_misalignment():
    shifted = [p + 0.5 for p in _pts()]
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), shifted,
                                    probe=_pass_probe())
    assert pre.ok is False
    assert pre.code == "pts_pair"


def test_precheck_accepts_non_uniform_pts_when_both_sides_match():
    """两侧都有同样的丢帧缺口时仍然可比：间隔是否均匀不再作为拒绝理由。"""
    vfr = [i / 30.0 if i % 3 else i / 30.0 + 0.05 for i in range(120)]
    pre = quality.evaluate_precheck(_spec(), _spec(), vfr, list(vfr),
                                    probe=_pass_probe())
    assert pre.ok is True
    assert any("丢帧缺口" in n for n in pre.notes)


def test_precheck_rejects_non_uniform_pattern_mismatch():
    """一侧均匀、另一侧有缺口：靠配对拦下（这才是会静默错配的情况）。"""
    vfr = [i / 30.0 if i % 3 else i / 30.0 + 0.05 for i in range(120)]
    pre = quality.evaluate_precheck(_spec(), _spec(), vfr, _pts(),
                                    probe=_pass_probe())
    assert pre.ok is False
    assert pre.code == "pts_pair"


def test_precheck_rejects_probe_suspect():
    probe = quality.judge_probe([1.0], [0.91], [0.90])
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), _pts(),
                                    probe=probe)
    assert pre.ok is False
    assert pre.code == "probe"


def test_precheck_rejects_probe_inconclusive():
    probe = quality.judge_probe([1.0], [0.995], [0.994])
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), _pts(),
                                    probe=probe)
    assert pre.ok is False
    assert pre.code == "probe"
    assert any("静态" in r for r in pre.reasons)


def test_precheck_without_probe_can_pass_when_not_required():
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), _pts(),
                                    probe=None, require_probe=False)
    assert pre.ok is True
    assert all(c.layer != "L3" for c in pre.checks)


def test_precheck_requires_probe_by_default():
    pre = quality.evaluate_precheck(_spec(), _spec(), _pts(), _pts(),
                                    probe=None)
    assert pre.ok is False
    assert pre.code == "probe"


# ============================================================ 结果与报告
def test_quality_result_keeps_no_per_frame_data():
    names = {f.name for f in dataclasses.fields(QualityResult)}
    assert "frames" not in names
    assert {"raw_vmaf_path", "raw_ssim_path"} <= names


def test_render_report_rejected_shows_reason_without_score():
    pre = quality.evaluate_precheck(_spec(), _spec(width=320), _pts(), _pts(),
                                    probe=None, require_probe=False)
    text = quality.render_report(QualityResult(ok=False, precheck=pre))
    assert "未给出画质分数" in text
    assert "VMAF 平均" not in text
    assert "分辨率一致" in text


# ============================================================ 端到端
@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    if not quality.libvmaf_available():
        pytest.skip("本机 ffmpeg 未编译 libvmaf")
    d = tmp_path_factory.mktemp("quality")
    ref = d / "ref.mp4"
    dist = d / "dist.mp4"
    shift = d / "dist_shift.mp4"
    fps24 = d / "dist_24.mp4"
    short = d / "dist_short.mp4"
    long_ref = d / "long_ref.mp4"
    long_dist = d / "long_dist.mp4"
    _gen(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=3",
          "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p"], ref)
    _gen(["-i", str(ref), "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], dist)
    # 错位一帧：元数据（帧率/时长/帧数/起始时间）与参考完全一致
    _gen(["-i", str(ref),
          "-vf", "trim=start_frame=1,setpts=PTS-STARTPTS,"
                 "tpad=stop_mode=clone:stop=1",
          "-c:v", "libx264", "-crf", "32", "-pix_fmt", "yuv420p"], shift)
    _gen(["-i", str(ref), "-r", "24", "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], fps24)
    _gen(["-i", str(ref), "-frames:v", "60", "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], short)
    # 12 秒素材：窗口时长下限是 5 秒，太短的片子无法真正抽样
    _gen(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=12",
          "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p"], long_ref)
    _gen(["-i", str(long_ref), "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], long_dist)
    # 分辨率不同（宽高比一致）的成片：用于缩放评价
    scaled = d / "long_dist_scaled.mp4"
    _gen(["-i", str(long_ref), "-vf", "scale=640:360", "-c:v", "libx264",
          "-crf", "30", "-pix_fmt", "yuv420p"], scaled)
    return {"ref": str(ref), "dist": str(dist), "shift": str(shift),
            "fps24": str(fps24), "short": str(short),
            "long_ref": str(long_ref), "long_dist": str(long_dist),
            "scaled": str(scaled)}


def test_end_to_end_strict_mode(clips, tmp_path):
    result = quality.analyze(clips["dist"], clips["ref"], tmp_path)
    assert result.ok is True
    assert result.mode == "strict"
    assert result.precheck.ok is True

    total = result.windows[0].ref_frames if result.windows else 0
    assert total > 0
    assert result.vmaf.frames_scored == -(-total // 5)   # n_subsample=5
    assert result.ssim.frames == total                    # SSIM 全量
    assert 40.0 <= result.vmaf.mean <= 100.0
    assert 0.0 < result.ssim.mean_all <= 1.0
    assert result.worst_frames
    scores = [w.score for w in result.worst_frames]
    assert scores == sorted(scores)

    # 原始数据与汇总分离：结果里只有路径，文件在 workdir
    assert os.path.isfile(result.raw_vmaf_path)
    assert os.path.isfile(result.raw_ssim_path)
    assert result.raw_vmaf_path.endswith("vmaf.json")

    # 收益区
    assert result.in_size > 0 and result.out_size > 0
    assert result.saved_ratio > 0

    text = quality.render_report(result)
    assert "VMAF 平均" in text and "测量口径" in text


def test_end_to_end_rejects_one_frame_shift(clips, tmp_path):
    result = quality.analyze(clips["shift"], clips["ref"], tmp_path)
    assert result.ok is False
    assert result.vmaf is None and result.ssim is None
    assert result.precheck.code == "probe"
    assert any("错位" in r or "探针" in r for r in result.precheck.reasons)
    assert "未给出画质分数" in quality.render_report(result)


def test_end_to_end_rejects_fps_change(clips, tmp_path):
    result = quality.analyze(clips["fps24"], clips["ref"], tmp_path)
    assert result.ok is False
    assert result.precheck.code == "fps"


def test_end_to_end_rejects_frame_count_change(clips, tmp_path):
    result = quality.analyze(clips["short"], clips["ref"], tmp_path)
    assert result.ok is False
    # 时长先被 L1 拦下；即使时长凑巧一致，帧数也会被 L2 拦下
    assert result.precheck.code in ("duration", "frame_count")


def test_end_to_end_log_written_in_workdir_with_drive_letter(clips, tmp_path):
    """Windows 绝对路径会破坏 filter 解析：必须靠「相对文件名 + 工作目录」。"""
    workdir = tmp_path / "带 空格 的目录"
    workdir.mkdir()
    result = quality.analyze(clips["dist"], clips["ref"], workdir)
    assert result.ok is True
    assert (workdir / "vmaf.json").is_file()
    assert (workdir / "ssim.log").is_file()


def test_swapped_input_order_changes_score(clips, tmp_path):
    """顺序必须锁死的实证：手动颠倒输入会得到不同分数。"""
    def mean_of(dist, ref, name):
        cmd = quality.build_vmaf_command(dist, ref, log_name=name)
        proc = subprocess.run(cmd, cwd=str(tmp_path), capture_output=True,
                              text=True, creationflags=CREATE_NO_WINDOW)
        assert proc.returncode == 0, proc.stderr[-300:]
        summary, _ = quality.parse_vmaf_json(tmp_path / name)
        return summary.mean

    correct = mean_of(clips["dist"], clips["ref"], "correct.json")
    swapped = mean_of(clips["ref"], clips["dist"], "swapped.json")
    assert abs(correct - swapped) > 0.01


# ============================================================ 时间轴配对
def test_match_timestamps_basic():
    m = quality.match_timestamps([0.0, 0.1, 0.2], [0.0, 0.1, 0.2], 0.01)
    assert m == {"matched": 3, "only_ref": 0, "only_dist": 0, "max_delta": 0.0}


def test_match_timestamps_with_extra_frame_in_dist():
    m = quality.match_timestamps([0.0, 0.1, 0.2], [0.0, 0.05, 0.1, 0.2], 0.01)
    assert m["matched"] == 3
    assert m["only_dist"] == 1
    assert m["only_ref"] == 0


def test_unmatched_limit():
    assert quality.unmatched_limit(10) == quality.PAIR_ABS_LIMIT
    assert quality.unmatched_limit(1000) == 5


def test_gap_summary():
    pts = [0.0, 0.016, 0.032, 0.082, 0.098]
    g = quality.gap_summary(pts, 1 / 60)
    assert g["count"] == 1
    assert g["max_gap"] == pytest.approx(0.05)


# ============================================================ 抽样规划
def test_should_sample_auto():
    assert qs.should_sample(60.0, 100 * 1024 ** 2)[0] is False
    assert qs.should_sample(3600.0, 100 * 1024 ** 2)[0] is True
    assert qs.should_sample(60.0, 3 * 1024 ** 3)[0] is True
    assert qs.should_sample(60.0, 1024, "sampled")[0] is True
    assert qs.should_sample(9999.0, 10 ** 12, "full")[0] is False


def test_plan_windows_evenly_spread():
    windows = qs.plan_windows(1000.0, count=5, win_dur=60.0)
    assert len(windows) == 5
    assert all(w.dur_s == 60.0 for w in windows)
    assert windows[0].start_s > 0
    assert windows[-1].start_s + windows[-1].dur_s <= 1000.0
    starts = [w.start_s for w in windows]
    assert starts == sorted(starts)


def test_plan_windows_degrades_to_full_for_short_clip():
    windows = qs.plan_windows(30.0, count=5, win_dur=60.0)
    assert len(windows) == 1
    assert windows[0].start_s == 0.0
    assert windows[0].dur_s == pytest.approx(30.0)


def test_refine_windows_adds_neighbours_of_bad_window():
    windows = qs.plan_windows(1000.0, count=5, win_dur=60.0)
    extra = qs.refine_windows(windows, [95.0, 95.0, 80.0, 95.0, 95.0], 1000.0)
    assert extra
    assert all(w.refine for w in extra)
    assert len(extra) <= qs.MAX_REFINE_WINDOWS


def test_refine_windows_noop_when_uniform():
    windows = qs.plan_windows(1000.0, count=5, win_dur=60.0)
    assert qs.refine_windows(windows, [95.0] * 5, 1000.0) == []


def test_estimate_seconds_scales_with_scored_seconds():
    a = qs.estimate_seconds(60.0, 1920, 1080, 30.0)
    b = qs.estimate_seconds(600.0, 1920, 1080, 30.0)
    assert b == pytest.approx(a * 10, rel=1e-6)
    sampled = qs.estimate_seconds(600.0, 1920, 1080, 30.0, scored_seconds=60.0)
    assert sampled == pytest.approx(a, rel=1e-6)


def test_fmt_duration():
    assert qs.fmt_duration(45) == "45 秒"
    assert qs.fmt_duration(200) == "3 分 20 秒"
    assert qs.fmt_duration(3900) == "1 小时 5 分"


def test_plan_persistence_roundtrip(tmp_path):
    windows = qs.plan_windows(1000.0, 5, 60.0)
    inputs = qs.inputs_fingerprint([str(tmp_path)])
    qs.save_plan(tmp_path, {"inputs": inputs, "n_subsample": 5,
                            "model": quality.DEFAULT_MODEL,
                            "windows": [w.to_dict() for w in windows]})
    saved = qs.load_plan(tmp_path)
    assert qs.plan_matches(saved, inputs=inputs, n_subsample=5,
                           model=quality.DEFAULT_MODEL, windows=windows)
    assert not qs.plan_matches(saved, inputs=inputs, n_subsample=9,
                               model=quality.DEFAULT_MODEL, windows=windows)


def test_window_meta_roundtrip(tmp_path):
    qs.save_window_meta(tmp_path, 3, {"verdict": "ok", "start_s": 12.0})
    assert qs.load_window_meta(tmp_path, 3)["verdict"] == "ok"
    assert qs.load_window_meta(tmp_path, 4) is None


# ============================================================ 窗口命令与解析
def test_window_commands_seek_both_inputs_and_limit_duration():
    cmd = quality.build_window_vmaf_command("d.mp4", "r.mp4", 120.0, 60.0,
                                            "win_0.json")
    seeks = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-ss"]
    assert seeks == ["120.000", "120.000"]
    assert cmd[cmd.index("-t") + 1] == "60.000"
    assert "log_path=win_0.json" in cmd[cmd.index("-lavfi") + 1]
    assert "framestep" not in " ".join(cmd)


def test_window_pts_command_uses_read_intervals_with_margin():
    cmd = quality.build_window_pts_command("r.mp4", 100.0, 60.0)
    intervals = cmd[cmd.index("-read_intervals") + 1]
    assert intervals.endswith("%+97.000")     # 60 + 12 + 25


def test_parse_window_pts_filters_by_absolute_time():
    text = json.dumps({"packets": [{"pts_time": "95.0"}, {"pts_time": "100.0"},
                                   {"pts_time": "110.0"},
                                   {"pts_time": "130.0"}]})
    pts = quality.parse_window_pts(text, 100.0, 20.0, 0.01)
    assert pts == [100.0, 110.0]


def test_aggregate_windows_uses_absolute_time(tmp_path):
    """窗口内 frameNum 是局部序号，聚合时必须加上窗口起点。"""
    vmaf_path = tmp_path / "win_1.json"
    vmaf_path.write_text(json.dumps({
        "version": "v1",
        "frames": [{"frameNum": 0, "metrics": {"vmaf": 90.0}},
                   {"frameNum": 30, "metrics": {"vmaf": 70.0}}],
        "pooled_metrics": {"vmaf": {"mean": 80.0, "min": 70.0, "max": 90.0}},
    }), encoding="utf-8")
    win = WindowResult(index=1, start_s=100.0, dur_s=10.0, verdict="ok",
                       raw_vmaf_path=str(vmaf_path),
                       vmaf=VmafSummary(model="m", n_subsample=5,
                                        frames_scored=2, mean=80.0))
    vmaf, ssim, worst, low, stats = quality.aggregate_windows(
        [win], 30.0, n_subsample=5, model="m")
    assert vmaf.mean == pytest.approx(80.0)
    assert vmaf.minimum == pytest.approx(70.0)
    # 该样本只有首尾两帧（frameNum 0 与 30，均为窗口边界）：按新口径
    # 全局最差排行排除边界帧，因此为空；非边界帧的绝对时间换算见
    # tests/test_quality_report.py 的兼容聚合用例。
    assert worst == []
    assert ssim is None
    assert stats["total_frames"] == 2
    assert len(low) == 1 and low[0]["min"] == pytest.approx(70.0)


# ============================================================ 抽样端到端
def test_end_to_end_sampled_mode(clips, tmp_path):
    result = quality.analyze(clips["long_dist"], clips["long_ref"], tmp_path,
                             mode="sampled", window_count=2, window_dur=5.0)
    assert result.ok is True
    assert result.sampling["mode"] == "sampled"
    assert len(result.windows) == 2
    assert result.sampling["coverage"] < 1.0
    text = quality.render_report(result)
    assert "抽样" in text and "窗口明细" in text


def test_end_to_end_resume_reuses_finished_windows(clips, tmp_path):
    first = quality.analyze(clips["long_dist"], clips["long_ref"], tmp_path,
                            mode="sampled", window_count=2, window_dur=5.0)
    assert first.ok is True
    second = quality.analyze(clips["long_dist"], clips["long_ref"], tmp_path,
                             mode="sampled", window_count=2, window_dur=5.0,
                             resume=True)
    assert second.ok is True
    assert second.sampling["resumed_windows"] == 2


def test_end_to_end_sampled_sequential_fallback(monkeypatch, clips, tmp_path):
    """低配设备（核数不足）走串行两步，结果与并行路径一致。"""
    monkeypatch.setattr(quality, "score_parallel_enabled", lambda *_: False)
    result = quality.analyze(clips["long_dist"], clips["long_ref"], tmp_path,
                             mode="sampled", window_count=2, window_dur=5.0)
    assert result.ok is True
    assert len(result.windows) == 2
    assert result.vmaf is not None and result.ssim is not None


# ============================================================ 开始前预估
def test_plan_preview_sampled(clips):
    p = quality.plan_preview(clips["long_dist"], clips["long_ref"],
                             mode="sampled", window_count=2, window_dur=5.0)
    assert p["ok"] is True
    assert p["sampled"] is True
    assert p["windows"] == 2
    assert p["coverage"] < 1.0
    assert p["estimate_s"] > 0


def test_plan_preview_full_and_missing_file(clips):
    p = quality.plan_preview(clips["dist"], clips["ref"], mode="full")
    assert p["ok"] is True
    assert p["sampled"] is False
    assert p["coverage"] == pytest.approx(1.0)
    bad = quality.plan_preview("不存在的文件.mp4", clips["ref"])
    assert bad["ok"] is False
    assert bad["error"]


# ============================================================ 任务与面板（离屏）
@pytest.fixture(scope="module")
def qt_app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _wait_until(pred, timeout_s: float = 300.0) -> bool:
    import time as _t

    from PySide6.QtWidgets import QApplication
    t0 = _t.time()
    while _t.time() - t0 < timeout_s:
        QApplication.processEvents()
        if pred():
            return True
        _t.sleep(0.05)
    return False


def test_worker_runs_sampled_and_emits_result(qt_app, clips, tmp_path):
    from compressor.quality_worker import QualityWorker

    w = QualityWorker()
    box: dict = {}
    w.finished_ok.connect(lambda r: box.setdefault("result", r))
    w.failed.connect(lambda e: box.setdefault("error", e))
    w.cancelled.connect(lambda: box.setdefault("cancelled", True))
    w.start(clips["long_dist"], clips["long_ref"], tmp_path,
            mode="sampled", window_count=2, window_dur=5.0)
    assert _wait_until(lambda: bool(box)) is True
    assert "error" not in box and "cancelled" not in box
    result = box["result"]
    assert result.ok is True
    assert len(result.windows) == 2
    assert result.sampling["mode"] == "sampled"
    assert w.is_running() is False


def test_worker_cancel_is_safe(qt_app, clips, tmp_path):
    from compressor.quality_worker import QualityWorker

    w = QualityWorker()
    box: dict = {}
    w.finished_ok.connect(lambda r: box.setdefault("result", r))
    w.failed.connect(lambda e: box.setdefault("error", e))
    w.cancelled.connect(lambda: box.setdefault("cancelled", True))
    w.start(clips["long_dist"], clips["long_ref"], tmp_path, mode="full")
    w.cancel()
    assert _wait_until(lambda: bool(box), 120.0) is True
    assert "error" not in box
    assert "cancelled" in box or "result" in box   # 极快完成时允许已经算完
    assert w.is_running() is False


def test_panel_async_estimate_does_not_block(qt_app, clips, tmp_path,
                                           monkeypatch):
    """预估走后台线程：调用立即返回，结果稍后写进标签。"""
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.set_paths(clips["long_ref"], clips["long_dist"])
        assert panel._refresh_estimate() is None
        assert _wait_until(lambda: panel._preview is not None, 60.0) is True
        assert "预计耗时" in panel.lbl_estimate.text()
    finally:
        panel.shutdown()


def test_panel_estimate_start_and_resume(qt_app, clips, tmp_path, monkeypatch):
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.set_paths(clips["long_ref"], clips["long_dist"])
        panel.cmb_mode.setCurrentIndex(1)          # 抽样
        panel.sp_count.setValue(2)
        panel.sp_dur.setValue(5)
        preview = panel._refresh_estimate(sync=True)
        assert preview["ok"] is True and preview["sampled"] is True
        assert "预计耗时" in panel.lbl_estimate.text()

        panel.start_analysis()
        assert _wait_until(lambda: not panel.is_running()) is True
        text = panel.txt_report.toPlainText()
        assert "VMAF" in text and "窗口明细" in text
        assert panel.btn_rerun.isEnabled() is True

        first_workdir = panel._last_workdir
        panel.rerun()                              # 重新执行 = 续跑
        assert _wait_until(lambda: not panel.is_running()) is True
        assert panel._last_workdir == first_workdir
        assert "复用" in panel.txt_report.toPlainText()
    finally:
        panel.shutdown()


# ============================================================ 缩放评价（批次 2）
def test_plan_scale_directions():
    ref = _spec(width=1920, height=1080)
    dist = _spec(width=1280, height=720)
    assert quality.plan_scale(quality.COMPARE_STRICT, ref, dist) is None
    up = quality.plan_scale(quality.COMPARE_FINAL_VIEW, ref, dist)
    assert up["side"] == "dist"
    assert (up["width"], up["height"]) == (1920, 1080)
    down = quality.plan_scale(quality.COMPARE_SAME_RES, ref, dist)
    assert down["side"] == "ref"
    assert (down["width"], down["height"]) == (1280, 720)
    assert quality.plan_scale(quality.COMPARE_FINAL_VIEW, ref, ref) is None


def test_pair_graph_scales_the_right_side():
    assert quality.pair_graph("ssim=x") == "[0:v][1:v]ssim=x"
    up = quality.pair_graph("libvmaf=x", {"side": "dist", "width": 1920,
                                          "height": 1080, "flags": "bicubic"})
    assert up.startswith("[0:v]scale=1920:1080:flags=bicubic[s0];[s0][1:v]")
    down = quality.pair_graph("libvmaf=x", {"side": "ref", "width": 1280,
                                            "height": 720, "flags": "bicubic"})
    assert down.startswith("[1:v]scale=1280:720:flags=bicubic[s1];[0:v][s1]")


def test_vmaf_command_with_scale_keeps_input_order():
    cmd = quality.build_vmaf_command(
        "d.mp4", "r.mp4",
        scale={"side": "dist", "width": 1920, "height": 1080,
               "flags": "bicubic"})
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["d.mp4", "r.mp4"]          # 失真在前，顺序不因缩放改变
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert lavfi.index("[0:v]scale=1920:1080") < lavfi.index("libvmaf")


def test_precheck_scaling_allows_resolution_but_not_aspect():
    ref = _spec(width=1920, height=1080)
    dist = _spec(width=1280, height=720)
    strict = quality.evaluate_precheck(ref, dist, _pts(), _pts(),
                                       probe=_pass_probe())
    assert strict.ok is False and strict.code == "resolution"

    fv = quality.evaluate_precheck(ref, dist, _pts(), _pts(),
                                   probe=_pass_probe(),
                                   compare=quality.COMPARE_FINAL_VIEW)
    assert fv.ok is True and fv.mode == quality.COMPARE_FINAL_VIEW
    assert any("缩放评价" in n for n in fv.notes)

    stretched = _spec(width=1000, height=720)     # 宽高比被改
    bad = quality.evaluate_precheck(ref, stretched, _pts(), _pts(),
                                    probe=_pass_probe(),
                                    compare=quality.COMPARE_FINAL_VIEW)
    assert bad.ok is False and bad.code == "resolution"


def test_end_to_end_scaling_and_strict_rejection(clips, tmp_path):
    """分辨率不同的成片：严格模式拒绝，缩放评价放行并写明缩放。"""
    strict = quality.analyze(clips["scaled"], clips["long_ref"],
                             tmp_path / "strict", mode="full")
    assert strict.ok is False
    assert strict.precheck.code == "resolution"

    result = quality.analyze(clips["scaled"], clips["long_ref"],
                             tmp_path / "scaled", mode="sampled",
                             window_count=1, window_dur=5.0,
                             compare=quality.COMPARE_FINAL_VIEW)
    assert result.ok is True
    assert result.compare == quality.COMPARE_FINAL_VIEW
    assert result.scaling["side"] == "dist"
    text = quality.render_report(result)
    assert "缩放" in text and "不可与严格模式" in text


# ============================================================ 低分区间（批次 2）
def test_low_threshold_is_median_minus_margin():
    values = [90.0, 92.0, 94.0, 96.0, 98.0]
    assert quality.low_threshold(values) == pytest.approx(
        94.0 - quality.LOW_MARGIN)


def test_aggregate_low_ranges_merges_and_breaks():
    frames = [(0.0, 95.0), (0.1, 95.0), (0.2, 70.0), (0.3, 72.0),
              (0.4, 95.0), (5.0, 60.0)]
    ranges = quality.aggregate_low_ranges(frames, 90.0, gap_s=0.5)
    assert len(ranges) == 2
    assert ranges[0]["start_s"] == pytest.approx(0.2)
    assert ranges[0]["end_s"] == pytest.approx(0.3)
    assert ranges[0]["frames"] == 2
    assert ranges[0]["min"] == pytest.approx(70.0)
    assert ranges[0]["below_abs"] is True
    assert ranges[1]["start_s"] == pytest.approx(5.0)
    assert ranges[1]["frames"] == 1


def test_aggregate_low_ranges_empty_when_all_above():
    assert quality.aggregate_low_ranges([(0.0, 95.0), (0.1, 96.0)], 90.0) == []


def test_end_to_end_low_intervals_and_json(clips, tmp_path):
    result = quality.analyze(clips["long_dist"], clips["long_ref"], tmp_path,
                             mode="sampled", window_count=1, window_dur=5.0)
    assert result.ok is True
    assert result.low_stats["total_frames"] > 0
    assert "低分区间" in quality.render_report(result)
    data = quality.result_to_dict(result)
    json.dumps(data, ensure_ascii=False)          # 必须可 JSON 序列化
    assert data["compare"] == quality.COMPARE_STRICT
    assert "low_stats" in data


# ============================================================ 自动分析与报告落盘（批次 2）
@pytest.fixture
def no_modal(monkeypatch):
    """offscreen 下模态对话框会永久阻塞，全部替换为不阻塞实现。"""
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Ok))


def test_panel_persists_report_and_beside_file(qt_app, clips, tmp_path,
                                               monkeypatch, no_modal):
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.set_paths(clips["long_ref"], clips["long_dist"])
        panel.cmb_mode.setCurrentIndex(1)          # 抽样
        panel.sp_count.setValue(1)
        panel.sp_dur.setValue(5)
        panel.start_analysis()
        assert _wait_until(lambda: not panel.is_running()) is True

        wd = panel._last_workdir
        assert (wd / "report.txt").is_file()
        assert (wd / "report.json").is_file()
        data = json.loads((wd / "report.json").read_text(encoding="utf-8"))
        assert data["compare"] == quality.COMPARE_STRICT
        assert "低分区间" in (wd / "report.txt").read_text(encoding="utf-8")

        dist = Path(clips["long_dist"])
        beside = dist.with_name(dist.stem + ".quality.txt")
        assert beside.is_file()
    finally:
        panel.shutdown()


def test_panel_running_analysis_not_retargeted_by_sync(qt_app, clips,
                                                       tmp_path, monkeypatch,
                                                       no_modal):
    """分析进行中上方又压完一条视频：路径回写不能顶掉正在分析的输入对，
    报告必须仍按本次成片的名字落盘。"""
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.chk_auto.setChecked(True)
        panel.cmb_mode.setCurrentIndex(1)          # 抽样
        panel.sp_count.setValue(1)
        panel.sp_dur.setValue(5)
        panel.set_paths(clips["long_ref"], clips["long_dist"])
        panel.start_analysis()
        assert panel.is_running() is True

        # 模拟上方新压完一条视频：压缩完成回调把新路径同步给面板并尝试自动分析
        other_ref = tmp_path / "other_in.mp4"
        other_dist = tmp_path / "other_out.mp4"
        panel.set_paths(str(other_ref), str(other_dist))
        assert panel.auto_analyze(str(other_ref), str(other_dist)) is False
        assert Path(panel.ed_ref.text()) == Path(clips["long_ref"])
        assert Path(panel.ed_dist.text()) == Path(clips["long_dist"])

        assert _wait_until(lambda: not panel.is_running()) is True
        dist = Path(clips["long_dist"])
        assert dist.with_name(dist.stem + ".quality.txt").is_file()
        assert not other_dist.with_name(
            other_dist.stem + ".quality.txt").exists()
        wd = panel._last_workdir
        text = (wd / "report.txt").read_text(encoding="utf-8")
        assert str(dist) in text
        assert str(other_dist) not in text
    finally:
        panel.shutdown()


def test_panel_auto_analyze_respects_checkbox(qt_app, clips, tmp_path,
                                              monkeypatch, no_modal):
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.cmb_mode.setCurrentIndex(1)          # 抽样，避免全量确认框
        panel.sp_count.setValue(1)
        panel.sp_dur.setValue(5)
        assert panel.auto_analyze(clips["long_ref"],
                                  clips["long_dist"]) is False   # 未勾选
        panel.chk_auto.setChecked(True)
        assert panel.auto_analyze("不存在的文件.mp4",
                                  clips["long_dist"]) is False
        assert panel.auto_analyze(clips["long_ref"],
                                  clips["long_dist"]) is True
        assert _wait_until(lambda: not panel.is_running()) is True
        assert "VMAF" in panel.txt_report.toPlainText()
    finally:
        panel.shutdown()


def test_panel_full_mode_requires_confirmation(qt_app, clips, tmp_path,
                                               monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.No))
    panel = qp.QualityPanel()
    try:
        panel.set_paths(clips["long_ref"], clips["long_dist"])
        panel.cmb_mode.setCurrentIndex(2)          # 全量
        panel.start_analysis()
        assert panel.is_running() is False
        assert "未确认" in panel.lbl_state.text()
    finally:
        panel.shutdown()


# ============================================================ 帧率对齐评价（批次 3）
def _ref60(**kw) -> VideoSpec:
    base = dict(avg_frame_rate="60/1", r_frame_rate="60/1", duration=3.0,
                frame_count=180)
    base.update(kw)
    return _spec(**base)


def _dist30(**kw) -> VideoSpec:
    base = dict(avg_frame_rate="30/1", r_frame_rate="30/1", duration=3.0,
                frame_count=90)
    base.update(kw)
    return _spec(**base)


def test_plan_frame_match_only_accepts_integer_higher_fps():
    assert quality.plan_frame_match(quality.COMPARE_STRICT,
                                    _ref60(), _dist30()) is None

    ok = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                  _ref60(), _dist30())
    assert ok["ok"] is True and ok["needed"] is True and ok["k"] == 2

    same = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                    _dist30(), _dist30())
    assert same["ok"] is True and same["needed"] is False

    reverse = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                       _dist30(), _ref60())
    assert reverse["ok"] is False and "插帧" in reverse["detail"]

    non_integer = quality.plan_frame_match(
        quality.COMPARE_FRAME_MATCH, _ref60(),
        _spec(avg_frame_rate="24/1", r_frame_rate="24/1"))
    assert non_integer["ok"] is False and "整数倍" in non_integer["detail"]


def test_decimate_filter_is_time_anchored_not_frame_index():
    plan = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                    _ref60(), _dist30())
    vf = quality.decimate_filter(plan, 1.0, 0)
    assert "round((t+1.000000)*60.000000)" in vf     # 绝对时间锚定
    assert vf.endswith(",2),0)'")
    assert "mod(n," not in vf                         # 不用帧序号
    # 窗口与全片用同一条规则，只是锚点不同
    assert quality.decimate_filter(plan, 0.0, 0) != vf


def test_pair_graph_decimates_reference_branch_only():
    plan = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                    _ref60(), _dist30())
    vf = quality.decimate_filter(plan, 0.0, 0)
    graph = quality.pair_graph("libvmaf=x", None, vf)
    # 抽帧时两侧都归一到 AVTB 并 setpts 归零，强制按帧序配对
    assert graph == (
        f"[0:v]settb=AVTB,setpts=PTS-STARTPTS[ds];"
        f"[1:v]{vf},settb=AVTB,setpts=PTS-STARTPTS[d1];"
        f"[ds][d1]libvmaf=x")
    # 不抽帧时保持原样，不加多余滤镜
    assert quality.pair_graph("libvmaf=x", None, "") == "[0:v][1:v]libvmaf=x"


def test_spec_commands_request_container_duration_and_start():
    """Matroska 视频流没有 stream.duration：两个规格命令都要请求流标签与容器字段。"""
    for cmd in (quality.build_spec_command("x.mkv"),
                quality.build_probe_spec_command("x.mkv")):
        entries = cmd[cmd.index("-show_entries") + 1]
        assert "stream_tags=DURATION" in entries
        assert "format=start_time,duration" in entries


def test_parse_probe_output_mkv_duration_fallbacks():
    # MKV/WebM：视频流没有 duration，只有流标签 DURATION（11.633 而非 format 的 11.7）
    mkv = ("{\"streams\":[{\"width\":1440,\"height\":1080,\"pix_fmt\":\"yuv420p\","
           "\"avg_frame_rate\":\"30/1\",\"r_frame_rate\":\"30/1\","
           "\"start_time\":\"0.033000\","
           "\"tags\":{\"DURATION\":\"00:00:11.633000000\"}}],"
           "\"format\":{\"start_time\":\"0.033000\",\"duration\":\"11.700000\"}}")
    spec, _ = quality.parse_probe_output("a.mkv", mkv)
    assert spec.duration == pytest.approx(11.633, abs=1e-6)
    assert spec.start_time == pytest.approx(0.033)
    assert spec.format_start_time == pytest.approx(0.033)

    # 流标签也没有时退回 format.duration；start_time 缺失时退回 format.start_time
    bare = ("{\"streams\":[{\"width\":640,\"height\":360,"
            "\"avg_frame_rate\":\"30/1\"}],"
            "\"format\":{\"start_time\":\"0.500000\",\"duration\":\"4.200000\"}}")
    spec2, _ = quality.parse_probe_output("b.webm", bare)
    assert spec2.duration == pytest.approx(4.2)
    assert spec2.start_time == pytest.approx(0.5)

    # MP4：stream.duration 优先于流标签（两者口径不同时不能读标签）
    mp4 = ("{\"streams\":[{\"width\":640,\"height\":360,"
           "\"avg_frame_rate\":\"30/1\",\"start_time\":\"0.033008\","
           "\"duration\":\"11.600000\","
           "\"tags\":{\"DURATION\":\"00:00:99.000000000\"}}],"
           "\"format\":{\"start_time\":\"0.000000\",\"duration\":\"11.633008\"}}")
    spec3, _ = quality.parse_probe_output("c.mp4", mp4)
    assert spec3.duration == pytest.approx(11.6)
    assert spec3.format_start_time == pytest.approx(0.0)


def test_calibration_frame_and_ref_seek():
    crc = "#tb 0: 1/1000000\n0,      16276,      16276,    33333,  2332800, 0x88f517bd\n"
    # 30fps mp4，视频首帧 0.033008、format 起点 0：seek 3.450033 落在第 103 帧
    assert quality.calibration_frame(crc, 3.450033, 0.033008, 30.0) == 103
    # 无音轨 mkv，首帧偏移为 0：同一 seek 落在第 104 帧
    assert quality.calibration_frame(crc, 3.450033, 0.0, 30.0) == 104
    assert quality.calibration_frame("", 1.0, 0.0, 30.0) is None

    ref = _ref60()
    ref.start_time = 0.03
    # 参考第 206±offset 个源帧（首帧 0.03 起）的中点 seek
    assert quality.neighbor_ref_seek(ref, 206, 0) == pytest.approx(
        0.03 + 206 / 60 - 0.5 / 60, abs=1e-6)
    assert quality.neighbor_ref_seek(ref, 206, -1) == pytest.approx(
        0.03 + 205 / 60 - 0.5 / 60, abs=1e-6)
    assert quality.neighbor_ref_seek(ref, 0, -2) == 0.0          # 夹到 ≥ 0

    # 首帧偏移：start_time − format_start_time（不小于 0）
    no_audio = _dist30(start_time=0.033, format_start_time=0.033)
    with_audio = _dist30(start_time=0.033008, format_start_time=0.0)
    assert quality.first_frame_offset(no_audio) == pytest.approx(0.0)
    assert quality.first_frame_offset(with_audio) == pytest.approx(0.033008, abs=1e-6)


def test_frame_match_command_locks_inputs_and_adds_passthrough():
    plan = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                    _ref60(), _dist30())
    cmd = quality.build_vmaf_command("d.mp4", "r.mp4", decim=plan)
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["d.mp4", "r.mp4"]               # 失真在前，顺序不变
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert "select=" in lavfi and lavfi.index("[1:v]") < lavfi.index("libvmaf")
    assert cmd[cmd.index("-fps_mode") + 1] == "passthrough"


def test_parse_framecrc_pts_uses_timebase_and_sorts():
    text = ("#tb 0: 1/60\n"
            "0,          2,          2,        1,    86400, 0x7e185d4f\n"
            "0,          0,          0,        1,    86400, 0x11111111\n"
            "0,          4,          4,        1,    86400, 0x22222222\n")
    pts = quality.parse_framecrc_pts(text)
    assert pts == [0.0, pytest.approx(2 / 60), pytest.approx(4 / 60)]
    assert quality.parse_framecrc_pts("0, 0, 0, 1, 1, 0x0") == []


def test_frame_pts_command_pins_microsecond_timebase():
    """framecrc 默认把 -ss 后的相对时间戳量化到 1/帧率（原片 1/60、成片 1/30），
    误差 ±16.7ms 已超过半个源帧容差 8.3ms —— 必须固定微秒时间基。"""
    cmd = quality.build_frame_pts_command("r.mkv", 951.379, 5.0, "select='1'")
    assert cmd[cmd.index("-enc_time_base") + 1] == "1/1000000"
    assert cmd[-3:] == ["-f", "framecrc", "-"]
    vf = cmd[cmd.index("-vf") + 1]
    assert vf.startswith("select='1'") and vf.endswith("settb=AVTB")
    # 成片侧不带抽帧滤镜也要归一 + 固定时间基
    cmd2 = quality.build_frame_pts_command("d.mkv", 951.379, 5.0)
    assert cmd2[cmd2.index("-enc_time_base") + 1] == "1/1000000"
    assert cmd2[cmd2.index("-vf") + 1] == "settb=AVTB"


def _framecrc_pts(cmd: list[str]) -> list[float]:
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=CREATE_NO_WINDOW)
    return quality.parse_framecrc_pts(p.stdout)


def test_decimated_pairing_is_stable_across_windows(tmp_path):
    """回归：60→30 帧率对齐时，正确相位必须对任意 seek 位置都配得上。

    修之前 framecrc 把相对时间戳量化到 1/60、1/30，同一相位在一个窗口全配上、
    另一个窗口 0 帧配上，流水线锁定错相位后第二个窗口被拒（decim_pair）。
    """
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    ref, dist = tmp_path / "r60.mkv", tmp_path / "d30.mkv"
    _gen(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=60:duration=4",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
          "-pix_fmt", "yuv420p"], ref)
    _gen(["-i", str(ref), "-vf", "fps=30", "-c:v", "libx264",
          "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p"], dist)
    plan = quality.plan_frame_match(quality.COMPARE_FRAME_MATCH,
                                    quality.quick_spec(str(ref)),
                                    quality.quick_spec(str(dist)))
    tol = 0.5 / 60.0
    passed: dict[float, list[int]] = {}
    for start in (0.137, 1.379, 2.026):
        d_pts = _framecrc_pts(quality.build_frame_pts_command(
            str(dist), start, 1.0))
        assert d_pts, "成片时间戳应可读"
        ok_phases = []
        for phase in range(int(plan["k"])):
            vf = quality.decimate_filter(dict(plan, phase=phase), start, phase)
            r_pts = _framecrc_pts(quality.build_frame_pts_command(
                str(ref), start, 1.0, vf))
            if quality.pair_decimated(r_pts, d_pts, tol)["ok"]:
                ok_phases.append(phase)
        passed[start] = ok_phases
    assert all(len(v) == 1 for v in passed.values()), passed
    assert len({tuple(v) for v in passed.values()}) == 1, passed


def test_pair_decimated_tolerance_must_be_half_source_interval():
    dist = [i / 30.0 for i in range(10)]
    ref = list(dist)                                   # 抽帧后落在成片网格上
    assert quality.pair_decimated(ref, dist, 0.5 / 60.0)["ok"] is True

    wrong = [t + 1 / 60.0 for t in dist]               # 相位错一档：偏一个源帧
    assert quality.pair_decimated(wrong, dist, 0.5 / 60.0)["ok"] is False
    # 容差若误取「半个成片帧间隔」，错误相位会被放过
    assert quality.pair_decimated(wrong, dist, 0.5 / 30.0 + 1e-9)["ok"] is True


def test_precheck_frame_match_l1_rules():
    ref, dist = _ref60(), _dist30()
    pre = quality.evaluate_precheck(ref, dist, [], [], probe=_pass_probe(),
                                    skip_timeline=True,
                                    compare=quality.COMPARE_FRAME_MATCH)
    assert pre.ok is True and pre.mode == quality.COMPARE_FRAME_MATCH
    assert any("帧率对齐评价" in n for n in pre.notes)

    strict = quality.evaluate_precheck(ref, dist, [], [], probe=_pass_probe(),
                                       skip_timeline=True)
    assert strict.ok is False and strict.code == "fps"
    assert any("帧率对齐评价" in r for r in strict.reasons)

    bad_res = quality.evaluate_precheck(
        _spec(avg_frame_rate="60/1", r_frame_rate="60/1"),
        _spec(avg_frame_rate="30/1", r_frame_rate="30/1", width=320, height=180),
        [], [], probe=_pass_probe(), skip_timeline=True,
        compare=quality.COMPARE_FRAME_MATCH)
    assert bad_res.ok is False and bad_res.code == "resolution"


def test_judge_probe_neighbors_verdicts():
    times = [0.3, 0.9, 1.5, 2.1, 2.7]

    def scores(grid, prev2, prev, next_, next2):
        return {-2: [prev2] * 5, -1: [prev] * 5, 0: [grid] * 5,
                1: [next_] * 5, 2: [next2] * 5}

    # 时间网格同帧最好 → pass，内容偏移 0
    ok = quality.judge_probe_neighbors(times, scores(0.967, 0.90, 0.935, 0.939, 0.90))
    assert ok.verdict == "pass" and ok.content_offset == 0

    # 成片帧固定对应参考的后一源帧（ffmpeg fps 滤镜在源首帧非 0 时的常态）：
    # 后一源帧最好且优势明显 → pass，content_offset=+1（由评分阶段换相位校准）
    nxt = quality.judge_probe_neighbors(
        times, scores(0.889, 0.83, 0.888, 0.973, 0.940))
    assert nxt.verdict == "pass" and nxt.content_offset == 1
    assert "后一源帧" in nxt.detail and "偏移 +1" in nxt.detail

    prev = quality.judge_probe_neighbors(
        times, scores(0.889, 0.940, 0.973, 0.888, 0.83))
    assert prev.verdict == "pass" and prev.content_offset == -1

    # 最好方向是 ±2 源帧：错开不止 1 个源帧 → suspect（不再说「错位一个源帧」）
    far = quality.judge_probe_neighbors(
        times, scores(0.891, 0.967, 0.908, 0.876, 0.855))
    assert far.verdict == "suspect" and far.content_offset is None
    assert "错开不止 1 个源帧" in far.detail
    assert "没有稳定的逐帧对应关系" in far.detail

    # 方向在各探针点之间摇摆：同帧与后一帧互有胜负、中位数打平 → suspect
    swing = {-2: [0.90] * 5, -1: [0.90] * 5,
             0: [0.95, 0.95, 0.94, 0.94, 0.94],
             1: [0.94, 0.94, 0.95, 0.94, 0.94], 2: [0.90] * 5}
    shaky = quality.judge_probe_neighbors(times, swing)
    assert shaky.verdict == "suspect" and shaky.content_offset is None
    assert "互相矛盾" in shaky.detail
    assert "没有稳定的逐帧对应关系" in shaky.detail

    # 静态画面：五个方向完全一样 → 分辨不出方向，但时间轴由 L2 验证过，
    # 按时间网格同帧评分（pass + ambiguous），不再拒绝出分
    static = quality.judge_probe_neighbors(
        times, scores(0.99, 0.99, 0.99, 0.99, 0.99))
    assert static.verdict == "pass" and static.content_offset == 0
    assert static.ambiguous is True and "静态" in static.detail

    missing = quality.judge_probe_neighbors(
        times, {-2: [0.9] * 5, -1: [0.9] * 5, 0: [0.97] * 5, 1: [0.9] * 5,
                2: [0.9] * 2})
    assert missing.verdict == "failed"


def test_judge_probe_neighbors_tolerates_uninformative_points():
    """各点分辨力不同：只要每点都「能接受 0 方向、分辨不出别的方向」，
    交集含 0 就应按时间网格同帧评分；真实 60fps 录屏素材就是这种分布。"""
    times = [1.0, 2.0, 3.0, 4.0, 5.0]

    def row(grid, next_, prev=0.90, prev2=0.86, next2=0.86):
        return {-2: prev2, -1: prev, 0: grid, 1: next_, 2: next2}

    # 仿真真实素材（按 C 锚定后的坐标）：5 个点里 2 个点 0 明显最好、2 个点
    # 0 与 −1 几乎并列、1 个点全方向静态 → 交集 {0}。
    # 旧「中位数差 ≥ 0.005」判定在同样数据上中位数差只有 0.00095，会判 suspect
    rows = [
        {-2: 0.86, -1: 0.973260, 0: 0.973268, 1: 0.86, 2: 0.86},
        {-2: 0.86, -1: 0.884, 0: 0.9675, 1: 0.86, 2: 0.86},
        {-2: 0.86, -1: 0.974231, 0: 0.974212, 1: 0.86, 2: 0.86},
        {-2: 0.990, -1: 0.990, 0: 0.990, 1: 0.990, 2: 0.990},
        {-2: 0.86, -1: 0.969091, 0: 0.976741, 1: 0.86, 2: 0.86},
    ]
    scores = {off: [r[off] for r in rows] for off in quality.NEIGHBOR_OFFSETS}
    res = quality.judge_probe_neighbors(times, scores)
    assert res.verdict == "pass" and res.content_offset == 0
    assert res.ambiguous is True          # 有并列点，备注里要说明

    # 全部点都分不出 0 与 +1：含 0 → 按时间网格评分，但标 ambiguous
    rows = [row(0.975, 0.974)] * 5
    scores = {off: [r[off] for r in rows] for off in quality.NEIGHBOR_OFFSETS}
    tie = quality.judge_probe_neighbors(times, scores)
    assert tie.verdict == "pass" and tie.content_offset == 0
    assert tie.ambiguous is True and "候选方向交集 +0 / +1" in tie.detail

    # 某点 +2 明显最好、其余点 0 明显最好 → 交集为空 → suspect
    rows = [row(0.86, 0.87, next2=0.97)] + [row(0.97, 0.92)] * 4
    scores = {off: [r[off] for r in rows] for off in quality.NEIGHBOR_OFFSETS}
    bad = quality.judge_probe_neighbors(times, scores)
    assert bad.verdict == "suspect" and bad.content_offset is None


def test_neighbor_base_index_anchors_to_time_phase():
    """探针「0 方向」必须锚到时间相位实际选中的源帧（C）。"""
    # 合成素材两侧首帧都从 0 起：锚定结果 = k × j（与旧行为一致）
    ref = _ref60()
    dist = _dist30()
    assert quality.neighbor_base_index(ref, 2, 103, dist, ts_phase=0) == 206
    # 两侧首帧严格对齐时，第 103 帧（3.4333s）左右两侧的相位 1 帧等距，
    # 取哪一个都行（相对它 +1 或 −1 都能指回同一网格帧 206）
    assert quality.neighbor_base_index(ref, 2, 103, dist, ts_phase=1) in (205, 207)

    # 真实素材口径：mkv 原片首帧 0.021（format 0），成片首帧 0.033
    ref_mkv = _ref60(start_time=0.021, format_start_time=0.0, duration=1273.5)
    dist_mkv = _dist30(start_time=0.033, format_start_time=0.0, duration=1273.5)
    j = 11461                 # t ≈ 382.0663s，对应原片帧号约 22922.7
    # 时间相位 0 选中的是第 22923 个源帧（不是 k×j=22922）
    assert quality.source_frame_phase(ref_mkv, 22923, 2) == 0
    assert quality.source_frame_phase(ref_mkv, 22922, 2) == 1
    assert quality.neighbor_base_index(ref_mkv, 2, j, dist_mkv, ts_phase=0) == 22923
    # 时间相位 1 选中的是离 382.0663s 最近的相位 1 帧：22922
    assert quality.neighbor_base_index(ref_mkv, 2, j, dist_mkv, ts_phase=1) == 22922
    # 没有 dist_spec 时退回 k×j
    assert quality.neighbor_base_index(ref_mkv, 2, j, None, ts_phase=0) == 22922


def test_parse_activity_output_and_plan_probe_times():
    text = ("[Parsed_metadata_4 @ 0x1] frame:0    pts:4188    pts_time:4.188\n"
            "[Parsed_metadata_4 @ 0x1] lavfi.signalstats.YAVG=4.58925\n"
            "[Parsed_metadata_4 @ 0x1] frame:1    pts:8354    pts_time:8.354\n"
            "[Parsed_metadata_4 @ 0x1] lavfi.signalstats.YAVG=80.0\n")
    parsed = quality.parse_activity_output(text)
    assert len(parsed) == 2
    assert parsed[0] == pytest.approx((4.188, 4.58925))
    assert parsed[1] == pytest.approx((8.354, 80.0))
    assert quality.parse_activity_output("") == []

    # 5 等分、margin=min(10, 5%×100)=5：每段 [5,23) [23,41) [41,59) [59,77) [77,95]
    samples = [(1.0, 99.0),                       # 首端余量内，忽略
               (10.0, 4.0), (20.0, 9.0),          # 段 0 → 20
               (25.0, 5.0), (30.0, 5.0),          # 段 1 并列 → 取最早 25
               (45.0, 2.0),                       # 段 2 → 45
               (60.0, 6.0), (70.0, 6.5),          # 段 3 → 70
               (80.0, 1.0),                       # 段 4 → 80
               (99.0, 100.0)]                     # 尾端余量内，忽略
    assert quality.plan_probe_times(samples, 100.0) == [20.0, 25.0, 45.0, 70.0, 80.0]

    # 某段没有采样 → 不猜，返回 []（调用方退回等间距）
    assert quality.plan_probe_times(
        [s for s in samples if s[0] != 45.0], 100.0) == []
    assert quality.plan_probe_times([], 100.0) == []
    assert quality.plan_probe_times(samples, 0.0) == []
    # 某段只有负活动度（异常值不计入）→ 该段视为无采样，返回 []
    assert quality.plan_probe_times(
        [(45.0, -1.0)] + [s for s in samples if s[0] != 45.0], 100.0) == []


def test_scan_activity_degrades_gracefully(tmp_path):
    """预扫失败（文件不存在 / ffmpeg 报错）不抛异常，调用方退回等间距。"""
    spec = _ref60(duration=3.0)
    samples, meta = quality.scan_activity(
        str(tmp_path / "missing.mkv"), spec, tmp_path, timeout=20)
    assert samples == [] and meta["reason"]
    assert meta["points"] == 0


def test_activity_scan_finds_high_motion_moments(tmp_path):
    """静止段活动度低、运动段活动度高；自适应探针点落在高变化时刻。"""
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    clip = tmp_path / "mixed.mp4"
    bg, fg = tmp_path / "bg.mp4", tmp_path / "fg.mp4"
    enc = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
           "-pix_fmt", "yuv420p"]
    _gen(["-f", "lavfi", "-i", "color=c=black:s=160x90:r=30:d=2"] + enc, bg)
    _gen(["-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=2"] + enc, fg)
    _gen(["-i", str(bg), "-i", str(fg), "-filter_complex",
          "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]"] + enc, clip)
    spec = quality.quick_spec(str(clip))
    assert spec is not None and spec.duration > 3.5
    samples, meta = quality.scan_activity(str(clip), spec, tmp_path, timeout=30)
    assert len(samples) >= 6, meta
    early = [a for t, a in samples if t < 1.8]
    late = [a for t, a in samples if t > 2.2]
    assert early and late
    assert max(early) < min(late)                  # 运动段明显更活跃
    plan = quality.plan_probe_times(samples, spec.duration)
    assert len(plan) == len(quality.PROBE_FRACTIONS)
    assert plan == sorted(plan)
    assert all(0.1 < t < spec.duration - 0.1 for t in plan)


def test_neighbor_probe_commands_use_explicit_seeks():
    calib = quality.build_probe_calib_command("d.mkv", 3.450033)
    assert calib[calib.index("-ss") + 1] == "3.450033"
    assert calib[calib.index("-frames:v") + 1] == "1"
    assert calib[calib.index("-enc_time_base") + 1] == "1/1000000"
    assert "showinfo" not in " ".join(calib)
    assert calib[-3:] == ["-f", "framecrc", "-"]
    assert "-an" in calib

    cmd = quality.build_neighbor_probe_command("d.mp4", "r.mp4", 3.4497,
                                               3.408333, "n.log")
    seeks = [float(cmd[i + 1]) for i, a in enumerate(cmd) if a == "-ss"]
    assert seeks == [pytest.approx(3.4497, abs=1e-6),
                     pytest.approx(3.408333, abs=1e-6)]
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["d.mp4", "r.mp4"]
    lavfi = cmd[cmd.index("-lavfi") + 1]
    assert lavfi.count("settb=AVTB") == 2
    assert lavfi.count("setpts=PTS-STARTPTS") == 2
    assert "select=" not in lavfi                       # 邻帧探针不抽帧
    assert "-fps_mode" not in cmd


def test_precheck_tolerates_measured_fps_and_duration_rounding():
    """实测素材：60.0017fps vs 60fps（相对差 0.003%）、时长差 17~50ms 都该放行。"""
    ref = _ref60(avg_frame_rate="695000/11583", r_frame_rate="60/1",
                 start_time=0.03, duration=11.583, format_start_time=0.0)
    # 严格模式：60fps 成片 697 帧，尾部多 2 帧（33.7ms）
    dist60 = _spec(avg_frame_rate="60/1", r_frame_rate="60/1", start_time=0.033008,
                   duration=11.616667, frame_count=697)
    pts60 = [i / 60 for i in range(697)]
    pre = quality.evaluate_precheck(ref, dist60, pts60, pts60,
                                    probe=_pass_probe())
    assert pre.ok is True, pre.reasons

    # 24fps 之类真的帧率不同仍拒绝
    bad = quality.evaluate_precheck(ref, _spec(avg_frame_rate="24/1",
                                               r_frame_rate="24/1"),
                                    [], [], probe=_pass_probe(),
                                    skip_timeline=True)
    assert bad.ok is False and bad.code == "fps"

    # 帧率对齐模式：mkv 时长口径 11.633 vs 原片 11.583（差 50ms）→ 通过
    dist30_mkv = _dist30(start_time=0.033, duration=11.633,
                         format_start_time=0.033, frame_count=348)
    fm = quality.evaluate_precheck(ref, dist30_mkv, [], [], probe=_pass_probe(),
                                   skip_timeline=True,
                                   compare=quality.COMPARE_FRAME_MATCH)
    assert fm.ok is True, fm.reasons
    assert any("容器时长口径" in n for n in fm.notes)

    # 旧 -r 30 压出来的 mkv（350 帧、11.666s，差 83ms）仍被拦
    bad_mkv = _dist30(start_time=0.0, duration=11.666,
                      format_start_time=0.0, frame_count=350)
    fm_bad = quality.evaluate_precheck(ref, bad_mkv, [], [], probe=_pass_probe(),
                                       skip_timeline=True,
                                       compare=quality.COMPARE_FRAME_MATCH)
    assert fm_bad.ok is False and fm_bad.code == "duration"


# ============================================================ 时长口径 / 帧时间轴跨度（批次 5）
def test_tail_pts_command_seeks_to_file_tail_and_reads_to_eof():
    cmd = quality.build_tail_pts_command("a.mkv", 11.650)
    assert "-count_packets" not in cmd
    interval = cmd[cmd.index("-read_intervals") + 1]
    assert interval == "6.650%"          # 只给起点 = 从末段读至文件尾
    # 短片（≤ 回退秒数）直接全读：起点为 0 的区间 "0.000%" 在起始时间非 0 的
    # MP4 上实测偶发返回空包列表（同一文件时好时坏），不做 0 起点 seek
    short = quality.build_tail_pts_command("b.mp4", 2.0)
    assert "-read_intervals" not in short
    assert short[-1] == "b.mp4"


def test_parse_pts_json_and_timeline_duration_from_last_pts():
    text = json.dumps({"packets": [{"pts_time": "11.633000"},
                                   {"pts_time": "11.583000"},
                                   {"pts_time": None}]})
    assert quality.parse_pts_json(text) == [11.583, 11.633]
    assert quality.parse_pts_json("not json") == []
    assert quality.parse_pts_json("") == []

    # 实测素材：695 帧 60fps，原始首帧 0.030s / 末帧 11.630s（容器报 11.583s），
    # 成片首帧 0.033s / 末帧 11.633s（容器报 11.650s）→ 帧时间轴跨度都是 11.617s
    ref = _ref60(avg_frame_rate="695000/11583", r_frame_rate="60/1",
                 start_time=0.03, duration=11.583)
    dist = _spec(avg_frame_rate="60/1", r_frame_rate="60/1",
                 start_time=0.033, duration=11.650)
    ref_span = quality.timeline_duration_from_last_pts(ref, [11.63])
    dist_span = quality.timeline_duration_from_last_pts(dist, [11.633])
    assert ref_span == pytest.approx(11.6167, abs=1e-4)
    assert dist_span == pytest.approx(11.6167, abs=1e-4)
    assert abs(ref_span - dist_span) < 1e-3
    # 读不到帧 / 帧率未知 → 0（退回容器时长，不猜）
    assert quality.timeline_duration_from_last_pts(dist, []) == 0.0
    unknown = _spec(avg_frame_rate="0/0", r_frame_rate="0/0")
    assert quality.timeline_duration_from_last_pts(unknown, [11.6]) == 0.0


def test_precheck_duration_uses_timeline_span_not_container_metadata():
    """同一批 695 帧：MP4 报 11.583s、MKV 报 11.650s（容器口径不同）。
    帧时间轴跨度两侧都是 11.617s → 放行并备注；跨度没测到时仍按容器时长拒绝。"""
    ref = _ref60(avg_frame_rate="695000/11583", r_frame_rate="60/1",
                 start_time=0.03, duration=11.583, frame_count=695)
    dist = _ref60(avg_frame_rate="60/1", r_frame_rate="60/1",
                  start_time=0.033, duration=11.650, frame_count=695,
                  format_start_time=0.033)
    before = quality.evaluate_precheck(ref, dist, [], [], probe=None,
                                       require_probe=False, skip_timeline=True)
    assert before.ok is False and before.code == "duration"

    ref.timeline_duration = 11.616667
    dist.timeline_duration = 11.616667
    after = quality.evaluate_precheck(ref, dist, [], [], probe=None,
                                      require_probe=False, skip_timeline=True)
    assert after.ok is True, after.reasons
    dur = next(c for c in after.checks if c.name == "duration")
    assert dur.ok and "帧时间轴跨度" in dur.detail
    assert any("容器报告时长不同" in n and "帧时间轴" in n for n in after.notes)

    # 帧时间轴真的对不上（成片短了 3 帧）仍拒绝
    dist.timeline_duration = 11.616667 - 3 / 60
    bad = quality.evaluate_precheck(ref, dist, [], [], probe=None,
                                    require_probe=False, skip_timeline=True)
    assert bad.ok is False and bad.code == "duration"


def test_pipeline_tail_probe_only_when_duration_is_the_only_failure(tmp_path):
    from compressor.quality_result import CheckItem, PrecheckResult

    pipe = quality.QualityPipeline("d.mkv", "r.mp4", tmp_path)

    def _pre(*fails):
        checks = [CheckItem("L1", "resolution", "分辨率一致", True)]
        checks += [CheckItem("L1", n, n, False) for n in fails]
        return PrecheckResult(ok=False, code=(fails[0] if fails else ""),
                              checks=checks)

    assert pipe._needs_tail_probe(_pre("duration")) is True
    assert pipe._needs_tail_probe(_pre("duration", "fps")) is False
    assert pipe._needs_tail_probe(_pre("fps")) is False
    # 帧率对齐评价不走末段复测
    pipe.compare = quality.COMPARE_FRAME_MATCH
    assert pipe._needs_tail_probe(_pre("duration")) is False


@pytest.fixture(scope="module")
def mkv_container_clips(tmp_path_factory):
    """同一批帧、不同容器时长口径：MP4 样本和 3.000s，MKV 的 DURATION 3.050s。"""
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    if not quality.libvmaf_available():
        pytest.skip("本机 ffmpeg 未编译 libvmaf")
    d = tmp_path_factory.mktemp("quality_container_dur")
    base = d / "base.mp4"
    ref = d / "ref.mp4"
    dist = d / "dist.mkv"
    _gen(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=3",
          "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p"], base)
    # 首帧起点 0.05s：MP4 的 stream.duration 仍是样本和 3.000s，
    # 转成 MKV 后 DURATION 标签 = 末帧 pts + 末帧时长 = 3.050s
    _gen(["-itsoffset", "0.05", "-i", str(base), "-c", "copy"], ref)
    _gen(["-copyts", "-i", str(ref), "-c", "copy"], dist)
    return {"ref": str(ref), "dist": str(dist)}


def test_end_to_end_tolerates_mkv_container_duration_convention(
        mkv_container_clips, tmp_path):
    ref_spec = quality.quick_spec(mkv_container_clips["ref"])
    dist_spec = quality.quick_spec(mkv_container_clips["dist"])
    # 前提：两侧容器报告的时长确实差出容差（否则这条测试没在测东西）
    assert dist_spec.duration - ref_spec.duration == pytest.approx(0.05, abs=1e-3)
    before = quality.evaluate_precheck(ref_spec, dist_spec, [], [], probe=None,
                                       require_probe=False, skip_timeline=True)
    assert before.ok is False and before.code == "duration"

    result = quality.analyze(mkv_container_clips["dist"], mkv_container_clips["ref"],
                             tmp_path)
    assert result.ok is True, (result.precheck.reasons
                               if result.precheck else result.notes)
    assert result.mode == quality.COMPARE_STRICT
    assert result.vmaf is not None and result.ssim is not None
    checks = {c.name: c for c in result.precheck.checks}
    assert checks["duration"].ok and "帧时间轴跨度" in checks["duration"].detail
    assert any("容器报告时长不同" in w for w in result.warnings)


@pytest.fixture(scope="module")
def fm_clips(tmp_path_factory):
    if not _ffmpeg_ok():
        pytest.skip("未找到 ffmpeg")
    if not quality.libvmaf_available():
        pytest.skip("本机 ffmpeg 未编译 libvmaf")
    d = tmp_path_factory.mktemp("quality_fm")
    ref60 = d / "ref60.mp4"
    dist30 = d / "dist30.mp4"
    shift1 = d / "dist30_shift1.mp4"
    offset2 = d / "dist30_offset2.mp4"
    dist24 = d / "dist24.mp4"
    _gen(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=3",
          "-c:v", "libx264", "-crf", "12", "-g", "6", "-pix_fmt", "yuv420p"],
         ref60)
    _gen(["-i", str(ref60), "-vf", "fps=30", "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], dist30)
    # 时间戳落在成片网格上，但内容固定对应参考的后一源帧（ref[2j+1]）：
    # 时间戳配对查不出来，靠内容探针识别出 +1 偏移并据此校准抽帧相位
    _gen(["-i", str(ref60),
          "-vf", "trim=start_frame=1,setpts=PTS-STARTPTS,fps=30",
          "-c:v", "libx264", "-crf", "32", "-pix_fmt", "yuv420p"], shift1)
    # 内容对应参考的后二源帧（ref[2j+2]）：错开不止 1 个源帧，必须拒绝
    _gen(["-i", str(ref60),
          "-vf", "trim=start_frame=2,setpts=PTS-STARTPTS,fps=30",
          "-c:v", "libx264", "-crf", "32", "-pix_fmt", "yuv420p"], offset2)
    _gen(["-i", str(ref60), "-vf", "fps=24", "-c:v", "libx264", "-crf", "32",
          "-pix_fmt", "yuv420p"], dist24)
    return {"ref60": str(ref60), "dist30": str(dist30),
            "dist30_shift1": str(shift1), "dist30_offset2": str(offset2),
            "dist24": str(dist24)}


def test_end_to_end_frame_match_60_to_30(fm_clips, tmp_path):
    result = quality.analyze(fm_clips["dist30"], fm_clips["ref60"], tmp_path,
                             compare=quality.COMPARE_FRAME_MATCH)
    assert result.ok is True
    assert result.compare == quality.COMPARE_FRAME_MATCH
    assert result.fps_align["k"] == 2 and result.fps_align["phase"] == 0
    assert result.vmaf.frames_scored == -(-90 // 5)   # 成片 90 帧，每 5 帧取 1
    assert result.ssim.frames == 90
    text = quality.render_report(result)
    assert "帧率对齐" in text and "不含降帧率本身的损失" in text
    assert "不可与严格模式" in text
    # ref60 关键帧间隔 6 帧（0.1s）：活动度预扫可用，探针点走自适应选取
    assert any("按画面活动度自适应选取" in w for w in result.warnings)


def test_end_to_end_strict_still_rejects_fps_mismatch(fm_clips, tmp_path):
    result = quality.analyze(fm_clips["dist30"], fm_clips["ref60"], tmp_path)
    assert result.ok is False
    assert result.precheck.code == "fps"
    assert any("帧率对齐评价" in r for r in result.precheck.reasons)
    assert result.vmaf is None


def test_end_to_end_frame_match_recalibrates_content_phase(fm_clips, tmp_path):
    """成片固定取参考后一源帧（ref[2j+1]）：内容探针判 +1 并换相位，正常出分。"""
    result = quality.analyze(fm_clips["dist30_shift1"], fm_clips["ref60"],
                             tmp_path, compare=quality.COMPARE_FRAME_MATCH)
    assert result.ok is True, result.precheck.reasons if result.precheck else ""
    fa = result.fps_align
    assert fa["content_offset"] == 1 and fa["ts_phase"] == 0 and fa["phase"] == 1
    probe = result.precheck.probe
    assert probe is not None and probe.verdict == "pass"
    assert probe.content_offset == 1
    assert probe.neighbor_next and probe.neighbor_prev2
    # 抽帧相位按内容对齐后，SSIM 应接近「按帧序一一配对」的水平而不是错一帧的低分
    assert result.ssim.frames == 90
    assert result.ssim.mean_all > 0.90
    text = quality.render_report(result)
    assert "内容相位" in text and "偏移 +1 源帧" in text


def test_end_to_end_frame_match_rejects_two_frame_content_offset(fm_clips,
                                                                 tmp_path):
    """成片内容错开 2 个源帧（ref[2j+2]）：内容探针拒绝，不出分。"""
    result = quality.analyze(fm_clips["dist30_offset2"], fm_clips["ref60"],
                             tmp_path, compare=quality.COMPARE_FRAME_MATCH)
    assert result.ok is False
    assert result.precheck.code == "probe"
    assert any("没有稳定的逐帧对应关系" in r for r in result.precheck.reasons)
    assert result.vmaf is None


def test_report_plain_summary_frame_match():
    from compressor.quality_result import PrecheckResult, SsimSummary

    result = QualityResult(
        ok=True, compare=quality.COMPARE_FRAME_MATCH,
        in_size=int(7.46 * 1024 * 1024), out_size=int(4.12 * 1024 * 1024),
        saved_ratio=44.71, in_bitrate=5386000, out_bitrate=2973000,
        vmaf=VmafSummary(model="m", n_subsample=5, frames_scored=70,
                         mean=92.92, harmonic_mean=92.86, p5=89.44,
                         minimum=88.86, psnr_y_mean=36.56),
        ssim=SsimSummary(frames=348, mean_all=0.9658),
        low_intervals=[
            {"start_s": 1.83, "end_s": 1.83, "frames": 1, "min": 89.44, "mean": 89.44},
            {"start_s": 10.0, "end_s": 10.33, "frames": 2, "min": 88.86, "mean": 89.14},
        ],
        low_stats={"median": 92.73, "margin": 3.0, "threshold": 89.73,
                   "total_frames": 70, "low_frames": 5, "ranges": 2,
                   "abs_low_frames": 0, "abs_threshold": 80.0},
        fps_align={"ref_fps": 60.002, "dist_fps": 30.0, "k": 2, "phase": 1},
        precheck=PrecheckResult(ok=True),
        sampling={"mode": "full"},
    )
    text = quality.render_report(result)
    assert text.index("【先看这里】") < text.index("详细数据与测量口径")
    assert text.index("详细数据与测量口径") < text.index("文件信息")
    summary = text.split("详细数据与测量口径", 1)[0]
    assert "44.71%" in summary and "92.92" in summary and "88.86" in summary
    assert "60 → 30 fps" in summary
    assert "不包含降帧率的损失" in summary
    assert "评分帧里没有低于 80 分的画面" in summary
    assert "不是合格线" in summary


def test_report_plain_summary_rejected():
    from compressor.quality_result import CheckItem, PrecheckResult

    result = QualityResult(
        ok=False, in_size=10 * 1024 * 1024, out_size=5 * 1024 * 1024,
        saved_ratio=50.0,
        precheck=PrecheckResult(
            ok=False, code="fps", reasons=["帧率不同：原始 60，成片 30"],
            checks=[CheckItem("L1", "fps", "帧率一致", False, "60 vs 30")]),
    )
    text = quality.render_report(result)
    summary = text.split("详细数据与测量口径", 1)[0]
    assert "为什么没有分数" in summary
    assert "帧率不同：原始 60，成片 30" in summary
    assert "未给出画质分数" in text


def test_end_to_end_frame_match_rejects_reverse_and_non_integer(fm_clips,
                                                                tmp_path):
    reverse = quality.analyze(fm_clips["ref60"], fm_clips["dist30"],
                              tmp_path / "rev",
                              compare=quality.COMPARE_FRAME_MATCH)
    assert reverse.ok is False and reverse.precheck.code == "fps"

    non_integer = quality.analyze(fm_clips["dist24"], fm_clips["ref60"],
                                  tmp_path / "ni",
                                  compare=quality.COMPARE_FRAME_MATCH)
    assert non_integer.ok is False and non_integer.precheck.code == "fps"


def test_panel_fps_hint_text(qt_app):
    from compressor import quality_panel as qp

    panel = qp.QualityPanel()
    try:
        base = {"fps_hint": {"mismatch": True, "supported": True,
                             "ref_fps": 60.0, "dist_fps": 30.0, "k": 2}}
        assert "帧率对齐评价" in panel._fps_hint_text(base)
        panel.cmb_compare.setCurrentIndex(
            panel.cmb_compare.findData(quality.COMPARE_FRAME_MATCH))
        assert "抽帧" in panel._fps_hint_text(base)
        unsupported = {"fps_hint": {"mismatch": True, "supported": False,
                                    "ref_fps": 60.0, "dist_fps": 24.0, "k": 1}}
        assert "拒绝出分" in panel._fps_hint_text(unsupported)
        assert panel._fps_hint_text({"fps_hint": {"mismatch": False}}) == ""
    finally:
        panel.shutdown()


def test_panel_auto_analyze_switches_to_frame_match(qt_app, fm_clips, tmp_path,
                                                    monkeypatch, no_modal):
    from compressor import quality_panel as qp

    monkeypatch.setattr(qp, "data_dir", lambda: tmp_path)
    panel = qp.QualityPanel()
    try:
        panel.cmb_mode.setCurrentIndex(2)          # 全量（3 秒素材）
        panel.chk_auto.setChecked(True)
        assert panel._compare_key() == quality.COMPARE_STRICT
        assert panel.auto_analyze(fm_clips["ref60"],
                                  fm_clips["dist30"]) is True
        assert panel._compare_key() == quality.COMPARE_FRAME_MATCH
        assert _wait_until(lambda: not panel.is_running()) is True
        text = panel.txt_report.toPlainText()
        assert "帧率对齐" in text and "VMAF" in text
    finally:
        panel.shutdown()
