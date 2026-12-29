"""端到端集成测试：使用真实 FFmpeg 生成素材并验证完整导出流程。

覆盖场景：多源片段拼接、快速/兼容两种模式、中文路径、无音轨输入、
非法时间范围、输出文件覆盖保护、任务取消、进度解析、媒体探测。
"""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from ffmpeg_service import (
    ExportResult,
    build_cut_command,
    export_project,
    run_ffmpeg,
)
from models import ClipItem, ExportMode, MediaInfo, OutputSettings, Project
from probe_service import probe_media


def _media(path: str) -> MediaInfo:
    return probe_media(path)


def _clip(path: str, start_ms: int, end_ms: int) -> ClipItem:
    return ClipItem(path, os.path.basename(path), start_ms, end_ms, media=_media(path))


def _make_project(clips, tmp_path, name="out.mp4", mode=ExportMode.FAST):
    return Project(
        clips=clips,
        output=OutputSettings(directory=str(tmp_path), filename=name, mode=mode),
    )


def _export(project, overwrite=False, on_progress=None, on_log=None) -> ExportResult:
    return export_project(
        project,
        threading.Event(),
        on_progress or (lambda p: None),
        on_log or (lambda t: None),
        overwrite=overwrite,
    )


# ---------------------------------------------------------------------------
# ffprobe 探测
# ---------------------------------------------------------------------------


class TestProbe:
    def test_probe_src_a(self, src_a):
        info = _media(src_a)
        assert 11_000 <= info.duration_ms <= 13_000
        assert (info.width, info.height) == (1280, 720)
        assert info.video_codec == "h264"
        assert info.has_audio
        assert 29.0 <= info.fps <= 31.0

    def test_probe_src_b_no_audio(self, src_b):
        info = _media(src_b)
        assert not info.has_audio
        assert (info.width, info.height) == (640, 360)

    def test_probe_multi_audio(self, src_multi_audio):
        info = _media(src_multi_audio)
        assert info.audio_stream_count == 2
        assert info.audio_streams[0].codec == "aac"
        assert info.audio_streams[1].codec == "aac"
        # 语言标签
        langs = {a.language for a in info.audio_streams}
        assert {"chi", "eng"} <= langs

    def test_probe_keyframe_interval(self, src_a):
        """src_a 为 -g 30 @30fps，关键帧间隔应约 1 秒（用于快速模式吸附提示）。"""
        info = _media(src_a)
        assert 800 <= info.keyframe_interval_ms <= 1300

    def test_probe_missing_file(self, tmp_path):
        from probe_service import ProbeError
        with pytest.raises(ProbeError):
            probe_media(os.path.join(tmp_path, "nope.mp4"))


# ---------------------------------------------------------------------------
# 快速模式导出
# ---------------------------------------------------------------------------


class TestFastExport:
    def test_two_segments_same_source(self, src_a, tmp_path):
        clips = [_clip(src_a, 1_000, 3_500), _clip(src_a, 5_000, 8_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "success", result.message
        out = project.output.output_path
        assert os.path.isfile(out) and os.path.getsize(out) > 0
        actual = probe_media(out).duration_ms
        expected = 2500 + 3000
        assert abs(actual - expected) <= max(1500, expected * 0.05)

    def test_three_segments_different_order(self, src_a, tmp_path):
        clips = [_clip(src_a, 6_000, 8_000), _clip(src_a, 0, 2_000), _clip(src_a, 3_000, 4_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "success", result.message
        expected = 2000 + 2000 + 1000
        actual = probe_media(project.output.output_path).duration_ms
        assert abs(actual - expected) <= max(1500, expected * 0.05)

    def test_chinese_path_source(self, src_cn, tmp_path):
        clips = [_clip(src_cn, 1_000, 5_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "success", result.message
        actual = probe_media(project.output.output_path).duration_ms
        assert abs(actual - 4000) <= 2000

    def test_inconsistent_sources_rejected(self, src_a, src_b, tmp_path):
        clips = [_clip(src_a, 0, 2_000), _clip(src_b, 0, 2_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "failed"
        assert "快速模式" in result.message

    def test_fast_mode_preserves_multiple_audio_tracks(self, src_multi_audio, tmp_path):
        """快速模式流复制应保留源的全部音轨（两条）。"""
        clips = [_clip(src_multi_audio, 1_000, 4_000),
                 _clip(src_multi_audio, 5_000, 8_000)]
        project = _make_project(clips, tmp_path, name="multi_fast.mp4",
                                mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "success", result.message
        info = probe_media(project.output.output_path)
        assert info.audio_stream_count == 2
        langs = {a.language for a in info.audio_streams}
        assert {"chi", "eng"} <= langs


# ---------------------------------------------------------------------------
# 兼容模式导出
# ---------------------------------------------------------------------------


class TestCompatExport:
    def test_mixed_sources_with_no_audio_input(self, src_a, src_b, tmp_path):
        clips = [_clip(src_a, 1_000, 4_000), _clip(src_b, 0, 3_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.COMPAT)
        result = _export(project)
        assert result.status == "success", result.message
        out = project.output.output_path
        info = probe_media(out)
        expected = 3000 + 3000
        assert abs(info.duration_ms - expected) <= max(1000, expected * 0.02)
        # 无音轨片段已被静音轨填充，输出应包含音轨
        assert info.has_audio
        assert (info.width, info.height) == (1280, 720)  # 统一分辨率
        assert info.video_codec == "h264"

    def test_compat_chinese_path(self, src_cn, tmp_path):
        clips = [_clip(src_cn, 1_000, 3_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.COMPAT)
        result = _export(project)
        assert result.status == "success", result.message

    def test_compat_multi_audio_fills_missing_tracks(self, src_multi_audio, src_b,
                                                     tmp_path):
        """双音轨片段 + 无音轨片段：输出统一为 2 条音轨，缺轨片段以静音补齐。"""
        clips = [_clip(src_multi_audio, 1_000, 4_000),
                 _clip(src_b, 0, 3_000)]
        project = _make_project(clips, tmp_path, name="multi_compat.mp4",
                                mode=ExportMode.COMPAT)
        result = _export(project)
        assert result.status == "success", result.message
        info = probe_media(project.output.output_path)
        assert info.audio_stream_count == 2
        for a in info.audio_streams:
            assert a.codec == "aac"
            assert a.sample_rate == 44100
            assert a.channels == 2
        expected = 3000 + 3000
        assert abs(info.duration_ms - expected) <= max(1000, expected * 0.02)

    def test_compat_progress_is_monotonic(self, src_a, tmp_path):
        clips = [_clip(src_a, 0, 3_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.COMPAT)
        progress = []
        result = _export(project, on_progress=progress.append)
        assert result.status == "success", result.message
        assert progress, "进度回调应至少触发一次"
        assert progress[0] >= 0.0
        assert progress[-1] >= 0.99

    def test_odd_target_is_evened_and_encodes(self, src_b, tmp_path):
        """回归：兼容模式目标宽高为奇数时必须先取偶。

        未取偶时 scale 的 SAR 舍入会让输出比 pad 目标大 1 像素，
        ffmpeg 直接报 "Padded dimensions cannot be smaller than input dimensions"，
        整个导出失败。这里用真实 ffmpeg 跑一遍确认修复有效。
        """
        media = probe_media(src_b)
        out = str(tmp_path / "odd_target.mp4")
        cmd = build_cut_command(src_b, 0.0, 1.0, out, ExportMode.COMPAT, media,
                                target_width=853, target_height=481)
        vf = cmd[cmd.index("-vf") + 1]
        assert "scale=854:482" in vf and "pad=854:482" in vf, vf
        code, cancelled = run_ffmpeg(cmd, 1_000, threading.Event(),
                                    lambda p: None, lambda t: None)
        assert not cancelled and code == 0, "奇数目标未取偶时 ffmpeg 会失败"
        info = probe_media(out)
        assert info.width % 2 == 0 and info.height % 2 == 0
        assert (info.width, info.height) == (854, 482)


# ---------------------------------------------------------------------------
# 校验 / 覆盖保护
# ---------------------------------------------------------------------------


class TestGuardrails:
    def test_invalid_time_range_fails(self, src_a, tmp_path):
        info = _media(src_a)
        bad = ClipItem(src_a, os.path.basename(src_a), 0, info.duration_ms + 5_000,
                       media=info)
        project = _make_project([bad], tmp_path, mode=ExportMode.FAST)
        result = _export(project)
        assert result.status == "failed"
        assert "超过源视频时长" in result.message

    def test_empty_project_fails(self, tmp_path):
        project = _make_project([], tmp_path)
        result = _export(project)
        assert result.status == "failed"
        assert "空" in result.message

    def test_output_exists_fails_without_overwrite(self, src_a, tmp_path):
        clips = [_clip(src_a, 0, 1_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        # 预先放置同名文件
        with open(project.output.output_path, "wb") as fh:
            fh.write(b"occupied")
        result = _export(project, overwrite=False)
        assert result.status == "failed"
        assert "已存在" in result.message
        # 已有文件未被覆盖
        with open(project.output.output_path, "rb") as fh:
            assert fh.read() == b"occupied"

    def test_output_overwrite_allowed(self, src_a, tmp_path):
        clips = [_clip(src_a, 0, 1_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)
        with open(project.output.output_path, "wb") as fh:
            fh.write(b"occupied")
        result = _export(project, overwrite=True)
        assert result.status == "success", result.message

    def test_missing_output_dir_fails(self, src_a, tmp_path):
        clips = [_clip(src_a, 0, 1_000)]
        project = Project(
            clips=clips,
            output=OutputSettings(
                directory=str(tmp_path / "no_such_dir"), filename="o.mp4",
                mode=ExportMode.FAST,
            ),
        )
        result = _export(project)
        assert result.status == "failed"
        assert "目录" in result.message

    def test_no_temp_leftovers_after_failure(self, src_a, src_b, tmp_path):
        import tempfile

        before = set(p for p in os.listdir(tempfile.gettempdir()) if p.startswith("vidclip_"))
        clips = [_clip(src_a, 0, 1_000), _clip(src_b, 0, 1_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.FAST)  # 必然失败
        result = _export(project)
        assert result.status == "failed"
        after = set(p for p in os.listdir(tempfile.gettempdir()) if p.startswith("vidclip_"))
        assert after == before


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------


class TestCancel:
    def test_cancel_during_export(self, src_long, tmp_path):
        clips = [_clip(src_long, 0, 60_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.COMPAT)
        cancel = threading.Event()
        holder: dict = {}

        def run():
            holder["result"] = export_project(
                project, cancel, lambda p: None, lambda t: None,
            )

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.6)  # 让 ffmpeg 启动并进入编码
        cancel.set()
        t.join(timeout=60)
        assert not t.is_alive(), "导出线程未在超时内退出"
        assert holder["result"].status == "cancelled"
        # 输出文件不应残留
        assert not os.path.exists(project.output.output_path)

    def test_cancel_before_start(self, src_a, tmp_path):
        clips = [_clip(src_a, 0, 2_000)]
        project = _make_project(clips, tmp_path, mode=ExportMode.COMPAT)
        cancel = threading.Event()
        cancel.set()  # 预先取消
        result = export_project(project, cancel, lambda p: None, lambda t: None)
        assert result.status == "cancelled"


# ---------------------------------------------------------------------------
# run_ffmpeg 底层：进度解析与取消
# ---------------------------------------------------------------------------


class TestRunFfmpeg:
    def _encode_cmd(self, out: str, duration: int) -> list:
        return [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "info",
            "-progress", "pipe:1", "-nostats",
            "-f", "lavfi", "-i", f"testsrc2=duration={duration}:size=320x180:rate=25",
            "-c:v", "libx264", "-preset", "veryfast", out,
        ]

    def test_progress_parsing(self, tmp_path):
        cmd = self._encode_cmd(str(tmp_path / "p.mp4"), 6)
        progress = []
        code, cancelled = run_ffmpeg(
            cmd, 6_000, threading.Event(), progress.append, lambda t: None,
        )
        assert code == 0
        assert not cancelled
        assert progress and max(progress) >= 0.5

    def test_burst_stderr_not_delayed_by_poll_timeout(self):
        """回归：子进程瞬间退出并吐出成批 stderr 日志时，不能被逐行"慢放"。

        旧实现每轮循环先阻塞等 stdout 50ms、且每轮只取一行 stderr；ffmpeg
        流复制 0.07 秒跑完后，几十行日志要一行一行等超时，导出完成提示
        被拖后一两秒。这里用一个立刻退出的假进程（40 行 stderr）复现。
        """
        n = 40
        script = (
            "import sys\n"
            f"n = {n}\n"
            "for i in range(n):\n"
            "    sys.stderr.write(f'log line {i}\\n')\n"
            "sys.stderr.flush()\n"
            "sys.stdout.write('out_time_us=1000000\\nprogress=continue\\n')\n"
            "sys.stdout.flush()\n"
        )
        logs = []
        progress = []
        t0 = time.monotonic()
        code, cancelled = run_ffmpeg(
            [sys.executable, "-c", script], 1_000, threading.Event(),
            progress.append, logs.append,
        )
        elapsed = time.monotonic() - t0
        assert code == 0 and not cancelled
        assert logs == [f"log line {i}" for i in range(n)]
        assert progress and progress[-1] == 1.0
        assert elapsed < 0.8, f"日志排空耗时 {elapsed:.2f}s，疑似仍在逐行等超时"

    def test_cancel_terminates_process(self, tmp_path):
        cmd = self._encode_cmd(str(tmp_path / "c.mp4"), 300)
        cancel = threading.Event()
        holder: dict = {}

        def run():
            holder["r"] = run_ffmpeg(cmd, 300_000, cancel, lambda p: None, lambda t: None)

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.4)
        cancel.set()
        t.join(timeout=30)
        assert not t.is_alive(), "run_ffmpeg 未在超时内退出"
        code, cancelled = holder["r"]
        assert cancelled
        # terminate 后退出码非 0（或进程被终止）
        assert code != 0
