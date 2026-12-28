# 压缩质量分析（Quality Analysis）接入方案

> 设计文档，**尚未实现**。撰写时未改动任何现有代码。
> 版本上下文：0.5.5　｜　撰写日期：2026-12-23
> 文档目的：把「画质评价」这件事的口径、边界和踩坑点一次写清，作为实现时的唯一依据，避免上下文丢失后重复讨论。

---

## 1. 目标与定位

在「压缩」页提供**可选的**「与原视频对比」功能：压缩完成后，一键给出这次压缩的**收益**（省了多少空间）和**画质变化**（相对原视频的感知指标、损失集中在哪些时间点），并明确标注本次测量所采用的**口径**。

设计原则（不可妥协）：

1. **可测量 ≠ 可比较**。不满足比较条件时不给分，或明确标注进入了另一种评价模式，绝不静默产出数字。
2. **口径必须和分数一起出现**。模型名、版本、抽样方式、缩放方向、两边规格，缺一不可。
3. **不给合格判定**。只提供判断依据（省了多少、指标变了多少、损失在哪），不输出「94 分所以合格」「画质优秀」这类结论，不硬编码分数等级。
4. **静默失败点必须在代码里锁死**，并配单元测试，不能依赖使用者填对参数。

---

## 2. 已验证的环境事实

以下均为本机实测（2026-12-23），实现时如换 FFmpeg 版本需重新确认。

| 项目 | 实测结果 |
| --- | --- |
| FFmpeg | `8.1.1-full_build-www.gyan.dev`（PATH 中的 `ffmpeg`） |
| 可用滤镜 | `libvmaf`、`ssim`、`psnr`、`xpsnr`、`ssim360`、`vmafmotion` |
| libvmaf 输入顺序 | `ffmpeg -h filter=libvmaf` 明确为 `#0 main`（失真）/ `#1 reference`（参考） |
| 内置模型 | `vmaf_v0.6.1`、`vmaf_v0.6.1neg`、`vmaf_4k_v0.6.1`、`vmaf_4k_v0.6.1neg`（全部可用） |
| `feature=` 支持 | `name=psnr`、`name=cambi` 可用；**`name=ssim`、`name=ms_ssim` 报 `Invalid argument`** |
| 位深 | `yuv420p10le` 可**直接**计算（实测 mean 93.05），无需先转 8-bit |
| 池化 | `pool=harmonic_mean` 可用；JSON 的 `pooled_metrics` 默认已含 `min`/`max`/`mean`/`harmonic_mean` |
| 配对机制 | 走 framesync，`eof_action=repeat`（默认）、`repeatlast=true`、`ts_sync_mode=default`（按时间戳取「不晚于主输入」的那一帧） |
| JSON 结构 | 顶层 `version` / `fps` / `frames` / `pooled_metrics` / `aggregate_metrics`；`frames[i]` 只有 `frameNum` + `metrics`，**没有 pts** |
| Windows 路径 | `log_path=E:/...` 失败；加单引号也失败；**只有 `E\\:/...`（冒号前双反斜杠）或相对路径可用** |

`version` 字段是 libvmaf 的哈希串（本机为 `151a9822`），不是语义化版本号，记录时原样保存。

---

## 3. 为什么口径必须锁死（实测数据）

### 3.1 1080p 样本（30fps，10 秒，300 帧；ref = x264 crf12，dist = x264 crf34）

| 测法 | 耗时 | VMAF 均值 | 备注 |
| --- | --- | --- | --- |
| 正确顺序 + 全量 | 12.4 s | 84.530 | 基准 |
| 顺序颠倒（参考放在第一个输入） | 12.3 s | 90.031 | **不报错，虚高 5.5 分** |
| 时间错位 0.5 秒 | 12.8 s | 23.622 | **不报错**，最低帧 9.19，仍跑满 300 帧 |
| `n_subsample=5` | 3.6 s | 84.524 | 快 3.4 倍，均值几乎不变 |
| `pool=harmonic_mean` | — | 84.458 | 对低分更敏感 |

### 3.2 360p 样本（30fps，5 秒，150 帧；ref = x264 crf12，dist = x264 crf30）

| 测法 | VMAF 均值 | 备注 |
| --- | --- | --- |
| 正确基准（`vmaf_v0.6.1` 全量） | 93.22 | 基准 |
| `n_subsample=5` | 93.20 | 与全量一致 |
| 模型 `vmaf_v0.6.1neg` | 91.17 | 跨模型不可比 |
| 模型 `vmaf_4k_v0.6.1` | 96.16 | 跨模型不可比 |
| 模型 `vmaf_4k_v0.6.1neg` | 94.55 | 跨模型不可比 |
| **`framestep=5` 预抽帧后送 VMAF** | **97.24** | **口径错误**：motion 特征失去相邻帧，分数虚高 4 分 |
| 错位 1 帧（元数据完全正常） | 37.09 | 帧率/时长/帧数/start_time 全部相同，流级预检查不出 |

### 3.3 缩放方向（320×180 失真 vs 640×360 参考）

| 方向 | VMAF 均值 | 语义 |
| --- | --- | --- |
| 失真上采样回参考分辨率 | 72.75 | 观众实际看到的损失（含降分辨率本身） |
| 参考下采样到失真分辨率 | 92.05 | 纯编码损失（排除分辨率差异） |

**同一对素材，两个方向差 19 分。方向必须写进报告，两种结果不可混排。**

### 3.4 其他关键实测

- **分辨率不一致**：直接报错 `Error reinitializing filters!`（退出码 -22），拿不到分数 —— 所以「统一尺度」不是可选项。
- **VFR 参考 vs CFR 失真**：`r_frame_rate=10/1` 而 `avg_frame_rate=375/37`；libvmaf 照样跑满 150 帧、退出码 0、mean 48.30、min 8.75 —— 静默错配。
- **局部复检**：用 `trim` 或 `-ss` 开窗口重算，与全量**逐帧完全一致**，仅窗口首帧偏差 1.99～2.32 分（缺前一帧 → motion 特征为 0）。窗口往前多取 1～2 帧、报告时丢弃首帧即可。
- **耗时量级**（360p / 150 帧）：`ssim` 0.08 s、`psnr` 0.08 s、`libvmaf` 0.73 s —— SSIM/PSNR 比 VMAF 快约 9 倍，抽样只对 VMAF 有意义。

---

## 4. 评价模式定义

| 模式 | 进入条件 | 行为 |
| --- | --- | --- |
| **严格模式** | 分辨率、帧率、帧数/时间轴一致；色彩格式与范围符合模型要求 | 直接配对计算。用于评价编码器、CRF、Preset 等参数造成的损失 |
| **缩放评价模式**（阶段 1） | 仅分辨率不同（降分辨率压缩） | 允许。两种方向固定命名为：**最终观看质量**（成片上采样回参考分辨率）与**同分辨率编码质量**（参考下采样到成片分辨率）。报告必须标注方向、`scale flags`、两边分辨率；结果不可与严格模式混用 |
| **不可比** | 帧率不同 / 帧数或时长不同 / 涉及 VFR / 剪辑拼接转场成片 / 色彩范围或矩阵不同 / HDR | **拒绝出分**，给出中文原因与建议 |

缩放评价模式两种方向的命名（评审确认）：

- **最终观看质量**：把成片上采样回参考分辨率后比较，回答「用户实际看到的损失」。
- **同分辨率编码质量**：把参考下采样到成片分辨率后比较，回答「同分辨率下编码本身损失多少」，与分辨率变化无关。

默认方向选「最终观看质量」的理由：用户降分辨率的目的就是省空间，想知道的是观看损失；「同分辨率编码质量」作为可选的纯编码损失分同时提供。**两个方向的分数不可互相比较，也不可与严格模式比较**（实测两方向差 19 分，见 3.3）。

---

## 5. 预检：三层验证

时长和帧数相同**不足以**证明对齐（见 3.2 错位 1 帧案例）。预检必须做三层：

### L1 流级（ffprobe）

```
ffprobe -v error -select_streams v:0 -count_frames \
  -show_entries stream=width,height,pix_fmt,color_range,color_space,color_transfer,color_primaries,avg_frame_rate,r_frame_rate,start_time,duration,nb_read_frames \
  -of json <file>
```

- VFR 判定：`avg_frame_rate` ≠ `r_frame_rate`。
- 帧率、分辨率、pix_fmt、色彩参数逐项比对。
- 音轨数与起始时间单独记录（不参与 VMAF，供成片核对）。

### L2 时间轴级（逐帧 pts）

```
ffprobe -v error -select_streams v:0 -show_entries frame=pts_time -of csv=p=0 <file>
```

比对两边：帧数、首末 pts、**相邻间隔是否恒定**。CFR↔VFR 转换造成的隐性错位在这一层暴露。

### L3 内容级（单帧探针 + 自比基线）

```
# 探针：两边取同样的帧序号
ffmpeg -i <dist> -i <ref> -lavfi \
  "[0:v]select='eq(n,10)+eq(n,75)+eq(n,140)'[a];[1:v]select='eq(n,10)+eq(n,75)+eq(n,140)'[b];[a][b]ssim=stats_file=probe.log" -f null -

# 基线：参考自身错位 1 帧（内容自适应，不硬编码阈值）
ffmpeg -i <ref> -i <ref> -lavfi \
  "[0:v]select='eq(n,10)+eq(n,75)+eq(n,140)'[a];[1:v]select='eq(n,11)+eq(n,76)+eq(n,141)'[b];[a][b]ssim=stats_file=baseline.log" -f null -
```

实测（360p 合成画面，n=10/75/140）：

| 场景 | SSIM |
| --- | --- |
| 正常对齐 | 0.982 / 0.981 / 0.985 |
| 错位 1 帧 | 0.917 / 0.916 / 0.917 |
| 参考自比错位 1 帧（基线） | 0.861 / 0.855 / 0.917 |

判定：探针明显高于基线 → 通过；接近基线 → 判错位，拒绝出分。

> ⚠️ 上述数值来自合成测试画面，真实素材运动更复杂，**阈值必须走自比基线，不要写死 0.95 之类的绝对值**。
> 长视频取帧成本高，实现时应先用 `-ss` 定位到目标时间点附近，再在窗口内取帧（注意此时 `select` 的 `n` 是窗口内序号）。

---

## 6. 测量流程

### 6.1 严格模式

```
ffmpeg -hide_banner -nostats -i <dist> -i <ref> \
  -lavfi "[0:v][1:v]libvmaf=log_fmt=json:log_path=vmaf.json:n_subsample=5:model=version=vmaf_v0.6.1:feature=name=psnr" \
  -f null -
```

- 一次运行同时得到 VMAF 与 PSNR（`feature=name=psnr` 会写入 `psnr_y`/`psnr_cb`/`psnr_cr`）。
- 不必设置 `pool`：JSON 的 `pooled_metrics` 已含 `min`/`max`/`mean`/`harmonic_mean`。
- SSIM 单独全量跑（成本极低）：

```
ffmpeg -hide_banner -nostats -i <dist> -i <ref> \
  -lavfi "[0:v][1:v]ssim=stats_file=ssim.log" -f null -
```

### 6.2 缩放评价模式（阶段 1，阶段 0 未实现，保留命令模板）

```
# 默认：最终观看质量 —— 成片上采样回参考分辨率
ffmpeg -hide_banner -nostats -i <dist> -i <ref> \
  -lavfi "[0:v]scale=<refW>:<refH>:flags=bicubic,format=<pix_fmt>[a];[a][1:v]libvmaf=log_fmt=json:log_path=vmaf.json:n_subsample=5" \
  -f null -

# 可选：同分辨率编码质量 —— 参考下采样到成片分辨率
ffmpeg -hide_banner -nostats -i <dist> -i <ref> \
  -lavfi "[1:v]scale=<distW>:<distH>:flags=bicubic,format=<pix_fmt>[b];[0:v][b]libvmaf=log_fmt=json:log_path=vmaf.json:n_subsample=5" \
  -f null -
```

- 评价用的 `scale flags` 固定为 `bicubic` 并记录，**与编码时的 `lanczos` 解耦**，避免把编码缩放算法和评价缩放算法混为一谈。
- 缩放后显式 `format` 统一 pix_fmt，禁止依赖隐式转换。

### 6.3 局部复检（异常检测）

```
ffmpeg -hide_banner -nostats -ss <t0> -i <dist> -ss <t0> -i <ref> \
  -lavfi "[0:v][1:v]libvmaf=log_fmt=json:log_path=recheck.json" -f null -
```

- 窗口向前多取 1～2 帧，报告时丢弃窗口首帧。
- 已验证与全量逐帧一致（除首帧）。

### 6.4 参数锁死清单

| 项 | 规定 | 理由 |
| --- | --- | --- |
| 输入顺序 | 固定「失真在前、参考在后」，不开放给用户 | 颠倒不报错，只虚高（3.1） |
| `log_path` | 用相对文件名 + QProcess 设置工作目录；必须用绝对路径时写 `E\\:/...` | Windows 路径冒号会破坏 filter 参数解析 |
| `n_subsample` | 默认 5；**禁止改用 `framestep` 预抽帧** | 预抽帧破坏 motion 特征（3.2） |
| 帧数不等 | 一律在预检拦下；或显式 `shortest=1` | 默认 `eof_action=repeat` 会静默重复参考末帧 |
| pix_fmt | 两侧显式统一，优先保留高位深 | 10-bit 可直算，转 8-bit 会引入额外量化损失 |
| 模型 | 显式传 `model=version=...`，并把模型名写进结果 | 跨模型分数不可比（3.2） |

---

## 7. 统计口径

- **VMAF**：全帧进滤镜、`n_subsample=5` 打分 → 分数与全量可比，耗时降到约 1/3.4。
- **SSIM / PSNR**：全量跑，不抽样（成本约为 VMAF 的 1/9）。SSIM 是无状态逐帧指标，抽帧不改变单帧值。
- **报告必须写明各自的帧数**（例：VMAF 30 帧 / SSIM 150 帧）。两者帧集合不同是可解释的；若要求严格同集合，唯一办法是 VMAF 全量。
- **平均 / 最低 / 调和均值**直接读 `pooled_metrics`；**5% 分位**需自己从 `frames` 排序计算。
- **时间点换算**：`frames[i]` 无 pts，用 `frameNum / fps`（`fps` 在 JSON 顶层）。
- 抽样是**按帧序号**的：30fps 下 `n_subsample=5` 约等于每 0.167 秒评价一次。均匀抽样可能漏掉短暂崩坏，靠分级检测兜底。

---

## 8. 分级检测

| 级别 | 触发 | 做法 |
| --- | --- | --- |
| 日常 | 默认 | `n_subsample=5` |
| 异常 | 某采样帧分数明显偏低 | 对该时间点前后窗口做全量复检（6.3） |
| 深度 | 用户主动要求 | 全片逐帧（`n_subsample=1`），并在界面上提示耗时 |

---

## 9. 结果数据结构（草案）

```python
@dataclass
class Spec:            # 单侧流规格
    width: int; height: int; pix_fmt: str
    color_range: str; color_space: str
    avg_frame_rate: str; r_frame_rate: str
    start_time: float; duration: float; nb_read_frames: int
    is_vfr: bool

@dataclass
class PrecheckResult:
    ok: bool
    mode: str                    # strict / scale / rejected
    reasons: list[str]           # 中文原因，直接可展示
    ref: Spec; dist: Spec
    probe_scores: list[float]; baseline_scores: list[float]
    scale_plan: dict | None      # direction / flags / target_w / target_h

@dataclass
class QualityResult:
    # 口径区（必须随分数展示）
    mode: str
    model: str                   # 例如 version=vmaf_v0.6.1
    libvmaf_version: str         # JSON 顶层 version
    ffmpeg_version: str
    n_subsample: int
    vmaf_frames: int; ssim_frames: int
    scale_plan: dict | None
    ref: Spec; dist: Spec
    # 指标区
    vmaf_mean / vmaf_min / vmaf_max / vmaf_harmonic / vmaf_p5: float
    psnr_y_mean: float
    ssim_all_mean: float
    # 帧级区
    frames: list[tuple[int, float]]     # (frameNum, vmaf)
    worst_frames: list[tuple[float, float]]   # (时间点秒, 分数)
    # 收益区
    in_size: int; out_size: int; saved_ratio: float
    in_bitrate: float; out_bitrate: float
    encode_params: dict          # family / codec / quality / preset 等
    # 复检区
    rechecks: list[dict]
```

---

## 10. 报告设计

分区呈现，**不输出任何合格/等级判定**：

1. **事实区**：原始大小、压缩后大小、节省比例、原始/输出码率、编码参数。
2. **口径区**：评价模式、模型名、libvmaf/ffmpeg 版本、抽样方式与帧数、缩放方向与 flags、两边规格。
3. **指标区**：VMAF 均值 / 调和均值 / P5 / 最低，SSIM 均值，PSNR 均值。
4. **帧级区**：画质曲线（横轴时间、纵轴 VMAF）、最差 N 帧的时间点。
5. **说明区**：一句话描述「本次测量评价的是什么、没评价什么」，例如「本次为缩放评价模式，已将成片上采样回 1920×1080 后比较，不可与严格模式结果直接对比」。

不可比时的界面表现：**不显示分数**，显示原因与建议（例如「帧率由 60fps 变为 30fps，涉及时间轴重映射，本次不给分；如需评价，请先将两边统一到同一帧率」）。

---

## 11. 代码落位与复用

按现有结构落位，不新建 `models/`、`UI/` 等顶层目录：

| 文件 | 职责 |
| --- | --- |
| `compressor/quality.py` | 预检三层、FFmpeg 调用、JSON/stats 解析、统计、模型与参数锁死、报告渲染 |
| `compressor/quality_result.py` | `VideoSpec` / `CheckItem` / `ProbeResult` / `PrecheckResult` / `VmafSummary` / `SsimSummary` / `WorstFrame` / `QualityResult` |
| `compressor/quality_worker.py` | 独立后台任务（QProcess 步骤队列，可启动/取消/重跑，失败不影响转码） |
| `compressor/quality_panel.py` | 报告 UI，由 `page.py` 挂「画质分析」面板 |
| `tests/test_quality.py` | 覆盖静默失败点（见第 13 节） |

可复用：

- `compressor/tools.py`：`FFMPEG` / `FFPROBE` 解析与可用性检查（新增：启动时检测 `libvmaf` 是否存在，缺失则功能置灰并说明）。
- `compressor/worker.py`：`TranscodeWorker`（QProcess + `-progress` 解析 + 收尾幂等），测量任务可直接复用。
- `compressor/media.py`：`MediaInfo` / `probe_media`。
- `compressor/queue.py`：`QueueItem` 已有 `input` / `output` / `in_size` / `out_size`，压缩收益几乎免费。
- `compressor/runlog.py`：关键事件落 `data/compressor_run.log`。

不改动：`builder.py`、`dialects.py`、`worker.py` 的编码路径。

---

## 12. 阶段划分

| 阶段 | 内容 | 验收标准 |
| --- | --- | --- |
| 0 | 预检三层 + 严格模式 VMAF（`n_subsample=5`）+ SSIM 全量 + 报告（指标区/口径区/收益区/最差帧时间点） | ① 错位 1 帧被 L3 拦下；② VFR 被 L1 拦下；③ 帧数不等被拦下；④ 报告含模型名与抽样说明；⑤ 顺序/路径有单测 |
| 1 | 缩放评价模式 + 分级检测 + 画质曲线 | ① 两个缩放方向都能出分且标注方向；② 局部复检与全量逐帧一致（首帧除外）；③ 曲线可定位最差片段 |
| 2 | 多方案对比（码率–VMAF 曲线）、VMAF 目标反推 CRF | ① 同一原片多方案结果可并排比较；② 反推使用代表性片段搜索，不做全片二分 |

**一期不做**：MS-SSIM（本机 libvmaf 不可用，`feature=name=ms_ssim` 报 `Invalid argument`）；HDR 评价（无内置模型）；剪辑/拼接链路的成片评价（需重建无损参考，成本高）。

---

## 13. 静默失败点清单与必测单测

| 失败点 | 表现 | 防护 |
| --- | --- | --- |
| 输入顺序颠倒 | 不报错，分数虚高 | 代码锁死顺序 + 单测 |
| `log_path` 用 Windows 绝对路径 | filter 解析失败 | 相对路径 + 工作目录；单测覆盖 |
| 分辨率不一致 | 报错退出（`-22`） | 捕获并转为「进入缩放模式」或「不可比」，不弹原始英文错误 |
| 帧率不同 / VFR | 静默错配 | L1 + L2 拦截 |
| 帧数不等 | `eof_action=repeat` 静默补帧 | 预检拦截或 `shortest=1` |
| `framestep` 预抽帧 | 分数虚高 | 禁止使用，单测断言命令里没有 `framestep` |
| 隐式 pix_fmt 转换 | 额外损失混入分数 | 两侧显式 `format` |
| 色彩范围/矩阵不同 | 分数被系统性低估 | L1 拦截 |
| `frames` 无 pts | 时间点算错 | 统一用 `frameNum / fps` |
| 换 FFmpeg 版本 | 分数可能变化 | 结果里记录 ffmpeg 与 libvmaf 版本 |

---

## 14. 待确认 / 未验证事项

1. **VMAF + SSIM 合并为一次运行**：已验证 `split` 结构可行（当时带 `framestep`），去掉 `framestep` 后的合并运行需在实现时再确认一次。
2. **HDR**：本机只有 SDR/4K 内置模型；`model=path=<外部模型文件>` 未验证。一期遇到 bt2020 / PQ / HLG 直接拒绝出分。
3. **模型自动选择规则**：是否按分辨率自动选 `vmaf_4k_v0.6.1`（4K 及以上）尚未定；当前建议先固定 `vmaf_v0.6.1` 并在报告里写明，暂不自动切换。
4. **L3 阈值敏感度**：数值来自合成测试画面，真实素材需用自比基线，禁止硬编码绝对阈值。
5. **长视频的 L2/L3 成本**：逐帧 pts 导出与取帧在长视频上开销待评估，需用 `-ss` 定位优化。
6. **剪辑/拼接链路的参考重建**：拼接成片与源文件不可直接比；如需支持，要先设计「按同样剪切点重建无损参考」的方案。
7. **libvmaf 版本记录方式**：`version` 字段是哈希串，展示时原样保留即可。

---

## 15. 评审补充确认（5 项，已合入）

1. **L3 定位为「风险探测」，不是绝对对齐证明**
   - L3 只能说明「没有发现错位迹象」，不能证明「严格对齐」。
   - 结论四态：`pass` / `suspect` / `inconclusive` / `failed`。
   - 只有 `pass` 允许出分；`suspect`（接近错位基线）、`inconclusive`（画面过于静态，无法验证）、`failed`（探针未取到有效分数）**一律拒绝出分**，不提供「强制通过」开关。
   - 静态画面属于「无法验证」，按拒绝处理；后续若要放行，需另设人工确认入口，并在报告里标注该结果未经自动对齐验证。

2. **缩放模式命名**：统一为「最终观看质量」（成片上采样）与「同分辨率编码质量」（参考下采样），见 4 与 6.2。

3. **最差帧聚合为时间区间（阶段 1）**
   - 阶段 0 只列分数最低的 5 个时间点。
   - 阶段 1 增加「低分区间」：把连续低分帧合并为 `[起, 止]` 区间，给出区间内最低分与均值，避免「5 个孤立帧」掩盖「连续两秒崩坏」。
   - 数据结构已预留 `QualityResult.low_intervals`（阶段 0 为空列表）。

4. **原始数据与汇总分离**
   - 逐帧数据只写 `workdir/vmaf.json` / `workdir/ssim.log`；`QualityResult` 只带汇总与两个路径字段。
   - 需要曲线或低分区间时用 `quality.load_vmaf_frames(path)` 按需读取；逐帧数组不进 UI、不进队列对象、不进信号负载。

5. **质量分析是独立任务**
   - `QualityWorker` 与 `TranscodeWorker` 完全独立：不复用其状态、不改 `worker.py`。
   - 压缩完成后可单独启动 / 取消 / 重新执行；失败只发 `failed`，不影响已完成的压缩任务与队列状态。
   - 宿主页只在 `shutdown()` / `stop_all()` 时取消它，并把 `is_busy()` 纳入分析状态，避免退出后残留后台进程。

---

## 16. 阶段 0 实施记录

### 16.1 文件修改计划（已执行）

| 文件 | 类型 | 变更 |
| --- | --- | --- |
| `compressor/quality_result.py` | 新增 | 数据结构 + `parse_rate` |
| `compressor/quality.py` | 新增 | 预检三层、命令构建（顺序/日志名锁死）、JSON 与 stats 解析、统计（P5 / 最差帧）、同步 `analyze()`、`render_report()` |
| `compressor/quality_worker.py` | 新增 | 独立 QProcess 步骤队列、进度、取消、幂等收尾、runlog |
| `compressor/quality_panel.py` | 新增 | 路径选择、开始 / 取消 / 重新执行、进度、状态、报告文本、`protected_widgets()` |
| `compressor/page.py` | 最小改动 | 导入面板；`__init__` 建属性；`_build_ui` 在状态盒后插入 `_build_quality_box()`；新增 `_sync_quality_paths()`；`_set_running` 的 `skip` 并入面板控件；`on_finished_ok`（单文件 / 批量）同步路径；`shutdown()` / `stop_all()` 取消分析；`is_busy()` 纳入分析状态 |
| `tests/test_quality.py` | 新增 | 42 条单测 / 集成测试 |
| `docs/quality-demo/*.png` | 新增 | 实机运行截图 |

未改动：`builder.py`、`worker.py`、`media.py`、`queue.py`、`config.py`，以及任何编码参数与压缩流程。

### 16.2 接口设计（实际签名）

```python
# compressor/quality.py
DEFAULT_MODEL = "version=vmaf_v0.6.1"
DEFAULT_N_SUBSAMPLE = 5
WORST_FRAME_COUNT = 5
PROBE_FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)
PROBE_MARGIN = 0.02      # 探针中位数 − 错位基线中位数 的最小可接受差
STATIC_LEVEL = 0.98      # 两者都 ≥ 该值 → 画面过于静态，无法验证对齐

build_probe_spec_command(path) -> list[str]
build_vmaf_command(dist, ref, log_name="vmaf.json", n_subsample=5,
                   model=DEFAULT_MODEL, with_progress=False) -> list[str]
build_ssim_command(dist, ref, log_name="ssim.log", with_progress=False)
build_probe_command(dist, ref, t, log_name)
build_baseline_command(ref, t, log_name)
probe_spec(path) -> (VideoSpec, list[float])
run_probe(dist, ref, spec, workdir) -> ProbeResult
judge_probe(times, probe_scores, baseline_scores) -> ProbeResult
evaluate_precheck(ref, dist, ref_pts, dist_pts,
                  probe=None, require_probe=True) -> PrecheckResult
parse_vmaf_json(path, model, n_subsample) -> (VmafSummary, frames)
parse_ssim_log(path) -> SsimSummary
parse_probe_score(path) -> float | None
load_vmaf_frames(path) -> list[(frameNum, vmaf)]
percentile(values, q) / pick_worst_frames(frames, fps, count)
fill_sizes(result, dist_path, ref_path) -> None
analyze(dist_path, ref_path, workdir, n_subsample=5,
        model=DEFAULT_MODEL, progress=None) -> QualityResult
render_report(result) -> str
escape_filter_path(path) -> str    # 仅在必须用绝对路径时使用

# compressor/quality_worker.py
class QualityWorker(QObject):
    stage = Signal(str); progress = Signal(dict)
    finished_ok = Signal(object); failed = Signal(str); cancelled = Signal()
    start(dist_path, ref_path, workdir, n_subsample=5, model=DEFAULT_MODEL)
    cancel(); is_running(); result()

# compressor/quality_panel.py
class QualityPanel(QGroupBox):
    protected_widgets() -> set
    set_paths(ref, dist)            # 用户手动改过的输入框不覆盖
    start_analysis(); cancel_analysis(); rerun()
    is_running(); shutdown()
```

### 16.3 单元测试方案（`tests/test_quality.py`，42 条）

| 类别 | 覆盖点 |
| --- | --- |
| 命令锁死 | 输入顺序固定「失真在前」；命令含 `n_subsample=5` 且**不含** `framestep`；`log_path` 为相对文件名；日志名含盘符 / 路径分隔符直接 `ValueError`；`escape_filter_path` 形态；探针两侧 `-ss` 相同；基线单输入 + `split/trim` |
| 解析与统计 | `parse_vmaf_json`（P5 用最近秩、调和均值、PSNR、libvmaf 版本、抽样帧数）、`parse_ssim_log`、`parse_probe_score`、空列表分位、最差帧时间点用**流帧率**而非 JSON 顶层 `fps` |
| L3 判定 | `pass` / `suspect` / `inconclusive`（静态）/ `failed` 四态 |
| 预检拒绝 | 分辨率、像素格式、帧率、VFR、帧数、时长、起始时间、色彩、HDR、pts 数量 / 对齐 / 等间隔、探针非 `pass`、默认必须探针 |
| 结果与报告 | `QualityResult` 不含逐帧字段（只有 `raw_*_path`）；被拒报告含「未给出画质分数」且不含「VMAF 平均」 |
| 端到端（需 ffmpeg + libvmaf） | 严格模式全流程（抽样帧数 = ⌈总帧数/5⌉、SSIM 全量帧数、原始文件落盘、收益区）；错位 1 帧被 L3 拦下；帧率变化被拦；帧数变化被拦；带空格与盘符的工作目录能正常写日志；手动颠倒输入顺序确实改变分数 |

运行结果：画质测试 `42 passed`；全量回归 `378 passed, 3 skipped`（3 条为既有 ffmpeg 相关跳过项）。

### 16.4 验收标准（阶段 0）

| # | 标准 | 结果 |
| --- | --- | --- |
| 1 | 错位 1 帧被拦下且不出分 | 通过（端到端测试 + 实机） |
| 2 | 帧率不一致、帧数不一致被拦下 | 通过 |
| 3 | 分辨率不一致不弹英文错误，转为「不可比」并说明原因 | 通过（实机截图） |
| 4 | VMAF 抽样 `n_subsample=5`、SSIM 全量，报告写明模型名 / 版本 / 抽样口径 | 通过 |
| 5 | 报告含平均、最低、调和均值、P5、最差帧时间点、压缩前后体积与收益 | 通过 |
| 6 | 输入顺序、日志路径有单测锁死 | 通过 |
| 7 | 质量分析可单独启动 / 取消 / 重新执行，失败不影响压缩任务 | 通过（实机四场景） |
| 8 | 逐帧数据不进 UI 与结果对象 | 通过 |
| 9 | 不改动编码参数与压缩流程，既有测试全绿 | 通过（378 passed） |

---

## 17. 已知限制（阶段 0）

1. **只支持严格模式**：分辨率不同直接拒绝出分，不做缩放评价（阶段 1）。
2. **像素格式不同直接拒绝**：不自动统一 pix_fmt，避免把转换损失混进分数。
3. **静态画面会被拒绝**：L3 无法验证对齐时按「不可确认即拒绝」处理，暂无人工作业放行开关。
4. **只支持 SDR**：HDR（bt2020 / PQ / HLG）直接拒绝；模型固定 `vmaf_v0.6.1`，不按分辨率自动切换 4K 模型。
5. **不做 MS-SSIM**（本机 libvmaf 不支持该 feature）、不做多方案对比、不画曲线、不做低分区间聚合。
6. **抽样可能漏掉极短的局部崩坏**：`n_subsample=5` 在 30fps 下约每 0.167 秒评一次；阶段 1 的分级检测 / 局部复检尚未接入。
7. **VMAF 与 SSIM 口径不同**：VMAF 抽样、SSIM 全量，报告已分别写明帧数，两者不是同一画面集合。
8. **时间点为近似值**：libvmaf JSON 的 `frames` 没有 pts，时间点按 `frameNum / 参考流帧率` 换算。
9. **剪辑 / 拼接成片不可比**：参考重建方案未做，此类成片需用原始素材分别评价。
10. **长视频成本未评估**：L2 逐帧 pts（`-count_packets`，不解码）与 5 个探针点在超长视频上的开销未实测。
11. **分析目录不自动清理**：每次分析新建 `data/quality/<时间戳>/`，长视频的 `vmaf.json` 可达数十 MB，需手动清理。
12. **离屏截图需显式字体目录**：演示脚本将 `QT_QPA_FONTDIR` 指向系统 Fonts 目录（如 `%WINDIR%\Fonts`），否则离屏渲染中文显示为方块（仅影响截图，不影响正常界面）。

> 第 6、10 条在批次 1 已处理（分级加密采样已接入、长视频成本已实测并改为窗口抽样），
> 详见第 18、19 节。

---

## 18. 批次 1：长视频窗口抽样模式（已实现）

### 18.1 为什么要做（实测成本）

用户真实素材：1440×1080 / 60fps / 7.27 小时（26167.424s），源 HEVC 11.26GB、
成片 AV1 10.84GB（仅节省 3.78% 空间）。

| 项目 | 实测 | 全片外推 |
| --- | --- | --- |
| VMAF（`n_subsample=5` + psnr），60s 窗口 = 3600 帧 | 40.83s | ≈297 分钟 |
| SSIM 全量，60s 窗口 | 5.57s | ≈40 分钟 |
| 合计 | — | **≈5.6 小时** |
| VMAF，10s 窗口 | 7.8s | — |
| 旧 L2 预检（整文件 `-count_packets`，不解码） | ≈4 分钟/文件 | 两侧合计 8–10 分钟，且要把 157 万时间戳导成 JSON 排序 |

结论：7 小时素材跑全片在桌面工具里不可接受，必须走窗口抽样；预检也必须降本。

### 18.2 关键纠正：区间 seek 造成的「测量假象」

**这一条必须记住，否则会得出完全错误的结论。**

`ffprobe -read_intervals "S%+D"` 的 seek 落在**更早的关键帧**，而且两侧落点**不同**
（同一 start：源从 start−0.6s 读起、成片从 start−4.5s 读起）。因此：

* 直接比较两侧读到的 pts → 得到「2s 窗口源 119 帧 / 成片 120 帧、成片把丢帧缺口补上了」
  的**错误结论**（此前据此判断「两侧帧数不同、严格模式拒绝是对的」）。
* 改为**读取带余量的区间后按绝对时间过滤再配对** → 两侧完全一致：
  干净窗口 3601/3601 配对、最大偏差 0.00ms；含缺口窗口 3600/3600 配对、缺口位置也一致。

**更正**：这对文件完全可比（时间戳逐帧一致，含同样的丢帧缺口），
此前「成片补帧」的判断是测量假象；拦住它们的只是过严的「等间隔」规则。

实现上把这条写进了 `parse_window_pts` 的 docstring：
**读取窗口 pts 必须带余量，并且必须按绝对时间过滤，禁止直接比较两次读取的原始序列。**

### 18.3 判据变更：「等间隔」→「逐帧配对」

| 层 | 阶段 0 | 批次 1 |
| --- | --- | --- |
| L1 | 分辨率 / 像素格式 / 帧率 / **帧数** / 时长 / 起始时间 / 色彩 | 去掉「帧数一致」——帧数交由 L2 依 pts 判定 |
| L2 | 「原始时间戳等间隔」硬判，VFR 一律拒绝 | `match_timestamps` **逐帧时间戳配对**；未配对上限 `max(2, 0.5%×帧数)`，超限才拒绝；丢帧缺口降级为备注（`gap_summary`） |

判据原则：**两侧都存在同样的缺口 → 可比**（录制素材常态）；
**一侧均匀、另一侧不均匀 → 拒绝**（会静默错配）。

### 18.4 抽样与窗口

`compressor/quality_sampling.py`（纯函数，不依赖 `quality.py`，避免循环导入）：

* 阈值：`LONG_DURATION_S=1200`（20 分钟）、`LONG_SIZE_BYTES=2GB`；
  `mode ∈ auto / sampled / full`。
* `plan_windows(duration, count=5, win_dur=60)`：按中心均分、避开首尾；
  片子不比窗口长多少时退化为「全片单窗口」（`MIN_WINDOW_DUR=5` 秒）。
* `refine_windows(...)`：**分级检测**——粗抽后均分低于中位数 3 分以上的窗口，
  前后各加密一个窗口（最多 `MAX_REFINE_WINDOWS=2` 个，只做一轮）。
* `estimate_seconds(...)`：按实测系数（VMAF 7.3e-9、SSIM 1.0e-9 秒/像素/帧）粗估。
* 持久化：`plan.json`（输入 path/size/mtime + n_subsample + model + 窗口列表）、
  `win_{i}.meta.json`（窗口结论）；`plan_matches(...)` 一致才允许续跑。

`compressor/quality.py`：

* `QualityPipeline`：步骤队列 + 动态追加（加密采样窗口在粗抽后追加），
  `quality_worker` 与同步 `analyze()` 共用同一套逻辑。
* 窗口命令：两侧 `-ss` 同一时间点 + `-t` 限时长；`framestep` 仍然禁用。
* `aggregate_windows(...)`：**现读各窗口原始 JSON 池化**；
  窗口内 `frameNum` 是**窗口局部序号**（10s 窗口为 0..600），
  绝对时间 = 窗口起点 + `frameNum / 参考流帧率`（libvmaf JSON 顶层 `fps` 是内部处理速率，
  实测 1304.35，**不可用于换算**）。
* 窗口级容错：单个窗口解析失败只标记该窗口 `rejected` 并继续，不拖垮整次分析；
  预检失败时把 L1 结论并回报告，保证「预检明细」完整。
* 续跑：计划一致且窗口结论存在时跳过该窗口（`sampling.resumed_windows`）。

### 18.5 预检降本

* 规格改用 `build_spec_command`（不 `count_packets`、不导 pts），长视频秒回。
* 时间轴核对只在窗口内做：`build_window_pts_command`（带 `PTS_MARGIN_BACK/FWD` 余量）
  + `parse_window_pts`（**按绝对时间过滤**）。全量模式保留 5×30s 核对窗口。
* 新增 `quick_spec()` / `plan_preview()`：开始前只读两个文件的容器头，
  给出「会走抽样还是全量、评多少秒、大概多久」，10GB 文件也能秒回。
  面板里的预估走**后台线程**（`QThreadPool` + `QRunnable`），
  只有「开始分析」需要立刻拿结论时才同步取一次——
  早期版本在界面线程里跑 ffprobe，会拖慢事件处理并改变信号时序
  （实测会让「命令预览」类测试偶发失败），因此改为异步。

### 18.6 文件改动（批次 1）

| 文件 | 改动 |
| --- | --- |
| `compressor/quality_sampling.py` | **新增**：阈值 / 窗口规划 / 分级加密 / 耗时估算 / 计划与窗口持久化 |
| `compressor/quality.py` | 整体重写为流水线：配对判据、窗口命令、绝对时间聚合、续跑、`plan_preview` |
| `compressor/quality_result.py` | `PrecheckResult` 增 `pairing` / `notes`；新增 `WindowResult`；`QualityResult` 增 `windows` / `sampling` / `warnings` |
| `compressor/quality_worker.py` | 改为驱动 `QualityPipeline`（步骤 `{"title","argv","progress","handler","expect_s"}`；`advance()` / `complete()` / `fail()`），进度叠加步骤内细分进度与剩余时间 |
| `compressor/quality_panel.py` | 模式（自动/抽样/全量）、窗口数与窗口时长、预计耗时、运行中剩余时间、全量二次确认、「重新执行」= 续跑（复用上次 workdir） |
| `tests/test_quality.py` | 语义变更用例更新 + 大量新增（见 18.7） |
| `docs/quality-plan.md` | 本节 |

未改动：编码参数、压缩流程、任何无关模块。

### 18.7 测试（`tests/test_quality.py`，67 条）

| 类别 | 覆盖点 |
| --- | --- |
| 配对与缺口 | `match_timestamps` 基本/多帧、`unmatched_limit`（`max(2, 0.5%)`）、`gap_summary` |
| 规划与估算 | `should_sample`（时长/体积/手动）、`plan_windows`（均匀分布、短片退化）、`refine_windows`（只在有低分窗口时加密）、`estimate_seconds` 线性、`fmt_duration` |
| 持久化 | 计划与窗口结论读写、`plan_matches`（参数不一致即不复用） |
| 窗口命令与解析 | 两侧 `-ss` 相同、`-t` 限时长、无 `framestep`；区间命令带余量；`parse_window_pts` **按绝对时间过滤** |
| 聚合 | 窗口局部 `frameNum` → 绝对时间换算 |
| 端到端 | 抽样模式两窗口、续跑复用已完成窗口 |
| 预估 | `plan_preview` 抽样 / 全量 / 文件不存在 |
| 任务与面板（离屏 Qt） | worker 抽样跑完并出结果、取消安全（不发 failed）、面板预估 + 开始 + 「重新执行」复用同一 workdir 且报告含「复用」 |

运行结果：画质测试 `67 passed`；全量回归见提交说明。

### 18.8 验收标准（批次 1）

| # | 标准 | 结果 |
| --- | --- | --- |
| 1 | 7 小时素材不再跑全片，改为窗口抽样 | 通过 |
| 2 | 预检不再整文件 `count_packets` | 通过（改为窗口内读取） |
| 3 | 两侧时间戳逐帧一致（含同样缺口）时放行 | 通过（配对判据 + 实测） |
| 4 | 一侧均匀、另一侧不均匀仍然拒绝 | 通过 |
| 5 | 无法可靠判断对齐时拒绝出分，不给「看似正常」的数字 | 保持（L3 静态画面仍拒绝） |
| 6 | 单个窗口失败不拖垮整次分析 | 通过 |
| 7 | 支持续跑（重新执行跳过已完成窗口） | 通过 |
| 8 | 开始前给出预计耗时，全量需二次确认 | 通过 |
| 9 | 原始逐帧数据不进 UI / 结果对象 | 通过 |
| 10 | 不改编码参数与压缩流程，既有测试全绿 | 见提交说明 |

---

## 19. 已知限制（批次 1 之后）

1. **只支持严格模式**：分辨率不同直接拒绝出分，缩放评价在批次 2。
2. **像素格式不同直接拒绝**：不自动统一 pix_fmt，避免把转换损失混进分数。
3. **静态画面会被拒绝**：L3 无法验证对齐时按「不可确认即拒绝」处理，暂无人工作业放行开关。
4. **只支持 SDR**：HDR（bt2020 / PQ / HLG）直接拒绝；模型固定 `vmaf_v0.6.1`，不按分辨率自动切 4K 模型。
5. **不做 MS-SSIM**（本机 libvmaf 该 feature 报 `Invalid argument`）、不做多方案对比、不画曲线。
6. **抽样可能漏掉极短的局部崩坏**：`n_subsample=5` 在 30fps 下约每 0.167 秒评一次；
   批次 1 的分级检测只在**窗口均分**明显偏低时加密前后窗口，
   窗口内部的短暂崩坏仍可能漏掉（低分区间聚合在批次 2）。
7. **窗口抽样不是全片结论**：报告已写明覆盖率与窗口明细，抽到的窗口不代表未抽到的片段。
8. **VMAF 与 SSIM 口径不同**：VMAF 抽样、SSIM 全量，报告分别写明帧数，不是同一画面集合。
9. **时间点为近似值**：libvmaf JSON 的 `frames` 没有 pts，按 `frameNum / 参考流帧率` 换算。
10. **剪辑 / 拼接成片不可比**：未做参考重建。
11. **分析目录不自动清理**：每次分析新建 `data/quality/<时间戳>/`（续跑复用同一目录），
    长视频的原始 JSON 可达数十 MB，需手动清理。
12. **耗时估算是线性外推**：按像素×帧数估算，未考虑片源复杂度与磁盘速度，仅用于「要不要跑全量」的判断。
13. **离屏截图需显式字体目录**：`QT_QPA_FONTDIR` 指向系统 Fonts 目录（如 `%WINDIR%\Fonts`，仅影响截图）。

---

## 20. 批次 2：缩放评价 + 自动分析 + 低分区间聚合（已实现）

### 20.1 缩放评价（两种方向，命名按评审建议）

| 模式 | 做什么 | 回答的问题 |
| --- | --- | --- |
| 严格模式 `strict` | 两侧分辨率必须一致 | 编码器 / CRF / Preset 造成的损失 |
| 最终观看质量 `final_view` | **成片上采样**到原始分辨率再评价 | 观众实际看到的画面有多好 |
| 同分辨率编码质量 `same_res` | **原始下采样**到成片分辨率再评价 | 只看编码损失，不含放大损失 |

实现要点：

* `plan_scale(compare, ref, dist)` 决定缩放哪一侧、缩到多大（`SCALE_FLAGS=bicubic`）；
  分辨率一致时返回 `None`，不插滤镜。
* `pair_graph(main, scale)` 拼滤镜图，**输入顺序锁死不变**（0=失真，1=参考），
  缩放只插在对应一侧前面；VMAF / SSIM / 窗口命令 / L3 探针全部走这一个函数。
* 预检：缩放评价允许分辨率不同，但**宽高比差异 > 1% 直接拒绝**
  （拉伸会引入与压缩无关的损失）；其余 L1 / L2 / L3 判据不变。
* 报告写明「缩放评价的分数不可与严格模式的结果直接比较」，结果里记 `compare` + `scaling`。
* 续跑计划把 `compare` / `scale` 一起存进 `plan.json`，模式变了就不复用旧窗口结论。

### 20.2 压缩完成后自动分析 + 报告落盘

* 面板新增「压缩完成后自动分析」勾选；压缩任务结束后由 `page.py` 调
  `panel.auto_analyze(ref, dist)` 启动一次**独立**分析任务
  （不改动压缩任务状态；已有分析在跑或文件不存在时直接跳过）。
  批量队列只在**整个队列完成后**对**最后完成的一项**自动分析，其余项手动选。
* 报告落盘：分析目录写 `report.txt`（人读）+ `report.json`（`result_to_dict`，只含汇总）；
  勾选「报告另存到成片旁边」时另写 `<成片名>.quality.txt`。
  面板正文末尾会列出实际写入的路径。

### 20.3 低分区间聚合

* `low_threshold(values)` = **本片中位数 − 3 分**（相对阈值；不同片源合理区间差别很大）。
  绝对偏低（< 80）只做标注，不参与区间划分。
* `aggregate_low_ranges(frames, threshold, gap_s=None)`：把连续低分帧合并成时间段；
  相邻低分帧间隔超过 `gap_s`（默认 2.5×相邻评分帧间隔的中位数）就断开。
* `aggregate_windows` 里按**窗口**分别聚合，**区间不跨窗口**（没被评价的时间不能算进同一段），
  统一用全片阈值；结果写进 `low_intervals` / `low_stats`。
* 报告新增「低分区间（损失集中的时间段）」：阈值、命中帧数/总帧数、区间列表
  （起止时间、帧数、最低、均值、是否绝对偏低），并注明时间是近似值。

### 20.4 文件改动（批次 2）

| 文件 | 改动 |
| --- | --- |
| `compressor/quality.py` | 缩放规划与滤镜图、预检 `compare`、低分区间聚合、`result_to_dict`、报告与预估扩展 |
| `compressor/quality_sampling.py` | `plan_matches` 增加 `compare` 校验 |
| `compressor/quality_result.py` | `QualityResult` 增 `compare` / `scaling` / `low_stats` |
| `compressor/quality_worker.py` | `start(..., compare=...)` |
| `compressor/quality_panel.py` | 评价模式下拉、自动分析勾选、报告另存勾选、`auto_analyze()`、报告落盘 |
| `compressor/page.py` | 压缩完成后触发自动分析（单任务 + 批量最后一项） |
| `tests/test_quality.py` | 新增缩放 / 低分区间 / 落盘 / 自动分析用例（共 80 条） |

### 20.5 验收标准（批次 2）

| # | 标准 | 结果 |
| --- | --- | --- |
| 1 | 分辨率不同时严格模式仍拒绝，缩放评价放行并写明方向与目标尺寸 | 通过 |
| 2 | 宽高比不一致在缩放评价下仍然拒绝 | 通过 |
| 3 | 缩放不改变输入顺序（失真在前） | 通过 |
| 4 | 缩放评价结果不可与严格模式混用（报告与结果都写明） | 通过 |
| 5 | 模式变化不复用旧窗口结论（续跑安全） | 通过 |
| 6 | 低分区间按连续帧合并、不跨窗口、阈值写进报告 | 通过 |
| 7 | 报告落盘（`report.txt` / `report.json` / 成片旁另存） | 通过 |
| 8 | 自动分析是独立任务：未勾选不启动、文件不存在跳过、已有任务在跑跳过 | 通过 |
| 9 | 全量模式仍需二次确认 | 通过 |
| 10 | 不改编码参数与压缩流程，既有测试全绿 | 见提交说明 |

### 20.6 已知限制（批次 2 之后）

1. **缩放评价只用 bicubic**，不提供 lanczos / 其它算法选择；缩放本身会引入损失，
   分数只能与同模式的其它结果比较。
2. **缩放评价不做色彩/像素格式统一**：pix_fmt 或色彩参数不同仍然拒绝。
3. **静态画面仍会被拒绝**（L3 无法验证对齐），暂无人工作业放行开关。
4. **只支持 SDR**，模型固定 `vmaf_v0.6.1`。
5. **低分区间阈值是相对值**：整片 uniformly 很差时不会报出「全片都差」，
   只能看绝对偏低标注（< 80）。
6. **区间边界偏粗**：抽样模式下相邻评分帧间隔较大，时间按帧序号换算。
7. **自动分析只覆盖单任务与批量最后一项**；批量逐项自动分析未做。
8. **不做 MS-SSIM、多方案对比、曲线**。
9. **分析目录不自动清理**；报告另存会覆盖同名的 `.quality.txt`（只覆盖本工具自己写的文件）。

---

## 21. 批次 3：帧率对齐评价（已实现）

### 21.1 要解决的问题

60fps 原片压成 30fps 时，严格模式在 L1 因「帧率一致」直接拒绝，
压缩完成后的自动分析拿不到任何报告。降帧率本身就是压缩处理的一部分，
不能因为帧率不一致就放弃评价——但也不能把它当成严格模式来比。

### 21.2 模式定义

新增**独立评价模式** `frame_match`「帧率对齐评价（参考抽帧到成片帧率）」，
不放宽严格模式：

| 情况 | 处理 |
| --- | --- |
| 原片帧率 > 成片帧率，且为整数倍（2% 容差） | 抽帧后比较 |
| 两侧帧率一致 | `needed=False`，不抽帧（等价于严格模式） |
| 非整数倍（60→24、30→24） | 拒绝：属于重采样，帧对应关系不确定 |
| 反向（成片帧率更高，插帧） | 拒绝：插帧无法还原原始画面 |
| 帧率读不到 | 拒绝 |
| 分辨率不同 | 拒绝：暂不支持与缩放评价组合 |

分数口径：**只反映编码损失，不含降帧率本身的损失**；报告与结果都写明
「不可与严格模式或缩放评价的结果直接比较」。

### 21.3 抽帧规则：按绝对时间锚定，不用帧序号

```
select='eq(mod(round((t+START)*REF_FPS),K),PHASE)'
```

* `t` 是 seek 之后的**相对**时间戳。实测 ffmpeg 输入 seek 会精确减去 `-ss`
  的值（`-ss 1.005` 后首帧绝对时间 1.016667，showinfo 相对 `pts_time=0.0116536`），
  所以加回 `START` 才是文件内绝对时间。
* 不用帧序号 `n`：窗口带 `-ss` 时 `n` 从窗口首帧重新计数，窗口相位可能与全片不同；
  源有丢帧缺口时帧序号也不对齐时间网格。
* 有抽帧时所有评分 / 探针命令都加 `-fps_mode passthrough`，
  防止输出端在抽帧后再次补帧或丢帧。
* **不写临时参考文件**：实测把 60fps 参考先写成 30fps mkv 再评分，
  VMAF 帧数与均值都会变（19 帧 / 75.0 对比图内方案的 18 帧 / 87.8），
  中间文件的时间戳取整会改变 framesync 配对；图内抽帧保留评分时真正使用的时间轴。

### 21.4 相位由逐帧时间戳配对确定

* 首个核对窗口先读成片**实际输出**时间戳（`framecrc` → stdout，解析 `#tb` 与每行第三个字段），
  再依次试相位 `0..k-1`；首个能逐帧配对的相位成为全局相位，后续窗口复用同一相位。
* 配对容差必须取**半个源帧间隔**：k=2 时错误相位正好整体偏移一个源帧间隔，
  若容差取半个成片帧间隔，错误相位会在边界上被放过。
* 任一核对窗口无法配对 → 拒绝出分（`code=decim_pair`），不猜相位。

### 21.5 时间戳配对不够：邻帧三方向比对（L3）

时间戳配对只能证明「抽帧后的参考帧落在成片时间网格上」，证明不了
「成片这一帧的内容就是那个时间点的参考帧」：把参考前一帧的内容重新打上
当前时间戳，时间戳照样对得上，但内容错位一个源帧。

所以帧率对齐评价的 L3 不用「参考自身错位基线」，改成三方向比对——
成片同一帧分别对参考的**同时间 / 前一源帧 / 后一源帧**：

| 成片 | 对齐方向 | 前一源帧 | 后一源帧 | 结论 |
| --- | --- | --- | --- | --- |
| 正常 `fps=30`（相位 0） | 0.967 | 0.935 | 0.939 | 通过 |
| 内容错位一个源帧（时间戳仍在网格上） | 0.942 | 0.926 | 0.966 | **拒绝** |

判据（`judge_probe_neighbors`）：

* 通过：median(对齐) − max(median(前), median(后)) ≥ `NEIGHBOR_MARGIN=0.005`，
  且 ≥ `NEIGHBOR_BEST_RATIO=60%` 的探针点「对齐方向最好」；
* 静态：三个方向都 ≥ `STATIC_LEVEL=0.98` → 无法验证，按拒绝处理；
* 其余 → 疑似错位一个源帧，拒绝出分（`code=probe`）。

邻帧探针命令（`build_neighbor_probe_command`）：

* 两侧都用**中点 seek**（目标帧时间 − 半个帧间隔）。直接 seek 到目标帧时间会因
  四舍五入把目标帧跳过（实测 `1.5167 > 91/60` 会落到下一帧）；
* 两侧各自 `setpts=PTS-STARTPTS`，强制 framesync 按帧序配对第一帧；
* 不加抽帧滤镜：要的就是参考的原始相邻源帧。

### 21.6 自动分析

* `panel.auto_analyze()` 在启动前只读两个文件的容器头，
  检测到「原片帧率是成片整数倍且更高」且当前是**严格模式**时，自动切到帧率对齐评价；
  用户已手动选了缩放评价等模式时不替他改。
* 手动点「开始分析」不切换：严格模式仍然照常拒绝出分。
* 预估标签会提示帧率情况（可改用帧率对齐评价 / 当前模式会拒绝出分）。

### 21.7 文件改动（批次 3）

| 文件 | 改动 |
| --- | --- |
| `compressor/quality.py` | `COMPARE_FRAME_MATCH`、`plan_frame_match`、`decimate_filter`、`build_frame_pts_command` / `parse_framecrc_pts`、`pair_decimated`、各命令的 `decim` 参数、预检帧率可对齐、流水线相位搜索与核对、邻帧三方向探针、报告口径 |
| `compressor/quality_result.py` | `QualityResult.fps_align`；`ProbeResult.neighbor_prev` / `neighbor_next` |
| `compressor/quality_panel.py` | 帧率提示文案、自动分析自动切换 |
| `tests/test_quality.py` | 新增 15 条（规划 / 滤镜 / 配对容差 / 邻帧判定 / 端到端 60→30、错位拒绝、严格仍拒绝、反向与非整数倍、面板自动切换），共 95 条 |

### 21.8 验收标准（批次 3）

| # | 标准 | 结果 |
| --- | --- | --- |
| 1 | 60→30 在帧率对齐评价下能出分，报告醒目标注口径 | 通过（VMAF 均值 87.82，18 个评分帧 / SSIM 90 帧） |
| 2 | 严格模式遇到 60→30 仍拒绝，并提示可改用帧率对齐评价 | 通过 |
| 3 | 非整数倍、反向插帧一律拒绝 | 通过 |
| 4 | 相位由逐帧时间戳配对确定，容差取半个源帧间隔 | 通过 |
| 5 | 内容错位一个源帧（时间戳对得上）被邻帧探针拦下并拒绝出分 | 通过 |
| 6 | 抽帧不改变输入顺序（失真在前），且只作用于参考分支 | 通过 |
| 7 | 不生成临时参考文件，不改编码参数与压缩流程 | 通过 |
| 8 | 自动分析自动切换；手动严格模式仍拒绝 | 通过 |
| 9 | 质量分析仍是独立任务，失败不影响已完成的压缩 | 通过（沿用批次 2 架构） |
| 10 | 既有测试全绿 | 通过（95 passed） |

### 21.9 已知限制（批次 3 之后）

1. **帧率对齐评价要求分辨率一致**，不支持「分辨率不同 + 帧率不同」的组合。
2. **只支持整数倍降帧率**：非整数倍与反向插帧一律拒绝，不做补帧 / 重采样对齐。
3. **分数不含降帧率本身的损失**，只能与同模式结果比较。
4. **VFR 仍按 L1 拒绝**：时间锚定抽帧虽能处理丢帧缺口，但没有放宽可变帧率判定。
5. **慢动作 / 近似静态画面可能被误拒**：邻帧差值小于 0.005 时按「无法确认」拒绝。
   （批次 6 起已改为候选集交集判定：分辨不出相邻源帧的探针点不算反对票，静态画面按时间网格同帧评分，不再拒绝。）
6. **相位只在核对窗口上验证**：未核对片段里若成片时间轴相位不同，不会被检出。
7. **未在真实长视频上实测帧率对齐**：现有真实素材两侧都是 60fps，不属于该场景；
   目前只有 3 秒合成素材的端到端验证。
8. **报告里有两条帧率对齐提示**（L1 备注 + 完成警告），内容相近但不重复。
9. 批次 1 / 2 的限制继续有效（只支持 SDR、固定模型、不做 MS-SSIM / 多方案对比 / 曲线、
   分析目录不自动清理等）。

## 22. 批次 4：真实 60→30 成片（MKV / mp4）修复

真实素材（`webcast_mate/2026-02-02-22-26-10_拼接.mp4`，1440x1080 60fps HEVC，695 帧，
视频流首帧 0.030s；及由它压出的 7 个成片）暴露并修复了以下问题：

### 22.1 根因

1. **MKV 时长读成 0**：Matroska 的视频流没有 `stream.duration`，旧规格命令又没请求
   `stream_tags.DURATION` / `format.duration` → `parse_probe_output` 得 0.000s → L1「时长一致」拒绝。
2. **L1 容差过紧**：
   * 严格模式帧率按 1e-6 绝对相等判，`695 帧 / 11.583s = 60.0017fps` 与 60fps 只差 0.003% 也被拒；
     60fps 成片尾部多 2 帧（时长差 33.7ms > 半个帧间隔 8.3ms）同样被拒。
   * 帧率对齐模式时长容差只有半个成片帧（16.7ms），而同一批帧在 mkv 里读出 11.633s、
     mp4 里 11.600s、原片 11.583s（容器时长口径不同），17ms 就被拒。
3. **成片内容相对时间网格偏移 1 个源帧**：ffmpeg `-vf fps=30` 在源首帧非 0（0.03s）时
   固定取网格**后一**源帧，成片第 j 帧内容 = 参考第 2j+1 帧。时间戳配对只能确定时间网格相位，
   评分时相位 0 的抽帧配到的全是错一帧的参考帧（实测 SSIM 0.889 / VMAF 68，
   按内容相位配对后 0.974 / 96）。
4. **评分/探针没有归一时间基**：抽帧后参考帧与成片网格差半个到一个源帧，且 mkv（1/1000）、
   mp4（1/15360）、原片（1/16000）时间基各不相同，framesync 会按时间戳错配/丢帧。
5. **邻帧探针两侧共用同一个 `t`**：ffmpeg CLI 读入文件时会减去 `format.start_time`，
   无音轨 mkv 与有音轨 mp4 的起始偏移不同，同一个 t 在两侧会落到错开一帧的位置
   （实测 mkv 上整体误判 +1）。
6. **压缩端 `-r 30`**：输出端 `-r` 按时间戳重采样，成片 350 帧且内容滞后约 2.3 个成片帧
   （约 2j−4.6），时间轴也对不上，不可能通过任何内容对齐检验。

### 22.2 改动

| 位置 | 改动 |
| --- | --- |
| `build_spec_command` / `build_probe_spec_command` | 增 `stream_tags=DURATION`、`format=start_time,duration` |
| `parse_probe_output` | 时长回退链 `stream.duration` → 流标签 DURATION（`HH:MM:SS.f`）→ `format.duration`；`start_time` 缺失回退 `format.start_time`；`VideoSpec.format_start_time` |
| `evaluate_precheck` | 严格模式：fps 相对容差 `FPS_SAME_TOLERANCE=5e-4`；duration 容差 = max(半帧, L2 允许未配对帧数 × 帧间隔)。帧率对齐：duration 容差 = max(半帧, 2 个成片帧)，start_time 容差 = max(两侧半帧) |
| `pair_graph` | 抽帧时两侧 `settb=AVTB,setpts=PTS-STARTPTS`，按帧序配对 |
| `build_probe_calib_command` + `calibration_frame` | 校准步：`-ss` 取成片落点帧（framecrc stdout、`-enc_time_base 1/1000000`、`-an`），j = round((seek + pts − first_offset) × dist.fps)，`first_offset = max(0, start_time − format_start_time)` |
| `build_neighbor_probe_command` / `neighbor_ref_seek` | 参考侧显式 seek：`start_time + (k×j+offset)/fps − 0.5/fps`，offset ∈ {−2,−1,0,+1,+2} |
| `judge_probe_neighbors` | 五方向比对（`NEIGHBOR_OFFSETS`）：最优 ∈ {−1,0,+1} 且比次优高 ≥ 0.005 且 ≥60% 探针点唯一最好 → pass 并记 `content_offset`；最优为 ±2 或方向摇摆 → suspect（「没有稳定的逐帧对应关系」）；缺分 → failed；静态 → inconclusive（**批次 6 起改为候选集交集判定并锚定时间相位，见 §24**） |
| `QualityPipeline._after_probes` → `_apply_content_phase` | pass 且 `content_offset≠0`：`phase = (ts_phase + offset) mod k`，写回计划与 runlog，后续评分/窗口续跑校验都用内容相位 |
| `ProbeResult` | 增 `neighbor_prev2` / `neighbor_next2` / `content_offset` |
| `compressor/builder.py` | `-r <fps>` → 与缩放滤镜合并为 `-vf …,fps=<fps>`：fps 滤镜按帧序取帧，成片 348 帧、相位恒定（+1） |
| `render_report` / warnings | 有 `content_offset≠0` 时注明「内容相位 偏移 +1 源帧」 |

### 22.3 验收（真实素材）

| 成片 | 模式 | 结果 |
| --- | --- | --- |
| `…_1440x1080_30fps_CRF38.mp4` | 帧率对齐（自动） | VMAF 95.97 / SSIM 0.9737（348 帧），探针 5/5 判 +1，相位 0→1 |
| `…_1440x1080_30fps_CRF42.mp4` | 帧率对齐 | VMAF 94.07 / SSIM 0.9687 |
| `…_1440x1080_30fps_CRF48.mp4` | 帧率对齐 | VMAF 90.16 / SSIM 0.9597 |
| `…_1440x1080_60fps_CRF38 / CRF42_D60 / CRF48.mp4` | 严格 | VMAF 94.32 / 92.94 / 90.01；SSIM 0.9782 / 0.9745 / 0.9670（697 帧） |
| 新 builder 压出的 mkv / mp4（libsvtav1 crf38 30fps acopy） | 帧率对齐（自动） | VMAF 95.97 / SSIM 0.9737（与 30fps CRF38 mp4 一致），GUI Worker 路径同样通过 |
| 旧 `-r 30` 压出的 mkv（350 帧、11.666s、起点 0） | 帧率对齐 | 仍在 L1 被拒（时长 83ms > 66.7ms、起点 30ms）：该文件本身时间轴/内容都错位，需用新命令重压 |

### 22.4 已知限制（批次 4 之后）

1. 内容偏移只接受 ±1 源帧；±2 及以上或各探针点方向不一致按「没有稳定的逐帧对应关系」拒绝。
2. 旧版压缩端（`-r`）产出的降帧率成片不会被放行，需用新版 `fps` 滤镜重压。
3. 批次 3 的限制 1~4、6、8、9 继续有效；限制 7 部分解除——已在真实 60→30 成片
   （11.6s 录屏拼接素材）上验证，长视频窗口抽样下尚未实测。

## 23. 批次 5：严格模式 MP4 → MKV 被「时长一致」误拒（容器时长口径）

真实素材：`webcast_mate/2026-02-02-22-26-10_拼接.mp4`（HEVC，1440x1080 60fps，
695 帧）与由它压出的 `…_libsvtav1_crf44_acopy.mkv`（AV1，同样 695 帧、同样
逐帧时间戳）。严格模式下 L1「时长一致」未通过：原始 11.583s vs 成片 11.650s
（差 67ms > 容差 50ms），不出分。

### 23.1 根因：容器时长字段不是同一把尺子

实测两侧逐帧 PTS 一一对应（695 对，MKV 按毫秒取整整体 +3~4ms），末帧前都有
同一处 0.05s 空档（拼接素材遗留，两侧一致）。差异只来自容器怎么记「时长」：

* **MP4** `stream.duration` = `stts` 样本时长求和 = 695 × 1/60 = 11.583s，
  **不含**合成时间（ctts）空档；
* **MKV** 流标签 `DURATION` = 末帧 PTS + 末帧时长 = 11.633 + 0.0167 = 11.650s，
  含空档，且 mk 时间基 1/1000 把 0.030 的起点取整成 0.033。

同一批帧，两个数一个偏低、一个偏高，直接相减必然误判。**帧时间轴跨度**
（首帧起点 → 末帧显示结束，由逐帧 pts 实测）两侧都是 **11.617s**。

### 23.2 改动

| 位置 | 改动 |
| --- | --- |
| `VideoSpec` | 增 `timeline_duration: float = 0.0`（帧时间轴跨度，0 = 未测，退回容器时长） |
| `build_tail_pts_command` | 末段 pts 读取：`-read_intervals "{duration-5}%"` 只给起点（读至文件尾）；**时长 ≤ 5s 直接全读**（起点为 0 的 `"0.000%"` 区间在起始时间非 0 的 MP4 上实测偶发返回空包列表，短片全读既便宜又稳定） |
| `parse_pts_json` / `timeline_duration_from_last_pts` | 解析末段 pts、跨度 = 末帧 pts + 一帧时长 − `start_time`（只取 `pts[-1]`，末段读取的 `pts[0]` 是文件中段关键帧） |
| `evaluate_precheck` | 两侧都有 `timeline_duration` 时「时长一致」改用帧时间轴跨度判定（详情同时列出容器报告值）；容器报告值差 > 容差时写备注说明口径；跨度为 0 时行为不变 |
| `QualityPipeline` | `_after_specs` 拆出 `_after_l1`；L1 只有 `duration` 一项未过且非帧率对齐评价时，先读末段 pts 复测（`_needs_tail_probe` / `_append_tail_probe` / `_on_tail`），复测仍不过才拒绝；成片/原始的尾帧缺失、多帧、起点异常照旧被拒（跨度判定含 `start_time` 与末帧 pts） |
| `tests/test_quality.py` | 新增 5 条（命令、解析/跨度、判定口径、末段复测条件、端到端 MP4→MKV 容器口径夹具），共 105 条 |

### 23.3 验收（真实素材）

`…_libsvtav1_crf44_acopy.mkv` vs `…_拼接.mp4`，严格模式：**出分** VMAF 平均 92.01 /
SSIM 0.9721（695 帧全量）；预检明细「时长一致：通过（原始 11.617s（容器报告 11.583s），
成片 11.617s（容器报告 11.650s）（帧时间轴跨度，容差 0.0500s）」；备注写明容器
时长口径不同、以帧时间轴为准。

### 23.4 已知限制（批次 5 之后）

1. 只有「仅 `duration` 一项失败」才触发末段复测：若同时还有帧率 / 起始时间等硬项
   失败，仍按原样立即拒绝。
2. 帧率对齐评价（`COMPARE_FRAME_MATCH`）不走末段复测，沿用原 2 个成片帧容差。
3. 帧时间轴跨度只在时长超出 L1 容差时才测（正常通过路径不增加任何进程开销）。
4. 容器报告时长的口径差异仅说明「为什么不能直接相减」：若成片实际多出 / 少掉
   末尾帧，跨度会如实反映并拒绝。

## 24. 批次 6：长视频 60→30 的 L3 内容探针误拒（鲁棒性）

真实素材：VRChat 录屏 `2025-12-23 17-54-43.mkv`（60fps，1273.5s，start_time 0.021）
与 `…_av1_nvenc_cq48_30fps_acopy.mkv`（AV1 nvenc cq48，start_time 0.033）。

时间基修复后（§24 前置：`build_frame_pts_command` 固定微秒时间基）L2 已稳定通过
（2 窗口共配对 300 帧、未配对 0、最大偏差 5ms），卡点转到 L3 五方向比对：
5 个探针点（127.37 / 382.07 / 636.77 / 891.47 / 1146.17s）里最好方向 +1
中位 0.974，只比 0 方向 0.973 高 **0.001**，低于旧阈值 0.005 → suspect 拒绝出分。

### 24.1 根因

1. **阈值把「分不出」当成「对不上」**：60fps VRChat 素材相邻源帧高度相似，
   部分探针点各方向 SSIM 只差 0.0001（甚至 0.000008），且 891s 处全方向 ≈0.99
   近乎静态。旧判定看整体中位数差 ≥ 0.005 且 ≥60% 探针点唯一最好，把静止点
   和几乎相同的点都算成「反对票」。
2. **探针「0 方向」的坐标没锚定到 L2 时间相位实际选中的帧**（更危险）：
   探针按 `k×j + offset` 取参考帧，但抽帧滤镜按**绝对时间**选帧。两侧首帧起点
   差半个源帧（0.021 vs 0.033）时，`k×j` 落到另一个相位 —— 这份素材里探针报的
   「+1」其实是时间相位 0 早就选对的帧（两窗口实测 VMAF：相位 0 为 88.26 / 87.84，
   相位 1 为 81.84 / 86.65，相位 0 明显更好）。若不修坐标就按 +1 换相位，
   `(ts_phase + offset) % k` 会把对的相位翻错。

### 24.2 改动

**A. 判定改为「候选集逐点交集」**（`judge_probe_neighbors`）

* 每点取与最好方向相差 ≤ `NEIGHBOR_TIE_EPS=0.005` 的方向作为该点候选（分辨不出
  的方向都算候选，不逼它对出唯一答案）；
* 各点候选集求交集：含 0 → pass、content_offset=0 按时间网格同帧评分；不含 0
  但唯一命中 {−1,+1} → pass 并记 `content_offset`；交集为空（各点矛盾）或只落在
  ±2 → suspect；全点都分不出方向（`blind_all`）→ pass 且按同帧评分；
* `ProbeResult.ambiguous`：有并列/静态点时置 True，pass 报告写入 warnings 备注；
* 旧常量 `NEIGHBOR_MARGIN` / `NEIGHBOR_BEST_RATIO` 移除（被 `NEIGHBOR_TIE_EPS` 取代）。

**C. 探针相位锚定**（`source_frame_phase` / `time_phase_frame_index` /
`neighbor_base_index`）

* `source_frame_phase(ref, idx, k)` 与 `decimate_filter` 用同一规则
  `round((first_frame_offset + idx/fps) × fps) mod k`；
* `neighbor_base_index(...)`：按两侧 `start_time` 把成片第 j 帧换到绝对时间，
  在参考里找离它最近、相位等于 `ts_phase` 的源帧，作为探针「0 方向」；
* `neighbor_ref_seek(ref, base_index, offset)` 改为相对锚定帧取 ±offset；
  流水线 `_on_probe_calib` 与独立函数 `run_probe_neighbors` 都改用锚定帧；
* `_apply_content_phase` 不变（坐标已锚定，0 = 该相位选中帧，±1 = 相邻源帧，
  `(ts_phase + off) % k` 即内容相位）。

### 24.3 测试与验证

* 新增/更新：`test_judge_probe_neighbors_verdicts`（静态改判 pass+ambiguous）、
  `test_judge_probe_neighbors_tolerates_uninformative_points`（仿真实分布：
  旧中位数差 0.00095 会拒、新交集 {0} 通过）、`test_neighbor_base_index_anchors_to_time_phase`
  （真实 start_time 0.021/0.033 口径：ts_phase 0 → 22923，ts_phase 1 → 22922）。
* `tests/test_quality.py` 111 passed（含 60→30 合成端到端：正常出分、内容 +1 换相位、
  ±2 拒绝）。

### 24.4 已知限制（A+C 之后）

1. 候选集交集判定要求**每个**探针点都能容忍同一个方向；若某一点画面特别有
   判别力且指向 +1、另一点指向 0，仍会拒绝（宁可拒绝不硬出分）。
2. 静默点靠 `NEIGHBOR_TIE_EPS=0.005` 判定，阈值是经验值；若压缩质量极低导致
   各方向 SSIM 都退化到差值 < 0.005，可能被整体判成 degenerate 而按同帧评分
   （仍受 L2 时间戳配对约束）。

## 25. 批次 6B：帧率对齐评价的探针点按画面活动度自适应选取

A+C 之后，固定 5 个百分比探针点仍可能整段撞上静态 / 慢画面（60fps 素材那里
相邻源帧几乎一模一样，五方向 SSIM 差 < 0.005）。B 用一次低成本预扫，把探针点
放到画面变化大的时刻。

### 25.1 预扫

* 命令（`build_activity_scan_command`）：`-skip_frame nokey` 只解关键帧 →
  `scale=320:180,format=gray,tblend=all_mode=difference,signalstats,
  metadata=print:key=lavfi.signalstats.YAVG` → `-f null -`，结果在 stderr。
* 实测真实素材（AV1 1080p60，1273.5s）：323 个关键帧采样点，耗时 **1.7s**。
  YAVG 分布 4~81（静态 4 分，运动 30~50，切镜 78~81），区分度足够。
* `parse_activity_output`：按 `pts_time` → `YAVG` 配对解析；`scan_activity`
  加上 `format_start_time` 偏移并裁剪到 `[0, duration]`。
* 预扫失败（ffmpeg 不支持 skip_frame / 超时 30s / 无样本）一律不抛异常，返回
  `([], {"reason": ...})`，退回等间距 `probe_times()`，不会拦住分析。

### 25.2 选点（`plan_probe_times`）

* 时间轴去掉首尾 `margin=min(10s, 5%)` 后等分 `len(PROBE_FRACTIONS)=5` 段；
* 每段取活动度最高的采样点（并列取最早）—— 既有全片覆盖，又尽量落在高变化时刻；
* 任一段没有采样 → 返回 []，退回等间距（不猜）；
* 只在**帧率对齐评价**启用（严格模式仍用 `probe_times`），流水线在 `_after_verify`
  调 `_activity_probe_times()`（`run_probe_neighbors()` 同步）；选中时刻照旧
  对齐到成片帧率网格再进校准步。
* 预扫结果写入 `self._data["probe_scan"]`（不用时也可查），通过时在 warnings 里
  记一条「内容探针：按画面活动度自适应选取 5 个高变化时刻…」。

### 25.3 测试

* 新增 `test_parse_activity_output_and_plan_probe_times`（解析 / 每段取最大 /
  并列取早 / 首尾余量 / 缺段退回）、`test_scan_activity_degrades_gracefully`
  （文件不存在不抛异常）、`test_activity_scan_finds_high_motion_moments`
  （静止段 vs 运动段活动度、5 点规划）；
* `fm_clips` 的 ref60 改为 `-g 6`（0.1s 关键帧），所有 60→30 端到端测试都会
  实际走自适应探针路径；`test_end_to_end_frame_match_60_to_30` 断言 warnings 含
  「按画面活动度自适应选取」；
* `tests/test_quality.py` 114 passed；全量 493 passed, 3 skipped。

### 25.4 已知限制（B 之后）

1. 预扫只解关键帧，活动度是「相邻关键帧的平均亮度差」，代表关键帧间隔内的
   总体变化（切镜会得高分）；它只用来选探针时刻，不参与评分或判定。
2. 长关键帧间隔的片源采样点少，某段没有采样时退回等间距（仍受 A+C 保护）。
3. 预算内无法验证全部片源：预扫超时 30s 即放弃。



