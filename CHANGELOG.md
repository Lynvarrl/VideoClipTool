# 更新日志（CHANGELOG）

本文件记录 VideoClipTool 的变更历史。格式参考 Keep a Changelog，版本暂按 `0.x` 递增。

## [0.2.0] - 2026-10-26

首次代码评审后的缺陷修复与健壮性改进。仓库同日起纳入 Git 版本管理。

### 修复（Fix）

- **片段「上移 / 下移」排序失效**（严重）
  - 现象：点击排序后界面毫无反应，但导出按新顺序输出，导致**输出顺序与列表显示不一致且不报错**。
  - 原因：`QTableWidget.insertRow(new_row)` 会在指定下标之前插入空行，使后续行下标整体后移，
    随后的 `takeItem(row)` 取到的是相邻行，最终表格回到原样。
  - 处理：新增 `_rebuild_table()`，排序/删除后按 `self._clips` 全量重绘表格，消除双份状态不同步。
- **兼容模式在奇数分辨率下必然导出失败**（严重）
  - 现象：源的最大宽或高为奇数（如 853x481）时，导出直接失败，日志只有一行 pad 报错。
  - 原因：`scale=W:H:force_original_aspect_ratio=decrease` 因 SAR 取整会输出 `W+1`/`H+1`，
    紧接着 `pad=W:H` 报 `Padded dimensions cannot be smaller than input dimensions`。
  - 处理：新增 `even_up()`，目标尺寸统一向上取偶数（已实测：无需 `force_divisible_by`，
    因此不引入 FFmpeg ≥ 5.1 的版本依赖）。
- **超过 24 小时的视频入点/出点回绕**
  - 原因：`QTime` 表示时刻而非时长，`addMSecs(25h)` 回读只剩 1 小时。
  - 处理：新增 `MAX_QTIME_MS` 上限，超长源的时间控件钳制在 24 小时内并在源信息区明确提示。
- **取消导出后目标位置残留半成品文件**
  - 处理：进入导出前记录输出文件是否已存在；取消时仅删除本次新建的未完成文件，
    绝不删除用户原有文件（覆盖导出的场景不做删除）。
- **`FileNotFoundError` 一律被误报成"未找到 FFmpeg"**
  - 处理：仅在 `shutil.which("ffmpeg")` 为空时才提示安装 FFmpeg，否则回显真实异常。
- **探测完成会冲掉已打好的入点/出点**
  - 处理：区分「切换源」（重置）与「探测完成」（保留）两种情形；用户手动打点后
    （点按钮 / 编辑时间控件 / 添加片段）不再被自动重置，只做源时长钳制。
- **`run_ffmpeg` 可能丢失尾部日志与进度**
  - 处理：进程退出后先 `join` 读取线程再排空队列，避免最后几行日志/进度丢失。

### 改进（Changed / Added）

- 启动时检测 `ffmpeg` / `ffprobe` 是否在 PATH 中，缺失即弹窗提示（不必等导出时才发现）。
- 快速模式兼容性校验新增两项：**像素宽高比（SAR）**、**编码档次（profile）** 不一致时给出提示
  （此前只比编码/分辨率/像素格式/音轨参数，SAR 不同会导致拼接后画面比例异常）。
- 探测时估算**关键帧间隔**（只读前 60 秒关键帧，代价极小）；间隔 ≥ 2s 时在源信息区提示
  "快速模式入点会吸附到关键帧，可能有偏差，需要精确请用兼容模式"。
- 导出后复测跳过关键帧间隔探测（`probe_media(..., with_keyframe_interval=False)`），省一次 ffprobe。
- `app.setOrganizationName` 由 `Doubao` 改为 `VideoClipTool`。
- 新增 `.gitignore`（忽略 `__pycache__` / `.pytest_cache` / 导出视频 / `vidclip_*` 临时目录）
  与 `.gitattributes`（统一 LF，避免 Windows CRLF 造成整文件 diff）。

### 测试

- 新增回归测试 12 项（107 → 119）：
  - 排序/删除后表格与 `_clips` 一致性（`test_move_keeps_table_in_sync_with_clips`）
  - `even_up` 取偶、奇数目标的 `compute_compat_target` / `build_cut_command`
  - 奇数目标下用真实 FFmpeg 跑一遍裁剪命令，确认不再失败
  - SAR 不一致 / profile 不一致触发快速模式告警；字段缺失时仍放行
  - 关键帧间隔探测（src_a 约 1s）
- 修正测试盲区：原 `test_move_and_delete` 只断言了 `_clips`，未校验表格，因此未能发现上述排序缺陷。

## [0.1.0] - 2026-10-26

- 代码评审前的基线版本（Git 初始提交 `3b2bd51`），可作为回滚点。
- 功能：多源导入与拖拽、内嵌预览打点、毫秒级入点/出点、片段增删排序、
  快速模式（流复制，保留全部音轨）与兼容模式（统一重编码、静音补轨）、
  导出进度/日志/取消、成功/失败/取消三态。
