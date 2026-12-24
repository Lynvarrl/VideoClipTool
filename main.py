"""视频裁剪拼接工具 - 程序入口（剪辑 + 压缩）。

启动方式：
    python main.py                # 正常启动（可看控制台报错）
    pythonw main.py               # 无控制台窗口
    双击 启动.bat                  # 推荐，无黑框
    python main.py D:/a.mp4 ...   # 传入视频：单个载入、多个加入压片队列
"""

from __future__ import annotations

import os
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox

from compressor import paths as compressor_paths
from ffmpeg_service import resolve_ffmpeg
from main_window import MainWindow
from probe_service import resolve_ffprobe
from ui_kit import build_ui_font, install_wheel_scroll_filter
import win_perf


def missing_tools() -> list[str]:
    """返回缺失的 ffmpeg / ffprobe（名称或配置的可执行文件路径）。"""
    return [name for name in (resolve_ffmpeg(), resolve_ffprobe()) if shutil.which(name) is None]


def crash_log_path() -> Path:
    """崩溃日志位置：默认 <项目>/data/error.log。"""
    return compressor_paths.data_dir() / "error.log"


def log_crash(text: str) -> str:
    """把异常堆栈追加到崩溃日志，返回日志路径（失败时返回空串）。

    用 pythonw / 双击 .bat 启动时没有控制台，异常没有任何可见出口，
    用户只会看到"什么也没发生"。所以这里落一份日志备查。
    """
    try:
        path = crash_log_path()
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
            fh.write(text)
        return str(path)
    except OSError:
        return ""


def _has_console() -> bool:
    """当前解释器是否带控制台（python.exe 有，pythonw.exe 无）。"""
    return not Path(sys.executable).name.lower().startswith("pythonw")


def main() -> int:
    # Windows 电源节流（EcoQoS）：窗口失焦/息屏后系统会把本进程及其子进程当后台
    # 任务降速。启动即退出节流，ffmpeg 子进程随后在各自启动处单独解除。
    win_perf.disable_power_throttling()

    app = QApplication(sys.argv)
    app.setApplicationName("视频裁剪拼接工具")
    app.setOrganizationName("VideoClipTool")
    app.setStyle("Fusion")
    # 界面字体：优先可变字体，可用时字重支持 100-900 无级调节
    app.setFont(build_ui_font(13))
    # 普通滚轮统一滚页面，避免指针停在下拉框/数字框/滑块上时误改参数
    install_wheel_scroll_filter(app)

    # 压片模块的预设/配置目录：默认 <项目>/data，可用 VIDEOCLIP_DATA_DIR 覆盖；
    # 若配置了 VIDEOCLIP_LEGACY_DIR 或同级存在旧目录，首次运行自动迁移（不删原件）
    configured_data = os.environ.get("VIDEOCLIP_DATA_DIR", "").strip()
    compressor_paths.set_data_dir(
        Path(configured_data).expanduser() if configured_data
        else Path(__file__).resolve().parent / "data"
    )
    compressor_paths.migrate_legacy_files()

    gone = missing_tools()
    if gone:
        # 启动时就提示，避免用户走完整个打点流程、点「开始导出」才发现 FFmpeg 不可用
        QMessageBox.warning(
            None, "未找到 FFmpeg",
            f"未找到：{'、'.join(gone)}\n\n"
            "本程序依赖 FFmpeg 完成视频探测与导出。请安装 FFmpeg 并将其 bin 目录加入 PATH，"
            "或设置 FFMPEG_PATH / FFPROBE_PATH 环境变量（winget install ffmpeg 也可安装）。\n\n"
            "程序仍会启动，但导入与导出都会失败。",
        )

    window = MainWindow()

    # 命令行/拖到图标上传入的视频文件：单个载入、多个进入压片队列
    dropped = [a for a in sys.argv[1:] if Path(a).is_file()]
    if dropped:
        window.navbar.select(window.page_compress)
        window.compress_page.open_paths(dropped)

    window.show()
    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        _tb = traceback.format_exc()
        _log = log_crash(_tb)
        # 无控制台时（双击 / pythonw）只能靠对话框把错误暴露出来
        if not _has_console():
            try:
                _app = QApplication.instance() or QApplication([])
                QMessageBox.critical(
                    None, "程序启动失败",
                    _tb[-1500:] + (f"\n\n完整日志：{_log}" if _log else ""),
                )
            except Exception:  # noqa: BLE001 - 对话框失败不能掩盖原始异常
                pass
        raise
