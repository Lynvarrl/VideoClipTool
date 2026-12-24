"""命令构建与 concat 清单转义测试。"""

import os
import tempfile

from ffmpeg_service import (
    build_concat_command,
    build_concat_list,
    build_cut_command,
    escape_concat_path,
    write_concat_list,
)
from models import AudioStreamInfo, ExportMode, MediaInfo


def _audio(n=1, codec="aac", sample_rate=44100, channels=2):
    return [
        AudioStreamInfo(index=i, codec=codec, sample_rate=sample_rate,
                        channels=channels)
        for i in range(n)
    ]


def _media(has_audio=True, width=1280, height=720, codec="h264", pix_fmt="yuv420p",
           n_audio=1):
    streams = _audio(n_audio) if has_audio else []
    first = streams[0] if streams else None
    return MediaInfo(
        path="x", duration_ms=10_000, width=width, height=height,
        video_codec=codec, pix_fmt=pix_fmt, has_audio=has_audio,
        audio_codec=first.codec if first else "",
        audio_sample_rate=first.sample_rate if first else 0,
        audio_channels=first.channels if first else 0,
        audio_streams=streams,
    )


class TestEscapeConcatPath:
    def test_backslash_to_forward(self):
        assert escape_concat_path(r"C:\videos\a.mp4") == "C:/videos/a.mp4"

    def test_single_quote(self):
        assert escape_concat_path("C:/videos/it's.mp4") == "C:/videos/it'\\''s.mp4"

    def test_chinese_and_space(self):
        p = escape_concat_path("D:/素材/测试 文件.mp4")
        assert p == "D:/素材/测试 文件.mp4"

    def test_build_list_lines(self):
        text = build_concat_list([r"C:\a.mp4", "D:/it's.mp4"])
        assert text == "file 'C:/a.mp4'\nfile 'D:/it'\\''s.mp4'"

    def test_write_concat_list_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            lst = os.path.join(tmp, "list.txt")
            write_concat_list([r"E:\中文 素材\片段.mp4"], lst)
            with open(lst, "r", encoding="utf-8") as fh:
                content = fh.read()
            assert "file 'E:/中文 素材/片段.mp4'" in content
            # 验证无 BOM
            with open(lst, "rb") as fh:
                assert not fh.read(3).startswith(b"\xef\xbb\xbf")


class TestBuildCutCommand:
    def test_fast_mode_structure(self):
        cmd = build_cut_command(
            r"C:\素材\in.mp4", 1.5, 3.0, r"C:\out\clip.mp4",
            ExportMode.FAST, _media(),
        )
        assert cmd[0] == "ffmpeg"
        # -ss 在 -i 之前（输入选项），-t 在输出文件之前
        assert cmd.index("-ss") < cmd.index("-i")
        assert cmd.index("-t") < len(cmd) - 1
        assert "-c" in cmd and cmd[cmd.index("-c") + 1] == "copy"
        assert cmd[-1] == r"C:\out\clip.mp4"
        # 时间精度：毫秒级字符串
        assert str(cmd[cmd.index("-ss") + 1]) == "1.500"
        assert str(cmd[cmd.index("-t") + 1]) == "3.000"

    def test_fast_mode_no_audio_maps_video_and_optional_audio(self):
        cmd = build_cut_command("in.mp4", 0, 1, "o.mp4", ExportMode.FAST, _media(has_audio=False))
        assert "0:v:0" in cmd
        assert "0:a?" in cmd  # 无音轨时可选映射，不报错

    def test_fast_mode_maps_all_audio_tracks(self):
        # 双音轨：流复制必须映射全部音轨，而不是只取第一条
        media = _media(has_audio=True, n_audio=2)
        cmd = build_cut_command("in.mp4", 0, 1, "o.mp4", ExportMode.FAST, media)
        assert "0:a?" in cmd
        assert "0:a:0" not in cmd
        assert cmd.count("-c") == 1 and cmd[cmd.index("-c") + 1] == "copy"

    def test_compat_mode_no_audio_injects_anullsrc(self):
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, _media(has_audio=False),
            target_width=1280, target_height=720,
        )
        # 静音轨作为第二个输入
        assert "-f" in cmd and cmd[cmd.index("-f") + 1] == "lavfi"
        assert any("anullsrc" in p for p in cmd)
        # 音轨映射到第二输入
        i = cmd.index("-map")
        assert cmd[i + 1] == "0:v:0"
        assert cmd[i + 3] == "1:a:0"
        assert "-shortest" in cmd

    def test_compat_mode_audio_no_anullsrc(self):
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, _media(has_audio=True),
            target_width=1280, target_height=720,
        )
        assert not any("anullsrc" in p for p in cmd)
        assert "-shortest" not in cmd
        i = cmd.index("-map")
        assert cmd[i + 1] == "0:v:0"
        assert cmd[i + 3] == "0:a:0"

    def test_compat_multi_audio_all_real_tracks(self):
        # 目标 2 轨、片段本身 2 轨：全部映射真实音轨，无静音输入
        media = _media(has_audio=True, n_audio=2)
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, media,
            target_width=1280, target_height=720, target_audio_tracks=2,
        )
        assert not any("anullsrc" in p for p in cmd)
        maps = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"]
        assert maps == ["0:v:0", "0:a:0", "0:a:1"]

    def test_compat_multi_audio_one_real_one_silence(self):
        # 目标 2 轨、片段只有 1 轨：第 2 轨用静音补齐
        media = _media(has_audio=True, n_audio=1)
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, media,
            target_width=1280, target_height=720, target_audio_tracks=2,
        )
        assert any("anullsrc" in p for p in cmd)
        assert "-shortest" in cmd
        maps = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"]
        assert maps == ["0:v:0", "0:a:0", "1:a:0"]

    def test_compat_multi_audio_zero_real_duplicates_silence(self):
        # 目标 2 轨、片段无音轨：同一条 anullsrc 重复映射为两条静音轨
        media = _media(has_audio=False)
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, media,
            target_width=1280, target_height=720, target_audio_tracks=2,
        )
        maps = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"]
        assert maps == ["0:v:0", "1:a:0", "1:a:0"]

    def test_compat_mode_uses_uniform_params(self):
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, _media(),
            target_width=1920, target_height=1080,
        )
        text = " ".join(cmd)
        assert "scale=1920:1080" in text
        assert "fps=30" in text
        assert "yuv420p" in text
        assert "libx264" in text
        assert "44100" in text
        assert "aac" in text

    def test_compat_requires_target_size(self):
        import pytest

        from ffmpeg_service import build_cut_command
        with pytest.raises(ValueError):
            build_cut_command("in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, _media())

    def test_compat_odd_target_is_evened(self):
        """奇数目标会被取偶，否则 pad 会因 scale 舍入超出目标而失败。"""
        cmd = build_cut_command(
            "in.mp4", 0, 1, "o.mp4", ExportMode.COMPAT, _media(),
            target_width=853, target_height=481,
        )
        vf = cmd[cmd.index("-vf") + 1]
        assert "scale=854:482" in vf
        assert "pad=854:482" in vf


class TestBuildConcatCommand:
    def test_structure(self):
        cmd = build_concat_command(r"C:\tmp\list.txt", r"C:\out\out.mp4")
        assert cmd[0] == "ffmpeg"
        assert cmd[cmd.index("-f") + 1] == "concat"
        assert cmd[cmd.index("-safe") + 1] == "0"
        assert cmd[cmd.index("-i") + 1] == r"C:\tmp\list.txt"
        assert cmd[-1] == r"C:\out\out.mp4"

    def test_maps_all_audio_tracks(self):
        # concat demuxer 必须显式映射全部音轨，否则只保留第一条
        cmd = build_concat_command("list.txt", "out.mp4")
        assert "0:a?" in cmd
        assert "0:v:0" in cmd
        assert cmd[cmd.index("-c") + 1] == "copy"

    def test_parameters_are_list_not_string(self):
        cmd = build_concat_command("list.txt", "out.mp4")
        assert isinstance(cmd, list)
        assert all(isinstance(p, str) for p in cmd)

    def test_ffmpeg_path_env_override(self, monkeypatch):
        custom = r"D:\Portable FFmpeg\bin\ffmpeg.exe"
        monkeypatch.setenv("FFMPEG_PATH", custom)
        assert build_concat_command("list.txt", "out.mp4")[0] == custom
