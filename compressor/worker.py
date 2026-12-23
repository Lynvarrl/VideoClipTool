# -*- coding: utf-8 -*-
"""后台任务：ffprobe 探测线程与 ffmpeg 转码工作器（QProcess + progress 协议）。

转码收尾的稳定性要点：
* 同时监听 `QProcess.finished` 与 `QProcess.errorOccurred`，任一路径都汇入
  `_finalize()`，用 `_finalized` 保证 `finished_ok` / `failed` / `cancelled`
  全局只发一次（幂等）；
* 所有槽函数都用 try/except 包住，槽内异常转成 `failed`，绝不吞掉收尾信号；
* 暴露 `is_finished()` / `last_outcome()` / `check_finished()` 供页面看门狗兜底；
* 关键事件写入 `data/compressor_run.log`（runlog），pythonw 无控制台也能事后查证。
"""

from __future__ import annotations

import traceback
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QThread, Signal

import win_perf

from . import runlog
from .media import probe_media
from .util import parse_speed

# QProcess.ProcessError -> 可读中文原因
_ERROR_TEXT = {
    QProcess.ProcessError.FailedToStart:
        "ffmpeg 无法启动（未找到程序或参数无效）",
    QProcess.ProcessError.Crashed: "ffmpeg 进程异常崩溃",
    QProcess.ProcessError.Timedout: "ffmpeg 进程响应超时",
    QProcess.ProcessError.ReadError: "读取 ffmpeg 输出失败",
    QProcess.ProcessError.WriteError: "向 ffmpeg 写入数据失败",
    QProcess.ProcessError.UnknownError: "ffmpeg 进程发生未知错误",
}


class ProbeThread(QThread):
    """后台 ffprobe，避免拖放大文件时卡 UI。"""
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, path: str):
        super().__init__()
        self.path = path

    def run(self):
        try:
            self.done.emit(probe_media(self.path))
        except Exception as e:
            runlog.log("probe", f"探测失败 {self.path}: {e}")
            self.failed.emit(str(e))


class TranscodeWorker(QObject):
    """用 QProcess 跑 ffmpeg，解析 -progress 机器可读输出。"""
    progress = Signal(dict)
    log = Signal(str)
    # 文件字节数可能超过 2 GiB（int32 上限 2147483647）；Signal(int) 会按
    # C int 截断成负数（如 10.04 GiB 变成 -2104179445），用 object 传完整 Python int。
    finished_ok = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self):
        super().__init__()
        self.process: QProcess | None = None
        self.output_path = ""
        self._stdout_buf = ""
        self._cur: dict = {}
        self._cancelled = False
        self._finalized = False
        self._outcome: tuple[str, object] | None = None
        self._awake = False          # 是否已声明「编码中，阻止睡眠」
        self._perf_applied = False   # 是否已对当前 ffmpeg 进程解除电源节流

    # -------------------------------------------------- 状态查询
    def is_running(self) -> bool:
        return bool(self.process and
                    self.process.state() != QProcess.NotRunning)

    def is_finished(self) -> bool:
        """是否已发出（或已确定将要发出）收尾信号。"""
        return self._finalized

    def last_outcome(self) -> tuple[str, object] | None:
        """已收尾时的结果：("ok", size) / ("failed", 原因) / ("cancelled", None)。"""
        return self._outcome

    def check_finished(self) -> bool:
        """看门狗兜底：进程已退出但尚未收尾时，按退出码补发收尾信号。

        返回 True 表示已收尾（含此前已收尾），False 表示进程仍在运行或尚未启动。
        """
        if self._finalized:
            return True
        proc = self.process
        if proc is None or proc.state() != QProcess.NotRunning:
            return False
        runlog.log(
            "watchdog-fix",
            f"进程已 NotRunning 但未收尾，补发收尾：exitCode="
            f"{proc.exitCode()} exitStatus={proc.exitStatus()} "
            f"cancelled={self._cancelled}")
        if self._cancelled:
            self._finalize("cancelled")
        else:
            self._on_finished(proc.exitCode(), proc.exitStatus())
        return True

    # -------------------------------------------------- 生命周期
    def start(self, argv: list[str], output_path: str):
        self.output_path = output_path
        self._cancelled = False
        self._finalized = False
        self._outcome = None
        self._stdout_buf = ""
        self._cur = {}
        self._perf_applied = False
        # 释放上一轮的 QProcess（批量长队列避免子对象累积）
        old = self.process
        if old is not None:
            try:
                old.disconnect(self)
            except (RuntimeError, TypeError):
                pass
            try:
                old.deleteLater()
            except RuntimeError:
                pass
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.SeparateChannels)
        self.process.readyReadStandardOutput.connect(self._on_stdout)
        self.process.readyReadStandardError.connect(self._on_stderr)
        self.process.finished.connect(self._on_finished)
        self.process.errorOccurred.connect(self._on_error_occurred)
        self.process.started.connect(self._on_started)
        runlog.log("start", f"启动 ffmpeg：out={output_path} "
                            f"argv={' '.join(argv)}")
        # 先声明「编码中」再启动进程：FailedToStart 的 errorOccurred 可能是同步
        # 发出的，若放在 start() 之后会先收尾、后置位，导致防睡眠永远不释放
        self._hold_awake()
        try:
            self.process.start(argv[0], argv[1:])
        except Exception:
            self._release_awake()
            raise
        # 部分情况下 start() 返回时进程已创建，先试一次；否则等 started 信号
        self._on_started()

    # -------------------------------------------------- 电源/性能保障
    def _hold_awake(self):
        """编码期间阻止系统睡眠/进入现代待机（允许息屏），并关闭宿主进程节流。"""
        if self._awake:
            return
        self._awake = True
        win_perf.disable_power_throttling()
        if not win_perf.IS_WINDOWS:
            return
        ok = win_perf.begin_keep_awake()
        runlog.log("perf",
                   "编码期间阻止系统睡眠：成功" if ok else
                   "编码期间阻止系统睡眠：失败（不影响编码）")

    def _release_awake(self):
        """编码结束（成功/失败/取消）恢复系统电源策略（幂等）。"""
        if not self._awake:
            return
        self._awake = False
        if win_perf.IS_WINDOWS:
            win_perf.end_keep_awake()

    def _on_started(self):
        """ffmpeg 进程创建后立刻解除其电源节流（EcoQoS）。

        Windows 的电源节流按进程生效、子进程不继承：不单独解除的话，
        窗口不在前台或电脑息屏后 ffmpeg 会被系统按后台进程限速
        （混合核心 CPU 上常被压到能效核），表现为编码骤降、CPU 占用变低。
        """
        if self._perf_applied or not win_perf.IS_WINDOWS:
            return
        proc = self.process
        pid = proc.processId() if proc is not None else 0
        if not pid:
            return  # 进程尚未创建，等 QProcess.started 信号
        self._perf_applied = True
        ok = win_perf.apply_to_pid(pid)
        runlog.log("perf", f"ffmpeg pid={pid} 解除电源节流："
                           f"{'成功' if ok else '失败（继续编码）'}")

    def cancel(self):
        """请求取消；进程已结束（NotRunning）时直接按取消收尾。"""
        if self._finalized:
            runlog.log("cancel", "已收尾，忽略取消请求")
            return
        self._cancelled = True
        runlog.log("cancel", "收到取消请求")
        proc = self.process
        if proc is None:
            return
        if proc.state() != QProcess.NotRunning:
            proc.kill()
            return
        # 进程已退出但 _on_finished 尚未到达（或丢失）：主动按取消收尾
        self._finalize("cancelled")

    # -------------------------------------------------- 收尾（幂等）
    def _finalize(self, kind: str, data=None) -> bool:
        """统一收尾入口：保证只发出一次终态信号。返回本次是否真正收尾。"""
        if self._finalized:
            runlog.log("finalize", f"忽略重复收尾：{kind}"
                                   f"（已收尾 {self._outcome}）")
            return False
        self._finalized = True
        self._outcome = (kind, data)
        self._release_awake()
        runlog.log("finalize", f"kind={kind} data={data!r}")
        try:
            if kind == "ok":
                self.finished_ok.emit(int(data or 0))
            elif kind == "cancelled":
                self.cancelled.emit()
            else:
                self.failed.emit(str(data or "未知错误"))
        except Exception as e:  # noqa: BLE001
            runlog.log("worker-error",
                       f"_finalize 发信号失败：{e}\n{traceback.format_exc()}")
        return True

    def _finalize_exception(self, where: str, e: Exception):
        tb = traceback.format_exc()
        runlog.log("worker-error", f"{where} 异常：{e}\n{tb}")
        if self._cancelled:
            self._finalize("cancelled")
        else:
            self._finalize("failed", f"{where} 内部错误：{e}")

    # -------------------------------------------------- 输出解析
    def _on_stdout(self):
        try:
            assert self.process
            data = bytes(self.process.readAllStandardOutput()).decode(
                "utf-8", errors="replace")
            self._stdout_buf += data
            *lines, self._stdout_buf = self._stdout_buf.split("\n")
            for line in lines:
                line = line.strip()
                if "=" not in line:
                    continue
                key, _, val = line.partition("=")
                self._cur[key.strip()] = val.strip()
                if key.strip() == "progress":
                    self._emit_progress(val.strip() == "end")
        except Exception as e:  # noqa: BLE001
            self._finalize_exception("_on_stdout", e)

    def _emit_progress(self, ended: bool):
        c = self._cur

        def intv(k):
            try:
                return int(c.get(k, 0) or 0)
            except ValueError:
                return 0

        info = {
            "ended": ended,
            "frame": intv("frame"),
            "fps": c.get("fps", "0"),
            "bitrate": c.get("bitrate", ""),
            "speed": c.get("speed", ""),
            "speed_x": parse_speed(c.get("speed", "")),
            "out_time": intv("out_time_us") / 1_000_000.0,
            "total_size": intv("total_size"),
        }
        if ended:
            runlog.log("progress", f"收到 progress=end：frame={info['frame']} "
                                   f"out_time={info['out_time']:.3f}")
        self.progress.emit(info)

    def _on_stderr(self):
        try:
            assert self.process
            text = bytes(self.process.readAllStandardError()).decode(
                "utf-8", errors="replace")
            for line in text.rstrip().splitlines():
                if line.strip():
                    self.log.emit(line.rstrip())
        except Exception as e:  # noqa: BLE001
            self._finalize_exception("_on_stderr", e)

    # -------------------------------------------------- 终态来源
    def _on_error_occurred(self, error):
        try:
            reason = _ERROR_TEXT.get(
                error, f"ffmpeg 进程错误（代码 {error}）")
            runlog.log("errorOccurred",
                       f"error={error!r} ({reason}) cancelled={self._cancelled}")
            if self._cancelled:
                self._finalize("cancelled")
                return
            code = None
            if self.process is not None:
                code = self.process.exitCode()
            detail = f"{reason}（退出码 {code}）" if code not in (None, 0) \
                else reason
            self._finalize("failed", detail)
        except Exception as e:  # noqa: BLE001
            self._finalize_exception("_on_error_occurred", e)

    def _on_finished(self, exit_code, _status):
        try:
            runlog.log("finished",
                       f"exitCode={exit_code} status={_status} "
                       f"cancelled={self._cancelled}")
            if self._finalized:
                runlog.log("finished", "已收尾，忽略重复的 finished")
                return
            if self._cancelled:
                self._finalize("cancelled")
                return
            crash = _status == QProcess.ExitStatus.CrashExit
            if exit_code == 0 and not crash:
                size = 0
                try:
                    size = Path(self.output_path).stat().st_size
                except OSError:
                    pass
                self._finalize("ok", size)
            elif crash:
                self._finalize("failed",
                               f"ffmpeg 进程异常崩溃（退出码 {exit_code}），"
                               f"详见日志")
            else:
                self._finalize("failed",
                               f"ffmpeg 退出码 {exit_code}，详见日志")
        except Exception as e:  # noqa: BLE001
            self._finalize_exception("_on_finished", e)
