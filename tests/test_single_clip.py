"""单片截取模式：页面切换、时间轴联动、输出自动命名、直接导出。"""

from __future__ import annotations

import os
import shutil
import time

import pytest

from models import MediaInfo


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _no_modal(qapp, monkeypatch):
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
    win.show()
    qapp.processEvents()
    yield win
    win.close()


def _register_source(win, path="D:/素材/单片 视频.mp4", duration=10_000):
    media = MediaInfo(
        path=path, duration_ms=duration, width=1280, height=720,
        video_codec="h264", pix_fmt="yuv420p", fps=30.0,
        has_audio=True, audio_codec="aac", audio_sample_rate=44100,
        audio_channels=2,
    )
    win._sources[path] = media
    win.cmb_source.addItem(f"{path}（{media.summary}）", path)
    win.cmb_source.setCurrentIndex(win.cmb_source.findData(path))
    return media


def _set_te(te, ms):
    from PySide6.QtCore import QTime
    te.setTime(QTime(0, 0, 0).addMSecs(ms))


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


class TestSingleModeUi:
    def test_switch_to_single_switches_widgets(self, window, qapp):
        window.mode_bar.select(2)
        qapp.processEvents()
        assert window._mode == "single"
        assert window.mode_stack.currentIndex() == 2
        assert "截取" in window.lbl_subtitle.text()
        assert window.timeline_bar.isVisibleTo(window)
        assert not window.seek_bar.isVisibleTo(window)
        assert not window.btn_add_clip.isVisibleTo(window)
        assert window.source_panel.parentWidget() is window.single_source_host
        assert not window.lbl_mode.isHidden() and not window.cmb_mode.isHidden()

        window.mode_bar.select(0)
        qapp.processEvents()
        assert window._mode == "clip"
        assert window.mode_stack.currentIndex() == 0
        assert not window.timeline_bar.isVisibleTo(window)
        assert window.seek_bar.isVisibleTo(window)
        assert window.btn_add_clip.isVisibleTo(window)
        assert window.source_panel.parentWidget() is window.clip_source_host

    def test_whole_mode_still_third_state(self, window):
        window.mode_bar.select(1)
        assert window._mode == "whole"
        assert window.mode_stack.currentIndex() == 1
        assert window.lbl_mode.isHidden() and window.cmb_mode.isHidden()
        window.mode_bar.select(2)
        assert window._mode == "single"

    def test_exports_disabled_without_ready_source(self, window):
        window.mode_bar.select(2)
        assert not window.btn_export.isEnabled()
        assert not window._single_ready()
        window._start_export()
        assert window._export_worker is None
        assert not window._exporting


class TestSingleOutput:
    def test_default_suffix_is_extract(self, window, tmp_path):
        clip_dir = tmp_path / "clip"
        single_dir = tmp_path / "single"
        clip_dir.mkdir()
        single_dir.mkdir()
        _register_source(window, path=str(clip_dir / "视频A.mp4"))
        assert window.edit_name.text() == "视频A_拼接.mp4"

        window.mode_bar.select(2)
        assert window.edit_dir.text() == str(clip_dir)
        assert window.edit_name.text() == "视频A_截取.mp4"

        window.mode_bar.select(0)
        assert window.edit_name.text() == "视频A_拼接.mp4"
        window.mode_bar.select(2)
        assert window.edit_name.text() == "视频A_截取.mp4"

    def test_suffix_avoids_existing_file(self, window, tmp_path):
        _register_source(window, path=str(tmp_path / "片段.mp4"))
        (tmp_path / "片段_截取.mp4").write_bytes(b"old")
        window.mode_bar.select(2)
        assert window.edit_name.text() == "片段_截取_2.mp4"

    def test_switch_source_follows_new_name_in_single_mode(self, window, tmp_path):
        d1, d2 = tmp_path / "1", tmp_path / "2"
        d1.mkdir()
        d2.mkdir()
        p1 = str(d1 / "一.mp4")
        p2 = str(d2 / "二.mp4")
        _register_source(window, path=p1)
        _register_source(window, path=p2)
        window.mode_bar.select(2)
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(p1))
        assert window.edit_dir.text() == str(d1)
        assert window.edit_name.text() == "一_截取.mp4"
        window.cmb_source.setCurrentIndex(window.cmb_source.findData(p2))
        assert window.edit_dir.text() == str(d2)
        assert window.edit_name.text() == "二_截取.mp4"

    def test_switch_source_resets_range_to_new_duration(self, window, tmp_path):
        d1, d2 = tmp_path / "1", tmp_path / "2"
        d1.mkdir()
        d2.mkdir()
        p1 = str(d1 / "短.mp4")
        p2 = str(d2 / "长.mp4")
        window.mode_bar.select(2)
        _register_source(window, path=p1, duration=10_000)
        window._on_timeline_range_changed(2000, 5000)
        _register_source(window, path=p2, duration=20_000)
        from main_window import qtime_to_ms

        assert qtime_to_ms(window.te_in.time()) == 0
        assert qtime_to_ms(window.te_out.time()) == 20_000
        assert window.timeline.duration_ms() == 20_000
        assert window.timeline.start_ms() == 0
        assert window.timeline.end_ms() == 20_000

    def test_manual_output_kept_in_single_mode(self, window, tmp_path):
        _register_source(window, path=str(tmp_path / "a.mp4"))
        _register_source(window, path=str(tmp_path / "b.mp4"))
        window.cmb_source.setCurrentIndex(0)
        window.mode_bar.select(2)
        window.edit_name.setText("自定名.mp4")
        window._output_name_touched = True
        window.edit_dir.setText("D:/custom_dir")
        window._output_dir_touched = True
        window.cmb_source.setCurrentIndex(1)
        assert window.edit_name.text() == "自定名.mp4"
        assert window.edit_dir.text() == "D:/custom_dir"

    def test_add_select_first_switches_current_and_output(self, window, tmp_path,
                                                         monkeypatch):
        monkeypatch.setattr(window, "_start_probe", lambda paths: None)
        window.mode_bar.select(2)
        a = tmp_path / "a.mp4"
        b = tmp_path / "b.mp4"
        a.write_bytes(b"x")
        b.write_bytes(b"x")
        window.add_videos([str(a)], select_first=True)
        assert window.cmb_source.currentData() == str(a)
        assert window.edit_name.text() == "a_截取.mp4"
        window.add_videos([str(b)], select_first=True)
        assert window.cmb_source.currentData() == str(b)
        assert window.edit_name.text() == "b_截取.mp4"

    def test_remove_source_in_single_mode_ignores_clip_list_guard(self, window,
                                                                   tmp_path):
        """片段剪辑列表里还留着该源的片段时，单片截取页仍可移除当前源。"""
        from models import ClipItem

        d1, d2 = tmp_path / "1", tmp_path / "2"
        d1.mkdir()
        d2.mkdir()
        p1 = str(d1 / "a.mp4")
        p2 = str(d2 / "b.mp4")
        m1 = _register_source(window, path=p1)
        _register_source(window, path=p2)
        window.cmb_source.setCurrentIndex(0)
        window._clips.append(ClipItem(p1, "a.mp4", 0, 1000, m1))
        window.mode_bar.select(2)
        window._remove_current_source()
        assert window.cmb_source.currentData() == p2
        assert window.edit_name.text() == "b_截取.mp4"


class TestTimelineIntegration:
    def test_source_sets_timeline_defaults(self, window):
        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=12_345)
        assert window.timeline.duration_ms() == 12_345
        assert window.timeline.start_ms() == 0
        assert window.timeline.end_ms() == 12_345
        assert window.tl_duration.text() == "00:00:12.345"
        assert window.btn_export.isEnabled()

    def test_range_change_updates_time_edits_and_hint(self, window):
        from main_window import qtime_to_ms

        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=10_000)
        window._on_timeline_range_changed(2000, 5500)
        assert qtime_to_ms(window.te_in.time()) == 2000
        assert qtime_to_ms(window.te_out.time()) == 5500
        assert window.timeline.start_ms() == 2000
        assert window.timeline.end_ms() == 5500
        hint = window.lbl_single_hint.text()
        assert "00:00:02.000" in hint
        assert "00:00:05.500" in hint
        assert "00:00:03.500" in hint
        assert "快速模式" in hint
        assert window.btn_export.isEnabled()

    def test_marks_buttons_update_timeline(self, window):
        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=10_000)
        window._set_mark_in(1500)
        window._set_mark_out(4200)
        assert window.timeline.start_ms() == 1500
        assert window.timeline.end_ms() == 4200

    def test_invalid_marks_disable_export(self, window):
        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=10_000)
        _set_te(window.te_in, 6000)
        _set_te(window.te_out, 3000)
        window._on_marks_edited()
        assert not window._single_ready()
        assert not window.btn_export.isEnabled()
        assert "入点必须早于出点" in window.lbl_single_hint.text()

        _set_te(window.te_out, 8000)
        window._on_marks_edited()
        assert window._single_ready()
        assert window.btn_export.isEnabled()

    def test_drag_on_timeline_updates_time_edits(self, window, qapp):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from main_window import qtime_to_ms

        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=10_000)
        qapp.processEvents()
        tl = window.timeline
        x0 = tl._ms_to_x(tl.start_ms())
        x1 = tl._ms_to_x(4000)

        def send(kind, x, button, buttons):
            ev = QMouseEvent(
                kind, QPointF(x, tl.height() / 2),
                QPointF(tl.mapToGlobal(tl.rect().topLeft())),
                button, buttons, Qt.KeyboardModifier.NoModifier,
            )
            from PySide6.QtWidgets import QApplication
            QApplication.sendEvent(tl, ev)
            qapp.processEvents()

        send(QEvent.Type.MouseButtonPress, x0,
             Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        send(QEvent.Type.MouseMove, x1,
             Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
        send(QEvent.Type.MouseButtonRelease, x1,
             Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)

        assert qtime_to_ms(window.te_in.time()) == pytest.approx(4000, abs=30)
        assert qtime_to_ms(window.te_out.time()) == 10_000

    def test_timeline_seek_moves_player(self, window, monkeypatch):
        class FakePlayer:
            def __init__(self):
                self.pos = 0
                self.paused = False

            def duration(self):
                return 10_000

            def pause(self):
                self.paused = True

            def stop(self):
                pass

            def setPosition(self, ms):  # noqa: N802
                self.pos = ms

        fake = FakePlayer()
        window.mode_bar.select(2)
        _register_source(window, path="D:/x.mp4", duration=10_000)
        monkeypatch.setattr(window, "player", fake)
        window._on_timeline_seek(3200)
        assert fake.paused is True
        assert fake.pos == 3200
        assert window.timeline.position_ms() == 3200
        assert window.tl_current.text() == "00:00:03.200"

    def test_shift_step_still_works_in_single_mode(self, window, monkeypatch):
        class FakePlayer:
            duration_ms = 60_000
            position_ms = 20_000

            def duration(self):
                return self.duration_ms

            def position(self):
                return self.position_ms

            def setPosition(self, ms):  # noqa: N802
                self.position_ms = ms

            def pause(self):
                pass

            def stop(self):
                pass

        fake = FakePlayer()
        _register_source(window, path="D:/x.mp4", duration=60_000)
        window.mode_bar.select(2)
        monkeypatch.setattr(window, "player", fake)
        window.shift_watch.set_down(True)
        assert window.btn_sec_fwd.text() == "10秒▶"
        window.btn_sec_fwd.click()
        assert fake.position_ms == 30_000
        window.btn_sec_back.click()
        assert fake.position_ms == 20_000
        window.shift_watch.set_down(False)
        window.btn_sec_fwd.click()
        assert fake.position_ms == 21_000


class TestSingleExportFlow:
    def test_single_export_creates_suffixed_file(self, qapp, src_a, tmp_path):
        from main_window import MainWindow

        src = tmp_path / "单段素材.mp4"
        shutil.copyfile(src_a, src)
        win = MainWindow()
        try:
            win.mode_bar.select(2)
            win.add_videos([str(src)], select_first=True)
            assert _wait_until(lambda: win._sources.get(str(src)) is not None), \
                "探测未在超时内完成"
            assert win.edit_dir.text() == str(tmp_path)
            assert win.edit_name.text() == "单段素材_截取.mp4"

            win._on_timeline_range_changed(1000, 4000)
            assert win.btn_export.isEnabled()
            win._start_export()
            assert win._exporting
            assert _wait_until(lambda: not win._exporting, timeout=90), \
                "单片截取导出未在超时内完成"

            out = tmp_path / "单段素材_截取.mp4"
            assert out.is_file() and out.stat().st_size > 0
            log = win.log_view.toPlainText()
            assert "开始单片截取" in log
            assert "导出成功" in log
            assert win.progress.value() == 100

            from probe_service import probe_media
            info = probe_media(str(out), with_keyframe_interval=False)
            assert abs(info.duration_ms - 3000) <= 1500
        finally:
            win.close()