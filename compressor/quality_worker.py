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

from functools import partial

from PySide6.QtCore import QObject, QProcess, Signal

from . import quality
from . import quality_sampling as qs
from . import runlog


class QualityWorker(QObject):
    """一次画质分析 = 一个 QualityPipeline + 按步骤启动的 QProcess。

    普通步骤只起一个进程；并行步骤（`step["parallel"]`，如同时跑同一窗口的
    VMAF 与 SSIM）会同时起多个 QProcess，全部正常结束后再交回流水线。
    """

    stage = Signal(str)              # 当前步骤标题
    progress = Signal(dict)          # {"stage","pct","eta_s","step_pct",...}
    finished_ok = Signal(object)     # QualityResult（可能 ok=False：不可比未出分）
    failed = Signal(str)             # 运行时错误（进程失败等）
    cancelled = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._pipe: quality.QualityPipeline | None = None
        self._jobs: list[dict] = []      # 当前步骤的并行子进程
        self._step: dict | None = None
        self._started = False
        self._cancelled = False
        self._finalized = False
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
        self._jobs = []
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
        running = [j["proc"] for j in self._jobs
                   if j["proc"].state() != QProcess.NotRunning]
        if running:
            for proc in running:
                proc.kill()      # finished 回调里按取消收尾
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
        subs = step.get("parallel") or [step]
        self._jobs = []
        self.stage.emit(step["title"])

        for sub in subs:
            proc = QProcess(self)
            proc.setProgram(sub["argv"][0])
            proc.setArguments([str(a) for a in sub["argv"][1:]])
            proc.setWorkingDirectory(str(pipe.workdir))
            job = {"proc": proc, "sub": sub, "buf": "", "cur": {},
                   "stdout": [], "err": [], "done": False}
            proc.readyReadStandardOutput.connect(partial(self._on_stdout, proc))
            proc.readyReadStandardError.connect(partial(self._on_stderr, proc))
            proc.finished.connect(partial(self._on_finished, proc))
            proc.errorOccurred.connect(partial(self._on_error, proc))
            self._jobs.append(job)
            runlog.log("quality", f"步骤：{sub['title']}")
            proc.start()
        self._emit_progress(ended=False)

    def _job_for(self, proc: QProcess) -> dict | None:
        for job in self._jobs:
            if job["proc"] is proc:
                return job
        return None

    def _on_stdout(self, proc: QProcess) -> None:
        job = self._job_for(proc)
        if job is None:
            return
        text = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace")
        if job["sub"].get("progress"):
            job["buf"] += text
            while "\n" in job["buf"]:
                line, job["buf"] = job["buf"].split("\n", 1)
                line = line.strip()
                if "=" not in line:
                    continue
                key, _, val = line.partition("=")
                job["cur"][key.strip()] = val.strip()
                self._emit_progress(ended=(key.strip() == "progress"))
        else:
            job["stdout"].append(text)

    def _on_stderr(self, proc: QProcess) -> None:
        job = self._job_for(proc)
        if job is None:
            return
        text = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
        job["err"].append(text)
        if len(job["err"]) > 20:
            job["err"] = job["err"][-20:]

    def _on_error(self, proc: QProcess, error) -> None:
        if self._finalized:
            return
        if self._cancelled:
            self._finalize("cancelled")
            return
        if error == QProcess.FailedToStart:
            self._fail("无法启动 ffmpeg / ffprobe，请检查工具路径设置")

    def _on_finished(self, proc: QProcess, exit_code: int, status) -> None:
        if self._finalized:
            return
        if self._cancelled:
            self._finalize("cancelled")
            return
        job = self._job_for(proc)
        if job is None:
            return
        title = job["sub"]["title"]
        if status == QProcess.CrashExit:
            self._fail(f"{title} 异常退出")
            return
        if exit_code != 0:
            tail = "".join(job["err"]).strip()[-400:]
            self._fail(f"{title} 失败（退出码 {exit_code}）"
                       + (f"：{tail}" if tail else ""))
            return
        job["done"] = True
        if not all(j["done"] for j in self._jobs):
            return

        pipe = self._pipe
        if pipe is None:
            self._fail("内部错误：流水线已丢失")
            return
        step = self._step or {"title": "步骤", "handler": lambda _o: False}
        jobs = self._jobs
        self._jobs = []
        for j in jobs:
            self._discard_proc(j["proc"])
        if step.get("parallel"):
            stdout: str | list[str] = ["".join(j["stdout"]) for j in jobs]
        else:
            stdout = "".join(jobs[0]["stdout"])
        self._result = pipe.result
        cont = pipe.complete(step, stdout)
        if pipe.error:
            self._fail(pipe.error)
            return
        if not cont:
            self._finish_from_pipeline()
            return
        self._run_next()

    @staticmethod
    def _discard_proc(proc: QProcess) -> None:
        try:
            proc.readyReadStandardOutput.disconnect()
            proc.readyReadStandardError.disconnect()
            proc.finished.disconnect()
            proc.errorOccurred.disconnect()
        except (RuntimeError, TypeError):
            pass
        proc.deleteLater()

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
        # 进度取「带 -progress 的那个子进程」（并行步骤里是 VMAF）
        job = (next((j for j in self._jobs if j["sub"].get("progress")), None)
               or (self._jobs[0] if self._jobs else None))
        sub = job["sub"] if job else step
        cur = job["cur"] if job else {}
        expect = float(sub.get("expect_s") or 0.0)
        try:
            out_us = int(cur.get("out_time_us", 0) or 0)
        except ValueError:
            out_us = 0
        frac = (min(1.0, out_us / 1_000_000.0 / expect) if expect > 0 else 0.0)
        total = max(1, len(pipe.steps)) if pipe else 1
        idx = pipe.idx if pipe else 0
        pct = min(0.99, (idx + frac) / total)
        self.progress.emit({
            "stage": sub.get("title", step.get("title", "")),
            "pct": pct,
            "step_pct": frac,
            "eta_s": (pipe.eta_s() if pipe else None),
            "out_time": out_us / 1_000_000.0,
            "speed": cur.get("speed", ""),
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
        jobs = self._jobs
        self._jobs = []
        for job in jobs:
            proc = job["proc"]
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
        if kind == "cancelled":
            runlog.log("quality", "已取消")
            self.cancelled.emit()
        elif kind == "failed":
            self.failed.emit(message)
        else:
            runlog.log("quality", "任务结束（完成或拒绝出分）")
            self.finished_ok.emit(self._result)
