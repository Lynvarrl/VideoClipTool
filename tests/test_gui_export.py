"""GUI 端到端导出测试（offscreen）：真实导入 → 添加片段 → 开始导出 → 信号回传 → 输出文件。

验证 GUI 层与后台 ExportWorker 的完整链路（进度、日志、成功状态），
覆盖真实素材与真实 FFmpeg。
"""

from __future__ import annotations

import os
import time

import pytest

from models import ExportMode


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _no_modal(qapp, monkeypatch):
    """offscreen 下模态对话框会永久阻塞，全部替换为不阻塞实现。"""
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(
        QMessageBox, "warning",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        QMessageBox, "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        QMessageBox, "critical",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )
    yield


def _wait_until(cond, timeout=60, interval=0.05) -> bool:
    """驱动 Qt 事件循环直到条件满足（处理 queued 信号）。"""
    from PySide6.QtWidgets import QApplication

    deadline = time.time() + timeout
    while time.time() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(interval)
    QApplication.processEvents()
    return cond()


class TestGuiExportFlow:
    def test_full_export_success(self, qapp, src_a, tmp_path):
        from main_window import MainWindow

        win = MainWindow()
        try:
            # 1) 真实导入（后台探测）
            win.add_videos([src_a])
            assert _wait_until(lambda: win._sources.get(src_a) is not None), \
                "探测未在超时内完成"

            # 2) 添加片段
            win.cmb_source.setCurrentIndex(win.cmb_source.findData(src_a))
            from PySide6.QtCore import QTime
            win.te_in.setTime(QTime(0, 0, 1))
            win.te_out.setTime(QTime(0, 0, 4))
            win._add_clip()
            assert len(win._clips) == 1

            # 3) 输出设置并导出
            win.edit_dir.setText(str(tmp_path))
            win.edit_name.setText("gui_out.mp4")
            win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(ExportMode.FAST))
            win._start_export()
            assert win._exporting, "导出应已启动"

            assert _wait_until(lambda: not win._exporting, timeout=90), \
                "导出未在超时内完成"

            out = os.path.join(str(tmp_path), "gui_out.mp4")
            assert os.path.isfile(out) and os.path.getsize(out) > 0
            log = win.log_view.toPlainText()
            assert "导出成功" in log
            assert win.progress.value() == 100
            assert win.btn_open_folder.isEnabled()
        finally:
            win.close()

    def test_export_cancel_from_gui(self, qapp, src_long, tmp_path):
        from main_window import MainWindow

        win = MainWindow()
        try:
            win.add_videos([src_long])
            assert _wait_until(lambda: win._sources.get(src_long) is not None), \
                "探测未在超时内完成"
            win.cmb_source.setCurrentIndex(win.cmb_source.findData(src_long))
            from PySide6.QtCore import QTime
            win.te_in.setTime(QTime(0, 0, 0))
            win.te_out.setTime(QTime(0, 1, 0))
            win._add_clip()
            assert len(win._clips) == 1, "片段应添加成功"

            win.edit_dir.setText(str(tmp_path))
            win.edit_name.setText("gui_cancel.mp4")
            win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(ExportMode.COMPAT))
            win._start_export()
            assert win._exporting

            # 等待 ffmpeg 真正进入编码后取消
            assert _wait_until(lambda: win.progress.value() > 0, timeout=30)
            win._cancel_export()

            assert _wait_until(lambda: not win._exporting, timeout=60), \
                "取消后导出未在超时内结束"
            log = win.log_view.toPlainText()
            assert "已取消" in log
            assert not os.path.exists(os.path.join(str(tmp_path), "gui_cancel.mp4"))
        finally:
            win.close()
