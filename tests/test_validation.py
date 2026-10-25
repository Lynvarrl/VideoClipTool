"""拼接兼容性校验与项目校验测试。"""

import pytest

from ffmpeg_service import (
    compute_compat_audio_tracks,
    compute_compat_target,
    even_up,
    validate_fast_mode,
)
from models import AudioStreamInfo, ClipItem, MediaInfo, Project, TimeParseError


def _audio(n=1, codec="aac", sample_rate=44100, channels=2):
    return [
        AudioStreamInfo(index=i, codec=codec, sample_rate=sample_rate,
                        channels=channels)
        for i in range(n)
    ]


def _media(has_audio=True, width=1280, height=720, codec="h264",
           pix_fmt="yuv420p", duration_ms=10_000, audio_streams=None):
    streams = _audio(1) if (has_audio and audio_streams is None) else (audio_streams or [])
    first = streams[0] if streams else None
    return MediaInfo(
        path="x", duration_ms=duration_ms, width=width, height=height,
        video_codec=codec, pix_fmt=pix_fmt, has_audio=bool(streams),
        audio_codec=first.codec if first else "",
        audio_sample_rate=first.sample_rate if first else 0,
        audio_channels=first.channels if first else 0,
        audio_streams=streams,
    )


def _clip(start, end, media):
    return ClipItem("x", "x.mp4", start, end, media=media)


def _media_with(sar="", profile="", **kw):
    m = _media(**kw)
    m.sample_aspect_ratio = sar
    m.profile = profile
    return m


class TestEvenUp:
    """目标尺寸取偶数：避免 scale 舍入后超出 pad 目标导致导出失败。"""

    def test_even_unchanged(self):
        assert even_up(1280) == 1280
        assert even_up(2) == 2

    def test_odd_rounded_up(self):
        assert even_up(481) == 482
        assert even_up(853) == 854

    def test_tiny_values_clamped(self):
        assert even_up(0) == 2
        assert even_up(1) == 2


class TestValidateFastMode:
    def test_consistent_clips_ok(self):
        a = _clip(0, 1000, _media())
        b = _clip(2000, 3000, _media())
        ok, reasons = validate_fast_mode([a, b])
        assert ok and not reasons

    def test_different_resolution_fails(self):
        a = _clip(0, 1000, _media(width=1280, height=720))
        b = _clip(0, 1000, _media(width=640, height=360))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("分辨率" in r for r in reasons)

    def test_different_codec_fails(self):
        a = _clip(0, 1000, _media(codec="h264"))
        b = _clip(0, 1000, _media(codec="hevc"))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("编码" in r for r in reasons)

    def test_audio_inconsistency_fails(self):
        a = _clip(0, 1000, _media(has_audio=True))
        b = _clip(0, 1000, _media(has_audio=False))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("音轨数量" in r for r in reasons)

    def test_multi_audio_same_layout_ok(self):
        streams = _audio(2)
        a = _clip(0, 1000, _media(audio_streams=list(streams)))
        b = _clip(2000, 3000, _media(audio_streams=list(streams)))
        ok, reasons = validate_fast_mode([a, b])
        assert ok, reasons

    def test_multi_audio_track_count_mismatch_fails(self):
        a = _clip(0, 1000, _media(audio_streams=_audio(2)))
        b = _clip(0, 1000, _media(audio_streams=_audio(1)))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("音轨数量不一致" in r for r in reasons)

    def test_multi_audio_track_params_mismatch_fails(self):
        a = _clip(0, 1000, _media(audio_streams=[
            AudioStreamInfo(0, "aac", 44100, 2),
            AudioStreamInfo(1, "aac", 44100, 2),
        ]))
        b = _clip(0, 1000, _media(audio_streams=[
            AudioStreamInfo(0, "aac", 44100, 2),
            AudioStreamInfo(1, "aac", 48000, 6),  # 第 2 轨参数不同
        ]))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("第 2 条音轨" in r for r in reasons)

    def test_pix_fmt_missing_is_tolerated(self):
        a = _clip(0, 1000, _media(pix_fmt=""))
        b = _clip(0, 1000, _media(pix_fmt=""))
        ok, _ = validate_fast_mode([a, b])
        assert ok

    def test_sar_mismatch_fails(self):
        """SAR 不同：流复制拼接后画面比例会异常。"""
        a = _clip(0, 1000, _media_with(sar="1:1"))
        b = _clip(0, 1000, _media_with(sar="4:3"))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("像素宽高比" in r for r in reasons)

    def test_profile_mismatch_fails(self):
        a = _clip(0, 1000, _media_with(profile="High"))
        b = _clip(0, 1000, _media_with(profile="Main"))
        ok, reasons = validate_fast_mode([a, b])
        assert not ok
        assert any("编码档次" in r for r in reasons)

    def test_sar_missing_is_tolerated(self):
        a = _clip(0, 1000, _media_with(sar=""))
        b = _clip(0, 1000, _media_with(sar=""))
        ok, _ = validate_fast_mode([a, b])
        assert ok

    def test_missing_media_reports_problem(self):
        clip = ClipItem("x", "x.mp4", 0, 1000, media=None)
        ok, reasons = validate_fast_mode([clip])
        assert not ok
        assert any("媒体信息" in r for r in reasons)

    def test_empty_fails(self):
        ok, reasons = validate_fast_mode([])
        assert not ok


class TestComputeCompatTarget:
    def test_max_dimensions(self):
        a = _clip(0, 1000, _media(width=1280, height=720))
        b = _clip(0, 1000, _media(width=1920, height=1080))
        w, h, fps = compute_compat_target([a, b])
        assert (w, h, fps) == (1920, 1080, 30)

    def test_single_source(self):
        a = _clip(0, 1000, _media(width=640, height=360))
        w, h, _ = compute_compat_target([a])
        assert (w, h) == (640, 360)

    def test_fallback_defaults(self):
        clip = ClipItem("x", "x.mp4", 0, 1000, media=None)
        w, h, _ = compute_compat_target([clip])
        assert (w, h) == (1280, 720)

    def test_odd_max_dimensions_are_evened(self):
        """奇数宽高必须向上取偶，否则 scale+pad 会失败（见 even_up 说明）。"""
        a = _clip(0, 1000, _media(width=853, height=481))
        b = _clip(0, 1000, _media(width=1280, height=719))
        w, h, _ = compute_compat_target([a, b])
        assert (w, h) == (1280, 720)
        assert w % 2 == 0 and h % 2 == 0

    def test_mixed_odd_and_even_sources(self):
        a = _clip(0, 1000, _media(width=853, height=481))
        w, h, _ = compute_compat_target([a])
        assert (w, h) == (854, 482)


class TestComputeCompatAudioTracks:
    def test_takes_max_track_count(self):
        a = _clip(0, 1000, _media(audio_streams=_audio(2)))
        b = _clip(0, 1000, _media(has_audio=False))
        assert compute_compat_audio_tracks([a, b]) == 2

    def test_all_silent_outputs_one_track(self):
        a = _clip(0, 1000, _media(has_audio=False))
        b = _clip(0, 1000, _media(has_audio=False))
        assert compute_compat_audio_tracks([a, b]) == 1


class TestProjectValidation:
    def test_clip_order_enforced(self):
        with pytest.raises(ValueError):
            ClipItem("x", "x.mp4", 5000, 1000)

    def test_negative_start_rejected(self):
        with pytest.raises(ValueError):
            ClipItem("x", "x.mp4", -100, 1000)

    def test_clip_out_of_source_range(self):
        clip = _clip(0, 20_000, _media(duration_ms=10_000))
        project = Project(clips=[clip])
        problems = project.validate_clips()
        assert any("超过源视频时长" in p for p in problems)

    def test_valid_clip_no_problems(self):
        clip = _clip(1000, 5000, _media(duration_ms=10_000))
        project = Project(clips=[clip])
        assert project.validate_clips() == []

    def test_total_duration(self):
        project = Project(clips=[_clip(0, 1000, _media()), _clip(0, 2500, _media())])
        assert project.total_duration_ms == 3500

    def test_audio_consistency_property(self):
        p1 = Project(clips=[_clip(0, 1000, _media(has_audio=True)),
                            _clip(0, 1000, _media(has_audio=True))])
        assert p1.has_audio_consistency
        p2 = Project(clips=[_clip(0, 1000, _media(has_audio=True)),
                            _clip(0, 1000, _media(has_audio=False))])
        assert not p2.has_audio_consistency
