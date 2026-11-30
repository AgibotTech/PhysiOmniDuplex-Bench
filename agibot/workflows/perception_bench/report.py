"""报告：把逐场指标汇总成可读的表 + 口径段。

**口径段比数字重要**。两件不可比的东西混在一起看会把结论读反：

1. **子集**：`dq`（双工问答与讲解）与 `st`（双工简单任务）分表，**不跨子集平均**——
   两者的素材结构与事件密度都不同（`dq` 1–3 轮问答，`st` 最多 6 轮带物理动作）。
2. **「说对了但挂错人」在 CER 与说话人 F1 上都可能是满分**，必须单列 `attribution_accuracy`。

2026-11-26 起真值只有一层（正式批人工金标，`annotation.speakers` + `annotation.turns`），
旧版那条「合成构造 / 剧本对齐」的子任务与可靠度分档一并下线（数据已归档）。`_reliability`
留着作安全网：读到 `speaker_gt_source != "inline:human_gold"` 的旧产物时仍会把它单列出来。

说话人描述这一项**由模型裁判打 0–5 分**（`speaker_description_judge`），所以它自带
`rubric_version` 与 `judged_by` 两个版本标记，跨批只做同一 judge 下的横比。

所以每张表下面都要写清分母，`--sut none` 那种没跑模型的批次不能显示成 0 分。
"""

import json
from collections import defaultdict
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.workflows._shared import batch_report, paper_headline
from agibot.workflows.perception_bench import metrics_doc, session_view

#: 报告格式版本。**字段 / 版式增删要升它**——下游按 `report.json` 读数，静默改结构会让旧脚本
#: 读到错位的数据。口径数据本身在 `metrics_doc`，与 `rule_speaker.md` 同源。
REPORT_VERSION = metrics_doc.REPORT_VERSION

#: 子集的显示名与顺序。顺序即报告里的分节顺序。
SUBTASK_LABELS = {
    "dq": "双工问答与讲解（`dq`）",
    "st": "双工简单任务（`st`）",
    "ch": "无目的闲聊（`ch`）",
    "et": "娱乐互动（`et`）",
    "tr": "双向口语翻译（`tr`）",
    "raw": "多模感知·原声（`raw`）",
    "denoised": "多模感知·降噪（`denoised`）",
}
SUBTASK_ORDER = ("dq", "st", "ch", "et", "tr", "raw", "denoised")


def _metrics_of(metrics_dir):
    """`002_metrics/<sut>/*.json`。**`.description.json` 是另一份产物**，这里只收主指标。"""
    rows = []
    for path in sorted(Path(metrics_dir).glob("*.json")):
        if path.name.endswith(".description.json"):
            continue
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except ValueError:
            continue
    return rows


def _descriptions_of(metrics_dir):
    """`002_metrics/<sut>/*.description.json` → `{case_id: payload}`。"""
    found = {}
    for path in sorted(Path(metrics_dir).glob("*.description.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        found[payload.get("case_id") or path.name.split(".")[0]] = payload
    return found


def _fmt(value, digits=3):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


_VALUE_KEY = {"attribution": "attribution_accuracy", "transcription": "cer",
               "coverage": "coverage"}


def _aggregate(rows, key, field=None):
    """一组行里某个数值字段的均值，只算 `status == measured` 的行。"""
    field = field or _VALUE_KEY[key]
    values = []
    for row in rows:
        block = row.get(key) or {}
        if block.get("status") != "measured":
            continue
        value = block.get(field)
        if isinstance(value, (int, float)):
            values.append(float(value))
    return round(sum(values) / len(values), 4) if values else None


def _pct(numerator, denominator):
    return f"{numerator / denominator:.1%}" if denominator else "—"


def _subtasks(rows):
    """按子集（`dq` / `st`）分组。缺 `subtask` 的旧指标归到「未标注」一档。"""
    groups = defaultdict(list)
    for row in rows:
        groups[row.get("subtask") or "unknown"].append(row)
    order = [name for name in SUBTASK_ORDER if name in groups]
    order += sorted(name for name in groups if name not in SUBTASK_ORDER)
    return [(name, groups[name]) for name in order]


def _reliability(rows):
    """按真值来源分组：人工金标 / 旧产物的合成与对齐档。

    2026-11-26 起 case 只有人工金标一种来源，所以正常批次只有 `gold` 一组。这张网是为
    **读旧产物**留的（`--cases-root` 指到历史 run 时仍会读到 `labels_jsonl` /
    `script_alignment`）。
    """
    groups = defaultdict(list)
    for row in rows:
        source = row.get("speaker_gt_source")
        if source == "inline:human_gold":
            groups["gold"].append(row)
        elif source == "labels_jsonl":
            groups["synthetic"].append(row)
        elif row.get("reliable"):
            groups["aligned"].append(row)
        else:
            groups["unreliable"].append(row)
    return groups


#: 论文 `tab:speaker-results` 的前三列（第五列 Service Request Tracking 属于复杂会话线，不放这里）。
PAPER_TABLE = "tab:speaker-results"
PAPER_COLUMNS = ("Mapped speaker accuracy (%)", "Addressee accuracy (%)", "CER (%)")
PAPER_FIELDS = (("attribution", "attribution_accuracy_mapped"),
                ("addressed", "addressed_accuracy"),
                ("transcription", "cer"))
PAPER_NOTE = ("> 每格是 raw → denoised (change)，百分点。分母按回合；`status != measured` 的场次不进均值；"
              "子集只有一侧时只印有的那侧、不算差。聚合与下文「结果」表同一口径（`_aggregate`）。")


def _as_pct(value):
    return None if value is None else round(value * 100, 2)


def _paper_cells(rows):
    by_subtask = dict(_subtasks(rows))
    cells = []
    for key, field in PAPER_FIELDS:
        sides = [_as_pct(_aggregate(by_subtask[name], key, field)) if name in by_subtask else None
                 for name in ("raw", "denoised")]
        cells.append(paper_headline.change_cell(*sides, "{:.2f}", "{:+.2f}"))
    return cells


def _paper_groups(entries):
    """`entries` 是 `[(sut, 标签后缀或 None, rows), ...]`；没有任何 raw / denoised 场次时返回 None。"""
    if not any(row.get("subtask") in ("raw", "denoised") for _, _, rows in entries for row in rows):
        return None
    order = paper_headline.sort_suts([sut for sut, _, _ in entries])
    ranked = sorted(entries, key=lambda item: order.index(item[0]))
    return [(None, [(paper_headline.display_name(sut) + (f"（{suffix}）" if suffix else ""),
                     _paper_cells(rows)) for sut, suffix, rows in ranked])]


def _paper_section(entries):
    """论文口径的 md 行与 json 块；不适用（没有 raw / denoised）时两者都为空。"""
    groups = _paper_groups(entries)
    if groups is None:
        return [], None
    return (paper_headline.render(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE),
            paper_headline.payload(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE))


def _description_summary(descriptions):
    """描述判分的汇总：判了几对、命中几对、均分、未覆盖对数。"""
    judged = [item for payload in descriptions.values() for item in payload.get("judged") or ()]
    scored = [item["score"] for item in judged if isinstance(item.get("score"), (int, float))]
    hits = sum(1 for item in judged if item.get("same_person") is True)
    return {
        "cases": len(descriptions),
        "pairs": len(judged),
        "hit_rate": round(hits / len(judged), 4) if judged else None,
        "mean_score": round(sum(scored) / len(scored), 4) if scored else None,
        "unparsable": sum(1 for item in judged if item.get("skipped_reason")),
    }


def render_markdown(meta, metrics_dir):
    """整份报告：口径 → 状态 → 覆盖实例 → 结果 → 附录（一整场的回合归属）。

    `metrics_dir` 恒为 `<run_dir>/002_metrics`，所以 `run_dir` 由它上一级推出——
    签名保持两参数，现有调用方与测试都不用改。
    """
    run_dir = Path(metrics_dir).parent
    lines = ["# 感知能力评测（主说话人归属 / 带说话人的转写 / 说话人描述）", ""]
    lines.append(f"- 产物目录：`{run_dir}`")
    lines.append(f"- 素材：`{meta.get('cases_root')}`（{meta.get('case_count')} 场）")
    lines.append(f"- 驱动：**自由会话**（不逐拍邀请，`window=autonomous`）；"
                 f"打断取消 {'开' if meta.get('interrupt_response') else '关'}；"
                 f"工具 {', '.join(meta.get('tools') or []) or '—'}")
    fps = meta.get("fps_by_sut") or {}
    fps_text = (f"逐家 {' / '.join(f'{kind} {value}' for kind, value in fps.items())}"
                if fps else str(meta.get('fps')))
    lines.append(f"- 推流：chunk {meta.get('chunk_ms')} ms / fps {fps_text}")
    lines.append(f"- 报告格式：`{REPORT_VERSION}`（与 `report.json` 的 `report_version` 同源）")
    lines.append("- 评分细则（文字口径 + 公式口径全文）：`_run/rule_speaker.md`，"
                 "与本节同源生成")
    lines.append("")

    paper_lines, _ = _paper_section(_run_entries(meta, metrics_dir))
    lines.extend(paper_lines)

    lines.extend(metrics_doc.render_definitions())
    lines.extend(metrics_doc.render_statuses())

    example = metrics_doc.coverage_example(run_dir)
    if example:
        lines.append("### 覆盖怎么判：一个真实例子")
        lines.append("")
        lines.extend(example)
        lines.append("")

    lines.append("## 二、结果")
    lines.append("")
    for kind in meta.get("suts") or [meta.get("sut")]:
        lines.append(_render_sut(meta, Path(metrics_dir) / kind, kind))

    appendix = _appendix(run_dir)
    if appendix:
        lines.append("## 附录：一整场的回合归属")
        lines.append("")
        lines.extend(appendix)
    # 各段自己就带空行，这里按行拼——用 `"\n\n".join` 会把段落之间的空行翻倍
    return "\n".join(lines)


def _run_entries(meta, metrics_dir):
    return [(kind, None, _metrics_of(Path(metrics_dir) / kind))
            for kind in meta.get("suts") or [meta.get("sut")]]


def _appendix(run_dir):
    picked = metrics_doc.pick_appendix_session(run_dir)
    if not picked:
        return []
    sut, case_id = picked
    try:
        return session_view.render_session(run_dir, sut, case_id)
    except (OSError, ValueError):
        # 产物残缺时附录缺席即可，不能把整份报告带走
        return []


def _render_sut(meta, metrics_dir, kind):
    rows = _metrics_of(metrics_dir)
    descriptions = _descriptions_of(metrics_dir)
    channels = sorted({(row.get("instruction_channel") or "?") for row in rows})
    lines = [f"## 被测系统：`{kind}`", ""]
    lines.append(f"- 模型 `{(meta.get('params') or {}).get('model') or '默认'}`；"
                 f"指令通道 {', '.join(channels) if channels else '—'}")
    reports = sum(row.get("report_count") or 0 for row in rows)
    valid = sum(row.get("valid_reports") or 0 for row in rows)
    truncated = sum(row.get("truncated_reports") or 0 for row in rows)
    if reports:
        lines.append(f"- **合规回报 {valid}/{reports}（{valid / reports:.1%}）**——`speaker_id` / "
                     "`appearance` / `utterance` / `addressed_to` 四项齐全且枚举合法的工具调用。"
                     "这是读下面所有数字的前提："
                     "回报不合法时，归属与 CER 量的是「它有没有按格式答」，不是感知准不准。")
        if truncated:
            judgeable = reports - truncated
            rate = (valid / judgeable) if judgeable else 0.0
            lines.append(f"- 其中 **{truncated} 条因用户插话被取消**、参数被截断（不算合规、也"
                         f"不算答错，已排除出归属与 CER 的分母）。可判格式的回报是 "
                         f"{valid}/{judgeable}（{rate:.1%}）。")
    else:
        lines.append("- **这一批一份回报都没有**：空表不是 0 分。先看 `turns.jsonl` 与 "
                     "`raw_events.jsonl`，确认工具下发了、模型走了工具通道。")

    lines.append("")
    lines.append("### 结果（口径见 §一；带 `诊断` 标记的列不是主指标）")
    lines.append("")

    for subtask, bucket in _subtasks(rows):
        lines.append(f"### {SUBTASK_LABELS.get(subtask, subtask)}")
        lines.append("")
        lines.append("| 组 | 场次 | 回报 | 合规 | 有GT回合 | 归属正确 | 映射后 | 对谁说 | CER | 覆盖 | 多报 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        lines.append(_row_cells("全部", bucket))
        lines.append("")

        scoped = {row.get("case_id") for row in bucket}
        summary = _description_summary(
            {key: value for key, value in descriptions.items() if key in scoped})
        lines.append("**说话人描述**")
        lines.append("")
        lines.append("| 组 | 判分场次 | 判分对数 | 同人命中率 | 平均分 | 无法解析 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        lines.append(f"| 全部 | {summary['cases']} | {summary['pairs']} | "
                     f"{_fmt(summary['hit_rate'])} | {_fmt(summary['mean_score'], 2)} | "
                     f"{summary['unparsable']} |")
        lines.append("")
        lines.append("> 没有金标描述的场次不在这里——它们在 `perception_eval` 里记 "
                     "`no_gt_descriptions`，不进分母。`—` 表示这一批一对都没判，不是 0 分。")
        lines.append("")

    lines.append("### 逐场")
    lines.append("")
    lines.append("| case | 子集 | 回报 | 合规 | 归属正确 | 映射后 | 对谁说 | CER | 覆盖 | 多报 | 描述命中 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        attribution = row.get("attribution") or {}
        focus = row.get("addressed") or {}
        transcription = row.get("transcription") or {}
        coverage = row.get("coverage") or {}
        judged = (descriptions.get(row.get("case_id")) or {}).get("judged") or []
        scored = [item for item in judged if item.get("same_person") is not None]
        hit = f"{sum(1 for item in scored if item['same_person'])}/{len(scored)}" if scored else "—"
        lines.append(
            "| {case} | {subtask} | {reports} | {valid} | {attr} | {mapped} | {focus} | "
            "{cer} | {coverage} | {spurious} | {description} |".format(
                case=row.get("case_id"), subtask=row.get("subtask") or "—",
                reports=row.get("report_count") or 0,
                valid=row.get("valid_reports") or 0,
                attr=_fmt(attribution.get("attribution_accuracy")),
                mapped=_fmt(attribution.get("attribution_accuracy_mapped")),
                focus=_fmt(focus.get("addressed_accuracy")),
                cer=_fmt(transcription.get("cer")),
                coverage=_fmt(coverage.get("coverage")),
                spurious=attribution.get("spurious_reports", "—"),
                description=hit))
    lines.append("")
    if not rows:
        lines.append("> 这一批没有产出任何指标（没有跑模型，或者全部失败）。空表不是 0 分。")
        lines.append("")
    return "\n".join(lines)


def _row_cells(label, bucket):
    reports = sum(row.get("report_count") or 0 for row in bucket)
    valid = sum(row.get("valid_reports") or 0 for row in bucket)
    used = sum((row.get("attribution") or {}).get("turns_used") or 0 for row in bucket)
    spurious = sum((row.get("attribution") or {}).get("spurious_reports") or 0
                   for row in bucket)
    return (f"| {label} | {len(bucket)} | {reports} | {_pct(valid, reports)} | {used} | "
            f"{_fmt(_aggregate(bucket, 'attribution'))} | "
            f"{_fmt(_aggregate(bucket, 'attribution', 'attribution_accuracy_mapped'))} | "
            f"{_fmt(_aggregate(bucket, 'addressed', 'addressed_accuracy'))} | "
            f"{_fmt(_aggregate(bucket, 'transcription'))} | "
            f"{_fmt(_aggregate(bucket, 'coverage'))} | {spurious} |")


def write_report(run_dir, meta):
    """落三份产物：`_run/report.md`、`_run/report.json`、`_run/rule_speaker.md`。

    run 挂在批次下（`--batch`）时，另刷新 `<批次>/_reports/PERCEPTION_REPORT.{md,json}`，
    并把细则复制一份到 `<批次>/_reports/rule_speaker.md`（跟批次报告放在一起看）。
    **不往 `output/` 根目录写**；细则内容以本函数生成的那份为准，不要手改。
    """
    run_dir = Path(run_dir)
    metrics_dir = run_dir / "002_metrics"
    text = render_markdown(meta, metrics_dir)
    (run_dir / "_run").mkdir(parents=True, exist_ok=True)
    (run_dir / "_run" / "report.md").write_text(text, encoding="utf-8")
    rows = {kind: _metrics_of(Path(metrics_dir) / kind)
            for kind in meta.get("suts") or [meta.get("sut")]}
    descriptions = {kind: _descriptions_of(Path(metrics_dir) / kind)
                    for kind in meta.get("suts") or [meta.get("sut")]}
    _, paper = _paper_section(_run_entries(meta, metrics_dir))
    (run_dir / "_run" / "report.json").write_text(
        dumps_json({"report_version": REPORT_VERSION, "meta": meta, "paper_headline": paper,
                    "rows": rows, "descriptions": descriptions}),
        encoding="utf-8")

    rules = metrics_doc.render_rules()
    (run_dir / "_run" / "rule_speaker.md").write_text(rules, encoding="utf-8")
    batch_dir = batch_report.batch_dir_of(run_dir)
    if batch_dir is not None:
        write_batch_report(batch_dir)
        reports_dir = batch_dir / batch_report.REPORTS_DIRNAME
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / "rule_speaker.md").write_text(rules, encoding="utf-8")
    return run_dir / "_run" / "report.md"


# ---------------------------------------------------------------- 批次汇总

#: 批次报告格式版本。**字段增删要升它**。
BATCH_REPORT_VERSION = "perception-batch-2"


def _batch_entries(batch_dir):
    """批次下每个 run × 每个 SUT 的逐场指标（读各 run 的 `_run/report.json`）。"""
    entries = []
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return entries
    for run in sorted(path for path in batch_dir.iterdir() if path.is_dir()):
        path = run / "_run" / "report.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8")) or {}
        except ValueError:
            continue
        # 只收感知线的 run：同一批次里场景线的 `report.json` 也有 `rows`，形状不同，混进来会错表。
        if not str(payload.get("report_version") or "").startswith("perception-report"):
            continue
        for kind, rows in (payload.get("rows") or {}).items():
            if not rows:
                # `--sut none` 与还没跑的家没有指标：空表不是 0 分，不并进表里。
                continue
            entries.append({"run": run.name, "sut": kind, "rows": rows,
                            "descriptions": (payload.get("descriptions") or {}).get(kind) or {}})
    return entries


def _batch_summary(bucket, descriptions):
    scoped = {row.get("case_id") for row in bucket}
    return {
        "cases": len(bucket),
        "reports": sum(row.get("report_count") or 0 for row in bucket),
        "valid_reports": sum(row.get("valid_reports") or 0 for row in bucket),
        "attribution_accuracy": _aggregate(bucket, "attribution"),
        "attribution_accuracy_mapped": _aggregate(bucket, "attribution",
                                                  "attribution_accuracy_mapped"),
        "addressed_accuracy": _aggregate(bucket, "addressed", "addressed_accuracy"),
        "cer": _aggregate(bucket, "transcription"),
        "coverage": _aggregate(bucket, "coverage"),
        "description": _description_summary(
            {key: value for key, value in descriptions.items() if key in scoped}),
    }


def write_batch_report(batch_dir):
    """批次级并排报告 `<批次>/_reports/PERCEPTION_REPORT.{md,json}`，返回 md 路径。

    批次下 run × SUT 不足 2 组时返回 None（一组就是它自己的 run 报告）。按子集分表，
    **不跨子集平均、不跨家平均**；每格的均值只算 `status == measured` 的场次，与 run 报告同口径。
    """
    entries = _batch_entries(batch_dir)
    if len(entries) < 2:
        return None
    by_subtask = defaultdict(list)
    for entry in entries:
        for subtask, bucket in _subtasks(entry["rows"]):
            by_subtask[subtask].append((entry, bucket))
    order = [name for name in SUBTASK_ORDER if name in by_subtask]
    order += sorted(name for name in by_subtask if name not in SUBTASK_ORDER)

    lines = [f"# 感知能力评测批次汇总 — `{Path(batch_dir).name}`", "",
             f"- 批次：`{batch_dir}`",
             f"- 报告格式：`{BATCH_REPORT_VERSION}`（与 `PERCEPTION_REPORT.json` 同源）",
             f"- 纳入 {len(entries)} 组（run × 被测系统）；各组明细见各自 `_run/report.md`，"
             "评分细则见同目录 `rule_speaker.md`",
             "- **按子集分表，不跨子集、不跨家求总分**；`—` 表示这一格没有可判场次，不是 0 分。",
             ""]
    names = [paper_headline.display_name(entry["sut"]) for entry in entries]
    paper_lines, paper = _paper_section(
        [(entry["sut"], entry["run"] if names.count(name) > 1 else None, entry["rows"])
         for entry, name in zip(entries, names)])
    lines += paper_lines
    payload_rows = []
    for subtask in order:
        lines += [f"## {SUBTASK_LABELS.get(subtask, subtask)}", "",
                  "| run | 被测系统 | 场次 | 回报 | 合规 | 归属正确 | 映射后 | 对谁说 | CER | 覆盖 | "
                  "描述判分对数 | 同人命中率 |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for entry, bucket in by_subtask[subtask]:
            summary = _batch_summary(bucket, entry["descriptions"])
            payload_rows.append({"run": entry["run"], "sut": entry["sut"],
                                 "subtask": subtask, **summary})
            description = summary["description"]
            lines.append(
                f"| `{entry['run']}` | `{entry['sut']}` | {summary['cases']} | "
                f"{summary['reports']} | {_pct(summary['valid_reports'], summary['reports'])} | "
                f"{_fmt(summary['attribution_accuracy'])} | "
                f"{_fmt(summary['attribution_accuracy_mapped'])} | "
                f"{_fmt(summary['addressed_accuracy'])} | {_fmt(summary['cer'])} | "
                f"{_fmt(summary['coverage'])} | {description['pairs']} | "
                f"{_fmt(description['hit_rate'])} |")
        lines.append("")
    lines += ["> 没有金标描述的场次记 `no_gt_descriptions`、待裁判的记 `pending_judge`，"
              "都不进分母，也都不是 0 分。", ""]
    return batch_report.write_batch_report(
        batch_dir, "PERCEPTION", "\n".join(lines),
        {"batch": Path(batch_dir).name, "paper_headline": paper, "rows": payload_rows},
        report_version=BATCH_REPORT_VERSION)
