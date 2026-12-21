"""整片拼接（批量拖入/多选整段视频、文件名自然排序、拖拽调整顺序、直接流复制拼接）测试。

核心行为：不逐个探测输入视频，加入列表后即可直接导出；导出只执行一次
``ffmpeg -f concat -safe 0 -i 清单 -c copy 输出``（等价于用户给的一行命令）。
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from models import natural_sort_key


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


@pytest.fixture()
def window(qapp):
    from main_window import MainWindow

    win = MainWindow()
    yield win
    win.close()


def _make_files(tmp_path, names, payload=b""):
    paths = []
    for name in names:
        p = tmp_path / name
        p.write_bytes(payload)
        paths.append(str(p))
    return paths


def _wait_until(cond, timeout=90, interval=0.05) -> bool:
    from PySide6.QtWidgets import QApplication

    deadline = time.time() + timeout
    while time.time() < deadline:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(interval)
    QApplication.processEvents()
    return cond()


class TestNaturalSort:
    def test_numbers_compare_numerically(self):
        names = ["10.mp4", "2.mp4", "1.mp4", "11.mp4"]
        assert sorted(names, key=natural_sort_key) == [
            "1.mp4", "2.mp4", "10.mp4", "11.mp4"
        ]

    def test_prefix_and_chinese_names(self):
        names = ["第10集.mp4", "第2集.mp4", "第1集.mp4"]
        assert sorted(names, key=natural_sort_key) == [
            "第1集.mp4", "第2集.mp4", "第10集.mp4"
        ]

    def test_case_insensitive(self):
        assert natural_sort_key("B.mp4") == natural_sort_key("b.mp4")
        names = ["b2.mp4", "A10.mp4", "a2.mp4"]
        assert sorted(names, key=natural_sort_key) == ["a2.mp4", "A10.mp4", "b2.mp4"]


class TestFileSizeText:
    def test_format_file_size(self):
        from main_window import format_file_size
        assert format_file_size(0) == "0 B"
        assert format_file_size(1023) == "1023 B"
        assert format_file_size(1024) == "1.0 KB"
        assert format_file_size(1024 * 1024 * 3 // 2) == "1.5 MB"
        assert format_file_size(1024 ** 3 * 2) == "2.0 GB"
        assert format_file_size(1024 ** 4 * 2) == "2.00 TB"


class TestWholeModeUi:
    def test_mode_bar_switches_between_clip_and_whole(self, window):
        assert window._mode == "clip"
        assert window.mode_stack.currentIndex() == 0
        assert not window.lbl_mode.isHidden() and not window.cmb_mode.isHidden()
        assert window.whole_table.columnCount() == 3
        assert [window.whole_table.horizontalHeaderItem(i).text()
                for i in range(3)] == ["#", "文件名", "大小"]

        window.mode_bar.select(1)
        assert window._mode == "whole"
        assert window.mode_stack.currentIndex() == 1
        assert "流复制" in window.lbl_subtitle.text()
        # 整片拼接固定为直接流复制，不显示模式下拉
        assert window.lbl_mode.isHidden() and window.cmb_mode.isHidden()

        window.mode_bar.select(0)
        assert window._mode == "clip"
        assert window.mode_stack.currentIndex() == 0
        assert not window.lbl_mode.isHidden() and not window.cmb_mode.isHidden()

    def test_ctrl_o_action_routes_to_active_mode(self, window, tmp_path, monkeypatch):
        from PySide6.QtWidgets import QFileDialog

        paths = _make_files(tmp_path, ["2.mp4", "1.mp4"])
        monkeypatch.setattr(
            QFileDialog, "getOpenFileNames",
            staticmethod(lambda *a, **k: (paths, "")),
        )
        window.mode_bar.select(1)
        window._browse_active()
        assert [c.source_name for c in window._whole_clips] == ["1.mp4", "2.mp4"]
        assert not window._sources  # 整片模式不进入源视频下拉框

    def test_whole_add_button_opens_dialog(self, window, tmp_path, monkeypatch):
        from PySide6.QtWidgets import QFileDialog

        paths = _make_files(tmp_path, ["b.mp4", "a.mp4"])
        monkeypatch.setattr(
            QFileDialog, "getOpenFileNames",
            staticmethod(lambda *a, **k: (paths, "")),
        )
        window.mode_bar.select(1)
        window.btn_whole_add.click()
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]
        assert window.whole_table.rowCount() == 2


class TestWholeAddNoProbe:
    def test_add_immediately_ready_without_probing(self, window, tmp_path, monkeypatch):
        """加入列表不启动任何探测，马上可导出（不再等逐个 ffprobe）。"""
        paths = _make_files(
            tmp_path, ["10.mp4", "2.mp4", "第10集.mp4", "1.mp4", "第2集.mp4"],
            payload=b"x" * 1536,
        )
        probes = []
        monkeypatch.setattr(window, "_start_probe", lambda ps: probes.append(list(ps)))

        window.mode_bar.select(1)
        window.add_whole_videos(paths)

        assert probes == []  # 绝不触发逐个探测
        names = [c.source_name for c in window._whole_clips]
        assert names == ["1.mp4", "2.mp4", "10.mp4", "第2集.mp4", "第10集.mp4"]

        assert window.whole_table.rowCount() == 5
        assert window.whole_table.item(0, 0).text() == "1"
        assert window.whole_table.item(0, 1).text() == "1.mp4"
        assert window.whole_table.item(0, 2).text() == "1.5 KB"
        assert "5 个" in window.lbl_whole_total.text()
        assert "7.5 KB" in window.lbl_whole_total.text()
        # 无探测等待：添加后立即可导出
        assert window.btn_export.isEnabled()

        # 自动填充目录/文件名（取自然排序最靠前的 1.mp4）
        assert window.edit_dir.text() == str(tmp_path)
        assert window.edit_name.text() == "1_拼接.mp4"

    def test_duplicate_paths_are_skipped(self, window, tmp_path):
        paths = _make_files(tmp_path, ["a.mp4", "b.mp4"])
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        window.add_whole_videos([paths[0], paths[1]])
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]

    def test_whole_list_is_independent_of_clip_mode(self, window, tmp_path):
        paths = _make_files(tmp_path, ["w.mp4"])
        window.add_whole_videos(paths)
        window.add_videos([])  # 片段剪辑列表保持为空
        assert len(window._whole_clips) == 1
        assert window._clips == []
        assert not window._sources
        assert window.cmb_source.count() == 0
        # 来回切换不丢列表
        window.mode_bar.select(1)
        window.mode_bar.select(0)
        window.mode_bar.select(1)
        assert len(window._whole_clips) == 1

    def test_missing_file_size_shown_placeholder(self, window, tmp_path):
        paths = _make_files(tmp_path, ["gone.mp4"])
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        os.remove(paths[0])
        window._rebuild_whole_table()
        assert window.whole_table.item(0, 2).text() == "—"


class TestWholeReorder:
    def _setup_four(self, window, tmp_path):
        paths = _make_files(tmp_path, ["1.mp4", "2.mp4", "3.mp4", "4.mp4"])
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        return paths

    def _names(self, window):
        return [c.source_name for c in window._whole_clips]

    def _table_names(self, window):
        return [window.whole_table.item(r, 1).text()
                for r in range(window.whole_table.rowCount())]

    def test_move_buttons_single_and_block(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window.whole_table.selectRow(2)  # 3.mp4
        window.btn_whole_down.click()
        assert self._names(window) == ["1.mp4", "2.mp4", "4.mp4", "3.mp4"]
        assert self._table_names(window) == self._names(window)
        assert window.whole_table.selectionModel().selectedRows()[0].row() == 3
        window.btn_whole_up.click()
        assert self._names(window) == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]

        # 多选相邻两行整体下移
        from PySide6.QtCore import QItemSelectionModel
        model = window.whole_table.selectionModel()
        model.clearSelection()
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        model.select(window.whole_table.model().index(0, 0), flags)
        model.select(window.whole_table.model().index(1, 0), flags)
        window.btn_whole_down.click()
        assert self._names(window) == ["3.mp4", "1.mp4", "2.mp4", "4.mp4"]
        assert self._table_names(window) == self._names(window)
        assert [i.row() for i in window.whole_table.selectionModel().selectedRows()] == [1, 2]
        assert window._whole_custom_order

        # 已在顶部时上移不动
        window.whole_table.selectRow(0)
        window.btn_whole_up.click()
        assert self._names(window) == ["3.mp4", "1.mp4", "2.mp4", "4.mp4"]

    def test_drag_drop_reorder_moves_block(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window._on_whole_reorder([0], 3)  # 把第 1 行拖到原第 3 行之后
        assert self._names(window) == ["2.mp4", "3.mp4", "1.mp4", "4.mp4"]
        assert self._table_names(window) == self._names(window)
        assert [i.row() for i in window.whole_table.selectionModel().selectedRows()] == [2]
        assert window._whole_custom_order

        # 多行整块拖动：把 [0,1] 拖到末尾
        window._on_whole_reorder([0, 1], 4)
        assert self._names(window) == ["1.mp4", "4.mp4", "2.mp4", "3.mp4"]
        assert self._table_names(window) == self._names(window)
        assert [i.row() for i in window.whole_table.selectionModel().selectedRows()] == [2, 3]
        # 序号列始终连续重排
        assert [window.whole_table.item(r, 0).text() for r in range(4)] == ["1", "2", "3", "4"]

    def test_drag_noop_keeps_state(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window._on_whole_reorder([1], 2)  # 放回原位
        assert self._names(window) == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]
        assert not window._whole_custom_order

    def test_sort_by_name_button_restores_natural_order(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window._on_whole_reorder([3], 0)
        assert self._names(window) == ["4.mp4", "1.mp4", "2.mp4", "3.mp4"]
        assert window._whole_custom_order
        window.btn_whole_sort.click()
        assert self._names(window) == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]
        assert self._table_names(window) == self._names(window)
        assert not window._whole_custom_order

    def test_new_items_after_manual_order_append_sorted(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window._on_whole_reorder([3], 0)  # 4,1,2,3
        more = _make_files(tmp_path, ["10.mp4", "5.mp4", "6.mp4"])
        window.add_whole_videos(more)
        assert self._names(window) == [
            "4.mp4", "1.mp4", "2.mp4", "3.mp4", "5.mp4", "6.mp4", "10.mp4"
        ]

    def test_delete_selected_multiple_rows(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        from PySide6.QtCore import QItemSelectionModel
        model = window.whole_table.selectionModel()
        model.clearSelection()
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        for r in (0, 2):
            model.select(window.whole_table.model().index(r, 0), flags)
        window._whole_delete_selected()
        assert self._names(window) == ["2.mp4", "4.mp4"]
        assert self._table_names(window) == ["2.mp4", "4.mp4"]
        assert [window.whole_table.item(r, 0).text() for r in range(2)] == ["1", "2"]

    def test_clear_list_requires_confirmation(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path)
        window._whole_clear_list()  # 默认 question 返回 No
        assert len(window._whole_clips) == 4

        from PySide6.QtWidgets import QMessageBox
        monkeypatch.setattr(
            QMessageBox, "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        window._whole_clear_list()
        assert window._whole_clips == []
        assert window.whole_table.rowCount() == 0
        assert not window._whole_custom_order
        assert not window.btn_export.isEnabled()
        assert "视频 0 个" in window.lbl_whole_total.text()

    def test_custom_order_reset_when_list_emptied_by_delete(self, window, tmp_path):
        paths = _make_files(tmp_path, ["b.mp4", "a.mp4"])
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        window._on_whole_reorder([1], 0)  # 手动调成 [b, a]
        assert window._whole_custom_order
        window.whole_table.selectAll()
        window._whole_delete_selected()
        assert not window._whole_custom_order
        window.add_whole_videos(paths)
        assert self._names(window) == ["a.mp4", "b.mp4"]

    def test_modified_order_is_what_export_uses(self, window, tmp_path):
        self._setup_four(window, tmp_path)
        window._on_whole_reorder([3], 0)
        assert window._whole_paths() == [c.source_path for c in window._whole_clips]
        assert [os.path.basename(p) for p in window._whole_paths()] == [
            "4.mp4", "1.mp4", "2.mp4", "3.mp4"
        ]


class TestWholeDragDropImport:
    def _drop(self, win, paths):
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        event = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction,
                           mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dropEvent(event)
        return event

    def test_drop_in_whole_mode_fills_whole_list(self, window, tmp_path):
        paths = _make_files(tmp_path, ["第10集.mp4", "第2集.mp4", "第1集.mp4"])
        txt = tmp_path / "说明.txt"
        txt.write_text("x", encoding="utf-8")
        window.mode_bar.select(1)
        self._drop(window, paths + [str(txt)])
        assert [c.source_name for c in window._whole_clips] == [
            "第1集.mp4", "第2集.mp4", "第10集.mp4"
        ]
        assert window.whole_table.rowCount() == 3
        assert not window._sources  # 没有进源视频列表
        assert window.cmb_source.count() == 0
        assert "3 个视频" in window.statusBar().currentMessage()
        assert window.btn_export.isEnabled()

    def test_drop_in_clip_mode_keeps_existing_behavior(self, window, tmp_path):
        paths = _make_files(tmp_path, ["c.mp4"])
        self._drop(window, paths)
        assert paths[0] in window._sources
        assert window._whole_clips == []
        assert window.cmb_source.count() == 1

    def test_table_files_dropped_filters_non_video(self, window, tmp_path):
        paths = _make_files(tmp_path, ["b.mp4", "a.mp4"])
        txt = tmp_path / "readme.txt"
        txt.write_text("x", encoding="utf-8")
        window.mode_bar.select(1)
        window._on_whole_files_dropped(
            [paths[0], str(txt), str(tmp_path / "missing.mp4"), paths[1]]
        )
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]

    def test_table_drop_event_accepts_external_files(self, window, tmp_path):
        """把视频直接拖到整片表格上：表格自行处理并过滤非视频文件。"""
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        paths = _make_files(tmp_path, ["2.mp4", "1.mp4"])
        txt = tmp_path / "note.txt"
        txt.write_text("x", encoding="utf-8")
        window.mode_bar.select(1)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths + [str(txt)]])
        event = QDropEvent(QPointF(5.0, 5.0), Qt.DropAction.CopyAction,
                           mime, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
        window.whole_table.dropEvent(event)
        assert event.isAccepted()
        assert [c.source_name for c in window._whole_clips] == ["1.mp4", "2.mp4"]
        assert not window._sources


class TestDirectConcatExport:
    def test_missing_input_fails_fast(self, tmp_path):
        from ffmpeg_service import STATUS_FAILED, export_concat_direct

        missing = str(tmp_path / "missing.mp4")
        res = export_concat_direct(
            [missing], str(tmp_path / "out.mp4"),
            threading.Event(), lambda p: None, lambda t: None,
        )
        assert res.status == STATUS_FAILED
        assert "不存在" in res.message

    def test_existing_output_protected_without_overwrite(self, tmp_path):
        from ffmpeg_service import STATUS_FAILED, export_concat_direct

        src = tmp_path / "a.mp4"
        src.write_bytes(b"x")
        out = tmp_path / "out.mp4"
        out.write_bytes(b"keep")
        res = export_concat_direct(
            [str(src)], str(out), threading.Event(), lambda p: None, lambda t: None,
        )
        assert res.status == STATUS_FAILED
        assert "已存在" in res.message
        assert out.read_bytes() == b"keep"

    def test_preset_cancel_cleans_up_output(self, tmp_path, src_a):
        from ffmpeg_service import STATUS_CANCELLED, export_concat_direct

        out = tmp_path / "cancelled.mp4"
        cancel = threading.Event()
        cancel.set()  # 进入 ffmpeg 后首个循环即取消
        res = export_concat_direct(
            [src_a, src_a], str(out), cancel,
            lambda p: None, lambda t: None,
        )
        assert res.status == STATUS_CANCELLED
        assert not out.exists()

    def test_direct_export_single_source(self, tmp_path, src_a):
        from ffmpeg_service import STATUS_SUCCESS, export_concat_direct

        out = tmp_path / "one.mp4"
        res = export_concat_direct(
            [src_a], str(out), threading.Event(),
            lambda p: None, lambda t: None,
        )
        assert res.status == STATUS_SUCCESS, res.message
        assert out.is_file() and out.stat().st_size > 0
        assert any("整片直接拼接" in line for line in res.log)
        assert any("-f concat" in line for line in res.log)


class TestWholeExportFlow:
    def test_whole_batch_direct_export_end_to_end(self, qapp, src_a, src_cn, tmp_path):
        """真实素材端到端：批量加入 → 不探测即可导出 → 一次 concat 流复制拼接。"""
        from main_window import MainWindow

        win = MainWindow()
        try:
            win.mode_bar.select(1)
            win.add_whole_videos([src_a, src_cn])
            # 没有探测阶段：加入后按钮立刻可用
            assert win.btn_export.isEnabled(), "整片列表加入后应立即可导出"
            assert not win._sources and win.cmb_source.count() == 0
            assert win.cmb_mode.isHidden()

            names = [c.source_name for c in win._whole_clips]
            assert names == sorted(names, key=natural_sort_key)
            assert "2 个" in win.lbl_whole_total.text()

            win.edit_dir.setText(str(tmp_path))
            win.edit_name.setText("whole_out.mp4")
            win._start_export()
            assert win._exporting
            assert win._export_worker is not None

            assert _wait_until(lambda: not win._exporting, timeout=90), "整片导出未完成"
            out = os.path.join(str(tmp_path), "whole_out.mp4")
            assert os.path.isfile(out) and os.path.getsize(out) > 0
            log = win.log_view.toPlainText()
            assert "整片直接拼接" in log
            assert "导出成功" in log
            assert "-f concat" in log
            assert "裁剪片段" not in log  # 没有逐片段裁剪/重编码阶段
            assert win.progress.value() == 100
            assert win.progress.maximum() == 100
            assert win.lbl_progress.text().startswith("100%")
            assert win.btn_open_folder.isEnabled()
        finally:
            win.close()

    def test_empty_whole_list_export_blocked(self, window):
        window.mode_bar.select(1)
        assert not window.btn_export.isEnabled()
        window._start_export()
        assert window._export_worker is None
        assert not window._exporting
