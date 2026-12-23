# -*- coding: utf-8 -*-
"""画质分析任务：独立于转码的可启动 / 取消 / 重跑任务。

执行器只负责「跑进程 + 把 stdout 交给流水线」，所有判断都在
`quality.QualityPipeline` 里（与同步入口 `quality.analyze` 共用同一套逻辑），
因此 UI 与测试得到的结果完全一致。

关键点：
* 每个步骤的子进程工作目录 = 分析目录（`workdir`）。ffmpeg 日志只写相对文件名，
  Windows 绝对路径会破坏 libvmaf 的 `log_path` 参数解析。
* 取消只 kill 当前子进程，**不会**触碰已经完成的压缩任务。
* 质量分析失败只发 `failed`，压缩产物与压缩任务状态不受影响。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QProcess, Signal

from . import quality
from . import quality_sampling as qs
from . import runlog


class QualityWorker(QObject):
    """一次画质分析 = 一个 QualityPipeline + 逐个 QProcess。"""

    stage = Signal(str)              # 当前步骤标题
    progress = Signal(dict)          # {"stage","pct","eta_s","step_pct",...}
    finished_ok = Signal(object)     # QualityResult（可能 ok=False：不可比未出分）
    failed = Signal(str)             # 运行时错误（进程失败等）
    cancelled = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._pipe: quality.QualityPipeline | None = None
        self._proc: QProcess | None = None
        self._step: dict | None = None
        self._started = False
        self._cancelled = False
        self._finalized = False
        self._buf = ""
        self._cur: dict[str, str] = {}
        self._stdout: list[str] = []
        self._err_tail: list[str] = []
        self._result = None

    # ------------------------------------------------------------ 状态
    def is_running(self) -> bool:
        return self._started and not self._finalized

    def result(self):
        """最终结果；被拒绝出分时同样有结果对象（ok=False）。"""
        return self._result

    # ------------------------------------------------------------ 启动
    def start(self, dist_path: str, ref_path: str, workdir,
              n_subsample: int = quality.DEFAULT_N_SUBSAMPLE,
              model: str = quality.DEFAULT_MODEL, *,
              mode: str = "auto",
              compare: str = quality.COMPARE_STRICT,
              window_count: int = qs.DEFAULT_WINDOW_COUNT,
              window_dur: float = qs.DEFAULT_WINDOW_DUR,
              resume: bool = False,
              allow_unmatched: bool = True) -> None:
        if self.is_running():
            raise RuntimeError("质量分析已在运行")
        self._started = True
        self._cancelled = False
        self._finalized = False
        self._buf = ""
        self._cur = {}
        self._stdout = []
        self._err_tail = []
        self._step = None
        self._result = None

        if not quality.libvmaf_available():
            self._fail("本机 ffmpeg 未编译 libvmaf 滤镜，无法进行画质分析")
            return

        try:
            self._pipe = quality.QualityPipeline(
                dist_path, ref_path, workdir,
                n_subsample=n_subsample, model=model, mode=mode,
                compare=compare,
                window_count=window_count, window_dur=window_dur,
                resume=resume, allow_unmatched=allow_unmatched,
                on_progress=self._on_pipeline)
        except Exception as e:  # noqa: BLE001
            self._fail(f"初始化分析失败：{e}")
            return

        self._result = self._pipe.result
        runlog.log("quality",
                   f"开始分析：dist={dist_path} ref={ref_path} "
                   f"workdir={workdir} mode={mode} compare={compare} "
                   f"resume={resume}")
        if self._pipe.done:
            # 预检在构建期就结束（拒绝 / 失败）
            self._finish_from_pipeline()
            return
        self._run_next()

    # ------------------------------------------------------------ 取消
    def cancel(self) -> None:
        if self._finalized or not self._started:
            return
        self._cancelled = True
        runlog.log("quality", "收到取消请求")
        proc = self._proc
        if proc is not None and proc.state() != QProcess.NotRunning:
            proc.kill()          # finished 回调里按取消收尾
            return
        self._finalize("cancelled")

    # ------------------------------------------------------------ 执行
    def _run_next(self) -> None:
        if self._finalized:
            return
        pipe = self._pipe
        if pipe is None:
            return
        if self._cancelled:
            self._finalize("cancelled")
            return
        step = pipe.advance()
        if step is None:
            self._finish_from_pipeline()
            return

        self._step = step
        self._buf = ""
        self._cur = {}
        self._stdout = []
        self._err_tail = []
        title = step["title"]
        self.stage.emit(title)
        self._emit_progress(ended=False)

        proc = QProcess(self)
        proc.setProgram(step["argv"][0])
        proc.setArguments([str(a) for a in step["argv"][1:]])
        proc.setWorkingDirectory(str(pipe.workdir))
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(self._on_stderr)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)
        self._proc = proc
        runlog.log("quality", f"步骤：{title}")
        proc.start()

    def _on_stdout(self) -> None:
        proc = self._proc
        if proc is None:
            return
        text = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
        step = self._step or {}
        if step.get("progress"):
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.strip()
                if "=" not in line:
                    continue
                key, _, val = line.partition("=")
                self._cur[key.strip()] = val.strip()
                self._emit_progress(ended=(key.strip() == "progress"))
        else:
            self._stdout.append(text)

    def _on_stderr(self) -> None:
        proc = self._proc
        if proc is None:
            return
        text = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
        self._err_tail.append(text)
        if len(self._err_tail) > 20:
            self._err_tail = self._err_tail[-20:]

    def _on_error(self, error) -> None:
        if self._finalized:
            return
        if self._cancelled:
            self._finalize("cancelled")
            return
        if error == QProcess.FailedToStart:
            self._fail("无法启动 ffmpeg / ffprobe，请检查工具路径设置")

    def _on_finished(self, exit_code: int, status) -> None:
        if self._finalized:
            return
        if self._cancelled:
            self._finalize("cancelled")
            return
        step = self._step or {"title": "步骤", "handler": lambda _o: False}
        title = step["title"]
        if status == QProcess.CrashExit:
            self._fail(f"{title} 异常退出")
            return
        if exit_code != 0:
            tail = "".join(self._err_tail).strip()[-400:]
            self._fail(f"{title} 失败（退出码 {exit_code}）"
                       + (f"：{tail}" if tail else ""))
            return

        pipe = self._pipe
        if pipe is None:
            self._fail("内部错误：流水线已丢失")
            return
        stdout = "".join(self._stdout)
        self._result = pipe.result
        cont = pipe.complete(step, stdout)
        if pipe.error:
            self._fail(pipe.error)
            return
        if not cont:
            self._finish_from_pipeline()
            return
        self._run_next()

    # ------------------------------------------------------------ 收尾
    def _on_pipeline(self, stage: str, pct: float, eta_s) -> None:
        if self._finalized:
            return
        self.stage.emit(stage)
        self.progress.emit({"stage": stage, "pct": float(pct),
                            "eta_s": eta_s, "step_pct": None,
                            "out_time": None, "speed": "", "ended": False})

    def _emit_progress(self, ended: bool) -> None:
        pipe = self._pipe
        step = self._step or {}
        expect = float(step.get("expect_s") or 0.0)
        try:
            out_us = int(self._cur.get("out_time_us", 0) or 0)
        except ValueError:
            out_us = 0
        frac = (min(1.0, out_us / 1_000_000.0 / expect) if expect > 0 else 0.0)
        total = max(1, len(pipe.steps)) if pipe else 1
        idx = pipe.idx if pipe else 0
        pct = min(0.99, (idx + frac) / total)
        self.progress.emit({
            "stage": step.get("title", ""),
            "pct": pct,
            "step_pct": frac,
            "eta_s": (pipe.eta_s() if pipe else None),
            "out_time": out_us / 1_000_000.0,
            "speed": self._cur.get("speed", ""),
            "ended": ended,
        })

    def _finish_from_pipeline(self) -> None:
        pipe = self._pipe
        if pipe is None:
            self._fail("内部错误：流水线已丢失")
            return
        self._result = pipe.result
        if pipe.error:
            self._fail(pipe.error)
            return
        self._finalize("ok")

    def _fail(self, message: str) -> None:
        if self._finalized:
            return
        runlog.log("quality", f"任务失败：{message}")
        self._finalize("failed", message)

    def _finalize(self, kind: str, message: str = "") -> None:
        if self._finalized:
            return
        self._finalized = True
        proc = self._proc
        if proc is not None:
            try:
                proc.readyReadStandardOutput.disconnect()
                proc.readyReadStandardError.disconnect()
                proc.finished.disconnect()
                proc.errorOccurred.disconnect()
            except (RuntimeError, TypeError):
                pass
            if proc.state() != QProcess.NotRunning:
                proc.kill()
                proc.waitForFinished(2000)
            proc.deleteLater()
            self._proc = None
        if kind == "cancelled":
            runlog.log("quality", "已取消")
            self.cancelled.emit()
        elif kind == "failed":
            self.failed.emit(message)
        else:
            runlog.log("quality", "任务结束（完成或拒绝出分）")
            self.finished_ok.emit(self._result)
