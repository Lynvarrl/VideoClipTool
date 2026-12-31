# -*- coding: utf-8 -*-
"""画质分析的数据结构。

约定：这里只放**汇总**数据（均值、最低、P5、最差几帧等）。
逐帧原始数据一律留在 workdir 下的 `vmaf.json` / `ssim.log` 里，
需要画曲线或做低分区间聚合时，用 `quality.load_vmaf_frames()` 按需读取，
不要把长视频的逐帧数据塞进 UI 或队列对象。
"""

from __future__ import annotations

from dataclasses import dataclass, field


def parse_rate(text: str) -> float:
    """把 ffprobe 的 "30/1" 形式帧率转成 float；无法解析时返回 0。"""
    if not text:
        return 0.0
    num, _, den = str(text).partition("/")
    try:
        n = float(num)
        d = float(den) if den else 1.0
    except ValueError:
        return 0.0
    return n / d if d else 0.0


@dataclass
class VideoSpec:
    """一侧视频流的规格（预检与报告共用）。"""

    path: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    color_range: str = ""
    color_space: str = ""
    color_transfer: str = ""
    color_primaries: str = ""
    avg_frame_rate: str = ""
    r_frame_rate: str = ""
    start_time: float = 0.0
    duration: float = 0.0
    frame_count: int = 0          # nb_read_packets（不解码，代价低）
    is_vfr: bool = False
    is_hdr: bool = False
    # 容器级起始时间（ffprobe format.start_time）。ffmpeg 命令行读入文件时会整体
    # 减去它，所以「首帧在滤镜时间轴上的位置」= start_time − format_start_time。
    format_start_time: float = 0.0
    # 由逐帧 pts 实测的「帧时间轴跨度」（首帧起点 → 末帧显示结束）。0 表示未测，
    # 此时时长判定退回容器时长字段。容器时长口径因容器而异（MP4 的 stts 样本和
    # 不含合成时间空档，MKV 的 DURATION 计入末帧时长并按毫秒取整），同一批帧
    # 两边能差出好几帧；只有逐帧 pts 才是同一把尺子。
    timeline_duration: float = 0.0

    @property
    def fps(self) -> float:
        return parse_rate(self.avg_frame_rate) or parse_rate(self.r_frame_rate)

    def brief(self) -> str:
        return (f"{self.width}×{self.height}  {self.pix_fmt or '未知像素格式'}  "
                f"{self.avg_frame_rate or '未知帧率'} fps  "
                f"{self.frame_count} 帧  {self.duration:.3f}s")


@dataclass
class CheckItem:
    """预检中的一项结论（UI 可逐条展示）。"""

    layer: str            # L1 流级 / L2 时间轴 / L3 内容探针
    name: str             # 机器可读标识
    title: str            # 中文标题
    ok: bool
    detail: str = ""


@dataclass
class ProbeResult:
    """L3 内容探针结果。

    verdict 取值：
      pass         探针明显高于「错位一帧」基线，未发现错位风险
      suspect      探针接近错位基线，疑似时间轴错位
      inconclusive 画面过于静态，无法验证对齐
      failed       探针未取得有效分数

    帧率对齐评价（参考抽帧到成片帧率）不用「参考自身错位基线」，
    改用五方向比对：成片同一帧分别对参考的「同时间网格 / 前一 / 后一 /
    前二 / 后二源帧」，结果记在 ``probe_scores``（偏移 0）、
    ``neighbor_prev``（-1）/ ``neighbor_next``（+1）/ ``neighbor_prev2``（-2）/
    ``neighbor_next2``（+2）里；``content_offset`` 是判定通过时成片帧实际
    对应的源帧偏移（-1 / 0 / +1）。
    """

    times: list[float] = field(default_factory=list)
    probe_scores: list[float] = field(default_factory=list)
    baseline_scores: list[float] = field(default_factory=list)
    verdict: str = "failed"
    detail: str = ""
    # 帧率对齐评价专用：成片同一帧对参考相邻源帧的 SSIM
    neighbor_prev: list[float] = field(default_factory=list)
    neighbor_next: list[float] = field(default_factory=list)
    neighbor_prev2: list[float] = field(default_factory=list)
    neighbor_next2: list[float] = field(default_factory=list)
    content_offset: int | None = None
    # 帧率对齐评价：相邻源帧在各探针点分辨不出来（静态画面 / 几乎重复），
    # 判定按时间网格相位评分；不参与拒绝
    ambiguous: bool = False


@dataclass
class PrecheckResult:
    """可比性预检结论。阶段 0 只有 strict / rejected 两种模式。"""

    ok: bool = False
    mode: str = "rejected"          # strict / rejected
    code: str = ""                  # 首个失败项的机器可读标识
    reasons: list[str] = field(default_factory=list)
    checks: list[CheckItem] = field(default_factory=list)
    ref: VideoSpec | None = None
    dist: VideoSpec | None = None
    probe: ProbeResult | None = None
    # 时间轴配对结果：{"matched": n, "only_ref": n, "only_dist": n, "max_delta": s}
    pairing: dict = field(default_factory=dict)
    # 备注（不参与判定）：例如「两侧均有 3 处丢帧缺口，位置一致」
    notes: list[str] = field(default_factory=list)


@dataclass
class VmafSummary:
    """VMAF 汇总（逐帧数据在 raw_vmaf_path 指向的 JSON 里）。

    以下解析元数据都带默认值，兼容旧版窗口 meta.json（缺字段时按
    complete 的旧口径恢复）；这里不保存逐帧列表。
    """

    model: str = ""
    n_subsample: int = 1
    frames_scored: int = 0
    mean: float = 0.0
    minimum: float = 0.0
    maximum: float = 0.0
    harmonic_mean: float = 0.0
    p5: float = 0.0
    psnr_y_mean: float | None = None
    libvmaf_version: str = ""
    # 解析状态：complete / partial；partial 及异常窗口不进入全局统计
    partial: bool = False
    parse_status: str = "complete"
    # 实际解析到的 frameNum 范围（截断救援时可能只是已救援片段）
    frame_num_first: int | None = None
    frame_num_last: int | None = None
    rescued_frames: int = 0
    duplicate_frames: int = 0
    nonfinite_values: int = 0
    # libvmaf 顶层处理速率（吞吐 fps），不是片源帧率
    libvmaf_fps: float | None = None
    available_fields: list[str] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)


@dataclass
class SsimSummary:
    """SSIM 汇总（全量逐帧，原始数据在 raw_ssim_path 指向的日志里）。"""

    frames: int = 0
    mean_all: float = 0.0
    mean_y: float = 0.0
    minimum_all: float = 0.0


@dataclass
class WorstFrame:
    """最差帧：时间点由 frameNum / fps 换算（JSON 的 frames 没有 pts）。"""

    time_s: float = 0.0
    frame_num: int = 0
    score: float = 0.0


@dataclass
class WindowResult:
    """一个采样窗口（或全片）的测量结果。

    长视频抽样模式下，每个窗口独立预检与评分；窗口被拒绝时只记录原因，
    不参与汇总。原始逐帧数据在 raw_vmaf_path / raw_ssim_path 指向的文件里。
    """

    index: int = 0
    start_s: float = 0.0
    dur_s: float = 0.0
    refine: bool = False          # 分级检测追加的加密采样窗口
    verdict: str = "pending"      # ok / drops / rejected / pending
    note: str = ""
    ref_frames: int = 0
    dist_frames: int = 0
    pairing: dict = field(default_factory=dict)
    vmaf: VmafSummary | None = None
    ssim: SsimSummary | None = None
    worst_frames: list[WorstFrame] = field(default_factory=list)
    raw_vmaf_path: str = ""
    raw_ssim_path: str = ""
    elapsed_s: float = 0.0


@dataclass
class QualityResult:
    """一次画质分析的完整结果（只含汇总与口径，不含逐帧数据）。"""

    ok: bool = False
    precheck: PrecheckResult | None = None
    vmaf: VmafSummary | None = None
    ssim: SsimSummary | None = None
    worst_frames: list[WorstFrame] = field(default_factory=list)
    # 低分区间聚合：[{start_s, end_s, frames, min, mean, below_abs}]
    low_intervals: list[dict] = field(default_factory=list)
    low_stats: dict = field(default_factory=dict)

    # 长视频抽样：窗口明细与口径（逐帧数据仍在 raw_* 文件里）
    windows: list[WindowResult] = field(default_factory=list)
    sampling: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    # 评价模式：strict / final_view / same_res / frame_match；
    # scaling 记录实际缩放，fps_align 记录实际抽帧方案（相位等）
    compare: str = "strict"
    scaling: dict = field(default_factory=dict)
    fps_align: dict = field(default_factory=dict)

    # 收益区
    in_size: int = 0
    out_size: int = 0
    saved_ratio: float = 0.0
    in_bitrate: int = 0
    out_bitrate: int = 0

    # 口径区（必须与分数一起展示）
    ffmpeg_version: str = ""
    mode: str = "rejected"
    # 本次分析的输入对：创建流水线时固定，之后界面怎么变都不影响落盘/报告
    ref_path: str = ""
    dist_path: str = ""
    workdir: str = ""
    raw_vmaf_path: str = ""
    raw_ssim_path: str = ""

    elapsed_s: float = 0.0
    notes: list[str] = field(default_factory=list)
