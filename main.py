"""视频裁剪拼接工具 - 程序入口。

启动：python main.py
"""

from __future__ import annotations

import shutil
import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from compressor import paths as compressor_paths
from ffmpeg_service import FFMPEG_NAME
from main_window import MainWindow
from probe_service import FFPROBE_NAME
from ui_kit import build_ui_font, font_status_text


def missing_tools() -> list[str]:
    """返回 PATH 中缺失的命令名（ffmpeg / ffprobe）。"""
    return [name for name in (FFMPEG_NAME, FFPROBE_NAME) if shutil.which(name) is None]


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("视频裁剪拼接工具")
    app.setOrganizationName("VideoClipTool")
    app.setStyle("Fusion")
    # 界面字体：优先可变字体，可用时字重支持 100-900 无级调节
    app.setFont(build_ui_font(13))

    # 压片模块的预设/配置目录；首次运行会从旧的独立压片工具迁移（不删原件）
    compressor_paths.set_data_dir(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    )
    compressor_paths.migrate_legacy_files()

    gone = missing_tools()
    if gone:
        # 启动时就提示，避免用户走完整个打点流程、点「开始导出」才发现 FFmpeg 不可用
        QMessageBox.warning(
            None, "未找到 FFmpeg",
            f"未在 PATH 中找到：{'、'.join(gone)}\n\n"
            "本程序依赖 FFmpeg 完成视频探测与导出。请安装 FFmpeg 并将其 bin 目录加入 PATH，"
            "或在 README 中查看配置方式（winget install ffmpeg）。\n\n"
            "程序仍会启动，但导入与导出都会失败。",
        )

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
