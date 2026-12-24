"""pytest 共享配置：路径注入、offscreen Qt 平台与测试素材生成。"""

import os
import subprocess
import sys

import pytest

# 必须在导入 PySide6 之前设置，避免无显示环境下崩溃
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@pytest.fixture(scope="session")
def _session_isolated_data_root(tmp_path_factory):
    """整个测试会话的兜底数据目录（防止延迟关闭窗口在测试收尾时写回真实 data/）。"""
    return tmp_path_factory.mktemp("vct_session_data")


@pytest.fixture(autouse=True)
def _isolate_compressor_data_dir(tmp_path, monkeypatch, _session_isolated_data_root):
    """隔离压片配置/日志目录，测试不读取也不写入仓库真实的 data/。"""
    from compressor import paths as cpaths

    isolated = tmp_path / "data"
    cpaths.set_data_dir(isolated)
    monkeypatch.setenv("VIDEOCLIP_DATA_DIR", str(isolated))
    try:
        yield
    finally:
        cpaths.set_data_dir(_session_isolated_data_root)


def _gen(args: list, path: str) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + args + [path]
    subprocess.run(cmd, check=True, creationflags=CREATE_NO_WINDOW)


def _require_ffmpeg() -> None:
    try:
        ok = subprocess.run(["ffmpeg", "-version"], capture_output=True,
                            creationflags=CREATE_NO_WINDOW).returncode == 0
    except FileNotFoundError:
        ok = False
    if not ok:
        pytest.skip("未找到 ffmpeg，跳过依赖真实素材的测试")


# ---------------------------------------------------------------------------
# 测试素材（session 级，生成一次复用）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory):
    _require_ffmpeg()
    return tmp_path_factory.mktemp("media")


@pytest.fixture(scope="session")
def src_a(media_dir):
    """1280x720 H.264 30fps + AAC，12 秒，关键帧间隔 1 秒。"""
    p = os.path.join(media_dir, "src_a.mp4")
    _gen([
        "-f", "lavfi", "-i", "testsrc2=duration=12:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "30", "-keyint_min", "30", "-c:a", "aac", "-shortest",
    ], p)
    return p


@pytest.fixture(scope="session")
def src_b(media_dir):
    """640x360 H.264 24fps 无音轨，10 秒（参数与 src_a 不同）。"""
    p = os.path.join(media_dir, "src_b.mp4")
    _gen([
        "-f", "lavfi", "-i", "testsrc2=duration=10:size=640x360:rate=24",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "24", "-keyint_min", "24",
    ], p)
    return p


@pytest.fixture(scope="session")
def src_cn(media_dir):
    """中文 + 空格 + 特殊字符路径的源视频（与 src_a 同参数）。"""
    p = os.path.join(media_dir, "测试 素材 #1.mp4")
    _gen([
        "-f", "lavfi", "-i", "testsrc2=duration=8:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=330:duration=8",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "30", "-keyint_min", "30", "-c:a", "aac", "-shortest",
    ], p)
    return p


@pytest.fixture(scope="session")
def src_long(media_dir):
    """60 秒长素材，用于取消测试。"""
    p = os.path.join(media_dir, "src_long.mp4")
    _gen([
        "-f", "lavfi", "-i", "testsrc2=duration=60:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=220:duration=60",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "30", "-keyint_min", "30", "-c:a", "aac", "-shortest",
    ], p)
    return p


@pytest.fixture(scope="session")
def src_multi_audio(media_dir):
    """双音轨素材（国语/英语），1280x720 H.264 30fps，两条 AAC 参数一致，10 秒。"""
    p = os.path.join(media_dir, "src_multi_audio.mp4")
    _gen([
        "-f", "lavfi", "-i", "testsrc2=duration=10:size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=10",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-g", "30", "-keyint_min", "30",
        "-c:a", "aac",
        "-metadata:s:a:0", "language=chi", "-metadata:s:a:0", "title=国语",
        "-metadata:s:a:1", "language=eng", "-metadata:s:a:1", "title=English",
        "-shortest",
    ], p)
    return p
