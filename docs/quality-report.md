# 离线画质报告 v2（`quality_report_cli`）

`compressor.quality_report_cli` 把已有 `win_N.json`、`win_N.meta.json`、
`win_N_ssim.log`、`plan.json` 与旧 `report.json/report.txt` 读成离线诊断报告：
解析/统计/事件/CSV/JSON 只用 Python 标准库；只有真正画图时才延迟导入
`matplotlib`（Agg 后端）。它**不执行 ffmpeg、不修改原始输入**，只生成可复制的
复核命令字符串。

## 安装与运行

核心路径只依赖标准库；生成 PNG 图表需要可选依赖：

```powershell
pip install -r requirements-quality.txt
```

> 注意：`python -m compressor.quality_report_cli` 启动时会先执行
> `compressor/__init__.py`，该包初始化当前仍导入本机 PySide6 相关模块；
> 因此即使核心统计只用标准库，CLI 运行环境仍需本机可导入 PySide6
> （本次不改包初始化）。图表依赖 `matplotlib` 仅在真正画图时延迟导入。

单批次（输出缺省 `<batch>\report_v2`）：

```powershell
python -m compressor.quality_report_cli `
  --batch "E:\path\to\batch" `
  --refine-indices "20,21" `
  --video-fps "60/1"
```

多 CQ（必须指定 `--output-dir`）：

```powershell
python -m compressor.quality_report_cli `
  --batch "CQ32=E:\batches\cq32" `
  --batch "E:\batches\cq38 空格" `
  --output-dir "E:\reports\multi" `
  --refine-indices "CQ32=20,21" `
  --event-sort qbve
```

`--batch` 可重复：`LABEL=PATH` 按**第一个 `=`** 分隔，不会按 Windows 盘符
冒号拆分；只给 `PATH` 时以目录名为 label。支持中文、空格和盘符路径，全程
`pathlib`。单批次可用 `--output-dir` 指定任意输出目录；多批次会在输出目录下
为每个 label 建子目录，并在根目录生成 `comparison.md`、`comparison.json` 与
`charts\` 对比图。

### 主要参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--batch LABEL=PATH` | 必填，可重复 | 批次输入目录 |
| `--output-dir DIR` | 单批次 `<batch>\report_v2`；多批次必填 | 输出根目录 |
| `--video-fps` | 旧 report / 60 | 有理数如 `60/1`；优先级最高 |
| `--subsample` | plan / 自动推断 | 抽样间隔 |
| `--refine-indices` | 空 | `20,21` 或 `LABEL=20,21`（多项用 `;`） |
| `--static-psnr` | `55` | `psnr_y >=` 视为静帧/黑帧 |
| `--normal-motion2` | `1.0` | 正常运动底线 |
| `--repeat-motion2` | `0.3` | 低运动重复帧门槛 |
| `--repeat-sad-near-zero` | `0.3` | 前向疑似重复帧 SAD 近零门槛 |
| `--repeat-sad-high` | `1.0` | 后向疑似重复帧 SAD 偏高门槛 |
| `--qbve-thresholds` | `93,85,72` | QBVE 阈值列表 |
| `--event-threshold` | `93` | 低分事件 VMAF 阈值（`VMAF <`） |
| `--event-sort` | `qbve` | `qbve|min|duration|time` |
| `--top-n` | `10` | 每个榜单 Top-N |
| `--recheck-count` | `3` | 复核命令最多段数（1–3） |
| `--recheck-pad-s` | `1.5` | 复核区间前后 pad，clamp 到片长 |

## 统计口径

- **窗口范围**：只有 `complete && !refine && !anomalous` 的窗口进入
  `global_uniform` 全局统计；`refine` 只出局部表/局部事件；`partial` 解析出的
  救援帧只进入局部输入诊断与告警，不进主排名；`invalid` 无有效帧。
- **事件**：同一窗口内 `VMAF < event_threshold` 的相邻采样点聚合，遇到非低分点
  或相邻间隔超过 `2.5 × 该窗正间隔中位数` 切断；不跨窗口、不混 refine/partial。
  `duration_s = span_s + subsample / video_fps`。`--event-sort qbve` 的排序键
  固定使用 `QBVE(93)` 降序（即使 `--qbve-thresholds` 不含 93，也会为事件补齐
  `QBVE(93)` 并按它排序），规则文本写明 `QBVE(93)`；其余排序规则固定记录在
  报告、`quality_metrics.json`、`low_events.csv` 和终端摘要中。
- **SAD spike**：同窗 SAD 样本取 nearest-rank `Q1/Q3`（`IQR = Q3 - Q1`），
  阈值 `T = max(spike_min_sad（默认 1.0）, Q3 + 3 * IQR)`；判定条件为
  `sad >= T` **且** `sad > Q3`。附加 `sad > Q3` 的原因是当 `IQR = 0`
  （分布完全平坦，例如全窗 SAD 相同且偏高）时，`Q3 + 3 * 0 = Q3 <= sad`
  会让阈值不高于全部样本、造成全员伪 spike；正常分散分布下
  `Q3 + 3 * IQR >= Q3`，该附加条件与 `sad >= max(1.0, Q3 + 3 * IQR)` 等价。
- **复核命令候选池**：使用完整事件集（全局 `global_events` 与各 refine/local
  窗口全部 `events`）按当前排序规则合并，再跳过 `boundary_only` /
  `static_only` 后取 `recheck_count` 段；不受 `--top-n` 榜单截断影响。
  部分窗口缺 SSIM 时在告警中列出覆盖窗口、匹配样本数与缺失窗口，SSIM 相关
  统计只按覆盖到的子集池化，不代表全部窗口。
- **四象限**：`all_all` / `all_normal_motion` / `valid_all` /
  `valid_normal_motion` 的 N、均值、min、P1/P5、调和均值及 QBVE。
- **运动分桶**：粗桶 `<1.0` / `>=1.0`；细桶 `[0,0.3)`、`[0.3,1.0)`、
  `[1.0,5.0)`、`[5.0,15.0)`、`>=15.0`（左闭右开，末桶含 15）。全局仅
  uniform complete，refine 分窗局部表另列。
- **归因**：`primary_label` + `secondary_flags` 按 `window_boundary` →
  `scene_change` → 低运动帧（`pure_motion_zero_penalty` / `double_overlay` /
  `low_motion_unresolved`）→ 正常运动低分（`true_compression_candidate` /
  `normal_motion_unresolved`）优先序。像素“明显下跌”使用同窗正常运动非静帧
  样本的 median / P5 / MAD 做可重现判断（阈值与规则写入报告配置段）。
- **邻帧对照**：低分点在同窗内找非边界、非静帧、`motion2 >= normal_motion2`
  的正常运动帧；默认半径前后 1.25 秒（按 `video_fps` 换算源帧）、最多 8 个；
  以 frame 距离为主，PSNR-Y 2.5 dB / ADM2 0.03 / VIF0 0.08 为建议起点，至少
  两项相近才算有效对照。`normal_motion_min`（正常运动对照底线）与
  `observed_min`（叠加后最低分）是两个独立字段。无有效对照标
  `insufficient_neighbor_evidence`，报告中写“无法仅凭目前日志区分”。
- **三重低谷群组**：同一 refine 窗口内相邻的低运动 `double_overlay` +
  `forward_repeat_suspect` 事件会另列“群组并集正常运动底线”；各事件自身的
  `normal_motion_min` 字段保持独立，不混为一个数。

## 单批次输出

输出只写入 `<batch>\report_v2` 或 `--output-dir` 内，同目录临时文件 +
`os.replace` 原子替换，不覆写旧 `report.*`：

| 文件 | 内容 |
| --- | --- |
| `quality_report.md` | 人读报告：按第 11.1 节顺序，定性句可回溯到 `win_N #frameNum metric=value` 或事件表 N/数值 |
| `quality_metrics.json` | `schema_version=2.0`：配置、窗口资格、全局/refine 四象限、分桶、诊断摘要、事件、告警、图表 manifest、复核命令 |
| `frame_diagnostics.csv` | 每个评分点的 `raw.<key>` / `canonical.<key>` 动态列、旗标、邻帧对照 JSON 与归因 |
| `low_events.csv` | 全部全局 + refine/local 事件（按当前排序记录 `current_sort_by/rule`） |
| `review_commands.txt` | A（subsample=1 VMAF）+ B（mpdecimate/showinfo）+ ffprobe 辅助命令 |
| `input_integrity.json` | 开始前/结束后原始输入的 size / mtime_ns / SHA-256 对比 |
| `charts\chart_manifest.json` | 每张图的 generated/skipped 状态、跳过原因与字体告警 |
| `charts\trend_overview.png` | 全片双层趋势（上层 VMAF + 1s 滑窗均值 + 93/85/72 参考线；下层 PSNR-Y、motion2、SAD；refine/静帧底色、前向/后向 marker、首尾边界独立符号、按窗口分段绘制且窗口之间不连线） |
| `charts\trend_win_XX.png` | Top 事件所在窗 + 指定回归窗 15/20/21 |
| `charts\ecdf.png` | 全局 ECDF：全量淡色参考 + 原始有效（剔静帧）+ 再剔低 motion2/边界（保留正常运动） |
| `charts\motion_buckets.png` | 全局运动分桶：N/占比、VMAF mean/P5、存在 PSNR-Y 时的 PSNR 子图 |
| `recheck\` | 独立复核输出空目录（仅创建，不执行命令） |

多批次每个 label 子目录包含同样的单批次输出，根目录另有：

- `comparison.md` / `comparison.json`：各批次独立 N/指标/事件/完整性表；
- `charts\ecdf_compare.png`：各 batch 同轴多线，label 与 N 写入图例，不混池；
- `charts\motion_buckets_compare.png`：可用时生成的多批次运动分桶均值对比；
- 各图 skipped 时在对应 manifest / comparison 中写原因。

缺失字段处理：缺 SSIM 不预留空白 SSIM 子图；缺 PSNR-Y 时运动分桶只画两面板
（不预留空白子图）；缺 motion2 时跳过运动分桶并记
`缺少 integer_motion2 字段...`；缺所有下层字段的趋势图仍出 VMAF 并在图内
注明字段缺失。中文字体依次尝试 `Microsoft YaHei`、`SimHei`、`Noto Sans CJK`，
`axes.unicode_minus=False`；均不可用时切英文图例并在 manifest/告警写原因。

## 完整性校验与退出码

开始前和结束后对原始 `win_*.json`、`win_*.meta.json`、`win_*_ssim.log`、
`plan.json`、旧 `report.*` 记录 size/mtime_ns/SHA-256 并对比；任一改变/新增/
删除都判失败并写入 `input_integrity.json`。退出码：

| 退出码 | 含义 | 落盘 |
| --- | --- | --- |
| `0` | 成功（partial/invalid/缺 SSIM 等仅作为告警继续） | 正常报告与输出 |
| `2` | CLI 参数/用法错误（如缺少必填参数、`--batch` 语法错误、多批次未给 `--output-dir`、`--refine-indices` 语法错误） | 终端 stderr |
| `3` | 完全无可用数据（`--batch` 目录不存在、无窗口日志，或没有任何含 vmaf 的有效评分点） | `quality_report_error.json`、简明 `quality_report.md`、`input_integrity.json` |
| `4` | 原始输入完整性核对失败 | 报告 + `input_integrity.json`（`ok=false`）及 changed/added/removed 明细 |
| `5` | 输出写入失败 | stderr + 尽力写入 `quality_report_error.json` |

## 复核命令

`review_commands.txt`、报告第 9 节与终端摘要来自 `quality_report.build_recheck_commands`，
只生成/校验字符串，不自动执行：

- A：`subsample=1` VMAF 复核，`dist`（成片）在前、`ref`（原片）在后，两侧同
  `-ss`/`-t`，保留 `model` 与 `feature=name=psnr`、`n_subsample=1`；禁用
  `framestep`；log 为独立相对文件名（`recheck_XX_<event>_subsample1.json`），
  绝不指向原 `win_N.json`；在建议 cwd（`recheck\` 独立目录）下执行。
- B：原片 `mpdecimate,showinfo` 相邻帧差筛查（stderr 重定向到新 log），只作
  筛查线索，不能当作精确复制证明。
- 辅助：`ffprobe` 读取区间 `pts_time` 到新 csv，用于核对时间网格。
- 报告第 9 节与 `review_commands.txt` 的小节标题显式标注 `refine/local` /
  `global/uniform` 范围；连接旧 `report.json`/`plan.json` 都找不到 dist/ref
  路径时仍会生成命令，但会在第 9 节、`review_commands.txt` 头部与每条命令旁
  及终端显式标注 `dist.mp4`/`ref.mp4` 为占位文件名，执行前必须替换为真实路径。
  `--qbve-thresholds` 未包含 93 时事件排序仍固定按 `QBVE(93)` 计算。
