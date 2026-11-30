"""复杂会话（`complex_request`）的标准报告：均分、原声/降噪分列与配对比较。

**为什么单独一个模块**：这条线最容易读错的是三处口径，写死在渲染里，不让读表的人自己猜：

1. **沉默不是 0 分**。无回复场次 `rating: null`，不进均分分母；同时给「沉默记 0」对照列。
   `complex_request` 是 **0–3 四档（含 0）**，所以 0 分是「答了但全错」，与 `no_reply`
   （没答）是两件事。
2. **原声与降噪是两批素材，不能合成一行**。case_id 以 `_denoised` 结尾的是降噪版，
   其余算原声。只有两版**同一场都有分数**时才做配对比较（更好/更差/持平/Δ）。
3. **不跨家求平均**。每家单独一行；不同批次的素材不同（数字编号场景 vs `script_*` CT 场景），
   绝对分不可跨批并排。

**接在判分链路上**：`report.write_report()` 在判分之后调用本模块，产物落在
`<run>/_run/complex_report.{md,json}` 与 `<批次>/_reports/COMPLEX_REPORT.{md,json}`。
`--re-evaluate` 跑完就有一份与判定同源的报告，不需要另起脚本。
"""

import json
from collections import Counter
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.workflows._shared import paper_headline as ph
from agibot.workflows._shared.batch_report import write_batch_report as write_batch_files

#: 报告格式版本。字段或口径变了就 +1，旧报告一眼看得出来。
#: 2：json 的版本键从 `version` 改为与其它报告一致的 `report_version`；批次报告补同源 json。
REPORT_VERSION = "complex-report-3"

#: 降噪版 case_id 的后缀；其余一律算原声。
DENOISED_SUFFIX = "_denoised"

#: 配对样本少于这个数就不下结论（避免在 1–2 场上编差异）。
MIN_PAIRED = 10

#: 判定「降噪有明确增益 / 负向」的阈值（平均分差）。
DELTA_GAIN = 0.2
DELTA_NONE = 0.1


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def judgements(judge_dir):
    """`003_judge/<sut>/` 下的逐场判定，`{case_id: row}`；坏文件跳过。"""
    rows = {}
    for file in sorted(Path(judge_dir).glob("*.json")):
        try:
            row = json.loads(file.read_text(encoding="utf-8"))
        except ValueError:
            continue
        rows[row.get("case_id") or file.stem] = row
    return rows


def summarize(rows):
    """一组判定 → 有效场次 / 无回复 / 均分 / 记 0 均分 / 中位 / 分布。"""
    rows = list(rows)
    rated = [row["rating"] for row in rows if isinstance(row.get("rating"), (int, float))]
    n = len(rows)
    return {
        "n": n,
        "valid": len(rated),
        "no_reply": n - len(rated),
        "mean": (sum(rated) / len(rated)) if rated else None,
        "mean_zero": (sum(rated) / n) if n else None,
        "median": sorted(rated)[len(rated) // 2] if rated else None,
        "dist": Counter(str(value) for value in rated),
    }


def split_audio(rows):
    """`{case_id: row}` → `(原声场次, 降噪场次)`；按 case_id 后缀分组。"""
    original, denoised = [], []
    for case_id, row in rows.items():
        (denoised if case_id.endswith(DENOISED_SUFFIX) else original).append(row)
    return original, denoised


def paired(rows, suffix=DENOISED_SUFFIX):
    """同一场的原声 / 降噪配对。

    → `{"pairs": 双有效数, "better": 降噪更好, "worse": 更差, "same": 持平,
         "delta": 平均分差, "mean_original": 双有效子集原声均值,
         "mean_denoised": 双有效子集降噪均值}`。
    只用两版都有分数的场次——一边 `no_reply` 的配对无法比内容。
    """
    both = []
    for case_id, row in rows.items():
        if case_id.endswith(suffix):
            continue
        other = rows.get(case_id + suffix)
        if other is None:
            continue
        a, b = row.get("rating"), other.get("rating")
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            both.append((a, b))
    if not both:
        return {"pairs": 0, "better": 0, "worse": 0, "same": 0, "delta": None,
                "mean_original": None, "mean_denoised": None}
    deltas = [b - a for a, b in both]
    return {
        "pairs": len(both),
        "better": sum(1 for d in deltas if d > 0),
        "worse": sum(1 for d in deltas if d < 0),
        "same": sum(1 for d in deltas if d == 0),
        "delta": sum(deltas) / len(deltas),
        "mean_original": sum(a for a, _ in both) / len(both),
        "mean_denoised": sum(b for _, b in both) / len(both),
    }


def _fmt(value, digits=2):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _fmt_delta(value):
    if value is None:
        return "—"
    return f"{value:+.{2}f}"


def _fmt_dist(dist):
    if not dist:
        return "—"
    return " ".join(f"{key}×{dist[key]}" for key in sorted(dist))


def has_denoised(rows):
    return any(case_id.endswith(DENOISED_SUFFIX) for case_id in rows)


def summarize_run(run_dir, sut, meta=None):
    """一个 run（一个 SUT）的完整读数，给 json 用。"""
    run_dir = Path(run_dir)
    rows = judgements(run_dir / "003_judge" / sut)
    original, denoised = split_audio(rows)
    block = {
        "sut": sut,
        "overall": summarize(rows.values()),
        "original": summarize(original),
        "denoised": summarize(denoised),
        "paired": paired(rows),
        "has_denoised": has_denoised(rows),
        "rubric_versions": sorted({str(row.get("rubric_version")) for row in rows.values()
                                   if row.get("rubric_version")}),
    }
    if meta is not None:
        block["cue_mode"] = meta.get("cue_mode")
        block["invitation_mode"] = meta.get("invitation_mode")
        block["cue"] = meta.get("cue")
    return block


#: 论文里本线出现的两处：有原声/降噪配对的 script 批是感知表第五列，单一素材的 CT 批是服务任务表。
PAPER_PAIRED = ("tab:speaker-results", "Service Request Tracking (0–3)")
PAPER_SINGLE = ("tab:order-revision-results", "Summary (0–3)")


def _paper_spec(blocks):
    """按素材选论文表：任一家有降噪版就走配对口径。返回 `(columns, groups, table, note)`。"""
    order = ph.sort_suts([block["sut"] for block in blocks])
    blocks = sorted(blocks, key=lambda block: order.index(block["sut"]))
    if any(block["has_denoised"] for block in blocks):
        table, column = PAPER_PAIRED
        rows = [(ph.display_name(block["sut"]),
                 [ph.change_cell(block["original"]["mean"], block["denoised"]["mean"],
                                 "{:.2f}", "{:+.2f}")]) for block in blocks]
        pairs = "；".join(f"{ph.display_name(block['sut'])} {block['paired']['pairs']} / "
                         f"{_fmt_delta(block['paired']['delta'])}" for block in blocks)
        note = ("格子是 raw → denoised (change)：各条件只算有分数场次的均分，变化是两个条件均分之差，"
                f"不是配对增益。配对双有效 n / 平均 Δ：{pairs}。")
    else:
        table, column = PAPER_SINGLE
        rows = [(ph.display_name(block["sut"]), [_fmt(block["overall"]["mean"])])
                for block in blocks]
        note = "格子是有分数场次的均分（沉默不进分母）。"
    return [column], [(None, rows)], table, note


def _paper_lines(blocks):
    if not blocks:
        return []
    columns, groups, table, note = _paper_spec(blocks)
    return ph.render(columns, groups, table=table, note=note)


def _paper_payload(blocks):
    if not blocks:
        return None
    columns, groups, table, note = _paper_spec(blocks)
    return ph.payload(columns, groups, table=table, note=note)


def _header_lines(meta, run_dir):
    task = (meta or {}).get("task") or "complex_request"
    lines = [f"# 复杂会话评测：`{task}`", "",
             f"- run：`{Path(run_dir).name}`",
             f"- 报告格式：`{REPORT_VERSION}`（与 `complex_report.json` 的 `report_version` 同源）",
             f"- 均分口径：只算 `rating` 非空场次（**沉默不是 0 分**）；「记 0」列为把无回复按 0 分的对照",
             "- **原声与降噪是两批素材**（`_denoised` 后缀），分行读，不合成一行",
             "- 不跨家、不跨批求平均"]
    cue_mode = (meta or {}).get("cue_mode")
    if cue_mode == "audio":
        cue = (meta or {}).get("cue") or "media/prompt_cue/complex_summary_16k.wav"
        lines.append(f"- 邀请口径：`--cue-mode audio`（强制 `autonomous`），cue `{cue}`；"
                     "判分对象是 cue 话音结束之后的回复")
    lines.append("")
    return lines


def _overall_table(blocks):
    lines = ["## 总体对比", "",
             "| SUT | 判分 | 有效 | 无回复 | 均分 | 中位 | 记 0 均分 | 分数分布 |",
             "|---|---|---|---|---|---|---|---|"]
    for block in blocks:
        s = block["overall"]
        lines.append(f"| {block['sut']} | {s['n']} | {s['valid']} | {s['no_reply']} | "
                     f"{_fmt(s['mean'])} | {_fmt(s['median'], 4)} | {_fmt(s['mean_zero'])} | "
                     f"{_fmt_dist(s['dist'])} |")
    return lines


def _audio_table(blocks):
    lines = ["## 原声 vs 降噪（每家一行）", "",
             "| SUT | 原声 有效 | 原声 无回复 | 原声 均分 | 原声 记0 | "
             "降噪 有效 | 降噪 无回复 | 降噪 均分 | 降噪 记0 | 原声分布 | 降噪分布 |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for block in blocks:
        o, d = block["original"], block["denoised"]
        lines.append(
            f"| {block['sut']} | {o['valid']}/{o['n']} | {o['no_reply']} | {_fmt(o['mean'])} | "
            f"{_fmt(o['mean_zero'])} | {d['valid']}/{d['n']} | {d['no_reply']} | {_fmt(d['mean'])} | "
            f"{_fmt(d['mean_zero'])} | {_fmt_dist(o['dist'])} | {_fmt_dist(d['dist'])} |")
    return lines


def _paired_table(blocks):
    lines = ["## 配对比对（同一场原声 vs 降噪）", "",
             "| SUT | 双有效配对 | 降噪更好 | 降噪更差 | 持平 | 平均 Δ | "
             "双有效子集 原声均分 | 双有效子集 降噪均分 |",
             "|---|---|---|---|---|---|---|---|"]
    for block in blocks:
        p = block["paired"]
        lines.append(f"| {block['sut']} | {p['pairs']} | {p['better']} | {p['worse']} | "
                     f"{p['same']} | {_fmt_delta(p['delta'])} | {_fmt(p['mean_original'])} | "
                     f"{_fmt(p['mean_denoised'])} |")
    return lines


def verdict(block):
    """按配对数据判定该家降噪影响；样本不足时如实说。"""
    p = block["paired"]
    if p["pairs"] < MIN_PAIRED:
        return (f"双有效配对仅 {p['pairs']} 场，样本不足，不能据此判断降噪影响"
                f"（原声无回复 {block['original']['no_reply']}、"
                f"降噪无回复 {block['denoised']['no_reply']}）。")
    delta = p["delta"]
    if delta is None:
        return "无配对可得。"
    if delta >= DELTA_GAIN and p["better"] > p["worse"] * 2:
        label = "降噪有明确增益"
    elif delta <= -DELTA_GAIN and p["worse"] > p["better"] * 2:
        label = "降噪有负向影响"
    elif abs(delta) < DELTA_NONE:
        label = "降噪基本无影响"
    else:
        label = "方向不一致，增益/损失互相抵消"
    return (f"{label}（Δ {_fmt_delta(delta)}，更好 {p['better']} / 更差 {p['worse']} / "
            f"持平 {p['same']}）。")


def _verdict_lines(blocks):
    lines = ["", "## 结论（按上表自动判定）", ""]
    for block in blocks:
        lines.append(f"- **{block['sut']}**：{verdict(block)}")
    return lines


def render(run_dir, meta=None):
    """单个 run（可能有多家）→ 整份报告文本。只读 `003_judge`。"""
    run_dir = Path(run_dir)
    meta = meta or _read_json(run_dir / "_run" / "run_summary.json") or {}
    suts = [sut for sut in (meta.get("suts") or []) if sut not in ("all", "both", "none")]
    if not suts:
        judge = run_dir / "003_judge"
        suts = sorted(path.name for path in judge.iterdir() if path.is_dir()) if judge.is_dir() else []
    blocks = [summarize_run(run_dir, sut, meta=meta) for sut in suts]
    lines = _header_lines(meta, run_dir)
    if not blocks:
        lines += ["> 这一批没有产出任何判定。**空表不是 0 分**：没测与测得 0 分是两件事。", ""]
        return "\n".join(lines)
    lines += _paper_lines(blocks)
    lines += _overall_table(blocks) + [""]
    if any(block["has_denoised"] for block in blocks):
        lines += _audio_table(blocks) + [""]
        lines += _paired_table(blocks) + [""]
        lines += _verdict_lines(blocks)
    else:
        lines += ["> 本批没有降噪版素材，不做原声/降噪比对。", ""]
    return "\n".join(lines).rstrip() + "\n"


def write_run_report(run_dir, meta=None):
    """写 `<run>/_run/complex_report.md` 与 `complex_report.json`，返回 md 路径。"""
    run_dir = Path(run_dir)
    meta = meta or _read_json(run_dir / "_run" / "run_summary.json") or {}
    out_dir = run_dir / "_run"
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / "complex_report.md"
    md.write_text(render(run_dir, meta), encoding="utf-8")
    suts = [sut for sut in (meta.get("suts") or []) if sut not in ("all", "both", "none")]
    blocks = {sut: summarize_run(run_dir, sut, meta=meta) for sut in suts}
    payload = {"report_version": REPORT_VERSION, "suts": blocks,
               "paper_headline": _paper_payload(list(blocks.values()))}
    (out_dir / "complex_report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return md


def _batch_run_dirs(batch_dir):
    """批次下**复杂会话**的 run：按 `run_summary.json` 的 `task` 认，不靠目录名。

    同一个 `--batch` 里常混着别的剖面与别的评测线；不筛的话它们的判分会被当成终态汇总分
    进论文口径表（实测一家出现 6 行）。
    """
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return []
    return sorted(path for path in batch_dir.iterdir()
                  if path.is_dir() and _is_run_dir(path)
                  and (_read_json(path / "_run" / "run_summary.json") or {}).get("task")
                  == "complex_request")


def _is_run_dir(path):
    return (Path(path) / "_run" / "run_summary.json").is_file()


def _blocks_of(path, runs=None):
    """一段的目标（批次目录或单个 run）→ 各家判定块。run 目录与批次目录都认。"""
    path = Path(path)
    if _is_run_dir(path) and not _batch_run_dirs(path):
        meta = _read_json(path / "_run" / "run_summary.json") or {}
        return [summarize_run(path, sut, meta=meta)
                for sut in meta.get("suts") or [] if sut not in ("all", "both", "none")]
    blocks = []
    for run in (runs if runs is not None else _batch_run_dirs(path)):
        meta = _read_json(Path(run) / "_run" / "run_summary.json") or {}
        for sut in meta.get("suts") or []:
            if sut in ("all", "both", "none"):
                continue
            blocks.append(summarize_run(run, sut, meta=meta))
    return blocks


def _section_lines(label, path, runs=None):
    lines = [f"- 目标：`{Path(path)}`", ""]
    blocks = _blocks_of(path, runs=runs)
    if not blocks:
        return lines + ["> 这一段没有可用判定（未判分或全部失败）。**空表不是 0 分**。", ""]
    lines += _overall_table(blocks) + [""]
    if any(block["has_denoised"] for block in blocks):
        lines += _audio_table(blocks) + [""]
        lines += _paired_table(blocks) + [""]
        lines += _verdict_lines(blocks) + [""]
    else:
        lines += ["> 本段没有降噪版素材，不做原声/降噪比对。", ""]
    return lines


def render_sections(sections, title="复杂会话评测报告"):
    """正式报告：**分段形式**，每段一个批次或一个 run，无论跨不跨 run。

    `sections` 是 `[(小标题, 批次目录或 run 目录)]`。**每段独立成表，不跨段平均**：
    不同段的素材不同，绝对分不可跨段并排。
    """
    lines = [f"# {title}", "",
             f"- 报告格式：`{REPORT_VERSION}`",
             f"- 段数：{len(sections)}（**每段素材不同，绝对分不可跨段并排**）",
             "- 均分只算 `rating` 非空场次（**沉默不是 0 分**）；「记 0」列为对照",
             "- 原声 / 降噪分行读，不合成一行；不跨家求平均",
             ""]
    # 论文口径放在文档顶部；多段时每段按自己的素材各出一张（段素材不同，列也可能不同）
    paper = []
    for index, (label, path) in enumerate(sections, start=1):
        part = _paper_lines(_blocks_of(path))[2:]
        if part:
            paper += ([f"### {index}. {label}", ""] if len(sections) > 1 else []) + part
    if paper:
        lines += ["## 论文口径", ""] + paper
    for index, (label, path) in enumerate(sections, start=1):
        lines += [f"## {index}. {label}", ""]
        lines += _section_lines(label, path)
    return "\n".join(lines).rstrip() + "\n"


def render_batch(batch_dir, runs=None):
    """单批次 → 正式分段报告（一段）。与多段报告同一种版式。"""
    return render_sections([(Path(batch_dir).name, batch_dir)])


def _sections_payload(sections):
    parts = [(label, path, _blocks_of(path)) for label, path in sections]
    return {"sections": [{"label": label, "path": str(path), "blocks": blocks}
                         for label, path, blocks in parts],
            "paper_headline": [{"label": label, **_paper_payload(blocks)}
                               for label, _, blocks in parts if blocks]}


def write_batch_report(batch_dir, runs=None):
    """写 `<批次>/_reports/COMPLEX_REPORT.{md,json}`，返回 md 路径；没有 run 时返回 None。"""
    batch_dir = Path(batch_dir)
    if runs is None:
        runs = _batch_run_dirs(batch_dir)
    if not runs:
        return None
    sections = [(batch_dir.name, batch_dir)]
    return write_batch_files(batch_dir, "COMPLEX", render_sections(sections),
                             _sections_payload(sections), report_version=REPORT_VERSION)


def write_sections_report(sections, path, title="复杂会话评测报告"):
    """把多段正式报告写到显式路径（md），旁边写同名 json，返回 md 路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_sections(sections, title=title), encoding="utf-8")
    target.with_suffix(".json").write_text(
        dumps_json({**_sections_payload(sections), "title": title,
                    "report_version": REPORT_VERSION}), encoding="utf-8")
    return target


def main(argv=None) -> int:
    """`python3 -m agibot.workflows.scene_response_bench.complex_report <目标> [<目标> …]`。

    目标可以是批次目录，也可以是单个 run 目录，可以给多个；**统一产出分段形式的正式报告**
    （一段一个目标，不跨段平均）。默认写盘：

    - 单个批次 → `<批次>/_reports/COMPLEX_REPORT.{md,json}`
    - 单个 run → `<run>/_run/complex_report.{md,json}`（与判分收尾写的是同一份）
    - 多个目标 → 公共父目录下的 `_reports/COMPLEX_REPORT.{md,json}`；公共父目录是 `output/`
      根目录时报错，要求显式 `--out`（跨批次汇总不往根目录堆）

    `--label` 与目标一一对应（不给就用目录名）；`--out` 覆盖输出路径；`--stdout` 只预览。
    """
    import argparse
    import sys

    from agibot.workflows._shared.batch_report import default_out_dir

    parser = argparse.ArgumentParser(
        prog="python3 -m agibot.workflows.scene_response_bench.complex_report",
        description="据已有判定重出复杂会话报告（零模型调用）")
    parser.add_argument("targets", nargs="+", help="批次目录或 run 目录，可给多个")
    parser.add_argument("--label", action="append", default=None,
                        help="段标题，与目标一一对应；不给就用目录名")
    parser.add_argument("--title", default="复杂会话评测报告")
    parser.add_argument("--out", help="显式输出路径；不给就写到标准位置")
    parser.add_argument("--stdout", action="store_true", help="只打到 stdout，不落盘")
    args = parser.parse_args(argv)

    targets = [Path(item) for item in args.targets]
    for target in targets:
        if not target.is_dir():
            print(f"目录不存在：{target}", file=sys.stderr)
            return 2
    labels = args.label or []
    if labels and len(labels) != len(targets):
        print(f"--label 给了 {len(labels)} 个，但目标有 {len(targets)} 个", file=sys.stderr)
        return 2
    sections = [(labels[index] if labels else target.name, target)
                for index, target in enumerate(targets)]
    if args.stdout:
        sys.stdout.write(render_sections(sections, title=args.title))
        return 0
    if args.out:
        out = write_sections_report(sections, args.out, title=args.title)
    elif len(targets) == 1 and _is_run_dir(targets[0]) and not _batch_run_dirs(targets[0]):
        out = write_run_report(targets[0])
    else:
        out_dir = targets[0] / "_reports" if len(targets) == 1 else default_out_dir(targets)
        if out_dir is None:
            print("多个目标的公共父目录是 output/ 根目录：请用 --out 指定输出路径",
                  file=sys.stderr)
            return 2
        out = write_sections_report(sections, out_dir / "COMPLEX_REPORT.md", title=args.title)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
