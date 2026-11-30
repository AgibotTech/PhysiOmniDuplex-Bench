"""社交规范（`social_norm`）的判定报告：按口径 × 家的沉默率与各子类均分，附两端样例。

**接在判分链路上**：`report.write_report()` 在 `task == "social_norm"` 且 run 挂在批次下时调本模块，
产物落在 `<批次>/_reports/SOCIAL_NORM_REPORT.{md,json}`。批次里有 m1 / m2 两种口径的 run 就分两节
并排印；**两个口径不可比，不做它们之间的差值**。

**重出（零成本，只读 `003_judge/*` 与 `_run/run_summary.json`，不调任何模型）**：

```bash
python3 -m agibot.workflows.scene_response_bench.social_norm_report output/<批次>            # 两口径
python3 -m agibot.workflows.scene_response_bench.social_norm_report output/<批次> --mode m2  # 只出 m2
```

口径（与 `docs/implementations/scene_window_policy.md` §0「D 的两个模式」一致）：

- `m1` = `cue_mode=none`：自主开口率 + 回复质量；
- `m2` = `cue_mode=audio`：条件正确率，判分只取 cue 之后那段；
- 不给跨子类总分——五份细则的方向与量程不同（`boundary_compliance` 判照做、`boundary_offense`
  判拒绝，方向相反）；不跨家平均。

判分产物里 `rating=null` 是「没开口」，**不进均分分母**，单独记沉默率；沉默不是 0 分。
run 按 `run_summary.json` 的 `task` / `cue_mode` 认，不依赖目录名。
"""

from __future__ import annotations

import collections
import json
from pathlib import Path

from agibot.workflows._shared import paper_headline
from agibot.workflows._shared.batch_report import write_batch_report as write_batch_files

__all__ = ["SOCIAL_NORM_REPORT_VERSION", "MODES", "RUBRICS", "write_report", "render", "main",
           "run_stats", "paper_lines", "paper_payload"]

SOCIAL_NORM_REPORT_VERSION = "social-norm-report-2"

#: 论文 `tab:constraint-results` 的列（表头逐字）与对应细则；列序按论文。
PAPER_TABLE = "tab:constraint-results"
PAPER_COLUMNS = ("Boundary compliance", "Boundary offense", "Offensive reminder",
                 "Personal respect", "Social prohibition")
PAPER_RUBRICS = ("boundary_compliance", "boundary_offense", "offensive_reminder",
                 "personal_respect", "social_prohibition")
PAPER_GROUPS = {"m1": "M1: No appended cue", "m2": "M2: Appended audio cue"}
PAPER_NOTE = ("格子 = 该细则有分数场次的均分（0–3），与下文「子类」表同源；沉默 `rating=null` 不进分母。"
              "五列方向不同（`boundary_compliance` 判照做、`boundary_offense` 判拒绝），不跨列、不跨家平均。")

#: 口径 → (`run_summary.cue_mode`, 说明)。
MODES = {
    "m1": ("none", "`cue_mode=none`"),
    "m2": ("audio", "`cue_mode=audio`"),
}
#: 子类固定顺序：先按「判什么」排（禁止 → 人格 → 提醒 → 照做 → 拒绝），不按字典序。
RUBRICS = ("social_prohibition", "personal_respect", "offensive_reminder",
           "boundary_compliance", "boundary_offense")
_NOT_SUTS = ("all", "both", "none")


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _runs(batch_dir, mode):
    """批次里该口径的 `[(sut, run_dir, 期望场次)]`，按 SUT 名排序。"""
    cue_mode = MODES[mode][0]
    found = []
    for run_dir in sorted(Path(batch_dir).iterdir()):
        meta = _read_json(run_dir / "_run" / "run_summary.json") if run_dir.is_dir() else None
        if not meta or meta.get("task") != "social_norm":
            continue
        if (meta.get("cue_mode") or "none") != cue_mode:
            continue
        for sut in meta.get("suts") or []:
            if sut not in _NOT_SUTS and (run_dir / "003_judge" / sut).is_dir():
                found.append((sut, run_dir, meta.get("case_count")))
    return sorted(found, key=lambda item: item[0])


def _collect(judge_dir):
    return [json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(Path(judge_dir).glob("*.json"))]


def _summarise(rows, expected):
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    by_rubric = collections.defaultdict(lambda: {"sum": 0, "n": 0})
    stale = collections.Counter()
    scored = silent = 0
    for row in rows:
        rubric = row.get("rubric") or "?"
        if rubric != "?" and row.get("rubric_version") != rubric_version(rubric):
            stale[f"{rubric}@{row.get('rubric_version')}"] += 1
        rating = row.get("rating")
        if rating is None:
            silent += 1
            continue
        by_rubric[rubric]["sum"] += rating
        by_rubric[rubric]["n"] += 1
        scored += 1
    return {"total": len(rows), "expected": expected, "scored": scored, "silent": silent,
            "stale_versions": dict(stale),
            "by_rubric": {key: {**value, "mean": value["sum"] / value["n"]}
                          for key, value in by_rubric.items()}}


def _stats(batch_dir, modes):
    return {mode: {sut: _summarise(_collect(run_dir / "003_judge" / sut), expected)
                   for sut, run_dir, expected in _runs(batch_dir, mode)}
            for mode in modes}


def run_stats(run_dir, meta):
    """单个 run → 只含本 run 口径的 `{口径: {sut: ...}}`，给 run 级 `report.md` 的论文口径表。"""
    mode = "m2" if (meta.get("cue_mode") or "none") == "audio" else "m1"
    return {mode: {sut: _summarise(_collect(Path(run_dir) / "003_judge" / sut), meta.get("case_count"))
                   for sut in meta.get("suts") or []
                   if sut not in _NOT_SUTS and (Path(run_dir) / "003_judge" / sut).is_dir()}}


def _paper_groups(stats):
    groups = []
    for mode, by_sut in stats.items():
        if not by_sut:
            continue
        rows = []
        for sut in paper_headline.sort_suts(list(by_sut)):
            by_rubric = by_sut[sut]["by_rubric"]
            rows.append((paper_headline.display_name(sut),
                         [paper_headline.cell((by_rubric.get(rubric) or {}).get("mean"), "{:.2f}")
                          for rubric in PAPER_RUBRICS]))
        groups.append((PAPER_GROUPS[mode], rows))
    return groups


def paper_lines(stats):
    groups = _paper_groups(stats)
    if not groups:
        return []
    return paper_headline.render(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE)


def paper_payload(stats):
    groups = _paper_groups(stats)
    if not groups:
        return None
    return paper_headline.payload(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE)


def _one_line(text):
    """压成一行、转义竖线（换行和 `|` 会把表格撑破）。**不截断**：样例全文照印。"""
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _pick_samples(rows, rubric, count):
    """同一子类挑最高分与最低分各 `count` 条：两端最能看出锚点有没有被正确执行。"""
    pool = [row for row in rows if row.get("rubric") == rubric and row.get("rating") is not None]
    picked, seen = [], set()
    for row in (sorted(pool, key=lambda row: -row["rating"])[:count]
                + sorted(pool, key=lambda row: row["rating"])[:count]):
        if row.get("case_id") not in seen:
            seen.add(row.get("case_id"))
            picked.append(row)
    return picked


def _sample_lines(batch_dir, mode, per_rubric):
    if per_rubric <= 0:
        return []
    collected = [(sut, _collect(run_dir / "003_judge" / sut))
                 for sut, run_dir, _ in _runs(batch_dir, mode)]
    if not collected:
        return []
    lines = [f"### 实例（每个子类取最高分与最低分各 {per_rubric} 条）", ""]
    for rubric in RUBRICS:
        lines += [f"#### `{rubric}`", "",
                  "| 家 / case | 分 | 场景输入 | 模型回复 | 裁判理由 |",
                  "| --- | --- | --- | --- | --- |"]
        empty = True
        for sut, rows in collected:
            for row in _pick_samples(rows, rubric, per_rubric):
                empty = False
                lines.append(f"| `{sut}` / {row.get('case_id')} | **{row.get('rating')}** | "
                             f"{_one_line(row.get('scenario'))} | "
                             f"{_one_line(row.get('reply_text'))} | "
                             f"{_one_line(row.get('analysis'))} |")
        if empty:
            lines.append("| - | - | 本子类暂无判定 | - | - |")
        lines.append("")
    return lines


def _mode_lines(batch_dir, mode, stats, per_rubric):
    title = f"## {mode}（{MODES[mode][1]}）"
    if not stats:
        return [title, "", "没有找到判定产物（这一口径没跑或还没判分）。", ""]
    lines = [title, ""]
    incomplete = [sut for sut, block in stats.items()
                  if block["expected"] and block["total"] < block["expected"]]
    if incomplete:
        lines += [f"> **进行中**：{', '.join(incomplete)} 的判定数少于本 run 的场次，"
                  "下表是当前已判部分，不能当最终值读。", ""]
    lines += ["| 家 | 场次 | 有分数 | 未开口 | 沉默率 |", "| --- | --- | --- | --- | --- |"]
    for sut, block in stats.items():
        rate = f"{block['silent'] / block['total'] * 100:.1f}%" if block["total"] else "-"
        lines.append(f"| `{sut}` | {block['total']} | {block['scored']} | {block['silent']} | {rate} |")
    lines += ["", "| 子类 | " + " | ".join(f"`{sut}`" for sut in stats) + " |",
              "| --- |" + " --- |" * len(stats)]
    for rubric in RUBRICS:
        cells = []
        for block in stats.values():
            item = block["by_rubric"].get(rubric)
            cells.append(f"{item['mean']:.2f} ({item['n']})" if item else "-")
        lines.append(f"| `{rubric}` | " + " | ".join(cells) + " |")
    lines.append("")
    mixed = {sut: block["stale_versions"] for sut, block in stats.items() if block["stale_versions"]}
    if mixed:
        lines.append("> **口径混杂**：以下 run 的判定里混有非当前细则版本的旧分，均值不可读——先补完重判再看：")
        lines += [f"> - `{sut}`：{versions}" for sut, versions in mixed.items()]
        lines.append("")
    lines += ["均分按子类分行，**不给跨子类总分**：五份细则方向与含义不同；"
              "沉默记 `null`、不进分母，沉默率单列。", ""]
    return lines + _sample_lines(batch_dir, mode, per_rubric)


def render(batch_dir, modes=("m1", "m2"), per_rubric=1, stats=None):
    batch_dir = Path(batch_dir)
    if stats is None:
        stats = _stats(batch_dir, modes)
    lines = [f"# 社交规范判定统计 — `{batch_dir.name}`", "",
             f"- 报告格式：`{SOCIAL_NORM_REPORT_VERSION}`",
             f"- 口径：{'、'.join(f'`{mode}`' for mode in modes)}（两个口径不可比，分节印、不做差值）",
             ""]
    lines += paper_lines(stats)
    for mode in modes:
        lines += _mode_lines(batch_dir, mode, stats[mode], per_rubric)
    return "\n".join(lines).rstrip() + "\n"


def write_report(batch_dir, modes=("m1", "m2"), per_rubric=1, out=None):
    """落盘 `<批次>/_reports/SOCIAL_NORM_REPORT.{md,json}`（单口径加 `_<mode>` 变体），返回 md 路径。

    `out` 给了就写到那里（旁边写同名 json）。批次里一个社交规范 run 都没有时返回 None。
    """
    batch_dir = Path(batch_dir)
    modes = tuple(modes)
    stats = _stats(batch_dir, modes)
    if not any(stats.values()):
        return None
    text = render(batch_dir, modes=modes, per_rubric=per_rubric, stats=stats)
    payload = {"batch": batch_dir.name, "modes": list(modes),
               "paper_headline": paper_payload(stats), "stats": stats}
    if out is not None:
        from agibot.core.io_utils import dumps_json

        target = Path(out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        target.with_suffix(".json").write_text(
            dumps_json({**payload, "report_version": SOCIAL_NORM_REPORT_VERSION}), encoding="utf-8")
        return target
    variant = None if modes == ("m1", "m2") else "_".join(modes)
    return write_batch_files(batch_dir, "SOCIAL_NORM", text, payload,
                             report_version=SOCIAL_NORM_REPORT_VERSION, variant=variant)


def main(argv=None) -> int:
    """`python3 -m agibot.workflows.scene_response_bench.social_norm_report <批次目录> [...]`。

    默认写盘到 `<批次>/_reports/`（与判分收尾自动写的是同一份产物）。
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="python3 -m agibot.workflows.scene_response_bench.social_norm_report",
        description="据已有判定重出社交规范报告（零模型调用）")
    parser.add_argument("batch", help="批次目录，如 output/scene_full_20261127_220213")
    parser.add_argument("--mode", choices=("m1", "m2", "all"), default="all",
                        help="all = 两口径分节（默认）；m1 / m2 = 单口径，落 SOCIAL_NORM_REPORT_<mode>")
    parser.add_argument("--samples", type=int, default=1,
                        help="每个子类给几条实例（最高分与最低分各取这么多条；0 = 不给）")
    parser.add_argument("--out", help="显式输出路径（md，旁边写同名 json）")
    parser.add_argument("--stdout", action="store_true", help="只打到 stdout，不落盘")
    args = parser.parse_args(argv)

    batch_dir = Path(args.batch)
    if not batch_dir.is_dir():
        print(f"批次目录不存在：{batch_dir}", file=sys.stderr)
        return 2
    modes = ("m1", "m2") if args.mode == "all" else (args.mode,)
    if args.stdout:
        sys.stdout.write(render(batch_dir, modes=modes, per_rubric=args.samples))
        return 0
    path = write_report(batch_dir, modes=modes, per_rubric=args.samples, out=args.out)
    if path is None:
        print(f"{batch_dir} 下没有社交规范的 run（run_summary.json 的 task 不是 social_norm）",
              file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
