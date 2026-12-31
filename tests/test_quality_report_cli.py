# -*- coding: utf-8 -*-
"""阶段 C：离线画质诊断报告 CLI / 图表 / 完整性 / 复核命令测试。

所有批量 fixture 均在 pytest tmp_path 内合成；真实批次只在 sample 存在时
只读调用 analyze_batch（不写任何文件）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from compressor import quality_report as qr
from compressor import quality_report_cli as cli


def _frame_tuple(n, vmaf, psnr=42.0, motion2=8.0, sad=2.0,
                 adm2=0.98, vif0=0.90):
    return {
        "frame_num": n, "vmaf": vmaf, "psnr_y": psnr,
        "motion2": motion2, "sad": sad, "adm2": adm2, "vif0": vif0,
    }


def _default_frames(vmaf_high=96.0):
    frames = []
    for n in (0, 5, 10, 15, 20, 25, 30, 35, 40):
        if n in (25, 30):
            frames.append(_frame_tuple(n, 70.0 if n == 25 else 75.0,
                                       psnr=30.0, motion2=0.1, sad=0.1,
                                       adm2=0.93, vif0=0.35))
        else:
            frames.append(_frame_tuple(n, vmaf_high))
    return frames


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def make_batch(root: Path, name: str, windows: list[dict], *,
               include_report: bool = True, include_plan: bool = True,
               include_ssim: bool = True, duration: float = 100.0,
               dist_path: str | None = None,
               ref_path: str | None = None) -> Path:
    batch = root / name
    batch.mkdir(parents=True, exist_ok=True)
    plan_windows = []
    report_windows = []
    for spec in windows:
        idx = int(spec["index"])
        start_s = float(spec.get("start_s", 10.0 + idx * 20.0))
        dur_s = float(spec.get("dur_s", 10.0))
        refine = bool(spec.get("refine", False))
        frames = spec["frames"]
        metrics_frames = []
        for fr in frames:
            metrics = {"vmaf": float(fr["vmaf"])}
            if fr.get("psnr_y") is not None:
                metrics["psnr_y"] = float(fr["psnr_y"])
            if fr.get("motion2") is not None:
                metrics["integer_motion2"] = float(fr["motion2"])
            if fr.get("sad") is not None:
                metrics["VMAF_integer_feature_motion_sad_score"] = float(fr["sad"])
            if fr.get("adm2") is not None:
                metrics["integer_adm2"] = float(fr["adm2"])
            if fr.get("vif0") is not None:
                metrics["integer_vif_scale0"] = float(fr["vif0"])
            metrics_frames.append({"frameNum": int(fr["frame_num"]),
                                   "metrics": metrics})
        vals = [float(fr["vmaf"]) for fr in frames]
        mean = sum(vals) / len(vals) if vals else 0.0
        vmaf_doc = {
            "version": "vtest",
            "fps": 100.0,
            "frames": metrics_frames,
            "pooled_metrics": {
                "vmaf": {
                    "min": min(vals) if vals else 0.0,
                    "max": max(vals) if vals else 0.0,
                    "mean": mean,
                    "harmonic_mean": mean,
                }
            },
        }
        _write_json(batch / f"win_{idx}.json", vmaf_doc)
        meta = {
            "index": idx, "start_s": start_s, "dur_s": dur_s,
            "refine": refine, "note": "加密采样" if refine else "",
            "verdict": "ok", "ref_frames": 1200, "dist_frames": 1200,
            "pairing": "frame_match",
            "raw_vmaf_path": f"win_{idx}.json",
            "raw_ssim_path": (f"win_{idx}_ssim.log" if include_ssim else None),
            "elapsed_s": 1.0,
        }
        _write_json(batch / f"win_{idx}.meta.json", meta)
        if include_ssim:
            lines = []
            for fr in frames:
                n = int(fr["frame_num"]) + 1
                lines.append(
                    f"n:{n} Y:0.9500 U:0.9510 V:0.9520 All:0.9500 (12.8)\n")
            (batch / f"win_{idx}_ssim.log").write_text(
                "".join(lines), encoding="utf-8")
        entry = {
            "index": idx, "start_s": start_s, "dur_s": dur_s,
            "refine": refine, "verdict": "ok",
            "ref_frames": 1200, "dist_frames": 1200,
            "pairing": "frame_match",
            "raw_vmaf_path": f"win_{idx}.json",
            "raw_ssim_path": (f"win_{idx}_ssim.log" if include_ssim else None),
            "elapsed_s": 1.0,
        }
        report_windows.append(entry)
        if not refine:
            plan_windows.append({
                "index": idx, "start_s": start_s, "dur_s": dur_s,
                "refine": False,
            })
    if include_plan:
        _write_json(batch / "plan.json", {
            "inputs": [
                {"path": ref_path or str(root / "原片 参考 ref.mkv")},
                {"path": dist_path or str(root / "成片 dist 输出.mkv")},
            ],
            "n_subsample": 5,
            "model": "version=vmaf_v0.6.1",
            "mode": "sampled",
            "compare": "strict",
            "scale": {},
            "frame_match": {},
            "windows": plan_windows,
        })
    if include_report:
        _write_json(batch / "report.json", {
            "precheck": {
                "ref": {
                    "path": ref_path or str(root / "原片 参考 ref.mkv"),
                    "avg_frame_rate": "60/1", "duration": duration,
                },
                "dist": {
                    "path": dist_path or str(root / "成片 dist 输出.mkv"),
                    "avg_frame_rate": "60/1", "duration": duration,
                },
            },
            "ref_path": ref_path or str(root / "原片 参考 ref.mkv"),
            "dist_path": dist_path or str(root / "成片 dist 输出.mkv"),
            "windows": report_windows,
            "warnings": [],
        })
        (batch / "report.txt").write_text(
            "旧版人读报告（不应被覆写）\n", encoding="utf-8")
    return batch


def _basic_windows():
    return [
        {"index": 0, "start_s": 10.0, "dur_s": 10.0, "refine": False,
         "frames": _default_frames()},
        {"index": 20, "start_s": 50.0, "dur_s": 10.0, "refine": True,
         "frames": _default_frames(vmaf_high=94.0)},
    ]


def _snapshot_bytes(batch: Path) -> dict[str, bytes]:
    data = {}
    for p in batch.iterdir():
        if p.is_file():
            data[p.name] = p.read_bytes()
    return data


# ---------------------------------------------------------------- 单批次
def test_single_batch_cli_outputs_and_integrity(tmp_path, capsys):
    batch = make_batch(tmp_path, "批次 单测", _basic_windows())
    before = _snapshot_bytes(batch)
    out_dir = tmp_path / "任意 输出目录"
    code = cli.main([
        "--batch", f"主 CQ={batch}",
        "--refine-indices", "20",
        "--video-fps", "60/1",
        "--output-dir", str(out_dir),
        "--recheck-pad-s", "1.5",
    ])
    captured = capsys.readouterr()
    assert code == 0
    for name in (
        "quality_report.md", "quality_metrics.json",
        "frame_diagnostics.csv", "low_events.csv",
        "review_commands.txt", "input_integrity.json",
        "charts/trend_overview.png", "charts/ecdf.png",
        "charts/motion_buckets.png", "charts/trend_win_20.png",
        "charts/chart_manifest.json",
    ):
        assert (out_dir / name).is_file(), name
    assert (out_dir / "recheck").is_dir()
    metrics = json.loads((out_dir / "quality_metrics.json").read_text(
        encoding="utf-8"))
    assert metrics["schema_version"] == cli.SCHEMA_VERSION
    assert metrics["batch"]["label"] == "主 CQ"
    assert metrics["config"]["event_sort"] == "qbve"
    assert metrics["config"]["event_sort_rule"]
    assert metrics["global"]["eligible_window_indices"] == [0]
    assert metrics["quadrants"] and "all_all" in metrics["quadrants"]
    assert metrics["motion_buckets"]["global"]["n_total"] > 0
    assert metrics["events"]["global_event_count"] >= 1
    assert metrics["events"]["refine_local"][0]["window_index"] == 20
    assert metrics["charts_manifest"]["entries"]
    integrity = json.loads((out_dir / "input_integrity.json").read_text(
        encoding="utf-8"))
    assert integrity["ok"] is True
    assert integrity["changed"] == [] and integrity["added"] == []
    assert integrity["before_count"] == integrity["after_count"]
    # 原始文件与新输出不互相污染
    assert _snapshot_bytes(batch) == before
    assert not (batch / "report_v2").exists()
    # 报告顺序与双排序/证据字段
    report = (out_dir / "quality_report.md").read_text(encoding="utf-8")
    section_titles = [
        "## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 6.",
        "## 7.", "## 8.", "## 9.", "## 10.",
    ]
    positions = [report.index(t) for t in section_titles]
    assert positions == sorted(positions)
    assert "当前事件排序规则：`qbve`" in report
    assert "QBVE(93)" in report
    assert "P1=" in report
    assert "harmonic_mean=" in report
    assert "harmonic_nonpositive=" in report
    assert "win_0 #25" in report or "win_0 #30" in report
    assert "无法仅凭目前日志区分" in report or "对照帧" in report
    for banned in ("合格", "不合格", "纯码率崩坏", "纯算法误伤", "纯重复帧误伤"):
        assert banned not in report
    # 事件 CSV 记录当前排序规则
    low_csv = (out_dir / "low_events.csv").read_text(encoding="utf-8")
    assert "current_sort_by" in low_csv and "qbve" in low_csv
    # 终端摘要含复核命令与退出码
    assert "复核命令" in captured.out
    assert "exit_code=0" in captured.out


def test_single_default_output_is_batch_report_v2_and_old_report_untouched(
        tmp_path):
    batch = make_batch(tmp_path, "default_out", _basic_windows())
    old_report = (batch / "report.json").read_bytes()
    old_txt = (batch / "report.txt").read_bytes()
    code = cli.main(["--batch", str(batch), "--refine-indices", "20",
                     "--video-fps", "60/1"])
    assert code == 0
    out = batch / "report_v2"
    assert (out / "quality_report.md").is_file()
    assert (batch / "report.json").read_bytes() == old_report
    assert (batch / "report.txt").read_bytes() == old_txt
    integrity = json.loads((out / "input_integrity.json").read_text(
        encoding="utf-8"))
    names = set(integrity["before"])
    assert "report.json" in names and "report.txt" in names
    assert "win_0.json" in names and "win_0.meta.json" in names
    assert any(n.endswith("_ssim.log") for n in names)
    assert "plan.json" in names
    assert integrity["ok"] is True


def test_refine_options_and_auto_label_split_equals(tmp_path):
    label, path = cli.parse_batch_spec("L=1=C:\\some dir\\批次")
    assert label == "L"
    assert str(path) == "1=C:\\some dir\\批次" or str(path).endswith("批次")
    label2, path2 = cli.parse_batch_spec("C:\\my dir\\batch x")
    assert label2 == "batch x" and path2.name == "batch x"
    assert cli.parse_refine_option("20,21", ["A"] ) == ([20, 21], {})
    g, by = cli.parse_refine_option("A=20,21", ["A", "B"])
    assert g == [] and by == {"A": [20, 21]}
    with pytest.raises(ValueError):
        cli.parse_refine_option("NOPE=1", ["A"])


def test_review_commands_dist_ref_order_subsample_and_no_overwrite(tmp_path,
                                                                   capsys):
    batch = make_batch(
        tmp_path, "复核 批次", _basic_windows(), duration=20.0,
        dist_path=str(tmp_path / "成片 输出 dist.mkv"),
        ref_path=str(tmp_path / "原片 参考 ref.mkv"))
    before = _snapshot_bytes(batch)
    out = tmp_path / "review 输出"
    code = cli.main(["--batch", f"CQ 32={batch}", "--refine-indices", "20",
                     "--video-fps", "60/1", "--output-dir", str(out),
                     "--recheck-count", "3"])
    assert code == 0
    captured = capsys.readouterr().out
    text = (out / "review_commands.txt").read_text(encoding="utf-8")
    md = (out / "quality_report.md").read_text(encoding="utf-8")
    assert "n_subsample=1" in text and "n_subsample=1" in md
    assert "framestep" not in text.lower()
    assert "recheck_01_" in text
    assert "win_0.json" not in text.replace("原始 win_N.json", "")
    # A 命令 dist 在前、ref 在后，且两侧同 -ss / 同 -t
    a_lines = [line for line in text.splitlines() if line.startswith("A: ")]
    assert a_lines
    cmd = a_lines[0][3:]
    assert cmd.index(str(tmp_path / "成片 输出 dist.mkv")) < \
        cmd.index(str(tmp_path / "原片 参考 ref.mkv"))
    assert cmd.count("-ss 10.000") == 2 or cmd.count("-ss ") >= 2
    assert " -t " in cmd
    # 独立 recheck cwd 且相对 log 名
    assert f"cwd: {out / 'recheck'}" in text
    assert "log_path=recheck_" in cmd
    assert "mpdecimate" in text and "showinfo" in text
    assert "ffprobe" in text
    # 终端与报告均接入命令
    assert "n_subsample=1" in captured
    assert "n_subsample=1" in md
    # 原档完全未变，也不存在新的 win_*.json 写进原批次
    assert _snapshot_bytes(batch) == before


def test_recheck_pad_clamp_to_duration(tmp_path):
    # 低分事件分别在 0.1s 与 1.9s 附近：start 被 clamp 到 0；末尾被 clamp 到片长
    frames = [
        _frame_tuple(0, 95.0), _frame_tuple(6, 90.0),
        _frame_tuple(12, 95.0), _frame_tuple(18, 96.0),
        _frame_tuple(108, 96.0), _frame_tuple(114, 90.0),
        _frame_tuple(120, 96.0),
    ]
    batch = make_batch(tmp_path, "pad_clamp", [
        {"index": 0, "start_s": 0.0, "dur_s": 2.0, "refine": False,
         "frames": frames},
    ], duration=2.0)
    out = tmp_path / "pad_out"
    code = cli.main(["--batch", str(batch), "--video-fps", "60/1",
                     "--output-dir", str(out), "--recheck-pad-s", "1.5",
                     "--recheck-count", "2"])
    assert code == 0
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    cmds = metrics["recheck_commands"]["commands"]
    assert len(cmds) == 2
    cmd = cmds[0]
    assert cmd["start_s"] == pytest.approx(0.0)
    assert cmd["end_s"] == pytest.approx(1.6)
    assert " -ss 0.000 " in cmd["vmaf_command"]
    assert " -t 1.600 " in cmd["vmaf_command"]
    cmd2 = cmds[1]
    assert cmd2["end_s"] == pytest.approx(2.0)
    assert " -ss 0.400 " in cmd2["vmaf_command"]
    assert " -t 1.600 " in cmd2["vmaf_command"]
    for c in cmds:
        assert c["start_s"] >= 0.0 and c["end_s"] <= 2.0


# ---------------------------------------------------------------- 多 CQ
def test_multi_batch_comparison_not_pooled(tmp_path, capsys):
    frames_a = [_frame_tuple(n, 96.0) for n in (0, 5, 10, 15, 20, 25, 30)]
    frames_b = [_frame_tuple(n, 90.0) for n in
                (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50)]
    # 两个 batch 各加一个低分点保证事件/复核链路
    frames_a[2] = _frame_tuple(10, 80.0, psnr=31.0, motion2=0.1, sad=0.1)
    frames_b[2] = _frame_tuple(10, 85.0, psnr=31.0, motion2=0.1, sad=0.1)
    b1 = make_batch(tmp_path, "cq32 中文", [
        {"index": 0, "start_s": 10.0, "dur_s": 10.0, "refine": False,
         "frames": frames_a}], duration=50.0)
    b2 = make_batch(tmp_path, "cq 38", [
        {"index": 0, "start_s": 20.0, "dur_s": 10.0, "refine": False,
         "frames": frames_b}], duration=50.0)
    missing_out = cli.main(["--batch", f"CQ32={b1}",
                            "--batch", f"CQ38={b2}"])
    assert missing_out == 2
    out = tmp_path / "multi 输出"
    code = cli.main([
        "--batch", f"CQ32={b1}",
        "--batch", f"CQ 38={b2}",  # label 含空格
        "--output-dir", str(out),
        "--video-fps", "60/1",
    ])
    assert code == 0
    assert (out / "comparison.md").is_file()
    assert (out / "comparison.json").is_file()
    assert (out / "charts/ecdf_compare.png").is_file()
    assert (out / "charts/motion_buckets_compare.png").is_file()
    assert (out / "CQ32/quality_report.md").is_file()
    assert (out / "CQ 38/quality_report.md").is_file()
    comp = json.loads((out / "comparison.json").read_text(encoding="utf-8"))
    by_label = {b["label"]: b for b in comp["batches"]}
    assert by_label["CQ32"]["global_frames"] == len(frames_a)
    assert by_label["CQ 38"]["global_frames"] == len(frames_b)
    assert by_label["CQ32"]["global_frames"] != by_label["CQ 38"]["global_frames"]
    m1 = json.loads((out / "CQ32/quality_metrics.json").read_text(
        encoding="utf-8"))
    m2 = json.loads((out / "CQ 38/quality_metrics.json").read_text(
        encoding="utf-8"))
    assert m1["global"]["quadrants"]["all_all"]["n_frames"] == len(frames_a)
    assert m2["global"]["quadrants"]["all_all"]["n_frames"] == len(frames_b)
    md = (out / "comparison.md").read_text(encoding="utf-8")
    assert "CQ32" in md and "CQ 38" in md
    assert "不把不同 batch 的样本混池" in md or "不混合样本池化" in md
    # 每批次完整性 ok
    for sub in ("CQ32", "CQ 38"):
        integ = json.loads((out / sub / "input_integrity.json").read_text(
            encoding="utf-8"))
        assert integ["ok"] is True


# ---------------------------------------------------------------- 错误/退出码
def test_no_usable_data_exit_3_and_error_files(tmp_path):
    batch = tmp_path / "empty 批次"
    batch.mkdir()
    _write_json(batch / "plan.json", {"windows": []})
    out = tmp_path / "empty_out"
    code = cli.main(["--batch", str(batch), "--output-dir", str(out)])
    assert code == cli.EXIT_NO_USABLE_DATA == 3
    err = json.loads((out / "quality_report_error.json").read_text(
        encoding="utf-8"))
    assert err["exit_code"] == 3
    assert "无可用数据" in err["error"] or "无 vmaf" in err["error"] or \
        "vmaf" in err["error"]
    assert (out / "quality_report.md").is_file()
    assert (out / "input_integrity.json").is_file()


def test_output_write_failure_exit_5_and_error_file(tmp_path, monkeypatch):
    batch = make_batch(tmp_path, "writefail", _basic_windows())
    out = tmp_path / "fail_out"
    orig_write_text = cli.atomic_write_text

    def fail_report(path, text):
        if Path(path).name == "quality_report.md":
            raise OSError("模拟磁盘写入失败")
        return orig_write_text(path, text)

    monkeypatch.setattr(cli, "atomic_write_text", fail_report)
    code = cli.main(["--batch", str(batch), "--output-dir", str(out),
                     "--refine-indices", "20", "--video-fps", "60/1"])
    assert code == cli.EXIT_OUTPUT_FAILURE == 5
    err = json.loads((out / "quality_report_error.json").read_text(
        encoding="utf-8"))
    assert err["exit_code"] == 5
    assert "写入" in err["error"]


def test_integrity_mismatch_exit_4(tmp_path, monkeypatch):
    batch = make_batch(tmp_path, "mutate", _basic_windows())
    out = tmp_path / "mutate_out"
    orig_render = cli.render_batch_charts

    def mutate_after_render(analysis, charts_dir, diag_cfg):
        res = orig_render(analysis, charts_dir, diag_cfg)
        raw = batch / "win_0.json"
        raw.write_text(raw.read_text(encoding="utf-8") + " ",
                       encoding="utf-8")
        return res

    monkeypatch.setattr(cli, "render_batch_charts", mutate_after_render)
    code = cli.main(["--batch", str(batch), "--output-dir", str(out),
                     "--refine-indices", "20", "--video-fps", "60/1"])
    assert code == cli.EXIT_INTEGRITY_MISMATCH == 4
    integ = json.loads((out / "input_integrity.json").read_text(
        encoding="utf-8"))
    assert integ["ok"] is False
    assert any(c["name"] == "win_0.json" for c in integ["changed"])
    report = (out / "quality_report.md").read_text(encoding="utf-8")
    assert "完整性核对失败" in report


# ---------------------------------------------------------------- 缺字段/图表
def test_missing_fields_and_ssim_skip_reason(tmp_path):
    frames = [_frame_tuple(n, 96.0, psnr=None, motion2=None, sad=None,
                           adm2=None, vif0=None)
              for n in (0, 5, 10, 15, 20, 25, 30)]
    frames[3] = _frame_tuple(15, 88.0, psnr=None, motion2=None, sad=None,
                             adm2=None, vif0=None)
    batch = make_batch(tmp_path, "missing_fields", [
        {"index": 0, "start_s": 10.0, "dur_s": 10.0, "refine": False,
         "frames": frames},
    ], include_ssim=False)
    out = tmp_path / "missing_out"
    code = cli.main(["--batch", str(batch), "--video-fps", "60/1",
                     "--output-dir", str(out)])
    assert code == 0
    manifest = json.loads((out / "charts/chart_manifest.json").read_text(
        encoding="utf-8"))
    entries = {e["name"]: e for e in manifest["entries"]}
    assert entries["motion_buckets"]["status"] == "skipped"
    assert "motion2" in entries["motion_buckets"]["reason"] or \
        "integer_motion2" in entries["motion_buckets"]["reason"]
    assert not (out / "charts/motion_buckets.png").exists()
    # 趋势图仍能以 VMAF 生成，并在 notes 说明下层字段缺失
    assert entries["trend_overview"]["status"] == "generated"
    assert (out / "charts/trend_overview.png").is_file()
    notes = " ".join(entries["trend_overview"].get("notes") or [])
    assert "PSNR-Y" in notes or "motion2" in notes
    # 缺 SSIM 不创建 SSIM 子图/面板名称
    assert not any("ssim" in name.lower() for name in entries)
    # 缺 SSIM 告警存在
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    assert any("SSIM" in w or "ssim" in w for w in metrics["warnings"])


def test_charts_agg_and_chinese_font_config():
    from compressor import quality_charts as qc
    plt, chinese_ok, warning = qc.configure_matplotlib()
    assert plt.get_backend().lower() == "agg" or "agg" in plt.get_backend().lower()
    assert plt.rcParams["axes.unicode_minus"] is False
    if not chinese_ok:
        assert warning
    assert qc.CHINESE_FONT_CANDIDATES[0] == "Microsoft YaHei"


def test_cli_import_is_lazy_for_matplotlib():
    import subprocess
    code = (
        "import sys; sys.path.insert(0, r'E:\\VCT\\VideoClipTool'); "
        "import compressor.quality_report_cli; "
        "print('matplotlib' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# ---------------------------------------------------------------- 返修回归
def _spaced_event_frames(static_count: int, normal_count: int,
                         static_vmaf: float = 60.0,
                         normal_vmaf: float = 70.0, step: int = 10):
    """生成单窗交替低分事件帧（事件间有高分帧隔开，非边界）。"""
    total = static_count + normal_count
    last_low = 10 + max(0, total - 1) * step
    frames_by_n = {n: _frame_tuple(n, 96.0)
                   for n in range(0, last_low + 2 * step + 5, 5)}
    n = 10
    for _ in range(static_count):
        frames_by_n[n] = _frame_tuple(
            n, static_vmaf, psnr=60.0, motion2=0.1, sad=0.1,
            adm2=0.99, vif0=0.80)
        n += step
    for _ in range(normal_count):
        frames_by_n[n] = _frame_tuple(
            n, normal_vmaf, psnr=30.0, motion2=8.0, sad=1.0,
            adm2=0.93, vif0=0.35)
        n += step
    return [frames_by_n[k] for k in sorted(frames_by_n)]


def test_recheck_pool_ignores_static_top_and_top_n_truncation(tmp_path):
    frames = _spaced_event_frames(12, 8)
    batch = make_batch(tmp_path, "static_top", [
        {"index": 0, "start_s": 0.0, "dur_s": 10.0, "refine": False,
         "frames": frames},
    ], duration=100.0)
    out = tmp_path / "static_top_out"
    code = cli.main([
        "--batch", str(batch), "--video-fps", "60/1",
        "--output-dir", str(out), "--top-n", "10",
        "--recheck-count", "3", "--event-threshold", "93",
    ])
    assert code == 0
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    events = metrics["events"]
    assert events["global_event_count"] == 20
    top = events["global_top_events"]
    assert len(top) == 10 and all(e["static_only"] for e in top)
    cmds = metrics["recheck_commands"]["commands"]
    assert len(cmds) == 3
    by_id = {e["event_id"]: e for e in events["global_events"]}
    for cmd in cmds:
        ev = by_id[cmd["event_id"]]
        assert ev["static_only"] is False
        assert ev["boundary_only"] is False
    skipped_reasons = [s["reason"]
                       for s in metrics["recheck_commands"]["skipped_events"]]
    assert skipped_reasons.count("static_only") >= 12
    assert metrics["recheck_commands"]["candidate_pool_size"] == 20
    report = (out / "quality_report.md").read_text(encoding="utf-8")
    assert "不受 `--top-n` 榜单截断限制" in report


def test_recheck_count_not_limited_by_top_n_when_all_events_qualified(tmp_path):
    # step=210(60fps 下 3.5s) 大于 2*pad(3s)，复核段互不重叠合并
    frames = _spaced_event_frames(0, 10, step=210)
    batch = make_batch(tmp_path, "topn1", [
        {"index": 0, "start_s": 0.0, "dur_s": 45.0, "refine": False,
         "frames": frames},
    ], duration=100.0)
    out = tmp_path / "topn1_out"
    code = cli.main([
        "--batch", str(batch), "--video-fps", "60/1",
        "--output-dir", str(out), "--top-n", "1",
        "--recheck-count", "3", "--event-threshold", "93",
    ])
    assert code == 0
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    assert len(metrics["events"]["global_top_events"]) == 1
    cmds = metrics["recheck_commands"]["commands"]
    assert len(cmds) == 3
    assert len({c["event_id"] for c in cmds}) == 3
    assert metrics["recheck_commands"]["candidate_pool_size"] == 10


def test_partial_ssim_warning_and_zero_event_csv_header(tmp_path):
    # 部分窗口缺 SSIM 告警
    batch = make_batch(tmp_path, "partial_ssim", [
        {"index": 0, "start_s": 10.0, "dur_s": 10.0, "refine": False,
         "frames": _default_frames()},
        {"index": 1, "start_s": 30.0, "dur_s": 10.0, "refine": False,
         "frames": _default_frames()},
    ])
    (batch / "win_1_ssim.log").unlink()
    out = tmp_path / "partial_ssim_out"
    code = cli.main(["--batch", str(batch), "--video-fps", "60/1",
                     "--output-dir", str(out)])
    assert code == 0
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    assert any("SSIM 仅覆盖部分窗口" in w for w in metrics["warnings"])
    report = (out / "quality_report.md").read_text(encoding="utf-8")
    assert "SSIM 仅覆盖部分窗口" in report

    # 0 事件且无 SSIM：low_events.csv 表头只含实际存在字段
    frames = [_frame_tuple(n, 96.0, psnr=42.0, motion2=None, sad=None,
                           adm2=None, vif0=None)
              for n in (0, 5, 10, 15, 20, 25, 30)]
    batch2 = make_batch(tmp_path, "zero_event_no_ssim", [
        {"index": 0, "start_s": 10.0, "dur_s": 10.0, "refine": False,
         "frames": frames},
    ], include_ssim=False)
    out2 = tmp_path / "zero_event_out"
    code2 = cli.main(["--batch", str(batch2), "--video-fps", "60/1",
                      "--output-dir", str(out2)])
    assert code2 == 0
    header = (out2 / "low_events.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "ssim_all_mean" not in header and "ssim_all_min" not in header
    assert "psnr_y_mean" in header and "psnr_y_min" in header
    assert "motion2_mean" not in header
    assert "motion_sad_mean" not in header


def test_placeholder_paths_are_marked_in_report_and_txt(tmp_path, capsys):
    batch = make_batch(tmp_path, "no_paths", _basic_windows(),
                       include_report=False, include_plan=False)
    out = tmp_path / "no_paths_out"
    code = cli.main(["--batch", str(batch), "--refine-indices", "20",
                     "--video-fps", "60/1", "--output-dir", str(out),
                     "--recheck-count", "1"])
    assert code == 0
    captured = capsys.readouterr().out
    text = (out / "review_commands.txt").read_text(encoding="utf-8")
    md = (out / "quality_report.md").read_text(encoding="utf-8")
    assert "占位" in text and "占位" in md and "占位" in captured
    assert "dist.mp4" in text and "ref.mp4" in text
    metrics = json.loads((out / "quality_metrics.json").read_text(
        encoding="utf-8"))
    recheck = metrics["recheck_commands"]
    assert recheck["placeholder_warning"]
    assert recheck["commands"]
    assert "dist.mp4" in recheck["commands"][0]["vmaf_command"]


def test_refine_local_scope_label_in_command_titles(tmp_path):
    batch = make_batch(tmp_path, "refine_title", _basic_windows())
    out = tmp_path / "refine_title_out"
    code = cli.main(["--batch", str(batch), "--refine-indices", "20",
                     "--video-fps", "60/1", "--output-dir", str(out)])
    assert code == 0
    md = (out / "quality_report.md").read_text(encoding="utf-8")
    text = (out / "review_commands.txt").read_text(encoding="utf-8")
    heading_lines = [line for line in md.splitlines()
                     if line.startswith("### 9.")]
    assert any("范围 refine/local" in line for line in heading_lines)
    txt_lines = [line for line in text.splitlines()
                 if line.startswith("## ") and "w20_" in line]
    assert txt_lines and all("[refine/local]" in line for line in txt_lines)


# ---------------------------------------------------------------- 真实样本只读回归
def test_sample_win20_triple_low_cli_group_readonly():
    sample = Path(r"E:\VCT\VideoClipTool\data\quality\20261230-033749")
    if not sample.is_dir():
        pytest.skip("sample batch not present")
    parser = cli.build_arg_parser()
    args = parser.parse_args([
        "--batch", str(sample), "--refine-indices", "20,21",
        "--video-fps", "60/1",
    ])
    diag_cfg = cli._prepare_diag_cfg(args)
    analysis = cli.analyze_batch(
        sample, label="20261230-033749", opts=args,
        refine_indices=[20, 21], diag_cfg=diag_cfg)
    assert analysis["usable"] is True
    win20 = next(b for b in analysis["refine_blocks"]
                 if b["window_index"] == 20)
    groups = win20["forward_double_groups"]
    assert groups
    group = groups[0]
    assert group["worst_frames"] == [835, 875, 890]
    assert group["union_normal_motion_min"] == pytest.approx(85.094450,
                                                              abs=1e-6)
    assert [p["local_normal_motion_min"] for p in group["points"]] == \
        pytest.approx([85.271654, 86.096193, 85.094450], abs=1e-6)
    assert [p["observed_min"] for p in group["points"]] == \
        pytest.approx([69.441119, 71.013267, 70.899383], abs=1e-6)
    for p in group["points"]:
        assert p["primary_label"] == "double_overlay"
        assert "forward_repeat_suspect" in p["secondary_flags"]
    # 正常运动对照点中的 840/870/880/905 均在并集对照集合中
    union = set(group["union_comparator_frames"])
    assert {840, 870, 880, 905}.issubset(union)
    # 全局口径仍为 20 窗 4820 点
    assert analysis["global"]["eligible_window_indices"] == list(range(20))
    assert analysis["global"]["quadrants"]["all_all"]["n_frames"] == 4820
