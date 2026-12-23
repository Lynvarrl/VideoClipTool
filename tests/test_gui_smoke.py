"""GUI 冒烟测试：窗口构建、片段增删排序、总时长与按钮状态。"""

from __future__ import annotations

import pytest

from models import MediaInfo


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


def _register_source(win, path="D:/素材/测试 视频.mp4", duration=10_000):
    media = MediaInfo(
        path=path, duration_ms=duration, width=1280, height=720,
        video_codec="h264", pix_fmt="yuv420p", fps=30.0,
        has_audio=True, audio_codec="aac", audio_sample_rate=44100,
        audio_channels=2,
    )
    win._sources[path] = media
    win.cmb_source.addItem(f"{path}（{media.summary}）", path)
    return media


def _set_te(te, ms):
    from PySide6.QtCore import QTime
    te.setTime(QTime(0, 0, 0).addMSecs(ms))


class TestMainWindow:
    def test_build(self, window):
        assert window.table.columnCount() == 6
        assert window.progress.value() == 0
        assert not window.btn_export.isEnabled()  # 空项目不可导出

    def test_add_clip_updates_table_and_total(self, window):
        media = _register_source(window, path="D:/a.mp4", duration=10_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_in, 1000)
        _set_te(window.te_out, 4500)
        window._add_clip()
        assert len(window._clips) == 1
        assert window.table.rowCount() == 1
        assert window.table.item(0, 1).text() == "a.mp4"
        assert window.table.item(0, 4).text() == "00:00:03.500"
        assert "00:00:03.500" in window.lbl_total.text()
        assert window.btn_export.isEnabled()

    def test_add_clip_invalid_time(self, window):
        media = _register_source(window, path="D:/b.mp4")
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_in, 5000)
        _set_te(window.te_out, 2000)
        window._add_clip()
        assert len(window._clips) == 0
        assert window.table.rowCount() == 0

    def test_te_out_clamped_to_duration(self, window):
        """时间控件上限钳制为源时长，UI 层无法输入超出值。"""
        from main_window import qtime_to_ms
        media = _register_source(window, path="D:/c.mp4", duration=5_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_out, 6000)
        assert qtime_to_ms(window.te_out.time()) == 5000
        _set_te(window.te_in, 4000)
        window._add_clip()
        assert len(window._clips) == 1
        assert window._clips[0].end_ms == 5000

    def test_move_and_delete(self, window):
        media = _register_source(window, path="D:/d.mp4")
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        for a, b in [(0, 1000), (1000, 3000)]:
            _set_te(window.te_in, a)
            _set_te(window.te_out, b)
            window._add_clip()
        assert [c.duration_ms for c in window._clips] == [1000, 2000]
        # 下移第一个
        window.table.selectRow(0)
        window._move_selected(1)
        assert [c.duration_ms for c in window._clips] == [2000, 1000]
        # 上移第二个
        window.table.selectRow(1)
        window._move_selected(-1)
        assert [c.duration_ms for c in window._clips] == [1000, 2000]
        # 删除全部
        window.table.selectAll()
        window._delete_selected()
        assert len(window._clips) == 0
        assert window.table.rowCount() == 0
        assert not window.btn_export.isEnabled()

    def test_add_clip_chains_in_point(self, window):
        """添加片段后入点自动跳到上一出点，便于连续打点。"""
        media = _register_source(window, path="D:/d2.mp4", duration=10_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_in, 1000)
        _set_te(window.te_out, 3500)
        window._add_clip()
        from main_window import qtime_to_ms
        assert qtime_to_ms(window.te_in.time()) == 3500

    def test_mark_in_out_buttons(self, window):
        """「设为入点/出点」接受显式毫秒值（真实播放器打点的同一路径）。"""
        from main_window import qtime_to_ms
        media = _register_source(window, path="D:/m.mp4", duration=20_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        window._set_mark_in(2500)
        window._set_mark_out(9000)
        assert qtime_to_ms(window.te_in.time()) == 2500
        assert qtime_to_ms(window.te_out.time()) == 9000
        window._add_clip()
        assert len(window._clips) == 1
        assert window._clips[0].duration_ms == 6500

    def test_edit_clip_time_via_dialog_logic(self, window):
        """直接修改片段数据并刷新（对话框逻辑与 TimeEditDialog 单测覆盖）。"""
        media = _register_source(window, path="D:/e.mp4", duration=10_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_in, 1000)
        _set_te(window.te_out, 4000)
        window._add_clip()
        clip = window._clips[0]
        clip.start_ms = 2000
        window._set_time_item(0, 2, clip.start_ms)
        window.table.item(0, 4).setText(clip.duration_text)
        window._refresh_summary()
        assert window.table.item(0, 2).text() == "00:00:02.000"
        assert window.table.item(0, 4).text() == "00:00:02.000"

    def test_time_edit_dialog(self, qapp):
        """TimeEditDialog 毫秒级读写与上限钳制。"""
        from main_window import TimeEditDialog, qtime_to_ms
        from PySide6.QtCore import QTime

        dlg = TimeEditDialog(None, "编辑入点", 1500, 10_000)
        dlg.te.setTime(QTime(0, 0, 8, 250))
        assert dlg.value_ms() == 8250
        assert dlg.te.maximumTime() == QTime(0, 0, 0).addMSecs(10_000)

    def test_empty_project_export_guard(self, window):
        window._start_export()
        # 空项目时不应启动导出线程
        assert window._export_worker is None
        assert not window._exporting


class TestToolbarConnections:
    """顶部工具栏按钮必须真正绑定到处理方法（防回归：按钮创建后漏接信号）。"""

    def test_toolbar_buttons_have_clicked_handler(self, window):
        from PySide6.QtCore import SIGNAL

        for btn in (window.btn_add_video, window.btn_delete,
                    window.btn_up, window.btn_down):
            assert btn.receivers(SIGNAL("clicked()")) >= 1, f"{btn.text()} 未绑定点击事件"

    def test_browse_button_imports_via_dialog(self, window, tmp_path, monkeypatch):
        from PySide6.QtWidgets import QFileDialog

        video = tmp_path / "对话框 视频.mp4"
        video.write_bytes(b"")
        monkeypatch.setattr(
            QFileDialog, "getOpenFileNames",
            staticmethod(lambda *a, **k: ([str(video)], "")),
        )
        window.btn_add_video.click()
        assert str(video) in window._sources
        assert window.cmb_source.count() == 1
        assert window.cmb_source.itemData(0) == str(video)

    def test_browse_dialog_cancel_changes_nothing(self, window, monkeypatch):
        from PySide6.QtWidgets import QFileDialog

        monkeypatch.setattr(
            QFileDialog, "getOpenFileNames",
            staticmethod(lambda *a, **k: ([], "")),
        )
        window.btn_add_video.click()
        assert window.cmb_source.count() == 0
        assert not window._sources

    def test_delete_button_click_removes_clip(self, window):
        media = _register_source(window, path="D:/del.mp4")
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        _set_te(window.te_in, 0)
        _set_te(window.te_out, 2000)
        window._add_clip()
        window.table.selectRow(0)
        window.btn_delete.click()
        assert len(window._clips) == 0
        assert window.table.rowCount() == 0

    def test_move_buttons_click_reorder(self, window):
        media = _register_source(window, path="D:/mov.mp4")
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        for a, b in [(0, 1000), (1000, 3000)]:
            _set_te(window.te_in, a)
            _set_te(window.te_out, b)
            window._add_clip()
        # 选中第一个，点「下移」
        window.table.selectRow(0)
        window.btn_down.click()
        assert [c.duration_ms for c in window._clips] == [2000, 1000]
        # 选中当前行（下移后已自动选中新行），点「上移」
        window.btn_up.click()
        assert [c.duration_ms for c in window._clips] == [1000, 2000]

    def test_move_keeps_table_in_sync_with_clips(self, window):
        """回归：排序后表格必须与 _clips 完全一致。

        曾经的缺陷是只交换了 _clips、表格原地不动（insertRow 会改变后续行下标），
        导致界面顺序与导出顺序不符且不报错。
        """
        media = _register_source(window, path="D:/sync.mp4", duration=30_000)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(media.path))
        for a, b in [(0, 1000), (1000, 3000), (3000, 6000)]:
            _set_te(window.te_in, a)
            _set_te(window.te_out, b)
            window._add_clip()

        def table_marks():
            return [window.table.item(r, 2).text() for r in range(window.table.rowCount())]

        def clip_marks():
            from models import format_ms_to_time
            return [format_ms_to_time(c.start_ms) for c in window._clips]

        assert table_marks() == ["00:00:00.000", "00:00:01.000", "00:00:03.000"]

        window.table.selectRow(0)
        window.btn_down.click()
        assert clip_marks() == ["00:00:01.000", "00:00:00.000", "00:00:03.000"]
        assert table_marks() == clip_marks(), "下移后表格未跟随 _clips"

        window.btn_up.click()
        assert clip_marks() == ["00:00:00.000", "00:00:01.000", "00:00:03.000"]
        assert table_marks() == clip_marks(), "上移后表格未跟随 _clips"

        # 删除中间一行后表格仍应保持一致
        window.table.selectRow(1)
        window.btn_delete.click()
        assert clip_marks() == ["00:00:00.000", "00:00:03.000"]
        assert table_marks() == clip_marks(), "删除后表格未跟随 _clips"


class TestDragDrop:
    def _drag_enter(self, win, paths):
        from PySide6.QtCore import QMimeData, QPoint, Qt, QUrl
        from PySide6.QtGui import QDragEnterEvent

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        event = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction,
                                mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dragEnterEvent(event)
        return event

    def _drop(self, win, paths):
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        event = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction,
                           mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dropEvent(event)
        return event

    def test_drag_enter_accepts_video_urls(self, window, tmp_path):
        video = tmp_path / "拖拽 视频.mp4"
        video.write_bytes(b"")
        event = self._drag_enter(window, [str(video)])
        assert event.isAccepted()

    def test_drop_imports_video_files(self, window, tmp_path):
        video = tmp_path / "拖拽 视频.mp4"
        video.write_bytes(b"")
        self._drop(window, [str(video)])
        assert str(video) in window._sources
        assert window.cmb_source.count() == 1
        assert window.cmb_source.itemData(0) == str(video)

    def test_drop_ignores_non_video(self, window, tmp_path):
        text = tmp_path / "说明.txt"
        text.write_text("not a video", encoding="utf-8")
        self._drop(window, [str(text)])
        assert window.cmb_source.count() == 0
        assert not window._sources

    def test_drop_mixed_video_and_non_video(self, window, tmp_path):
        video = tmp_path / "a.mp4"
        video.write_bytes(b"")
        text = tmp_path / "b.txt"
        text.write_text("x", encoding="utf-8")
        self._drop(window, [str(video), str(text)])
        assert str(video) in window._sources
        assert str(text) not in window._sources
        assert window.cmb_source.count() == 1


class TestAutoFillOutput:
    def test_auto_fill_dir_and_name(self, window, tmp_path):
        video = tmp_path / "夏日旅行.mp4"
        video.write_bytes(b"")
        window.add_videos([str(video)])
        assert window.edit_dir.text() == str(tmp_path)
        assert window.edit_name.text() == "夏日旅行_拼接.mp4"

    def test_auto_fill_avoids_existing_file(self, window, tmp_path):
        video = tmp_path / "clip.mp4"
        video.write_bytes(b"")
        (tmp_path / "clip_拼接.mp4").write_bytes(b"x")
        window.add_videos([str(video)])
        assert window.edit_name.text() == "clip_拼接_2.mp4"

    def test_manual_values_not_overwritten(self, window, tmp_path):
        window.edit_dir.setText("D:/manual_out")
        window._output_dir_touched = True
        window.edit_name.setText("my.mp4")
        window._output_name_touched = True
        video = tmp_path / "v.mp4"
        video.write_bytes(b"")
        window.add_videos([str(video)])
        assert window.edit_dir.text() == "D:/manual_out"
        assert window.edit_name.text() == "my.mp4"

    def test_unique_output_filename_helper(self, tmp_path):
        from main_window import unique_output_filename
        assert unique_output_filename(str(tmp_path), "v") == "v_拼接.mp4"
        (tmp_path / "v_拼接.mp4").write_bytes(b"")
        (tmp_path / "v_拼接_2.mp4").write_bytes(b"")
        assert unique_output_filename(str(tmp_path), "v") == "v_拼接_3.mp4"

    def test_switching_source_updates_auto_output(self, window, tmp_path):
        """回归：切换当前源后，自动填充的输出目录与文件名跟随新源。"""
        dir_a = tmp_path / "甲"
        dir_b = tmp_path / "乙"
        dir_a.mkdir()
        dir_b.mkdir()
        path_a = str(dir_a / "第一集.mp4")
        path_b = str(dir_b / "第二集.mp4")
        _register_source(window, path=path_a)
        _register_source(window, path=path_b)

        window.cmb_source.setCurrentIndex(window.cmb_source.findData(path_a))
        assert window.edit_dir.text() == str(dir_a)
        assert window.edit_name.text() == "第一集_拼接.mp4"

        window.cmb_source.setCurrentIndex(window.cmb_source.findData(path_b))
        assert window.edit_dir.text() == str(dir_b)
        assert window.edit_name.text() == "第二集_拼接.mp4"

    def test_remove_then_add_next_follows_new_source(self, window, tmp_path,
                                                      monkeypatch):
        """回归：处理完一个视频，移除当前源再换成下一个，输出不再残留旧文件名。"""
        from main_window import DEFAULT_OUTPUT_NAME

        monkeypatch.setattr(window, "_start_probe", lambda paths: None)
        dir_a = tmp_path / "甲"
        dir_b = tmp_path / "乙"
        dir_a.mkdir()
        dir_b.mkdir()
        video_a = dir_a / "旧视频.mp4"
        video_b = dir_b / "新视频.mp4"
        video_a.write_bytes(b"x")
        video_b.write_bytes(b"x")

        window.add_videos([str(video_a)])
        assert window.edit_dir.text() == str(dir_a)
        assert window.edit_name.text() == "旧视频_拼接.mp4"

        window._remove_current_source()
        assert window.edit_dir.text() == ""
        assert window.edit_name.text() == DEFAULT_OUTPUT_NAME

        window.add_videos([str(video_b)])
        assert window.edit_dir.text() == str(dir_b)
        assert window.edit_name.text() == "新视频_拼接.mp4"

    def test_remove_current_source_switches_output_to_remaining(self, window,
                                                                 tmp_path):
        dir_a = tmp_path / "甲"
        dir_b = tmp_path / "乙"
        dir_a.mkdir()
        dir_b.mkdir()
        path_a = str(dir_a / "a.mp4")
        path_b = str(dir_b / "b.mp4")
        _register_source(window, path=path_a)
        _register_source(window, path=path_b)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(path_a))
        assert window.edit_name.text() == "a_拼接.mp4"

        window._remove_current_source()
        assert window.cmb_source.currentData() == path_b
        assert window.edit_dir.text() == str(dir_b)
        assert window.edit_name.text() == "b_拼接.mp4"

    def test_manual_output_preserved_on_source_switch(self, window, tmp_path):
        """手动改过的输出目录/文件名不因切源被覆盖。"""
        _register_source(window, path=str(tmp_path / "a.mp4"))
        _register_source(window, path=str(tmp_path / "b.mp4"))
        window.cmb_source.setCurrentIndex(0)
        window.edit_dir.setText("D:/manual_out")
        window._output_dir_touched = True
        window.edit_name.setText("my.mp4")
        window._output_name_touched = True
        window.cmb_source.setCurrentIndex(1)
        assert window.edit_dir.text() == "D:/manual_out"
        assert window.edit_name.text() == "my.mp4"

    def test_remove_resets_manual_output_to_auto_mode(self, window, tmp_path,
                                                      monkeypatch):
        """移除当前源后回到自动跟随：下一个视频不会沿用上一个的手动文件名。"""
        from main_window import DEFAULT_OUTPUT_NAME

        monkeypatch.setattr(window, "_start_probe", lambda paths: None)
        dir_a = tmp_path / "甲"
        dir_b = tmp_path / "乙"
        dir_a.mkdir()
        dir_b.mkdir()
        video_a = dir_a / "a.mp4"
        video_b = dir_b / "b.mp4"
        video_a.write_bytes(b"x")
        video_b.write_bytes(b"x")
        window.add_videos([str(video_a)])
        window.edit_dir.setText("D:/manual_out")
        window._output_dir_touched = True
        window.edit_name.setText("custom.mp4")
        window._output_name_touched = True

        window._remove_current_source()
        assert window.edit_dir.text() == ""
        assert window.edit_name.text() == DEFAULT_OUTPUT_NAME

        window.add_videos([str(video_b)])
        assert window.edit_dir.text() == str(dir_b)
        assert window.edit_name.text() == "b_拼接.mp4"
