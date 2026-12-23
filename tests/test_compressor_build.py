"""压片模块的命令构建测试（纯函数，不依赖 FFmpeg 是否安装）。"""

from __future__ import annotations

import os

import pytest

from compressor import EncodeConfig, scale_filter
from compressor.builder import CommandBuilder
from compressor.naming import naming_tokens, render_output_stem
from compressor.util import fmt_clock, fmt_size, parse_speed


def cfg(**kw):
    return EncodeConfig(**kw)


class TestCommandBuilder:
    def test_x264_quality(self):
        cmd = CommandBuilder.build(cfg(video_codec="libx264", quality=23,
                                       preset="medium"), "in.mp4", "out.mp4")
        assert os.path.basename(cmd[0]).lower().startswith("ffmpeg")
        assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "libx264"
        assert "-crf" in cmd and cmd[cmd.index("-crf") + 1] == "23"
        assert "-preset" in cmd
        assert cmd[-1] == "out.mp4"

    def test_bitrate_mode(self):
        cmd = CommandBuilder.build(cfg(rate_mode="bitrate",
                                       video_bitrate="4M"), "in.mp4", "out.mp4")
        assert cmd[cmd.index("-b:v") + 1] == "4M"
        assert "-crf" not in cmd

    def test_copy_mode_has_no_video_params(self):
        cmd = CommandBuilder.build(cfg(video_codec="copy"), "in.mp4", "out.mp4")
        assert cmd[cmd.index("-c:v") + 1] == "copy"
        assert "-crf" not in cmd and "-preset" not in cmd and "-b:v" not in cmd

    def test_maps_all_audio_by_default(self):
        cmd = CommandBuilder.build(cfg(), "in.mp4", "out.mp4")
        assert "-map" in cmd
        assert "0:a?" in cmd

    def test_first_track_only(self):
        cmd = CommandBuilder.build(cfg(audio_tracks="first"), "in.mp4", "out.mp4")
        assert "0:a:0?" in cmd
        assert "0:a?" not in cmd

    def test_audio_none_drops_audio_mapping(self):
        cmd = CommandBuilder.build(cfg(audio_codec="none"), "in.mp4", "out.mp4")
        assert "0:a?" not in cmd and "0:a:0?" not in cmd

    def test_scale_filter_applied(self):
        cmd = CommandBuilder.build(cfg(resolution_mode="720p"), "in.mp4", "out.mp4")
        assert "-vf" in cmd
        assert cmd[cmd.index("-vf") + 1] == "scale=-2:720:flags=lanczos"

    def test_fps_applied(self):
        cmd = CommandBuilder.build(cfg(fps_mode="30"), "in.mp4", "out.mp4")
        # 帧率用 fps 滤镜改，不用输出端 -r（-r 按时间戳重采样会让内容错位）
        assert cmd[cmd.index("-vf") + 1] == "fps=30"
        assert "-r" not in cmd

    def test_fps_filter_combined_with_scale(self):
        cmd = CommandBuilder.build(cfg(resolution_mode="720p", fps_mode="custom",
                                       fps_custom="29.97"),
                                   "in.mp4", "out.mp4")
        assert cmd[cmd.index("-vf") + 1] == (
            "scale=-2:720:flags=lanczos,fps=29.97")
        assert "-r" not in cmd

    def test_fps_filter_not_added_when_keep(self):
        cmd = CommandBuilder.build(cfg(), "in.mp4", "out.mp4")
        assert "-vf" not in cmd and "-r" not in cmd

    def test_extra_args_go_before_output(self):
        cmd = CommandBuilder.build(cfg(extra_args="-movflags +faststart"),
                                   "in.mp4", "out.mp4")
        idx = cmd.index("-movflags")
        assert cmd[idx:idx + 2] == ["-movflags", "+faststart"]
        assert cmd[-1] == "out.mp4"

    def test_x265_params_packed(self):
        cmd = CommandBuilder.build(cfg(video_codec="libx265", refs=3,
                                       lookahead=20, aq="2"), "in.mp4", "out.mp4")
        assert "-x265-params" in cmd
        params = cmd[cmd.index("-x265-params") + 1]
        assert "refs=3" in params and "rc-lookahead=20" in params and "aq-mode=2" in params

    def test_av1_uses_zero_bitrate_and_row_mt(self):
        cmd = CommandBuilder.build(cfg(video_codec="libaom-av1", quality=30),
                                   "in.mp4", "out.mp4")
        assert "-crf" in cmd
        assert "-b:v" in cmd and cmd[cmd.index("-b:v") + 1] == "0"

    def test_no_progress_flag_when_disabled(self):
        cmd = CommandBuilder.build(cfg(), "in.mp4", "out.mp4", with_progress=False)
        assert "-progress" not in cmd


class TestScaleFilter:
    def test_keep(self):
        assert scale_filter(cfg()) is None

    def test_preset_heights(self):
        for mode, h in (("480p", 480), ("720p", 720), ("1080p", 1080)):
            assert scale_filter(cfg(resolution_mode=mode)) == f"scale=-2:{h}:flags=lanczos"

    def test_only_one_side(self):
        assert scale_filter(cfg(resolution_mode="custom", scale_w="1280")) == \
            "scale=1280:-2:flags=lanczos"

    def test_odd_values_aligned_to_even(self):
        assert scale_filter(cfg(resolution_mode="custom", scale_w="1281",
                                scale_h="721")) == "scale=1280:720:flags=lanczos"

    def test_empty_custom(self):
        assert scale_filter(cfg(resolution_mode="custom")) is None


class TestDefaultOutput:
    def test_appends_codec_and_rate(self):
        p = CommandBuilder.default_output(cfg(), "D:/x/视频.mp4")
        assert p.name == "视频_libx264_crf23.mp4"

    def test_container_overrides_ext(self):
        p = CommandBuilder.default_output(cfg(container=".mkv"), "D:/x/a.mp4")
        assert p.name == "a_libx264_crf23.mkv"

    def test_copy_keeps_source_ext(self):
        p = CommandBuilder.default_output(cfg(video_codec="copy"), "D:/x/a.mkv")
        assert p.name == "a_copy.mkv"

    def test_spec_includes_non_default_res_fps_audio(self):
        p = CommandBuilder.default_output(
            cfg(video_codec="hevc_nvenc", family="H.265 / HEVC", quality=28,
                resolution_mode="1080p", fps_mode="30",
                audio_codec="libopus", audio_bitrate="128k"),
            "D:/x/旅行.mp4")
        assert p.name == "旅行_hevc_nvenc_cq28_1080p_30fps_opus128k.mp4"

    def test_bitrate_mode(self):
        p = CommandBuilder.default_output(
            cfg(rate_mode="bitrate", video_bitrate="4000k"), "D:/x/a.mp4")
        assert p.name == "a_libx264_4000k.mp4"

    def test_copy_with_no_audio(self):
        p = CommandBuilder.default_output(
            cfg(video_codec="copy", audio_codec="none"), "D:/x/a.mkv")
        assert p.name == "a_copy_noaudio.mkv"


class TestNaming:
    def test_template_placeholders(self):
        c = cfg(video_codec="libx265", family="H.265 / HEVC", quality=28,
                preset="slow", resolution_mode="custom",
                scale_w="1281", scale_h="721", audio_codec="aac",
                audio_bitrate="160k", audio_tracks="first")
        assert render_output_stem(
            "{name}_{codec}_{rc}_{preset}_{res}_{audio}", c, "D:/x/片.mp4"
        ) == "片_libx265_crf28_slow_1280x720_aac160k-1tr"

    def test_empty_placeholders_collapse(self):
        assert render_output_stem("{name}_{preset}_{spec}", cfg(), "a.mp4") \
            == "a_libx264_crf23"

    def test_default_template(self):
        assert render_output_stem("", cfg(), "a.mp4") == "a_libx264_crf23"

    def test_unknown_placeholder_removed(self):
        assert render_output_stem("{name}_{foo}_x", cfg(), "a.mp4") == "a_x"

    def test_audio_variants(self):
        for kw, expect in (
            ({"audio_codec": "none"}, "a_libx264_crf23_noaudio.mp4"),
            ({"audio_codec": "copy"}, "a_libx264_crf23_acopy.mp4"),
            ({"audio_codec": "aac", "audio_bitrate": "160k"},
             "a_libx264_crf23_aac160k.mp4"),
            ({"audio_codec": "aac", "audio_bitrate": "128k",
              "audio_tracks": "first"}, "a_libx264_crf23_aac128k-1tr.mp4"),
            # 默认音频（aac 128k 全部音轨）省略
            ({"audio_codec": "aac", "audio_bitrate": "128k"},
             "a_libx264_crf23.mp4"),
        ):
            p = CommandBuilder.default_output(cfg(**kw), "D:/x/a.mp4")
            assert p.name == expect, kw

    def test_mpeg4_without_quality_uses_bitrate(self):
        p = CommandBuilder.default_output(
            cfg(video_codec="mpeg4", family="MPEG-4 (XviD/DivX 兼容)",
                rate_mode="quality", video_bitrate="1800k"), "D:/x/a.mp4")
        assert p.name == "a_mpeg4_1800k.mp4"

    def test_illegal_chars_sanitized(self):
        assert render_output_stem("{name}_{preset}", cfg(preset="a/b:c"),
                                  "x.mp4") == "x_a_b_c"

    def test_blank_template_falls_back(self):
        assert render_output_stem("   ", cfg(), "x.mp4") == "x_libx264_crf23"

    def test_custom_resolution_one_side(self):
        c = cfg(resolution_mode="custom", scale_w="1280")
        assert naming_tokens(c)["res"] == "1280xauto"

    def test_fps_custom(self):
        c = cfg(fps_mode="custom", fps_custom="25")
        assert naming_tokens(c)["fps"] == "25fps"


class TestFormatting:
    @pytest.mark.parametrize("sec,expect", [
        (0, "00:00:00"), (61, "00:01:01"), (3600, "01:00:00"), (7325.4, "02:02:05"),
    ])
    def test_fmt_clock(self, sec, expect):
        assert fmt_clock(sec) == expect

    @pytest.mark.parametrize("size,unit", [
        (0, "B"), (1024, "KB"), (1048576, "MB"), (1073741824, "GB"),
    ])
    def test_fmt_size(self, size, unit):
        assert unit in fmt_size(size)

    @pytest.mark.parametrize("text,value", [
        ("1.42x", 1.42), ("0.5x", 0.5), ("", 0.0), ("N/A", 0.0),
    ])
    def test_parse_speed(self, text, value):
        assert parse_speed(text) == value
