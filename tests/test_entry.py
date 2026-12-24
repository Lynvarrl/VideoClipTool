"""入口测试：防止 main.py 出现"能导入但一启动就崩"的问题（如漏 import）。"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def window(qapp):
    from main_window import MainWindow

    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    win.close()


# 子进程里跑真实入口：exec 直接返回，弹窗一律放行
_RUNNER = """
import sys
from PySide6.QtWidgets import QApplication, QMessageBox
QApplication.exec = lambda self: 0
QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
import main_window
_holder = {}
_orig_init = main_window.MainWindow.__init__
def _patched(self, *a, **k):
    _orig_init(self, *a, **k)
    _holder['win'] = self
main_window.MainWindow.__init__ = _patched
import main
__ARGV__
_rc = main.main()
_w = _holder.get('win')
if _w is not None:
    sys.stderr.write('PAGE=%s INPUT=%s\\n' % (_w.stack.currentIndex(),
                                              _w.compress_page.ed_input.text()))
    # 模拟用户关闭窗口（触发 closeEvent -> shutdown，收尾后台线程）
    _w.close()
sys.exit(_rc)
"""


def _run_entry(extra_argv: str = "") -> subprocess.CompletedProcess:
    code = _RUNNER.replace("__ARGV__", extra_argv)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT), env=env,
        capture_output=True, text=True, timeout=180,
    )


class TestMainEntry:
    def test_missing_tools_helper(self):
        import main

        assert isinstance(main.missing_tools(), list)

    def test_tool_path_env_overrides(self, tmp_path, monkeypatch):
        import json
        import types

        import main
        import probe_service
        from compressor.tools import _resolve_tool

        fake_ffmpeg = tmp_path / "ffmpeg-custom.exe"
        fake_ffprobe = tmp_path / "ffprobe-custom.exe"
        fake_ffmpeg.write_bytes(b"")
        fake_ffprobe.write_bytes(b"")
        monkeypatch.setenv("FFMPEG_PATH", str(fake_ffmpeg))
        monkeypatch.setenv("FFPROBE_PATH", str(fake_ffprobe))

        assert main.missing_tools() == []
        assert probe_service.resolve_ffprobe() == str(fake_ffprobe)
        assert _resolve_tool("FFMPEG_PATH", "ffmpeg") == str(fake_ffmpeg)

        captured = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            payload = {
                "streams": [{
                    "codec_type": "video", "codec_name": "h264",
                    "width": 320, "height": 240, "avg_frame_rate": "30/1",
                    "pix_fmt": "yuv420p",
                }],
                "format": {"duration": "1.0"},
            }
            return types.SimpleNamespace(
                returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b""
            )

        media_file = tmp_path / "sample.mp4"
        media_file.write_bytes(b"demo")
        monkeypatch.setattr(probe_service.subprocess, "run", _fake_run)
        probe_service.probe_media(str(media_file), with_keyframe_interval=False)
        assert captured["cmd"][0] == str(fake_ffprobe)

    def test_entry_point_runs(self):
        """真跑一遍入口（子进程）：能捕获漏 import、启动期异常。"""
        proc = _run_entry()
        assert proc.returncode == 0, f"启动失败：\n{proc.stdout}\n{proc.stderr}"

    def test_entry_with_video_argument(self, tmp_path):
        """传入视频文件：应切到压缩页并载入（拖到启动图标上的场景）。"""
        video = tmp_path / "拖入 的 视频.mp4"
        video.write_bytes(b"")
        proc = _run_entry(f"sys.argv.append({str(video)!r})\n")
        assert proc.returncode == 0, f"启动失败：\n{proc.stderr}"
        assert "PAGE=1" in proc.stderr, proc.stderr[-1500:]
        assert "拖入 的 视频.mp4" in proc.stderr, proc.stderr[-1500:]

    def test_launcher_bat_exists(self):
        """双击启动用的批处理应存在、能探测解释器并指向 main.py。"""
        bat = PROJECT_ROOT / "启动.bat"
        assert bat.is_file()
        # 批处理是 GBK 编码（配合中文 Windows 的 936 代码页），不能按 UTF-8 读
        raw = bat.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk")
        assert "main.py" in text
        # 必须先确认解释器装了 PySide6 再启动：pythonw 静默失败是致命的
        assert "import PySide6" in text
        assert "--which" in text

    @pytest.mark.skipif(os.name != "nt", reason="批处理只在 Windows 上可执行")
    def test_launcher_bat_probes_interpreter(self):
        """真跑一遍 --which：验证批处理的探测逻辑语法正确、能选出解释器。"""
        proc = subprocess.run(
            ["cmd", "/c", "启动.bat", "--which"],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        chosen = proc.stdout.strip()
        assert chosen, "未选中任何解释器"
        # 批处理输出的路径带首尾引号（如 "E:\...\pythonw.exe"），也可能带参数
        # （如 pyw -3）。Windows 下不能直接 split()：引号会留在 argv[0] 里，
        # subprocess 会把它当普通字符再转义一次，导致找不到文件。
        if os.name == "nt":
            probe = [
                tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'"
                else tok
                for tok in shlex.split(chosen, posix=False)
            ]
        else:
            probe = shlex.split(chosen)
        assert probe, f"无法解析解释器：{chosen!r}"
        check = subprocess.run(
            probe + ["-c", "import PySide6"], cwd=str(PROJECT_ROOT),
            capture_output=True, timeout=120,
        )
        assert check.returncode == 0, f"{chosen} 无法 import PySide6"


class TestCrashLog:
    """pythonw 启动时没有控制台，异常必须落到日志里，否则用户只看到"没反应"。"""

    def test_log_crash_writes_to_data_dir(self, tmp_path, monkeypatch):
        import main
        from compressor import paths as compressor_paths

        monkeypatch.setattr(compressor_paths, "_data_dir", None)
        compressor_paths.set_data_dir(tmp_path)
        where = main.log_crash("Traceback: boom\n")
        assert where and Path(where).is_file()
        text = Path(where).read_text(encoding="utf-8")
        assert "boom" in text
        assert text.startswith("\n===== ")  # 带时间戳分隔，多次崩溃可区分

    def test_log_crash_appends(self, tmp_path, monkeypatch):
        import main
        from compressor import paths as compressor_paths

        monkeypatch.setattr(compressor_paths, "_data_dir", None)
        compressor_paths.set_data_dir(tmp_path)
        main.log_crash("first\n")
        main.log_crash("second\n")
        text = (tmp_path / "error.log").read_text(encoding="utf-8")
        assert text.count("===== ") == 2  # 两个带时间戳的条目，不是覆盖
        assert "first" in text and "second" in text

    def test_crash_log_path_default_under_project(self):
        import main

        assert main.crash_log_path().name == "error.log"

    def test_console_detection(self, monkeypatch):
        import main

        monkeypatch.setattr(main.sys, "executable", r"C:\Python\pythonw.exe")
        assert main._has_console() is False
        monkeypatch.setattr(main.sys, "executable", r"C:\Python\python.exe")
        assert main._has_console() is True


class TestOpenPaths:
    def test_single_file_loads(self, window, tmp_path, monkeypatch):
        page = window.compress_page
        calls = []
        monkeypatch.setattr(page, "load_input", lambda p: calls.append(("load", p)))
        monkeypatch.setattr(page, "_add_to_queue",
                            lambda ps: calls.append(("queue", list(ps))))
        f = tmp_path / "a.mp4"
        f.write_bytes(b"")
        page.open_paths([str(f)])
        assert calls == [("load", str(f))]

    def test_multiple_files_go_to_queue(self, window, tmp_path, monkeypatch):
        page = window.compress_page
        calls = []
        monkeypatch.setattr(page, "load_input", lambda p: calls.append(("load", p)))
        monkeypatch.setattr(page, "_add_to_queue",
                            lambda ps: calls.append(("queue", list(ps))))
        paths = []
        for name in ("a.mp4", "b.mkv"):
            p = tmp_path / name
            p.write_bytes(b"")
            paths.append(str(p))
        page.open_paths(paths)
        assert calls == [("queue", paths)]

    def test_empty_list_is_noop(self, window, monkeypatch):
        page = window.compress_page
        monkeypatch.setattr(page, "load_input", lambda p: pytest.fail("不应调用"))
        page.open_paths([])
