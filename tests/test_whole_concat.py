"""整片拼接（批量拖入/多选整段视频、文件名自然排序、拖拽调整顺序）测试。

包含纯排序单测、GUI 交互（探测结果用模拟数据注入）与真实 FFmpeg 端到端导出。
"""

from __future__ import annotations

import os
import time

import pytest

from models import MediaInfo, natural_sort_key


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


def _make_files(tmp_path, names):
    paths = []
    for name in names:
        p = tmp_path / name
        p.write_bytes(b"")
        paths.append(str(p))
    return paths


def _stub_probe(win, monkeypatch):
    """拦截后台探测，记录待探测路径，由测试手动注入探测结果。"""
    probed = []
    monkeypatch.setattr(win, "_start_probe", lambda paths: probed.extend(paths))
    return probed


def _media(path, duration_ms=10_000):
    return MediaInfo(
        path=path, duration_ms=duration_ms, width=1280, height=720,
        video_codec="h264", pix_fmt="yuv420p", fps=30.0,
        has_audio=True, audio_codec="aac", audio_sample_rate=44100,
        audio_channels=2,
    )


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


class TestWholeModeUi:
    def test_mode_bar_switches_between_clip_and_whole(self, window):
        assert window._mode == "clip"
        assert window.mode_stack.currentIndex() == 0
        window.mode_bar.select(1)
        assert window._mode == "whole"
        assert window.mode_stack.currentIndex() == 1
        assert "自然排序" in window.lbl_subtitle.text()
        assert window.whole_table.columnCount() == 4
        window.mode_bar.select(0)
        assert window._mode == "clip"
        assert window.mode_stack.currentIndex() == 0

    def test_ctrl_o_action_routes_to_active_mode(self, window, tmp_path, monkeypatch):
        from PySide6.QtWidgets import QFileDialog

        paths = _make_files(tmp_path, ["2.mp4", "1.mp4"])
        _stub_probe(window, monkeypatch)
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
        _stub_probe(window, monkeypatch)
        monkeypatch.setattr(
            QFileDialog, "getOpenFileNames",
            staticmethod(lambda *a, **k: (paths, "")),
        )
        window.mode_bar.select(1)
        window.btn_whole_add.click()
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]
        assert window.whole_table.rowCount() == 2


class TestWholeAddAndProbe:
    def test_natural_order_and_pending_state(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["10.mp4", "2.mp4", "第10集.mp4", "1.mp4", "第2集.mp4"])
        probed = _stub_probe(window, monkeypatch)
        window.add_whole_videos(paths)

        names = [c.source_name for c in window._whole_clips]
        assert names == ["1.mp4", "2.mp4", "10.mp4", "第2集.mp4", "第10集.mp4"]
        assert sorted(probed) == sorted(paths)
        # 每个整段片段的入点都是 0；探测完成前尚无媒体信息
        assert all(c.start_ms == 0 and c.media is None for c in window._whole_clips)

        assert window.whole_table.rowCount() == 5
        assert window.whole_table.item(0, 0).text() == "1"
        assert window.whole_table.item(0, 1).text() == "1.mp4"
        assert window.whole_table.item(0, 2).text() == "—"
        assert window.whole_table.item(0, 3).text() == "探测中…"
        assert "探测中 5" in window.lbl_whole_total.text()
        # 探测完成前不可导出
        assert not window.btn_export.isEnabled()

        # 自动填充目录/文件名（取自然排序最靠前的 1.mp4）
        assert window.edit_dir.text() == str(tmp_path)
        assert window.edit_name.text() == "1_拼接.mp4"

    def test_duplicate_paths_are_skipped(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["a.mp4", "b.mp4"])
        probed = _stub_probe(window, monkeypatch)
        window.add_whole_videos(paths)
        window.add_whole_videos([paths[0], paths[1]])
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]
        assert len(probed) == 2

    def test_probe_success_fills_full_duration_and_enables_export(
            self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["3.mp4", "1.mp4", "2.mp4"])
        _stub_probe(window, monkeypatch)
        window.mode_bar.select(1)
        window.add_whole_videos(paths)

        durations = {"1.mp4": 10_000, "2.mp4": 5_000, "3.mp4": 7_000}
        for path in paths:
            window._on_probed(path, _media(path, durations[os.path.basename(path)]), "")

        # 整段片段：出点 = 源时长，时长总和正确
        by_name = {c.source_name: c for c in window._whole_clips}
        assert by_name["1.mp4"].end_ms == 10_000
        assert by_name["2.mp4"].duration_ms == 5_000
        assert by_name["3.mp4"].media is not None
        assert window.whole_table.item(0, 1).text() == "1.mp4"
        assert window.whole_table.item(0, 2).text() == "00:00:10.000"
        assert "h264" in window.whole_table.item(0, 3).text()
        assert window.lbl_whole_total.text() == "视频 3 个 · 总时长 00:00:22.000"
        assert window.btn_export.isEnabled()

    def test_probe_failure_blocks_export_until_deleted(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["ok.mp4", "bad.mp4"])
        _stub_probe(window, monkeypatch)
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        window._on_probed(paths[0], _media(paths[0], 4_000), "")
        window._on_probed(paths[1], None, "无法识别的文件")

        failed_row = next(r for r in range(2)
                          if window.whole_table.item(r, 1).text() == "bad.mp4")
        assert window.whole_table.item(failed_row, 3).text() == "探测失败：无法识别的文件"
        assert "探测失败 1" in window.lbl_whole_total.text()
        assert not window.btn_export.isEnabled()

        warnings = []
        monkeypatch.setattr(
            __import__("PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox,
            "warning", staticmethod(lambda *a, **k: warnings.append(a[1:3])),
        )
        window._start_export()
        assert window._export_worker is None
        assert warnings and warnings[0][0] == "存在无法识别的视频"

        window.whole_table.selectRow(failed_row)
        window._whole_delete_selected()
        assert [c.source_name for c in window._whole_clips] == ["ok.mp4"]
        assert window._whole_errors == {}
        assert window.btn_export.isEnabled()
        assert window.lbl_whole_total.text() == "视频 1 个 · 总时长 00:00:04.000"

    def test_zero_duration_blocks_export(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["empty.mp4"])
        _stub_probe(window, monkeypatch)
        window.mode_bar.select(1)
        window.add_whole_videos(paths)
        window._on_probed(paths[0], _media(paths[0], 0), "")
        assert "时长异常" in window.lbl_whole_total.text()
        assert not window.btn_export.isEnabled()
        warnings = []
        monkeypatch.setattr(
            __import__("PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox,
            "warning", staticmethod(lambda *a, **k: warnings.append(a[1:3])),
        )
        window._start_export()
        assert window._export_worker is None
        assert warnings and warnings[0][0] == "视频时长异常"

    def test_whole_probe_does_not_reload_clip_preview(self, window, tmp_path, monkeypatch):
        """整片列表的后台探测不应打断片段剪辑页当前源的预览刷新。"""
        paths = _make_files(tmp_path, ["w.mp4"])
        _stub_probe(window, monkeypatch)
        calls = []
        monkeypatch.setattr(window, "_on_source_changed",
                            lambda *a, **k: calls.append(1))
        window.add_whole_videos(paths)
        window._on_probed(paths[0], _media(paths[0], 3_000), "")
        assert calls == []
        assert window._sources.get(paths[0]) is not None


class TestWholeReorder:
    def _setup_four(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["1.mp4", "2.mp4", "3.mp4", "4.mp4"])
        _stub_probe(window, monkeypatch)
        window.add_whole_videos(paths)
        return paths

    def _names(self, window):
        return [c.source_name for c in window._whole_clips]

    def _table_names(self, window):
        return [window.whole_table.item(r, 1).text()
                for r in range(window.whole_table.rowCount())]

    def test_move_buttons_single_and_block(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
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

        # 已在顶部/底部时不动
        window.whole_table.selectRow(0)
        window.btn_whole_up.click()
        assert self._names(window) == ["3.mp4", "1.mp4", "2.mp4", "4.mp4"]

    def test_drag_drop_reorder_moves_block(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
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

    def test_drag_noop_keeps_state(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
        window._on_whole_reorder([1], 2)  # 放回原位
        assert self._names(window) == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]
        assert not window._whole_custom_order

    def test_sort_by_name_button_restores_natural_order(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
        window._on_whole_reorder([3], 0)
        assert self._names(window) == ["4.mp4", "1.mp4", "2.mp4", "3.mp4"]
        assert window._whole_custom_order
        window.btn_whole_sort.click()
        assert self._names(window) == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]
        assert self._table_names(window) == self._names(window)
        assert not window._whole_custom_order

    def test_new_items_after_manual_order_append_sorted(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
        window._on_whole_reorder([3], 0)  # 4,1,2,3
        more = _make_files(tmp_path, ["10.mp4", "5.mp4", "6.mp4"])
        # 重新 stub 探测计数（add_whole_videos 会再次调用 _start_probe）
        window.add_whole_videos(more)
        assert self._names(window) == [
            "4.mp4", "1.mp4", "2.mp4", "3.mp4", "5.mp4", "6.mp4", "10.mp4"
        ]

    def test_delete_selected_multiple_rows(self, window, tmp_path, monkeypatch):
        self._setup_four(window, tmp_path, monkeypatch)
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
        self._setup_four(window, tmp_path, monkeypatch)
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

    def test_custom_order_reset_when_list_emptied_by_delete(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["b.mp4", "a.mp4"])
        _stub_probe(window, monkeypatch)
        window.add_whole_videos(paths)
        window._on_whole_reorder([1], 0)  # 手动调成 [b, a]
        assert window._whole_custom_order
        window.whole_table.selectAll()
        window._whole_delete_selected()
        assert not window._whole_custom_order
        window.add_whole_videos(paths)
        assert self._names(window) == ["a.mp4", "b.mp4"]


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

    def test_drop_in_whole_mode_fills_whole_list(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["第10集.mp4", "第2集.mp4", "第1集.mp4"])
        txt = tmp_path / "说明.txt"
        txt.write_text("x", encoding="utf-8")
        _stub_probe(window, monkeypatch)
        window.mode_bar.select(1)
        self._drop(window, paths + [str(txt)])
        assert [c.source_name for c in window._whole_clips] == [
            "第1集.mp4", "第2集.mp4", "第10集.mp4"
        ]
        assert window.whole_table.rowCount() == 3
        assert not window._sources  # 没有进源视频列表
        assert window.cmb_source.count() == 0
        assert "3 个视频" in window.statusBar().currentMessage()

    def test_drop_in_clip_mode_keeps_existing_behavior(self, window, tmp_path):
        paths = _make_files(tmp_path, ["c.mp4"])
        self._drop(window, paths)
        assert paths[0] in window._sources
        assert window._whole_clips == []
        assert window.cmb_source.count() == 1

    def test_table_files_dropped_filters_non_video(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["b.mp4", "a.mp4"])
        txt = tmp_path / "readme.txt"
        txt.write_text("x", encoding="utf-8")
        _stub_probe(window, monkeypatch)
        window._on_whole_files_dropped(paths + [str(txt), str(tmp_path / "missing.mp4")])
        assert [c.source_name for c in window._whole_clips] == ["a.mp4", "b.mp4"]

    def test_table_drop_event_accepts_external_files(self, window, tmp_path, monkeypatch):
        """把视频直接拖到整片表格上：表格自行处理并过滤非视频文件。"""
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        paths = _make_files(tmp_path, ["2.mp4", "1.mp4"])
        txt = tmp_path / "note.txt"
        txt.write_text("x", encoding="utf-8")
        _stub_probe(window, monkeypatch)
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

    def test_reorder_signal_drives_main_window(self, window, tmp_path, monkeypatch):
        paths = _make_files(tmp_path, ["1.mp4", "2.mp4", "3.mp4"])
        _stub_probe(window, monkeypatch)
        window.add_whole_videos(paths)
        window.whole_table.reorder_requested.emit([0], 2)
        assert [c.source_name for c in window._whole_clips] == [
            "2.mp4", "1.mp4", "3.mp4"
        ]
        assert window._whole_custom_order


class TestWholeExportFlow:
    def test_whole_batch_fast_export_end_to_end(self, qapp, src_a, src_cn, tmp_path):
        """真实素材端到端：批量整片导入 → 自动探测 → 整片列表导出快速拼接。"""
        from models import ExportMode
        from main_window import MainWindow

        win = MainWindow()
        try:
            win.mode_bar.select(1)
            win.add_whole_videos([src_a, src_cn])
            assert _wait_until(
                lambda: win._whole_status() == (0, 0, 2), timeout=60
            ), f"整片探测未完成：{win._whole_status()}"

            names = [c.source_name for c in win._whole_clips]
            assert names == sorted(names, key=natural_sort_key)
            total_ms = sum(c.end_ms for c in win._whole_clips)
            assert total_ms == 20_000  # src_a 12s + src_cn 8s
            assert win.lbl_whole_total.text().endswith("00:00:20.000")
            assert win.btn_export.isEnabled()

            win.edit_dir.setText(str(tmp_path))
            win.edit_name.setText("whole_out.mp4")
            win.cmb_mode.setCurrentIndex(win.cmb_mode.findData(ExportMode.FAST))
            win._start_export()
            assert win._exporting

            assert _wait_until(lambda: not win._exporting, timeout=90), "整片导出未完成"
            out = os.path.join(str(tmp_path), "whole_out.mp4")
            assert os.path.isfile(out) and os.path.getsize(out) > 0
            log = win.log_view.toPlainText()
            assert "导出成功" in log
            assert win.progress.value() == 100
            assert win.btn_open_folder.isEnabled()
        finally:
            win.close()
