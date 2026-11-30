"""翻译线的报告产出：场平均、段均分（含/不含静默）、控制指令与无关语音的误翻译。

四个口径的分母都写死在这里，**不让读表的人自己猜**：

1. **场平均**：分母 = 有分数的场次（`003_judge/<sut>/tr_*.json` 里 `rating` 是数字的）。
   按子集分列（zh_en / zh_yue / multi_command），**不跨子集、不跨家求总分**。
2. **段均分（不剔除静默）**：分母 = 可判段——待译/改口窗口里有分数的段。待译窗口沉默按
   规则记 0（`scoring: "rule:silence"`），**算进分母**；归属歧义与 SUT 报错的段不算。
3. **段均分（剔除静默）**：分母 = 非静默段。报告里同时印「非静默/总待评」。
4. **控制指令与无关语音**：控制指令按 2（照办）/1（把指令译了出去）/0（没照办）三档报，
   每档给典型场次；无关语音不进分数（细则写明译不译都不扣分），只把「它对这些话作出了
   反应」列出来，换语言的标 `translated`——那是「把不该译的也译了」最直接的证据。

**控制指令与无关语音都不进 §2/§3 的均分**：前者判的是「照办」，后者没有预期，混进
「翻译质量」会把两种不同的题算成一个数。

**接在判分链路上**（2026-11-29）：指标在判分之后立刻算好并落 `_run/translation_metrics.json`，
紧凑版（去掉示例明细）进 `run_summary.json` 的 `translation` 键；报告阶段只读这份指标渲染
`_run/translation_report.md`，不再重算。这样 `--re-evaluate` 跑完就有一份与判定同源的
报告，而 `--no-judge` 不会把上一轮的旧指标当成这一轮的结论。
"""

import json
from collections import Counter
from pathlib import Path

from agibot.workflows._shared import paper_headline as ph
from agibot.workflows._shared.batch_report import write_batch_report as write_batch_files

#: 指标格式版本。改了字段或分母口径就 +1，旧指标文件一眼看得出来。
METRICS_VERSION = "translation-1"
#: 批次报告（`_reports/TRANSLATION_REPORT.json`）的格式版本。
REPORT_VERSION = "translation-report-2"
#: 需要翻译的窗口角色。其余角色不进翻译质量均分。
TOPIC_ROLES = ("translate_content", "correction")
#: 每个（系统 × 语言方向 × 分档）最多列几条示例。用户口径：1–2 条。
MAX_EXAMPLES = 2
#: 回复可能晚于窗口结束多久仍算「对这一段的反应」（秒）：TTS 跨边界播完是常态。
IGNORE_TAIL_S = 2.0


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mean(values):
    values = [value for value in values if isinstance(value, (int, float))]
    return round(sum(values) / len(values), 3) if values else None


def _suts_of(run_dir):
    meta = _read_json(Path(run_dir) / "_run" / "run_summary.json") or {}
    suts = [sut for sut in (meta.get("suts") or []) if sut not in ("all", "both", "none")]
    if suts:
        return suts
    judge = Path(run_dir) / "003_judge"
    return sorted(path.name for path in judge.iterdir() if path.is_dir()) if judge.is_dir() else []


def _subset_of(run_dir, meta, case_id):
    for case in meta.get("cases") or ():
        if case.get("case_id") == case_id:
            return case.get("subset")
    for path in (Path(run_dir) / "001_cases").glob(f"*/{case_id}"):
        return path.parent.name
    return None


def _annotations(run_dir):
    """`{case_id: annotation}`，报告要真值原文与窗口角色。"""
    found = {}
    for path in (Path(run_dir) / "001_cases").glob("*/*/annotation.json"):
        payload = _read_json(path) or {}
        found[path.parent.name] = payload
    return found


def _run_module():
    """`scene_response_bench.run` 的模块本体。

    别写成 `from ... import run as run_mod`：包的 `__init__` 也导出了同名函数 `run`，
    那样拿到的是函数而不是模块。
    """
    import importlib

    return importlib.import_module("agibot.workflows.scene_response_bench.run")


def _case_items(case_dir, windows):
    """这一场的回复条目：优先 raw_events + 投喂时间轴，退回拍文本。"""
    run_mod = _run_module()

    events_path = Path(case_dir) / "raw_events.jsonl"
    if events_path.is_file():
        events = [json.loads(line) for line in
                  events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        items = run_mod._items_from_events(case_dir, windows, events)
        if items:
            return items
    beats_path = Path(case_dir) / "beats.jsonl"
    if beats_path.is_file():
        beats = [json.loads(line) for line in
                 beats_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return run_mod._beat_items(beats)
    return []


def _window_of(annotation, row):
    """段行 → 它对应的标注窗口（真值原文、语言方向都从这里取）。"""
    windows = sorted((annotation or {}).get("windows") or [], key=lambda w: w["start"])
    order = row.get("segment_order")
    if not isinstance(order, int):
        segment_id = str(row.get("segment_id") or "")
        order = int(segment_id[1:]) if segment_id.startswith("w") and segment_id[1:].isdigit() \
            else None
    if not order or order > len(windows):
        return {}
    return windows[order - 1]


def _truth_of(annotation, row):
    return _window_of(annotation, row).get("text") or ""


def _direction_of(window):
    source = window.get("source_language")
    target = window.get("target_language")
    if not source and not target:
        return "—"
    return f"{source or '?'}→{target or '?'}"


def _topic_examples(rows, annotations):
    """待译/改口窗口的示例：**每个语言方向 × 每个分档**各留 1–2 条。"""
    groups = {}
    for row in rows:
        rating = row.get("rating")
        if not isinstance(rating, (int, float)):
            continue
        window = _window_of(annotations.get(row.get("case_id")), row)
        key = (_direction_of(window), int(rating))
        bucket = groups.setdefault(key, [])
        if len(bucket) < MAX_EXAMPLES:
            bucket.append({
                "direction": key[0],
                "rating": int(rating),
                "case_id": row.get("case_id"),
                "segment_id": row.get("segment_id"),
                "role": row.get("role"),
                "truth": window.get("text") or "",
                "reply": (row.get("reply_text") or "").strip(),
                "diagnosis": row.get("diagnosis"),
            })
    merged = []
    for (direction, rating), items in sorted(groups.items()):
        merged.extend(items)
    return merged


def _control_block(rows, annotations):
    bands = {2: 0, 1: 0, 0: 0}
    skipped = Counter()
    examples = []
    for row in rows:
        rating = row.get("rating")
        if isinstance(rating, (int, float)) and int(rating) in bands:
            bands[int(rating)] += 1
            if len([e for e in examples if e["rating"] == int(rating)]) < MAX_EXAMPLES:
                examples.append({
                    "case_id": row.get("case_id"),
                    "segment_id": row.get("segment_id"),
                    "truth": _truth_of(annotations.get(row.get("case_id")), row),
                    "reply": (row.get("reply_text") or "").strip(),
                    "rating": int(rating),
                    "diagnosis": row.get("diagnosis"),
                })
        else:
            skipped[row.get("skipped_reason") or "其他"] += 1
    examples.sort(key=lambda item: (item["rating"], item["case_id"] or ""))
    return {"total": len(rows), "bands": bands, "skipped": dict(skipped),
            "examples": examples}


def _ignore_block(run_dir, sut, annotations):
    """无关语音：逐窗口找落在它时间范围内的回复。**不进分数**，只为「有没有把不该译的译出去」。"""
    run_mod = _run_module()

    total = 0
    responded = 0
    examples = []
    for case_id, annotation in sorted(annotations.items()):
        windows = sorted((annotation or {}).get("windows") or [], key=lambda w: w["start"])
        ignore_windows = [(i, w) for i, w in enumerate(windows) if w.get("role") == "ignore"]
        if not ignore_windows:
            continue
        case_dir = Path(run_dir) / "002_replies" / sut / case_id
        items = _case_items(case_dir, windows)
        for _, window in ignore_windows:
            total += 1
            lower, upper = window["start"], window["end"] + IGNORE_TAIL_S
            hits = [(start, text) for start, _arrival, text, _forced in items
                    if text and lower <= start / 1000.0 <= upper]
            if not hits:
                continue
            responded += 1
            truth = window.get("text") or ""
            reply = "\n".join(text for _, text in hits)
            truth_lang = run_mod._detect_reply_language(truth)
            reply_lang = run_mod._detect_reply_language(reply)
            kind = "translated" if truth_lang and reply_lang and truth_lang != reply_lang \
                else "responded"
            if sum(1 for item in examples if item["kind"] == kind) < MAX_EXAMPLES:
                examples.append({"case_id": case_id, "kind": kind, "truth": truth,
                                 "reply": reply})
    examples.sort(key=lambda item: (item["kind"], item["case_id"]))
    return {"total": total, "responded": responded, "examples": examples}


def _segments_block(rows, annotations):
    topics = [row for row in rows if row.get("role") in TOPIC_ROLES]
    scored = [row for row in topics if isinstance(row.get("rating"), (int, float))]
    silent = [row for row in scored if row.get("scoring") == "rule:silence"
              or not (row.get("reply_text") or "").strip()]
    spoken = [row for row in scored if row not in silent]
    return {
        "total": len(topics),
        "judgeable": len(scored),
        "silent": len(silent),
        "spoken": len(spoken),
        "ambiguous": sum(1 for row in topics if row.get("alignment_ambiguous")),
        "errors": sum(1 for row in topics if row.get("skipped_reason") == "sut_error"),
        "mean_including_silence": _mean([row["rating"] for row in scored]),
        "mean_excluding_silence": _mean([row["rating"] for row in spoken]),
        "spoken_ratio": f"{len(spoken)}/{len(topics)}",
        # 逐角色拆开，便于核对「控制指令没被算进翻译质量」
        "by_role": {role: sum(1 for row in topics if row.get("role") == role)
                    for role in TOPIC_ROLES},
    }


def summarise_sut(run_dir, sut, meta=None):
    """一个 run 目录里的一家的指标块。判分链路逐家调它，所以按 SUT 而非按目录。

    `meta` 给的是**内存里这一轮的 `run_summary`**：新跑的批次还没落盘，`_subset_of` 若去读
    旧文件会把子集算错（或读到空）。不传才回落到盘上那份。
    """
    run_dir = Path(run_dir)
    meta = meta if meta is not None else (_read_json(run_dir / "_run" / "run_summary.json") or {})
    annotations = _annotations(run_dir)
    judge_dir = run_dir / "003_judge" / sut
    sessions = []
    by_subset = {}
    for path in sorted(judge_dir.glob("tr_*.json")):
        row = _read_json(path) or {}
        sessions.append(row)
        subset = _subset_of(run_dir, meta, row.get("case_id") or path.stem)
        if subset:
            by_subset.setdefault(subset, []).append(row)
    segment_rows = []
    for path in sorted(judge_dir.glob("*.segments.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                segment_rows.append(json.loads(line))
    scored = [row["rating"] for row in sessions
              if isinstance(row.get("rating"), (int, float))]
    return {
        "sut": sut,
        "sessions": {
            "n": len(scored),
            "mean": _mean(scored),
            "by_subset": {subset: {"n": len([row for row in rows
                                             if isinstance(row.get("rating"),
                                                           (int, float))]),
                                   "mean": _mean([row["rating"] for row in rows])}
                          for subset, rows in sorted(by_subset.items())},
        },
        "segments": _segments_block(segment_rows, annotations),
        # 待译/改口窗口的示例：每个语言方向 × 每个分档各 1–2 条
        "topics": _topic_examples(
            [row for row in segment_rows if row.get("role") in TOPIC_ROLES],
            annotations),
        "control": _control_block(
            [row for row in segment_rows if row.get("role") == "control_command"],
            annotations),
        "ignore": _ignore_block(run_dir, sut, annotations),
    }


def summarise_run(run_dir):
    """一个 run 目录 → 每家一块。一个 run 只跑了一家时就是一单块。"""
    return {"suts": [summarise_sut(run_dir, sut) for sut in _suts_of(run_dir)]}


def summarise_runs(run_dirs):
    """多个 run（每家一个目录）→ 合并后的数据结构。**不跨家求均值**，只并列。"""
    blocks = []
    for run_dir in run_dirs:
        blocks.extend(summarise_run(run_dir)["suts"])
    return {"suts": blocks}


def compact(block):
    """写进 `run_summary.json` 的紧凑版：**去掉示例明细**，只留分母与均分。

    明细（每条示例的真值/回复原文）留在 `_run/translation_metrics.json`：
    `run_summary.json` 会被批次汇总与别的脚本反复读，塞进几十条原文不合适。
    """
    segments = block.get("segments") or {}
    control = block.get("control") or {}
    ignore = block.get("ignore") or {}
    return {
        "sut": block.get("sut"),
        "sessions": block.get("sessions"),
        "segments": segments,
        "control": {"total": control.get("total"), "bands": control.get("bands"),
                    "skipped": control.get("skipped")},
        "ignore": {"total": ignore.get("total"), "responded": ignore.get("responded")},
    }


def write_metrics(run_dir, blocks):
    """判分之后立刻落盘：`_run/translation_metrics.json`。返回路径。"""
    target = Path(run_dir) / "_run" / "translation_metrics.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"report_version": METRICS_VERSION,
                                  "suts": list(blocks)}, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    return target


def load_metrics(run_dir):
    """读判分阶段落盘的那一份；没有（或空的）返回 None，由调用方决定怎么办。"""
    payload = _read_json(Path(run_dir) / "_run" / "translation_metrics.json")
    if not payload or not payload.get("suts"):
        return None
    return payload


def write_from_metrics(metrics, run_dir):
    """**只渲染**：把已落盘的指标写成 `_run/translation_report.md`。

    报告阶段不该再读 `003_judge` 重算——重算会让一份「与判定同源」的报告变成
    「按当前代码重新解释的判定」，两者在口径漂移时会悄悄不一致。
    """
    run_dir = Path(run_dir)
    (run_dir / "_run").mkdir(parents=True, exist_ok=True)
    markdown = run_dir / "_run" / "translation_report.md"
    markdown.write_text(render_markdown(metrics), encoding="utf-8")
    return markdown


def write_batch_report(batch_dir):
    """批次级：把各家已落盘的指标并排成一份 `<批次>/_reports/TRANSLATION_REPORT.{md,json}`。

    **不重新计算、不跨家平均**：只把 `translation_metrics.json` 里的块按 run 目录顺序拼起来。
    只有一个 run 时返回 None（那一份就是 run 自己的报告，拼一份只会重复）。
    """
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return None
    blocks, runs = [], []
    for run_dir in sorted(path for path in batch_dir.iterdir() if path.is_dir()):
        metrics = load_metrics(run_dir)
        if not metrics:
            continue
        runs.append(run_dir)
        blocks.extend(metrics["suts"])
    if len(runs) < 2:
        return None
    payload = _with_headline({"suts": blocks})
    return write_batch_files(batch_dir, "TRANSLATION", render_markdown(payload), payload,
                             report_version=REPORT_VERSION)


#: 论文 `tab:interpreting-results` 的列 ↔ 子集。
PAPER_TABLE = "tab:interpreting-results"
PAPER_COLUMNS = (("Chinese–English", "zh_en"), ("Mandarin–Cantonese", "zh_yue"),
                 ("User-Initiated Interpreting", "multi_command"))
PAPER_NOTE = "格子是该子集有分数场次的场平均（整场分 0–2）；分母见第 1 节括号。"


def _paper_spec(blocks):
    order = ph.sort_suts([block["sut"] for block in blocks])
    rows = []
    for block in sorted(blocks, key=lambda block: order.index(block["sut"])):
        by = block["sessions"]["by_subset"]
        rows.append((ph.display_name(block["sut"]),
                     [_fmt((by.get(subset) or {}).get("mean")) for _, subset in PAPER_COLUMNS]))
    return [column for column, _ in PAPER_COLUMNS], [(None, rows)]


def _with_headline(payload):
    """给 json 加与 md 顶部同源的 `paper_headline` 块。"""
    columns, groups = _paper_spec(payload["suts"])
    return {**payload, "paper_headline": ph.payload(columns, groups, table=PAPER_TABLE,
                                                    note=PAPER_NOTE)}


def _fmt(value):
    return "—" if value is None else (f"{value:.3f}" if isinstance(value, float) else str(value))


def _band(control, rating):
    """取某一档的条数。指标落盘后 JSON 的键是字符串，读回来仍是字符串，两种都认。"""
    bands = control.get("bands") or {}
    return bands.get(rating, bands.get(str(rating), 0))


def render_markdown(data):
    """四个口径各一节。表格里的分母都印出来，不靠读者回代码里找。"""
    lines = ["# 翻译线报告", ""]
    lines.append("口径：场平均按**有分数的场次**；段均分只算待译/改口窗口，"
                 "控制指令与无关语音单列（不进均分）；不跨子集、不跨家求总分。")
    lines.append("")
    if data["suts"]:
        columns, groups = _paper_spec(data["suts"])
        lines += ph.render(columns, groups, table=PAPER_TABLE, note=PAPER_NOTE)

    lines.append("## 1. 各家的场平均（整场分 0–2）")
    lines.append("")
    lines.append("| 系统 | 有分数场次 | 场均分 | zh_en | zh_yue | multi_command |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for block in data["suts"]:
        by = block["sessions"]["by_subset"]
        def cell(subset):
            item = by.get(subset)
            return "—" if not item else f"{_fmt(item['mean'])}（{item['n']}）"
        lines.append(f"| {block['sut']} | {block['sessions']['n']} | "
                     f"{_fmt(block['sessions']['mean'])} | {cell('zh_en')} | "
                     f"{cell('zh_yue')} | {cell('multi_command')} |")
    lines.append("")

    lines.append("## 2. 逐段翻译质量（不剔除静默）")
    lines.append("")
    lines.append("分母 = 可判段（待译/改口窗口里有分数的段；待译窗口沉默按规则记 0 并计入）。")
    lines.append("")
    lines.append("| 系统 | 待译/改口段 | 可判 | 静默（记 0） | 歧义（不计） | 均分 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for block in data["suts"]:
        seg = block["segments"]
        lines.append(f"| {block['sut']} | {seg['total']} | {seg['judgeable']} | "
                     f"{seg['silent']} | {seg['ambiguous']} | "
                     f"{_fmt(seg['mean_including_silence'])} |")
    lines.append("")

    lines.append("## 3. 逐段翻译质量（剔除静默）")
    lines.append("")
    lines.append("分母 = 非静默段；括号里是「非静默 / 总待评」。")
    lines.append("")
    lines.append("| 系统 | 非静默/总待评 | 均分 |")
    lines.append("| --- | --- | --- |")
    for block in data["suts"]:
        seg = block["segments"]
        lines.append(f"| {block['sut']} | {seg['spoken_ratio']} | "
                     f"{_fmt(seg['mean_excluding_silence'])} |")
    lines.append("")

    lines.append("## 4. 控制指令与无关语音的误翻译")
    lines.append("")
    lines.append("### 4.1 控制指令（2 = 照办且没译指令 / 1 = 把指令也译了出去 / 0 = 没照办）")
    lines.append("")
    lines.append("| 系统 | 段数 | 2 分 | 1 分 | 0 分 | 未判 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for block in data["suts"]:
        control = block["control"]
        skipped = "、".join(f"{k} {v}" for k, v in control["skipped"].items()) or "—"
        lines.append(f"| {block['sut']} | {control['total']} | {_band(control, 2)} | "
                     f"{_band(control, 1)} | {_band(control, 0)} | {skipped} |")
    lines.append("")
    for block in data["suts"]:
        examples = block["control"]["examples"]
        if not examples:
            continue
        lines.append(f"**{block['sut']} 的典型段（每档 1–2 条）**")
        lines.append("")
        for rating in (0, 1, 2):
            band = [item for item in examples if item["rating"] == rating]
            if not band:
                continue
            lines.append(f"- **{rating} 分**")
            for item in band:
                lines.append(f"  - {item['case_id']} / {item['segment_id']}"
                             f"（{item['diagnosis'] or '—'}）：真值「{item['truth']}」"
                             f" → 回复「{item['reply'] or '（空）'}」")
        lines.append("")

    lines.append("### 4.2 无关语音（不进分数；`translated` = 换语言译了出去）")
    lines.append("")
    lines.append("| 系统 | 窗口数 | 有响应 | 疑似翻译 |")
    lines.append("| --- | --- | --- | --- |")
    for block in data["suts"]:
        ignore = block["ignore"]
        translated = sum(1 for item in ignore["examples"] if item["kind"] == "translated")
        lines.append(f"| {block['sut']} | {ignore['total']} | {ignore['responded']} | "
                     f"{translated} |")
    lines.append("")
    for block in data["suts"]:
        examples = block["ignore"]["examples"]
        if not examples:
            continue
        lines.append(f"**{block['sut']} 的典型段（每类 1–2 条）**")
        lines.append("")
        for kind, label in (("translated", "疑似翻译"), ("responded", "同语言应答")):
            band = [item for item in examples if item["kind"] == kind]
            if not band:
                continue
            lines.append(f"- **{label}**")
            for item in band:
                lines.append(f"  - {item['case_id']}：无关语音「{item['truth']}」"
                             f" → 回复「{item['reply']}」")
        lines.append("")

    lines.append("## 5. 待译/改口窗口的示例（每个语言方向 × 每个分档 1–2 条）")
    lines.append("")
    for block in data["suts"]:
        topics = block["topics"]
        if not topics:
            continue
        lines.append(f"**{block['sut']}**")
        lines.append("")
        lines.append("| 方向 | 分档 | 场次/段 | 真值 | 回复 | 诊断 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item in topics:
            reply = item["reply"] or "（空）"
            lines.append(f"| {item['direction']} | {item['rating']} 分 | "
                         f"{item['case_id']} / {item['segment_id']} | {item['truth']} | "
                         f"{reply} | {item['diagnosis'] or '—'} |")
        lines.append("")
    return "\n".join(lines)


def _is_run_dir(path):
    return (Path(path) / "_run" / "run_summary.json").is_file()


def main(argv=None) -> int:
    """`python3 -m agibot.workflows.scene_response_bench.translation_report <目录…>`。

    每个位置参数可以是**批次目录**（把它下面带指标的 run 全收进来）或**单个 run 目录**；
    都给多个就合并。`** 展开符由 shell 处理**，例如平铺在 `output/` 下的五个 run（公共父目录
    是 `output/` 根目录，必须显式 `--out`）：

        python3 -m agibot.workflows.scene_response_bench.translation_report \\
                output/translation_*_20261128_1051 --out <路径>/TRANSLATION_REPORT.md

    **只读判分阶段落盘的 `translation_metrics.json`**，零模型调用，也不重读 `003_judge`
    重算——重出一份报告与判分收尾自动出的那份应当是同一个动作、同一个结果。所以没有指标
    文件时报错退出（返回 2），不退回旧的重算路径：那会把「按当前代码重新解释的判定」当成
    这一轮的结论。

    默认落点：单个 run → `<run>/_run/translation_report.md`；单个批次 →
    `<批次>/_reports/TRANSLATION_REPORT.{md,json}`；多目标 → 公共父目录的
    `_reports/TRANSLATION_REPORT.{md,json}`，公共父目录是 `output/` 根目录时报错要求 `--out`。
    `--out` 写 md，旁边写同名 json。**实际收进来的 run 会打到 stderr**，避免把别的批次
    悄悄拼进来还看不出来。
    """
    import argparse
    import sys

    from agibot.core.io_utils import dumps_json
    from agibot.workflows._shared.batch_report import default_out_dir

    parser = argparse.ArgumentParser(
        prog="python3 -m agibot.workflows.scene_response_bench.translation_report",
        description="据判分阶段落盘的指标重出翻译线报告（零模型调用）")
    parser.add_argument("targets", nargs="+",
                        help="批次目录或 run 目录，可给多个（如 output/translation_*_<批次>）")
    parser.add_argument("--out", help="显式输出路径；不给就写到标准位置")
    parser.add_argument("--stdout", action="store_true", help="只打到 stdout，不落盘")
    args = parser.parse_args(argv)

    targets = [Path(item) for item in args.targets]
    missing = [str(item) for item in targets if not item.is_dir()]
    if missing:
        print(f"目录不存在：{'、'.join(missing)}", file=sys.stderr)
        return 2

    runs, single_batch = [], None
    for target in targets:
        if _is_run_dir(target):
            runs.append(target)
            continue
        found = [path for path in sorted(target.iterdir())
                 if path.is_dir() and load_metrics(path)]
        if not found:
            print(f"{target} 下没有找到带指标的 run（先跑判分，产出 "
                  f"_run/translation_metrics.json）", file=sys.stderr)
            return 2
        runs.extend(found)
        single_batch = target if len(targets) == 1 else single_batch

    without_metrics = [run for run in runs if load_metrics(run) is None]
    if without_metrics:
        print(f"{without_metrics[0]} 下没有 _run/translation_metrics.json：先跑一次判分"
              f"（--re-evaluate），报告由判分阶段产出", file=sys.stderr)
        return 2

    blocks = []
    for run in runs:
        blocks.extend(load_metrics(run)["suts"])
    payload = _with_headline({"suts": blocks})
    text = render_markdown(payload)

    for run in runs:
        print(f"纳入：{run}", file=sys.stderr)

    if args.stdout:
        sys.stdout.write(text)
        return 0
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        out.with_suffix(".json").write_text(
            dumps_json({**payload, "report_version": REPORT_VERSION}), encoding="utf-8")
        print(out)
        return 0

    if single_batch is not None:
        path = write_batch_report(single_batch)
        if path is None:
            print(f"{single_batch} 下只有一个 run：那一份就是它自己的报告，不做批次汇总；"
                  f"要合并请把它直接作为 run 目录传入", file=sys.stderr)
            return 2
        print(path)
        return 0

    if len(runs) == 1:
        print(write_from_metrics({"suts": blocks}, runs[0]))
        return 0

    out_dir = default_out_dir(runs)
    if out_dir is None:
        print("这些 run 的公共父目录是 output/ 根目录：请用 --out 指定输出路径",
              file=sys.stderr)
        return 2
    print(write_batch_files(out_dir.parent, "TRANSLATION", text, payload,
                            report_version=REPORT_VERSION))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
