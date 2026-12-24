"""FFmpeg 命令构建、执行与导出校验。

职责：
  - 以参数数组（不使用 shell 字符串）构建 ffmpeg 命令；
  - 快速模式：流复制裁剪 + concat demuxer 拼接，不重新编码；
  - 兼容模式：统一分辨率/帧率/像素格式/音频参数重编码，无音轨片段以静音轨填充；
  - 解析 `-progress pipe:1` 进度输出（stdout），stderr 仅作为日志；
  - 支持取消：终止子进程并清理临时文件；
  - 综合退出码 + 输出文件存在性 + ffprobe 复测来判断成功。

路径（含中文、空格、特殊字符）通过参数数组传递，concat 清单按规则转义并以 UTF-8 写入。
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

import win_perf
from models import ClipItem, ExportMode, Project, ms_to_seconds
from probe_service import probe_media, resolve_ffprobe

FFMPEG_NAME = "ffmpeg"
FFMPEG_PATH_ENV = "FFMPEG_PATH"


def resolve_ffmpeg() -> str:
    """返回 ffmpeg 可执行文件：优先 FFMPEG_PATH 环境变量，否则用 PATH 中的 ffmpeg。"""
    configured = os.environ.get(FFMPEG_PATH_ENV, "").strip()
    return os.path.expanduser(configured) if configured else FFMPEG_NAME

# 进度回调：当前阶段完成百分比（0-1），用于外部加权计算总进度
ProgressCb = Callable[[float], None]
LogCb = Callable[[str], None]

STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# 输出文件名受支持的视频扩展名（导出前校验）
SUPPORTED_OUTPUT_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm", ".flv")

# 兼容模式统一目标参数
COMPAT_FPS = 30
COMPAT_SAMPLE_RATE = 44100
COMPAT_CHANNELS = 2


class ExportCancelled(Exception):
    """导出被用户取消。"""


class OutputExistsError(Exception):
    """输出文件已存在且未授权覆盖。"""


@dataclass
class ExportResult:
    status: str = STATUS_FAILED
    message: str = ""
    output_path: Optional[str] = None
    log: List[str] = field(default_factory=list)
    # 非致命提示（如快速模式输出时长与设定有偏差），成功时一并告知用户
    warnings: List[str] = field(default_factory=list)


def _no_window_flag() -> int:
    if os.name == "nt":
        return subprocess.CREATE_NO_WINDOW
    return 0


def even_up(value: int) -> int:
    """把尺寸向上取偶数。

    yuv420p 要求宽高为偶数；更重要的是，当目标宽/高为奇数时，
    `scale=W:H:force_original_aspect_ratio=decrease` 会因 SAR 取整输出 W+1 / H+1，
    紧接着 pad 到 W:H 会直接报
    "Padded dimensions cannot be smaller than input dimensions" 导致导出失败。
    """
    n = max(2, int(value))
    return n if n % 2 == 0 else n + 1


# ---------------------------------------------------------------------------
# concat 清单（快速/兼容模式拼接共用）
# ---------------------------------------------------------------------------


def escape_concat_path(path: str) -> str:
    """转义 concat 清单中的文件路径。

    concat demuxer 的 `file` 指令：单引号需写成 `'\\''`；为兼容 Windows，
    反斜杠统一转换为正斜杠。
    """
    p = path.replace("\\", "/")
    return p.replace("'", "'\\''")


def build_concat_list(file_paths: List[str]) -> str:
    """生成 concat 清单文本（不含首尾空行）。"""
    lines = [f"file '{escape_concat_path(p)}'" for p in file_paths]
    return "\n".join(lines)


def write_concat_list(file_paths: List[str], list_path: str) -> None:
    """以 UTF-8（无 BOM）写入 concat 清单文件。"""
    content = build_concat_list(file_paths)
    with open(list_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
        fh.write("\n")


# ---------------------------------------------------------------------------
# 命令构建（纯函数，便于测试）
# ---------------------------------------------------------------------------


def _common_prefix() -> List[str]:
    return [resolve_ffmpeg(), "-y", "-hide_banner", "-loglevel", "info",
            "-progress", "pipe:1", "-nostats"]


def build_cut_command(
    input_path: str,
    start_s: float,
    duration_s: float,
    output_path: str,
    mode: str,
    media,
    target_width: int = 0,
    target_height: int = 0,
    target_audio_tracks: int = 1,
) -> List[str]:
    """构建单个片段的裁剪（快速/兼容）命令。

    fast   : -ss <start> -i input -t <dur> -c copy（关键帧精度，受关键帧限制）
             映射全部视频流与全部音轨（-map 0:a?），保留多音轨。
    compat : -ss <start> -i input -t <dur> 统一缩放/帧率/像素格式，重编码 x264；
             每条音轨统一重编码为 AAC（44.1kHz/双声道）；当片段音轨数少于
             target_audio_tracks 时，用 anullsrc 静音轨补齐，使所有分段流布局一致。
    """
    n_real = len(media.audio_streams) if media else 0
    cmd = _common_prefix() + ["-ss", f"{start_s:.3f}", "-i", input_path]

    if mode == ExportMode.COMPAT:
        target_tracks = max(1, int(target_audio_tracks))
        need_silence = target_tracks > n_real
        if need_silence:
            cmd += ["-f", "lavfi", "-i",
                    f"anullsrc=r={COMPAT_SAMPLE_RATE}:cl=stereo"]
    else:
        target_tracks = max(1, int(target_audio_tracks))
        need_silence = False

    cmd += ["-t", f"{duration_s:.3f}"]

    if mode == ExportMode.COMPAT:
        if not (target_width > 0 and target_height > 0):
            raise ValueError("兼容模式需要目标分辨率")
        # 目标尺寸统一取偶数，避免 scale 舍入后超出 pad 目标导致失败
        tw, th = even_up(target_width), even_up(target_height)
        vf = (
            f"scale={tw}:{th}:force_original_aspect_ratio=decrease,"
            f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={COMPAT_FPS},setsar=1"
        )
        cmd += ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p"]
        # 视频流（第一条），再按目标轨数映射音频：真实音轨在前，静音轨补齐
        cmd += ["-map", "0:v:0"]
        for j in range(target_tracks):
            if j < n_real:
                cmd += ["-map", f"0:a:{j}"]
            else:
                # anullsrc 为第二输入（索引 1）；同一输入可重复映射为多条输出
                cmd += ["-map", "1:a:0"]
        cmd += ["-c:a", "aac", "-ar", str(COMPAT_SAMPLE_RATE),
                "-ac", str(COMPAT_CHANNELS)]
        if need_silence:
            cmd += ["-shortest"]
    else:  # fast：流复制，保留全部音轨（0:a? 表示无音轨时不报错）
        cmd += ["-map", "0:v:0", "-map", "0:a?"]
        cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]

    cmd.append(output_path)
    return cmd


def build_concat_command(concat_list_path: str, output_path: str) -> List[str]:
    """构建 concat demuxer 拼接命令（输出始终为流复制）。

    显式映射全部视频/音频流：concat demuxer 默认每种类型只选一条流，
    不显式 -map 会丢失多音轨中的第 2 条及以后音轨。
    """
    return _common_prefix() + [
        "-f", "concat", "-safe", "0", "-i", concat_list_path,
        "-map", "0:v:0", "-map", "0:a?",
        "-c", "copy", output_path,
    ]


def display_command(cmd: List[str]) -> str:
    """将参数数组格式化为可读的命令行文本（仅用于日志显示）。"""
    if os.name == "nt":
        return subprocess.list2cmdline(cmd)
    return " ".join(f"'{c}'" if " " in c else c for c in cmd)


# ---------------------------------------------------------------------------
# 拼接兼容性校验
# ---------------------------------------------------------------------------


def validate_fast_mode(clips: List[ClipItem]) -> Tuple[bool, List[str]]:
    """快速模式（流复制 + concat）可行性校验。

    concat demuxer 要求所有片段流参数一致：视频编码、分辨率、像素格式、
    音轨数量，且每条对应音轨的编码/采样率/声道一致。
    不满足时建议使用兼容模式。返回 (是否可行, 问题列表)。
    """
    problems: List[str] = []
    if not clips:
        return False, ["项目为空"]

    infos = []
    for i, clip in enumerate(clips, start=1):
        if clip.media is None:
            problems.append(f"片段 {i}：缺少媒体信息，无法校验")
        else:
            infos.append((i, clip.media))

    if infos:
        media_list = [m for _, m in infos]

        def all_equal(key, label):
            vals = {getattr(m, key) for m in media_list}
            return len(vals) <= 1

        if not all_equal("video_codec", "视频编码"):
            problems.append("片段视频编码不一致（流复制拼接会失败）")
        if not all_equal("width", "分辨率") or not all_equal("height", "分辨率"):
            problems.append("片段分辨率不一致（流复制拼接会失败）")
        pix_fmts = {m.pix_fmt for m in media_list if m.pix_fmt}
        if len(pix_fmts) > 1:
            problems.append("片段像素格式不一致（流复制拼接会失败）")
        # 像素宽高比：SAR 不同的源拼在一起会导致画面比例异常
        sars = {m.sample_aspect_ratio for m in media_list if m.sample_aspect_ratio}
        if len(sars) > 1:
            problems.append(
                f"片段像素宽高比（SAR）不一致（{'、'.join(sorted(sars))}），"
                "流复制拼接后画面比例可能异常，请用兼容模式"
            )
        # 编码档次：High/Main 混拼时输出只会保留第一条的解码参数，可能播不出来
        profiles = {m.profile for m in media_list if m.profile}
        if len(profiles) > 1:
            problems.append(
                f"片段编码档次不一致（{'、'.join(sorted(profiles))}），"
                "流复制拼接可能解码异常，请用兼容模式"
            )

        # 音轨数量与逐轨参数（多音轨）
        track_counts = {m.audio_stream_count for m in media_list}
        if len(track_counts) > 1:
            detail = "、".join(
                f"片段 {i} 为 {m.audio_stream_count} 条" for i, m in infos
            )
            problems.append(
                f"片段音轨数量不一致（{detail}），流复制拼接会失败，请用兼容模式"
            )
        else:
            n = next(iter(track_counts))
            for j in range(n):
                specs = {m.audio_streams[j].spec_text for m in media_list}
                if len(specs) > 1:
                    problems.append(
                        f"第 {j + 1} 条音轨的编码/采样率/声道不一致"
                        "（流复制拼接会失败，请用兼容模式）"
                    )

    return len(problems) == 0, problems


def duration_tolerance_ms(expected_ms: int, mode: str) -> int:
    """输出时长校验容差（毫秒）：快速模式更宽松（流复制会吸附关键帧）。"""
    if mode == ExportMode.FAST:
        return max(1500, int(expected_ms * 0.05))
    return max(1000, int(expected_ms * 0.02))


def evaluate_duration(expected_ms: int, actual_ms: int,
                      mode: str) -> Tuple[bool, str, str]:
    """校验输出时长，返回 ``(是否失败, 失败消息, 警告消息)``。

    快速模式（流复制）不重新编码，裁剪点会吸附到最近的关键帧，输出时长与
    设定值存在偏差是**正常现象** —— 只记录警告，不判为失败；
    兼容模式为精确重编码，超出容差才说明导出异常。
    """
    if actual_ms <= 0:
        return True, f"输出时长校验失败：复测得到 {actual_ms}ms（异常）", ""

    diff = actual_ms - expected_ms
    if abs(diff) <= duration_tolerance_ms(expected_ms, mode):
        return False, "", ""

    sign = "长" if diff > 0 else "短"
    detail = (f"预期 {expected_ms / 1000:.2f}s，实际 {actual_ms / 1000:.2f}s"
              f"（{sign} {abs(diff)}ms）")
    if mode == ExportMode.FAST:
        return False, "", (
            f"输出时长与设定不一致：{detail}。快速模式为流复制，"
            "裁剪点会吸附到最近关键帧，时长偏差属正常现象；"
            "如需精确边界请改用兼容模式。"
        )
    return True, f"输出时长校验失败：{detail}（兼容模式应精确对齐，请检查导出日志）", ""


def compute_compat_target(clips: List[ClipItem]) -> Tuple[int, int, int]:
    """计算兼容模式统一目标参数：取所有片段的最大宽高（统一取偶数），帧率固定。"""
    widths = [c.media.width for c in clips if c.media and c.media.width]
    heights = [c.media.height for c in clips if c.media and c.media.height]
    w = max(widths) if widths else 1280
    h = max(heights) if heights else 720
    return even_up(w), even_up(h), COMPAT_FPS


def compute_compat_audio_tracks(clips: List[ClipItem]) -> int:
    """兼容模式输出音轨数：取所有片段的最大音轨数；全部无音轨时输出 1 条静音轨。"""
    counts = [c.media.audio_stream_count for c in clips if c.media]
    return max(1, max(counts) if counts else 1)


# ---------------------------------------------------------------------------
# 进程执行（进度 / 日志 / 取消）
# ---------------------------------------------------------------------------


def _read_pipe(stream, lines: "queue.Queue"):
    """后台线程：持续读取进程管道并按行放入队列。"""
    for raw in iter(stream.readline, b""):
        lines.put(raw)
    stream.close()


def run_ffmpeg(
    cmd: List[str],
    total_duration_ms: int,
    cancel_event: threading.Event,
    on_progress: ProgressCb,
    on_log: LogCb,
) -> Tuple[int, bool]:
    """执行 ffmpeg，返回 (退出码, 是否被取消)。

    - 启动后立刻关闭子进程的电源节流（避免窗口不在前台/息屏时被系统降速）；
    - 运行期间阻止系统睡眠（允许息屏），结束后恢复电源策略；
    - stdout 为 `-progress pipe:1` 的 key=value 进度块；
    - stderr 为日志（不当作错误文本处理）；
    - 取消时 terminate 子进程并回收管道。
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_no_window_flag(),
    )
    # Windows 电源节流（EcoQoS）按进程生效：ffmpeg 子进程必须单独解除，否则宿主
    # 窗口失焦或电脑息屏后 ffmpeg 会被系统限速，编码速度与 CPU 占用骤降。
    win_perf.apply_to_popen(proc)
    win_perf.begin_keep_awake()
    try:
        return _pump_ffmpeg(proc, total_duration_ms, cancel_event,
                            on_progress, on_log)
    finally:
        win_perf.end_keep_awake()


def _pump_ffmpeg(
    proc: "subprocess.Popen[bytes]",
    total_duration_ms: int,
    cancel_event: threading.Event,
    on_progress: ProgressCb,
    on_log: LogCb,
) -> Tuple[int, bool]:
    """读取 ffmpeg 进度/日志直到进程退出（run_ffmpeg 的内层循环）。"""
    out_lines: "queue.Queue[bytes]" = queue.Queue()
    err_lines: "queue.Queue[bytes]" = queue.Queue()
    t_out = threading.Thread(target=_read_pipe, args=(proc.stdout, out_lines), daemon=True)
    t_err = threading.Thread(target=_read_pipe, args=(proc.stderr, err_lines), daemon=True)
    t_out.start()
    t_err.start()

    cancelled = False
    progress_state: dict = {}  # 累积 key=value 进度块
    last_progress = -1.0

    def flush_progress():
        nonlocal last_progress
        out_time_us = progress_state.get("out_time_us")
        if out_time_us is None:
            out_time_ms_raw = progress_state.get("out_time_ms")
            out_time_ms = float(out_time_ms_raw) if out_time_ms_raw else 0.0
        else:
            out_time_ms = float(out_time_us) / 1000.0
        if out_time_ms > 0 and total_duration_ms > 0:
            pct = min(1.0, out_time_ms / total_duration_ms)
            if pct - last_progress >= 0.002 or pct == 1.0:
                last_progress = pct
                on_progress(pct)

    while True:
        # 取消检查优先
        if cancel_event.is_set():
            cancelled = True
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            break

        if proc.poll() is not None and out_lines.empty() and err_lines.empty():
            break

        try:
            raw = out_lines.get(timeout=0.05)
        except queue.Empty:
            raw = None
        if raw:
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith("progress="):
                flush_progress()
                progress_state.clear()
            elif "=" in line:
                k, _, v = line.partition("=")
                progress_state[k.strip()] = v.strip()
        try:
            raw_err = err_lines.get(timeout=0.0)
        except queue.Empty:
            raw_err = None
        if raw_err:
            text = raw_err.decode("utf-8", errors="replace").rstrip()
            if text:
                on_log(text)

    # 进程已退出但读取线程可能还没把管道尾部的数据入队，稍等再排空，避免丢失最后的进度/日志
    t_out.join(timeout=0.5)
    t_err.join(timeout=0.5)
    for raw in _drain(out_lines):
        line = raw.decode("utf-8", errors="replace").strip()
        if line.startswith("progress="):
            flush_progress()
            progress_state.clear()
        elif "=" in line:
            k, _, v = line.partition("=")
            progress_state[k.strip()] = v.strip()
    for raw in _drain(err_lines):
        text = raw.decode("utf-8", errors="replace").rstrip()
        if text:
            on_log(text)

    if not cancelled:
        flush_progress()
    try:
        code = proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        code = proc.returncode
    return code, cancelled


def _drain(lines: "queue.Queue"):
    """把队列中当前剩余的元素全部取出（非阻塞）。"""
    items = []
    while True:
        try:
            items.append(lines.get_nowait())
        except queue.Empty:
            return items


# ---------------------------------------------------------------------------
# 导出主流程
# ---------------------------------------------------------------------------


def _check_project(project: Project, overwrite: bool) -> Optional[str]:
    """导出前置校验，返回错误信息（None 表示通过）。"""
    if not project.clips:
        return "项目为空，请先添加片段"
    problems = project.validate_clips()
    if problems:
        return "；".join(problems)
    out = project.output
    if not out.directory or not out.filename:
        return "请设置输出目录和输出文件名"
    if not os.path.isdir(out.directory):
        return f"输出目录不存在：{out.directory}"
    if os.path.splitext(out.filename)[1].lower() not in SUPPORTED_OUTPUT_EXTS:
        return f"输出文件名缺少受支持的扩展名：{out.filename}"
    if os.path.exists(out.output_path) and not overwrite:
        raise OutputExistsError(f"输出文件已存在：{out.output_path}")
    return None


def export_project(
    project: Project,
    cancel_event: threading.Event,
    on_progress: ProgressCb,
    on_log: LogCb,
    *,
    overwrite: bool = False,
    ffprobe_path: str | None = None,
    temp_root: Optional[str] = None,
) -> ExportResult:
    """执行完整导出流程，返回结果（success / failed / cancelled）。"""
    result = ExportResult(output_path=project.output.output_path or None)
    result.log.append(f"导出模式：{'快速（流复制）' if project.output.mode == ExportMode.FAST else '兼容（统一重编码）'}")
    result.log.append(f"输出文件：{project.output.output_path}")

    try:
        err = _check_project(project, overwrite)
        if err is not None:
            result.message = err
            result.log.append(f"[错误] {err}")
            return result

        mode = project.output.mode
        if mode == ExportMode.FAST:
            ok, reasons = validate_fast_mode(project.clips)
            if not ok:
                msg = "快速模式不适用于当前片段：" + "；".join(reasons)
                result.message = msg
                result.log.append(f"[错误] {msg}")
                return result

        expected_ms = project.total_duration_ms
        # 记录导出前输出文件是否已存在：取消时只清理本次新建的半成品，绝不删用户原有文件
        out_path = project.output.output_path
        output_pre_existed = os.path.exists(out_path)
        tmpdir = tempfile.mkdtemp(prefix="vidclip_", dir=temp_root)
        result.log.append(f"临时目录：{tmpdir}")
        clip_files: List[str] = []

        try:
            # ---- 阶段一：逐片段裁剪 ----
            target_w = target_h = 0
            target_audio_tracks = 1
            if mode == ExportMode.COMPAT:
                target_w, target_h, _ = compute_compat_target(project.clips)
                target_audio_tracks = compute_compat_audio_tracks(project.clips)
                result.log.append(
                    f"兼容模式统一参数：{target_w}x{target_h} @ {COMPAT_FPS}fps, "
                    f"yuv420p, {target_audio_tracks} 条音轨（AAC "
                    f"{COMPAT_SAMPLE_RATE}Hz/{COMPAT_CHANNELS}ch，缺轨自动补静音）"
                )
            else:
                n_audio = max(
                    (c.media.audio_stream_count for c in project.clips if c.media),
                    default=0,
                )
                result.log.append(f"快速模式：流复制，保留全部音轨（{n_audio} 条）")

            cut_total = sum(c.duration_ms for c in project.clips) or 1
            for idx, clip in enumerate(project.clips):
                if cancel_event.is_set():
                    raise ExportCancelled()
                out_clip = os.path.join(tmpdir, f"clip_{idx:03d}.mp4")
                cmd = build_cut_command(
                    clip.source_path,
                    ms_to_seconds(clip.start_ms),
                    ms_to_seconds(clip.duration_ms),
                    out_clip,
                    mode,
                    clip.media,
                    target_w,
                    target_h,
                    target_audio_tracks,
                )
                result.log.append(f"→ 片段 {idx + 1}/{len(project.clips)}：{clip.source_name}")
                result.log.append(f"  命令：{display_command(cmd)}")

                base = 0.0
                span = 70.0 * clip.duration_ms / cut_total

                def cut_progress(pct: float, _base=base, _span=span):
                    on_progress((_base + pct * _span) / 100.0)

                code, cancelled = run_ffmpeg(
                    cmd, clip.duration_ms, cancel_event, cut_progress, on_log
                )
                if cancelled:
                    raise ExportCancelled()
                if code != 0 or not (os.path.isfile(out_clip) and os.path.getsize(out_clip) > 0):
                    result.message = f"片段 {idx + 1}（{clip.source_name}）裁剪失败（退出码 {code}）"
                    result.log.append(f"[错误] {result.message}")
                    return result
                clip_files.append(out_clip)
                result.log.append(f"  ✓ 已生成 {out_clip}")

            # ---- 阶段二：concat 拼接 ----
            if cancel_event.is_set():
                raise ExportCancelled()
            list_path = os.path.join(tmpdir, "concat.txt")
            write_concat_list(clip_files, list_path)
            result.log.append(f"→ concat 清单：{list_path}")
            concat_cmd = build_concat_command(list_path, project.output.output_path)
            result.log.append(f"  命令：{display_command(concat_cmd)}")

            def concat_progress(pct: float):
                on_progress(0.70 + pct * 0.30)

            code, cancelled = run_ffmpeg(
                concat_cmd, expected_ms, cancel_event, concat_progress, on_log
            )
            if cancelled:
                raise ExportCancelled()
            if code != 0:
                result.message = f"拼接失败（退出码 {code}）"
                result.log.append(f"[错误] {result.message}")
                return result

            # ---- 阶段三：结果校验 ----
            if not (os.path.isfile(out_path) and os.path.getsize(out_path) > 0):
                result.message = "导出失败：输出文件不存在或为空"
                result.log.append(f"[错误] {result.message}")
                return result

            try:
                info = probe_media(out_path, ffprobe_path=ffprobe_path or resolve_ffprobe(),
                                   with_keyframe_interval=False)
                actual_ms = info.duration_ms
            except Exception as exc:
                result.message = f"导出后复测失败：{exc}"
                result.log.append(f"[错误] {result.message}")
                return result

            failed, err, warn = evaluate_duration(expected_ms, actual_ms, mode)
            if failed:
                result.message = err
                result.log.append(f"[错误] {err}")
                return result
            if warn:
                result.warnings.append(warn)
                result.log.append(f"[提示] {warn}")

            result.status = STATUS_SUCCESS
            result.message = (
                f"导出成功：{out_path}（时长 {actual_ms / 1000:.2f}s，"
                f"预期 {expected_ms / 1000:.2f}s，"
                f"{info.audio_stream_count} 条音轨）"
            )
            if result.warnings:
                result.message += "\n\n提示：" + "\n".join(result.warnings)
            result.log.append(f"[成功] {result.message}")
            return result

        except ExportCancelled:
            result.status = STATUS_CANCELLED
            # 拼接阶段被中断时，目标位置可能已留下一个不完整的视频，这里一并清理
            if not output_pre_existed:
                try:
                    if os.path.isfile(out_path):
                        os.remove(out_path)
                        result.log.append(f"[清理] 已删除未完成的输出文件：{out_path}")
                except OSError as exc:
                    result.log.append(f"[警告] 未能删除未完成的输出文件：{exc}")
            result.message = "导出已取消"
            result.log.append("[取消] 导出被用户取消")
            return result

        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            result.log.append(f"已清理临时目录：{tmpdir}")

    except OutputExistsError as exc:
        result.message = str(exc)
        result.log.append(f"[错误] {exc}")
        return result
    except FileNotFoundError as exc:
        # 只有真的找不到 ffmpeg 才提示装 FFmpeg，避免掩盖其他"文件不存在"错误
        ffmpeg_tool = resolve_ffmpeg()
        if shutil.which(ffmpeg_tool) is None:
            result.message = (
                f"未找到 FFmpeg（{ffmpeg_tool}）。请安装 FFmpeg 并加入 PATH，"
                "或设置 FFMPEG_PATH 环境变量（详见 README）。"
            )
        else:
            result.message = f"导出失败：{exc}"
        result.log.append(f"[错误] {result.message}")
        return result
    except Exception as exc:  # 兜底：任何未预期异常都归为失败
        result.message = f"导出失败：{exc}"
        result.log.append(f"[错误] {result.message}")
        return result


# ---------------------------------------------------------------------------
# 整片直接拼接（不逐个探测源视频，一次 concat demuxer 流复制）
# ---------------------------------------------------------------------------


def export_concat_direct(
    file_paths: List[str],
    output_path: str,
    cancel_event: threading.Event,
    on_progress: ProgressCb,
    on_log: LogCb,
    *,
    overwrite: bool = False,
    temp_root: Optional[str] = None,
) -> ExportResult:
    """整片直接拼接：不逐个探测输入，只写一份 concat 清单并执行一次 ffmpeg。

    等价于命令行::

        ffmpeg -f concat -safe 0 -i list.txt -map 0:v:0 -map 0:a? -c copy out.mp4

    与 ``export_project`` 的区别：没有逐片段裁剪/重编码阶段，不调用 ffprobe
    探测输入视频，加入列表后即可立即拼接；仅以 ffmpeg 退出码与输出文件是否存在
    且非空判断成败。适合把大量已切好的同参数片段按文件名顺序原样拼起来。
    """
    result = ExportResult(output_path=output_path or None)
    result.log.append(
        "处理方式：整片直接拼接（concat demuxer + 流复制，不重新编码、不逐个探测源视频）"
    )
    result.log.append(f"输出文件：{output_path}")
    on_log("整片直接拼接：不逐个探测源视频，直接 concat + 流复制（不重新编码）")
    on_log(f"输出文件：{output_path}")

    if not file_paths:
        result.message = "列表为空，请先添加至少一个视频。"
        result.log.append(f"[错误] {result.message}")
        return result
    if not output_path:
        result.message = "请设置输出目录和输出文件名"
        result.log.append(f"[错误] {result.message}")
        return result

    out_dir = os.path.dirname(output_path) or "."
    if not os.path.isdir(out_dir):
        result.message = f"输出目录不存在：{out_dir}"
        result.log.append(f"[错误] {result.message}")
        return result
    if os.path.splitext(output_path)[1].lower() not in SUPPORTED_OUTPUT_EXTS:
        result.message = f"输出文件名缺少受支持的扩展名：{os.path.basename(output_path)}"
        result.log.append(f"[错误] {result.message}")
        return result
    if os.path.exists(output_path) and not overwrite:
        result.message = f"输出文件已存在：{output_path}"
        result.log.append(f"[错误] {result.message}")
        return result
    for path in file_paths:
        if not os.path.isfile(path):
            result.message = f"视频文件不存在：{path}"
            result.log.append(f"[错误] {result.message}")
            return result

    # 取消时只清理本次新建的半成品，绝不删用户原有文件
    output_pre_existed = os.path.exists(output_path)
    tmpdir = tempfile.mkdtemp(prefix="vidclip_", dir=temp_root)
    result.log.append(f"临时目录：{tmpdir}")
    try:
        try:
            list_path = os.path.join(tmpdir, "concat.txt")
            write_concat_list(file_paths, list_path)
            result.log.append(
                f"→ concat 清单：{list_path}（{len(file_paths)} 个视频，按列表顺序）"
            )
            cmd = build_concat_command(list_path, output_path)
            result.log.append(f"  命令：{display_command(cmd)}")
            on_log(f"concat 清单：{list_path}（{len(file_paths)} 个视频，按列表顺序）")
            on_log(f"命令：{display_command(cmd)}")

            code, cancelled = run_ffmpeg(
                cmd, 0, cancel_event, on_progress, on_log
            )
            if cancelled:
                raise ExportCancelled()
            if code != 0:
                result.message = (
                    f"拼接失败（ffmpeg 退出码 {code}）：各视频的编码/分辨率/音轨参数"
                    "不一致时流复制拼接会失败，请展开日志查看 ffmpeg 报错，"
                    "或改用「片段剪辑」的兼容模式重编码。"
                )
                result.log.append(f"[错误] {result.message}")
                return result
            if not (os.path.isfile(output_path) and os.path.getsize(output_path) > 0):
                result.message = "导出失败：输出文件不存在或为空"
                result.log.append(f"[错误] {result.message}")
                return result

            size_mb = os.path.getsize(output_path) / (1024 * 1024)
            result.status = STATUS_SUCCESS
            result.message = (
                f"导出成功：{output_path}（{len(file_paths)} 个视频直接拼接，"
                f"{size_mb:.1f} MB）"
            )
            result.log.append(f"[成功] {result.message}")
            on_log(result.message)
            return result

        except ExportCancelled:
            result.status = STATUS_CANCELLED
            if not output_pre_existed:
                try:
                    if os.path.isfile(output_path):
                        os.remove(output_path)
                        result.log.append(f"[清理] 已删除未完成的输出文件：{output_path}")
                except OSError as exc:
                    result.log.append(f"[警告] 未能删除未完成的输出文件：{exc}")
            result.message = "导出已取消"
            result.log.append("[取消] 导出被用户取消")
            return result

    except FileNotFoundError as exc:
        ffmpeg_tool = resolve_ffmpeg()
        if shutil.which(ffmpeg_tool) is None:
            result.message = (
                f"未找到 FFmpeg（{ffmpeg_tool}）。请安装 FFmpeg 并加入 PATH，"
                "或设置 FFMPEG_PATH 环境变量（详见 README）。"
            )
        else:
            result.message = f"导出失败：{exc}"
        result.log.append(f"[错误] {result.message}")
        return result
    except Exception as exc:  # 兜底：任何未预期异常都归为失败
        result.message = f"导出失败：{exc}"
        result.log.append(f"[错误] {result.message}")
        return result
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        result.log.append(f"已清理临时目录：{tmpdir}")
