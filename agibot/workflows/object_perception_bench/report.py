"""报告：IoU 命中曲线 + 作答质量，**口径段比数字重要**。

读的人要先看清三件事，否则会把结论读反：

1. **没答与答错分开**：`status != measured`（没调工具 / cue 之后没回报 / 回报不合规）不是 IoU=0，
   单列「回报率」「合规率」。命中率给两个分母——**全部 case**（没答 = 没找到）与**已作答**
   （只看定位本身），两个都给，不替读的人选。
2. **阈值曲线而不是一个正确率**：数据集 README 明说「未增加模型评分阈值」，所以 0.3 / 0.5 / 0.75
   三档只是让人看到曲线形状，没有哪一档是「及格线」。
3. **按目标大小分层**：框的面积中位只占画面 4%，10 条小于 1%。整体平移 8 px，大目标 IoU 几乎不变，
   小目标会被「差一点」直接判死——不分层看，小目标的定位偏差会被大目标稀释掉。

**坐标契约是 0～1000 归一化**（2026-11-27 起）：判据先换算成像素再算 IoU。归一化丢掉了像素
约定自带的越界检测器（见判据能力 `object_box_eval` 的模块头），所以每条 measured 都多记一份 `iou_if_pixels`
——把模型原始数值**当像素读**会得多少 IoU。**它明显高于 `iou` 就说明这家在按像素作答**，
不是定位差。`summarize` 把它折成 `pixel_contract_suspect`，报告里直接告警。

**不跨 SUT 求总分**：每家一张表，家与家之间并排但不平均（与另三条线同一条约定）。
"""

import json
import statistics
from pathlib import Path

from agibot.core.io_utils import write_json_output
from agibot.capabilities.evaluation.object_box_eval import IOU_THRESHOLDS
from agibot.workflows._shared import batch_report, paper_headline

#: run 级 `report.json` 格式版本。字段增删要升它。
REPORT_VERSION = "object-report-2"

#: 目标大小分层（框面积占画面比例）。三档的分界取数据集实测分布的自然断点：
#: <1%（10 条）/ 1–10%（64 条）/ ≥10%（26 条）。
#: 目标大小分层（框面积占画面比例）。三档的分界取数据集实测分布的自然断点：
#: <1%（10 条）/ 1–10%（64 条）/ ≥10%（26 条）。
#: **上界写成 1.01 而不是 1.0**：满幅框的面积比正好是 1.0，用 1.0 作开区间上界它会掉出所有档。
SIZE_BANDS = (("small", "小（<1%画面）", 0.0, 0.01),
              ("medium", "中（1–10%）", 0.01, 0.10),
              ("large", "大（≥10%）", 0.10, 1.01))

#: 「按像素读更好」的判定：`iou_if_pixels - iou` 超过这个差值才算「更像像素」。
#: 0.2 是保守值——归一化与像素两把尺在多数 case 上给出的 IoU 都在 0 附近，差不到 0.2 的
#: 抖动没有说服力；真按像素作答的家（豆包实测）差值在 0.6 以上。
PIXEL_SUSPECT_MARGIN = 0.2
#: 已有作答的 case 里若有这个比例「按像素读明显更好」，整批判为疑似没按归一化答题。
PIXEL_SUSPECT_SHARE = 0.2


def _metrics_of(metrics_dir):
    rows = []
    for path in sorted(Path(metrics_dir).glob("*.json")):
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except ValueError:
            continue
    return rows


def _gt_of(gt_dir):
    table = {}
    for path in sorted(Path(gt_dir).glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        table[payload["case_id"]] = payload
    return table


def _area_ratio(gt):
    x1, y1, x2, y2 = gt["bbox_xyxy"]
    return (x2 - x1) * (y2 - y1) / float(gt["width"] * gt["height"])


def _pct(numerator, denominator):
    return None if not denominator else round(100.0 * numerator / denominator, 1)


def _fmt(value, digits=3):
    return "—" if value is None else f"{value:.{digits}f}"


def summarize(rows, gt_table=None):
    """一组 case 的指标汇总。`rows` 是该 SUT 的 `002_metrics/*.json`。"""
    total = len(rows)
    measured = [row for row in rows if row.get("status") == "measured"]
    ious = [row["iou"] for row in measured if row.get("iou") is not None]
    status = {}
    for row in rows:
        status[row.get("status")] = status.get(row.get("status"), 0) + 1
    summary = {
        "cases": total,
        "status": status,
        "report_rate": _pct(total - status.get("no_report", 0), total),
        "valid_rate": _pct(len(measured), total),
        "measured_cases": len(measured),
        "mean_iou_answered": round(statistics.fmean(ious), 4) if ious else None,
        "median_iou_answered": round(statistics.median(ious), 4) if ious else None,
        "mean_iou_all": round(sum(ious) / total, 4) if total else None,
        "center_hit_rate_all": _pct(sum(1 for row in measured if row.get("center_hit")), total),
        "premature_reports": sum(row.get("premature_reports") or 0 for row in rows),
        "multi_report_cases": sum(1 for row in rows if (row.get("reports_after_cue") or 0) > 1),
        "out_of_frame_cases": sum(1 for row in measured if (row.get("out_of_frame") or 0) > 0),
        "cue_split_unavailable": sum(1 for row in rows if row.get("cue_split") == "unavailable"),
    }
    # 坐标契约的检测器：原始数值当像素读是否明显更好（见模块头）。
    pixel_better = [row for row in measured
                    if row.get("iou_if_pixels") is not None and row.get("iou") is not None
                    and row["iou_if_pixels"] - row["iou"] > PIXEL_SUSPECT_MARGIN]
    summary["pixel_contract_suspect"] = bool(
        measured and len(pixel_better) / len(measured) >= PIXEL_SUSPECT_SHARE)
    summary["pixel_contract_suspect_cases"] = len(pixel_better)
    summary["mean_iou_if_pixels"] = (round(statistics.fmean(
        row["iou_if_pixels"] for row in measured if row.get("iou_if_pixels") is not None), 4)
        if any(row.get("iou_if_pixels") is not None for row in measured) else None)
    for threshold in IOU_THRESHOLDS:
        hits = sum(1 for row in measured if row.get(f"hit@{threshold}"))
        summary[f"hit@{threshold}_all"] = _pct(hits, total)
        summary[f"hit@{threshold}_answered"] = _pct(hits, len(measured))
    if gt_table:
        bands = {}
        for key, label, low, high in SIZE_BANDS:
            subset = [row for row in rows
                      if row.get("case_id") in gt_table
                      and low <= _area_ratio(gt_table[row["case_id"]]) < high]
            answered = [row for row in subset if row.get("status") == "measured"]
            band = {"label": label, "cases": len(subset), "answered": len(answered),
                    "mean_iou_answered": (round(statistics.fmean(row["iou"] for row in answered), 4)
                                          if answered else None)}
            for threshold in IOU_THRESHOLDS:
                band[f"hit@{threshold}_all"] = _pct(
                    sum(1 for row in answered if row.get(f"hit@{threshold}")), len(subset))
            bands[key] = band
        summary["by_size"] = bands
    return summary


#: 论文 `tab:object-results`。
PAPER_TABLE = "tab:object-results"
PAPER_COLUMNS = ("Valid boxes", "Hit rate (%)", "Mean IoU")
PAPER_NOTE = ("> Valid boxes = `status == measured` 的场次数；Hit rate = `hit@0.5_all`，分母为全部场次"
              "（未答 / 不合规算未命中）；Mean IoU = `mean_iou_answered`，只用有效框。")


def _paper_section(entries):
    """`entries` 是 `[(sut, 标签后缀或 None, summary), ...]`；没有任何一家有指标时返回 `([], None)`。"""
    entries = [entry for entry in entries if entry[2] and entry[2].get("cases")]
    if not entries:
        return [], None
    order = paper_headline.sort_suts([sut for sut, _, _ in entries])
    ranked = sorted(entries, key=lambda item: order.index(item[0]))
    groups = [(None, [(paper_headline.display_name(sut) + (f"（{suffix}）" if suffix else ""),
                       [str(summary["measured_cases"]),
                        _fmt(summary.get("hit@0.5_all"), 1),
                        _fmt(summary.get("mean_iou_answered"))])
                      for sut, suffix, summary in ranked])]
    return (paper_headline.render(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE),
            paper_headline.payload(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE))


def render_markdown(meta, metrics_root, gt_dir):
    gt_table = _gt_of(gt_dir)
    lines = ["# 物品感知评测报告", "",
             f"- case 集：`{meta.get('case_spec')}`（{meta.get('case_count')} 条）",
             f"- 驱动：`{meta.get('drive')}`（视频 + 尾部 cue，`{meta.get('invitation_mode')}`，"
             f"工具 `{', '.join(meta.get('tools') or [])}`）",
             f"- 末帧补推：{'是' if meta.get('last_frame_pushed') else '否'}"
             "（真值框标在视频解码末帧上，模型最后看到的那张图与它像素一致）",
             f"- 坐标契约：`{meta.get('coord_contract') or '（未记，旧产物按像素读）'}`"
             "（0～1000 归一化 = 模型报归一化值、判据换算成像素；像素契约的旧产物不可与之并列）",
             f"- 推帧率：{json.dumps(meta.get('fps_by_sut'), ensure_ascii=False)}", ""]
    lines += _paper_section([(kind, None, summarize(_metrics_of(Path(metrics_root) / kind), gt_table))
                             for kind in meta.get("suts") or []])[0]
    lines += ["## 怎么读", "",
              "1. **先看回报率与合规率**：它们是读后面所有数字的前提。没调工具 / cue 之后没回报 / 回报不合规"
              "都**不是 IoU=0**，单列状态；命中率给「全部 case」与「已作答」两个分母，不替你选。",
              "2. **坐标契约是 0～1000 归一化**（与画面尺寸无关），判据已换算成像素再算 IoU。"
              "若某一家出现「疑似没按归一化答题」的告警，它的数字**不能与别家并列**。",
              "3. **阈值 0.3 / 0.5 / 0.75 只是曲线上的三个点，不是及格线**（数据集 README：未增加模型评分阈值）。",
              "4. **按目标大小分层读**：小目标（<1% 画面）整体平移几个像素 IoU 就掉得很厉害，不分层会被大目标稀释。",
              "5. **不跨 SUT 求总分**：每家一张表，并排看，不平均。", ""]
    for kind in meta.get("suts") or []:
        metrics = _metrics_of(Path(metrics_root) / kind)
        lines += [f"## {kind}", ""]
        if not metrics:
            lines += ["（没有指标：`--sut none` 或这一家还没跑。**空表不是 0 分**）", ""]
            continue
        summary = summarize(metrics, gt_table)
        lines += [f"- case 数 {summary['cases']}；状态分布 {json.dumps(summary['status'], ensure_ascii=False)}",
                  f"- 回报率 {_fmt(summary['report_rate'], 1)}%；合规率（有可评回报）{_fmt(summary['valid_rate'], 1)}%",
                  f"- IoU 均值：已作答 {_fmt(summary['mean_iou_answered'])} / 全部 case（没答按 0 计入）"
                  f" {_fmt(summary['mean_iou_all'])}；已作答中位 {_fmt(summary['median_iou_answered'])}",
                  f"- 中心命中率（全部 case）{_fmt(summary['center_hit_rate_all'], 1)}%",
                  f"- cue 之前的抢答 {summary['premature_reports']} 次；cue 之后改口（多次回报）"
                  f"{summary['multi_report_cases']} 个 case；框超出画面 {summary['out_of_frame_cases']} 个",
                  ""]
        if summary["pixel_contract_suspect"]:
            lines += [f"> ⚠ **疑似没按 0～1000 归一化答题**：{summary['pixel_contract_suspect_cases']}"
                      f"/{summary['measured_cases']} 个作答 case 上「把原始数值当像素读」的 IoU 明显更高"
                      f"（按像素读均值 {_fmt(summary['mean_iou_if_pixels'])} vs 按归一化读"
                      f" {_fmt(summary['mean_iou_answered'])}）。这一家的数字**不能与别家并列**——"
                      "它答的是另一套坐标。先确认工具描述与指令是否被遵守，再决定重跑或单列。", ""]
        if summary["cue_split_unavailable"]:
            lines += [f"> ⚠ {summary['cue_split_unavailable']} 个 case 没能把回报切成「cue 前 / 后」"
                      "（`feed_timeline` 与事件不同源或缺失），这些 case 的所有回报都按「cue 之后」处理。", ""]
        header = "| 阈值 | 命中（全部 case） | 命中（已作答） |\n| --- | --- | --- |"
        rows = [f"| IoU ≥ {t} | {_fmt(summary[f'hit@{t}_all'], 1)}% | {_fmt(summary[f'hit@{t}_answered'], 1)}% |"
                for t in IOU_THRESHOLDS]
        lines += [header, *rows, ""]
        if summary.get("by_size"):
            lines += ["**按目标大小**", "",
                      "| 目标大小 | case 数 | 已作答 | 已作答 IoU 均值 | "
                      + " | ".join(f"≥{t}（全部）" for t in IOU_THRESHOLDS) + " |",
                      "| --- | --- | --- | --- | " + " | ".join("---" for _ in IOU_THRESHOLDS) + " |"]
            for key, label, _low, _high in SIZE_BANDS:
                band = summary["by_size"][key]
                lines.append(f"| {label} | {band['cases']} | {band['answered']} | "
                             f"{_fmt(band['mean_iou_answered'])} | "
                             + " | ".join(f"{_fmt(band[f'hit@{t}_all'], 1)}%" for t in IOU_THRESHOLDS) + " |")
            lines.append("")
    return "\n".join(lines) + "\n"


def write_report(run_dir, meta):
    """`_run/report.{md,json}`。每次都重写（只读盘上的指标，零模型调用）。

    run 目录挂在批次目录下（`--batch`）时，顺手刷新批次级并排报告
    `<批次>/_reports/OBJECT_REPORT.{md,json}`——与其它评测线同一约定（`_shared/batch_report`）：
    主链路跑完就有，不用另跑脚本。
    """
    run_dir = Path(run_dir)
    metrics_root = run_dir / "002_metrics"
    gt_dir = run_dir / "000_gt"
    gt_table = _gt_of(gt_dir)
    summaries = {kind: summarize(_metrics_of(metrics_root / kind), gt_table)
                 for kind in meta.get("suts") or []}
    write_json_output(run_dir / "_run", "report.json",
                      {"report_version": REPORT_VERSION,
                       "meta": {key: meta.get(key) for key in
                                ("case_spec", "case_count", "suts", "fps_by_sut", "drive",
                                 "invitation_mode", "last_frame_pushed", "tools",
                                 "coord_contract")},
                       "paper_headline": _paper_section(
                           [(kind, None, summary) for kind, summary in summaries.items()])[1],
                       "summary": summaries})
    (run_dir / "_run").mkdir(parents=True, exist_ok=True)
    (run_dir / "_run" / "report.md").write_text(
        render_markdown(meta, metrics_root, gt_dir), encoding="utf-8")
    batch_dir = batch_report.batch_dir_of(run_dir)
    if batch_dir is not None:
        write_batch_report(batch_dir)
    return summaries


# ---------------------------------------------------------------- 批次汇总

#: 批次报告格式版本。**字段增删要升它**——下游按这份 md 读数，静默改结构会让旧记录错位。
BATCH_REPORT_VERSION = "object-batch-2"

#: 短标签（报告里用；产物目录用的是 provider 名）。
SUT_LABELS = {"dashscope_omni": "omni", "doubao_duplex": "doubao", "moss_live": "moss",
              "gpt_realtime": "gpt", "gemini_live": "gemini"}

#: 名单类的项超过这个数就截断，报告是给人读的，不是全量清单。
LIST_LIMIT = 20


def _sut_label(kind):
    return SUT_LABELS.get(kind, kind)


def _is_object_run(run_dir):
    """是不是物品感知的 run：看真值本身，不靠目录名。

    一个 `--batch` 里常混着几条评测线（感知 / 场景 / FDB 的 run 也有 `run_summary.json`），
    不筛就会把别的线的真值当成框去读（`KeyError: 'bbox_xyxy'`）。物品感知的 `000_gt/*.json`
    每条都带 `bbox_xyxy`，别的线没有；真值为空（还没摊出来）的也不收。
    """
    gt_files = sorted((Path(run_dir) / "000_gt").glob("*.json"))
    if not gt_files:
        return False
    try:
        return "bbox_xyxy" in (json.loads(gt_files[0].read_text(encoding="utf-8")) or {})
    except (OSError, ValueError):
        return False


def _batch_run_dirs(batch_dir):
    """批次目录下**物品感知**的各个 run 目录（通常每家一个），按名字排序。"""
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return []
    return sorted(path for path in batch_dir.iterdir()
                  if path.is_dir() and (path / "_run" / "run_summary.json").is_file()
                  and _is_object_run(path))


def _model_of(run_dir, kind, case_ids):
    """模型名只在逐场 `run.json` 的 `session.model` 里（`run_summary.params.model` 是 null）。"""
    for case_id in case_ids:
        path = Path(run_dir) / "001_beats" / kind / case_id / "run.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        model = (payload.get("session") or {}).get("model")
        if model:
            return model
    return "—"


def _listed(ids):
    """名单打印：超过 `LIST_LIMIT` 截断，并注明总数。"""
    ids = sorted(ids)
    if len(ids) <= LIST_LIMIT:
        return "、".join(f"`{case_id}`" for case_id in ids) or "—"
    return ("、".join(f"`{case_id}`" for case_id in ids[:LIST_LIMIT])
            + f" …（共 {len(ids)} 场）")


def _batch_entries(batch_dir):
    """批次下每个 run × 每个 SUT 的读数。不跨 SUT 平均，只并排。"""
    entries = []
    for run in _batch_run_dirs(batch_dir):
        try:
            meta = json.loads((run / "_run" / "run_summary.json").read_text(encoding="utf-8")) or {}
        except ValueError:
            continue
        gt_table = _gt_of(run / "000_gt")
        for kind in meta.get("suts") or []:
            rows = _metrics_of(run / "002_metrics" / kind)
            if not rows:
                # `--sut none` 与还没跑的家没有指标：空表不是 0 分，不并进表里。
                continue
            summary = summarize(rows, gt_table)
            entries.append({
                "kind": kind, "label": _sut_label(kind), "run": run, "meta": meta,
                "rows": rows, "summary": summary,
                "model": _model_of(run, kind, [row.get("case_id") for row in rows]),
            })
    return entries


def _batch_paper_entries(entries):
    """同一家出现在多个 run 时，行名后缀带 run 名，避免两行同名。"""
    kinds = [entry["kind"] for entry in entries]
    return [(entry["kind"], entry["run"].name if kinds.count(entry["kind"]) > 1 else None,
             entry["summary"]) for entry in entries]


def _render_batch(batch_dir, entries):
    """批次级并排报告。**排序只按 hit@0.5_all，不是总分**。"""
    batch = Path(batch_dir)
    labels = "、".join(f"`{entry['label']}`" for entry in entries)
    case_spec = next((entry["meta"].get("case_spec") for entry in entries
                      if entry["meta"].get("case_spec")), "—")
    case_counts = sorted({entry["summary"]["cases"] for entry in entries})
    lines = [f"# 物品感知批次报告：`{batch.name}`", "",
             f"- 报告格式：`{BATCH_REPORT_VERSION}`",
             f"- case 集：`{case_spec}`"
             + (f"（{case_counts[0]} 条）" if len(case_counts) == 1 else f"（{case_counts} 条）"),
             f"- 被测：{labels}（{len(entries)} 个 run）",
             "- 生成方式：主链路 `run()` → `evaluate` 之后由 `write_report()` 自动刷新，"
             "零模型调用；不另跑脚本。",
             ""]
    lines += _paper_section(_batch_paper_entries(entries))[0]
    lines += ["## 怎么读", "",
             "1. **不跨 SUT 求总分**：每家一列，并排读，不平均。下表按 `hit@0.5_all` 排序，"
             "**排序不是总分**，换阈值顺序可能变。",
             "2. **两个分母**：`_all` = 全部 case（没答算没找到）；`_answered` = 只算 "
             "`status == measured` 的场次。两个都给，不替读的人选。",
             "3. **没答 ≠ 答错**：`no_report` / `invalid_report` 不进 IoU 分母，见 §三「逐家诊断」。",
             "4. **阈值 0.3 / 0.5 / 0.75 只是曲线上的三个点，不是及格线。**",
             "5. **按目标大小分层读**（小目标整体平移几个像素 IoU 就掉得很厉害，不分层会被大目标稀释）。",
             ""]

    ordered = sorted(entries, key=lambda entry: (
        entry["summary"]["hit@0.5_all"] is None, -(entry["summary"]["hit@0.5_all"] or 0.0)))
    lines += ["## 一、总表", "",
              "| 系统 | 模型 | 有效框 | 回报率 | hit@0.3（all / answered） "
              "| hit@0.5（all / answered） | hit@0.75（all / answered） "
              "| mIoU（all / answered） | 中位 IoU | 中心命中 |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for entry in ordered:
        summary = entry["summary"]
        cells = [f"{_fmt(summary[f'hit@{t}_all'], 1)} / {_fmt(summary[f'hit@{t}_answered'], 1)}"
                 for t in IOU_THRESHOLDS]
        lines.append(
            f"| `{entry['label']}` | {entry['model']} | {summary['measured_cases']} | "
            f"{_fmt(summary['report_rate'], 1)} | " + " | ".join(cells) + " | "
            f"{_fmt(summary['mean_iou_all'])} / {_fmt(summary['mean_iou_answered'])} | "
            f"{_fmt(summary['median_iou_answered'])} | "
            f"{_fmt(summary['center_hit_rate_all'], 1)} |")
    lines.append("")

    lines += ["## 二、按目标大小分层", "",
              "面积占画面比例：小 <1%、中 1–10%、大 ≥10%。每格是 **hit@0.3 / 0.5 / 0.75（全部 case）**。",
              "",
              "| 系统 | 大 | 中 | 小 |", "| --- | --- | --- | --- |"]
    for entry in ordered:
        bands = entry["summary"].get("by_size") or {}
        cells = []
        # `SIZE_BANDS` 是按小 → 中 → 大定义的（分层累加时用），表头要反过来印。
        for key in ("large", "medium", "small"):
            band = bands.get(key)
            cells.append("—" if not band else " / ".join(
                _fmt(band[f"hit@{t}_all"], 1) for t in IOU_THRESHOLDS))
        lines.append(f"| `{entry['label']}` | " + " | ".join(cells) + " |")
    lines.append("")
    # 尺度衰减是数据里能直接看出来的事，给一句机械判读，不替人下结论。
    for entry in ordered:
        bands = entry["summary"].get("by_size") or {}
        large, small = bands.get("large") or {}, bands.get("small") or {}
        if (large.get("hit@0.5_all") or 0) >= 50 and (small.get("cases") or 0) \
                and not (small.get("hit@0.5_all") or 0):
            lines.append(f"- `{entry['label']}`：大目标 hit@0.5 "
                         f"{_fmt(large['hit@0.5_all'], 1)}%，小目标 0.0%——**尺度衰减**。")
    lines.append("")

    hits = {}
    for entry in entries:
        hits[entry["kind"]] = {row["case_id"]: bool(row.get("hit@0.5"))
                               for row in entry["rows"] if row.get("case_id")}
    cases = sorted({case_id for table in hits.values() for case_id in table})
    if len(entries) >= 2 and cases:
        all_hit = [case_id for case_id in cases
                   if all(hits[kind].get(case_id) for kind in hits)]
        all_miss = [case_id for case_id in cases
                    if all(case_id in hits[kind] and not hits[kind][case_id] for kind in hits)]
        lines += ["## 三、跨家一致性", "",
                  f"- **全员命中**（五家都 IoU≥0.5）{len(all_hit)} 场：{_listed(all_hit)}",
                  f"- **全员未中** {len(all_miss)} 场：{_listed(all_miss)}",
                  "  这些场次值得先复核真值与末帧（小目标、遮挡、标注框与末帧是否对齐），"
                  "再当成模型问题。"]
        for entry in entries:
            only = [case_id for case_id in cases
                    if hits[entry["kind"]].get(case_id)
                    and all(not hits[other].get(case_id) for other in hits
                            if other != entry["kind"])]
            if only:
                lines.append(f"- `{entry['label']}` **独中** {len(only)} 场：{_listed(only)}")
        lines.append("")

    lines += ["## 四、逐家诊断", ""]
    for entry in ordered:
        summary, rows = entry["summary"], entry["rows"]
        lines += [f"### `{entry['label']}`（{entry['model']}）", "",
                  f"- 有效框 {summary['measured_cases']}/{summary['cases']}；"
                  f"状态分布 {json.dumps(summary['status'], ensure_ascii=False)}；"
                  f"cue 前抢答 {summary['premature_reports']} 次。"]
        no_report = [row["case_id"] for row in rows
                     if row.get("status") == "no_report" and row.get("case_id")]
        invalid = [row["case_id"] for row in rows
                   if row.get("status") == "invalid_report" and row.get("case_id")]
        multi = [row["case_id"] for row in rows
                 if (row.get("reports_after_cue") or 0) > 1 and row.get("case_id")]
        suspects = [(row["case_id"], row["iou_if_pixels"] - row["iou"])
                    for row in rows
                    if row.get("case_id") and row.get("iou") is not None
                    and row.get("iou_if_pixels") is not None
                    and row["iou_if_pixels"] - row["iou"] > PIXEL_SUSPECT_MARGIN]
        if no_report:
            lines.append(f"- 没调工具（`no_report`）{len(no_report)} 场：{_listed(no_report)}"
                         "——不进 IoU 分母，进 `_all` 分母。")
        if invalid:
            lines.append(f"- 回报不合规（`invalid_report`）{len(invalid)} 场：{_listed(invalid)}")
        if multi:
            lines.append(f"- cue 之后多次回报（改口）{len(multi)} 场：{_listed(multi)}"
                         "——判据取**最后一次合规**的框。")
        if suspects:
            lines.append("- 契约违约诊断（`iou_if_pixels` 明显更高）：" + "；".join(
                f"`{case_id}` 差 {delta:.2f}" for case_id, delta in sorted(suspects)))
        center, hit05 = summary["center_hit_rate_all"], summary["hit@0.5_all"]
        if center is not None and hit05 is not None and center - hit05 >= 20:
            lines.append(f"- 中心命中 {_fmt(center, 1)}% 远高于 hit@0.5 {_fmt(hit05, 1)}%："
                         "**位置大致对、框的尺度不对**。")
        lines.append("")

    lines += ["## 五、缺口", "",
              "- **模型名不在 `run_summary.params.model`**（是 `null`）：上表取自逐场 "
              "`001_beats/<sut>/<case_id>/run.json` 的 `session.model`。",
              "- **各家分母可能不同**（有效框一列）：横比 `_all` 列前先看这一列。",
              "- **归一化宽高比失真**：640×400 归一化后 x/y 尺度比 1.6，模型若默认给方形框会系统性偏，"
              "「尺度不对」可能部分来自这里。",
              "- **fps 各家可能不同**（gemini 1.0、其余 2.0）；末帧总是追加，差别只在抽样帧密度。",
              "- 替代 / 补跑场次以各 run 的 `run_summary.replacement_runs` 为准，本报告不另做标注。",
              "",
              "## 六、复算（零成本）", "",
              "指标重算走 `--re-evaluate`（只读 `001_beats`，不调被测系统）；"
              "批次这份报告随 `write_report()` 自动刷新，删掉后跑任意一家即可重建。", ""]
    return "\n".join(lines) + "\n"


def write_batch_report(batch_dir):
    """批次级并排报告 `<批次>/_reports/OBJECT_REPORT.{md,json}`，返回 md 路径。

    只在批次目录下有 **≥2 个 run**（通常每家一个）时写；单 run 或 run 直接挂在
    `output/` 下时返回 `None`。读数口径与单 run 报告一致，唯一区别是把各家并排放一页：
    性能表、按目标大小分层、跨家一致性、逐家诊断。**不跨 SUT 平均**。
    json 是同一批读数（每个 run × SUT 一条），不另算。
    """
    entries = _batch_entries(batch_dir)
    if len(entries) < 2:
        return None
    payload = {"batch": Path(batch_dir).name,
               "paper_headline": _paper_section(_batch_paper_entries(entries))[1],
               "entries": [{"run": entry["run"].name, "sut": entry["kind"],
                            "model": entry["model"], "summary": entry["summary"]}
                           for entry in entries]}
    return batch_report.write_batch_report(
        batch_dir, "OBJECT", _render_batch(batch_dir, entries), payload,
        report_version=BATCH_REPORT_VERSION)
