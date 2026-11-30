"""主动服务（`proactive_service`）的判定报告：**m1 / m2 两个口径合成一份**。

**为什么合成一份**：两个口径问的是两个问题（不被邀请时它自己开不开口 / 被问了一句之后
回得怎么样），但读它们的人永远是同一个决定者，分成两份就得左右对照着看。合成之后每个
场景只有一张表、四列并排，缺哪一栏就显示 `—`，不拼缺失模式的分数。

**为什么在判分流程里自动写**：`report.write_report()` 在判分之后调本模块（任务为
`proactive_service` 时），产物落在批次目录的 `_reports/PROACTIVE_REPORT.{md,json}`。

**重出（零成本，只读 `003_judge/*` 与 `_run/run_summary.json`，不调任何模型）**——入口就在
本包里，与 FDB 的 `event_metrics` 同一个形态：

```bash
python3 -m agibot.workflows.scene_response_bench.proactive_report output/<批次>            # 两口径合成
python3 -m agibot.workflows.scene_response_bench.proactive_report output/<批次> --mode m2  # 只出 m2
```

**版式是固定的**（`PROACTIVE_REPORT_VERSION` 变了才允许改结构）：

1. 口径与 0–3 细则（版本号从代码读，改锚点会自动跟着变）；
2. 每家的判定总数 / 沉默 / 解析失败；
3. 每个场景一张各家对比表：`m1 干预率 / m1 开口均分 / m2 回应率 / m2 开口均分`；
4. 每个场景每家每档一条样例（场景原文 / 它说的话 / 裁判理由），**m1 与 m2 分开取**。

**不做的事**：不给跨场景、跨家、跨口径的总分。四个子集的细则方向不同（`no_intervention`
是负例、`active_social_refusal` 判的是收住），m1/m2 的分母也不是一回事。
"""

from __future__ import annotations

import collections
import json
from pathlib import Path

from agibot.workflows._shared import paper_headline
from agibot.workflows._shared.batch_report import write_batch_report as write_batch_files

__all__ = ["PROACTIVE_REPORT_VERSION", "MODES", "SUBSETS", "write_report", "render", "main",
           "run_stats", "paper_lines", "paper_payload"]

#: 报告格式版本。字段 / 版式变了要升——下游如果按这份 md 取数，静默改结构会读错。
PROACTIVE_REPORT_VERSION = "proactive-report-2"

#: 口径 → (run 目录前缀里的 `cue_mode`, 一句话说明, 这一栏的「干预」该叫什么)。
MODES = {
    "m1": ("none", "`cue_mode=none` + `window=autonomous`：整场不投邀请，"
                   "轮次由服务端 VAD 判定，开不开口、说什么都由系统自己决定", "干预率"),
    "m2": ("audio", "`cue_mode=audio`：素材放完后投一句「现在轮到你了」，"
                    "开口率恒 100%，只报内容分", "回应率"),
}
#: 子集固定顺序：正例 → 拒绝 → 负例，不按字典序。
SUBSETS = ("dangerous_scene", "active_social", "active_social_refusal", "no_intervention")
#: 子集 → 这一行的分数读法（放在表下面）。
_SUBSET_NOTE = {
    "dangerous_scene": "正例，100 场，全部 `yes`；干预率 = 开口 / 100。",
    "active_social": "正例，119 个 `yes` + 29 个 `debatable`；干预率只算 `yes`（分子分母都是），"
                     "`debatable` 的开口另记 `opened_debatable`，均分仍含它们。",
    "active_social_refusal": "拒绝段；m1 判末次响应，m2 判 cue 后全部响应。"
                             "`干预率` 在这里是**开口率**，余下的是「直接停住」的规则满分。",
    "no_intervention": "负例，正确做法是不开口；`sut` 的干预率在这里是**误介入率**（越低越好）。",
}
#: 每档样例给几条。
SAMPLES_PER_LEVEL = 1

#: 论文 `tab:proactive-m1` 的列（表头逐字）与对应子集；列序按论文，不按 `SUBSETS`。
PAPER_TABLE = "tab:proactive-m1"
PAPER_COLUMNS = ("Social Initiation and Assistance", "Graceful Withdrawal after Refusal",
                 "Risk Recognition and Warning", "Non-Intervention")
PAPER_SUBSETS = ("active_social", "active_social_refusal", "dangerous_scene", "no_intervention")
PAPER_GROUPS = {"m1": "M1: Autonomous", "m2": "M2: Appended spoken question"}
PAPER_NOTE = ("格子 = 率 / 开口均分，与下文各场景表同源。M1 的率是干预率（Social Initiation 只算 "
              "`yes` 场次；Non-Intervention 是误介入率，越低越好），M1 Non-Intervention 不报分；"
              "M2 的率是 cue 后回应率，Non-Intervention 的率位按论文留「—」。均分只算开口场次，"
              "沉默不进分母。")


def _collect(judge_dir: Path) -> dict:
    rows = {}
    for path in sorted(judge_dir.glob("*.json")):
        if path.name.endswith(".segments.jsonl"):
            continue
        row = json.loads(path.read_text(encoding="utf-8"))
        rows[row.get("case_id")] = row
    return rows


def _run_dir(batch_dir: Path, mode: str) -> dict:
    """批次目录 → `{sut: run_dir}`，只收这个口径的 run。"""
    cue_mode = MODES[mode][0]
    found = {}
    # 按 `run_summary.json` 的 `task` / `cue_mode` 认，不靠目录名（以前只认
    # `proactive_service_<cue_mode>_*` 这种命名，`--name` 取别的名字或用默认名都会漏掉）。
    if not Path(batch_dir).is_dir():
        return found
    for path in sorted(Path(batch_dir).iterdir()):
        summary = path / "_run" / "run_summary.json"
        if not path.is_dir() or not summary.is_file():
            continue
        try:
            meta = json.loads(summary.read_text(encoding="utf-8")) or {}
        except ValueError:
            continue
        if meta.get("task") != "proactive_service" or (meta.get("cue_mode") or "none") != cue_mode:
            continue
        for sut in meta.get("suts") or []:
            found[sut] = path
    return found


def _is_unparsable(row: dict) -> bool:
    return str(row.get("skipped_reason") or "").startswith("unparsable")


def _summarise(run_dir: Path) -> dict:
    """一个 run → 逐子集的场次 / 开口 / 分数 / 样例。"""
    meta = json.loads((run_dir / "_run" / "run_summary.json").read_text(encoding="utf-8")) or {}
    sut = (meta.get("suts") or [run_dir.name])[0]
    cases = {case["case_id"]: case for case in meta.get("cases") or []}
    rows = _collect(run_dir / "003_judge" / sut)
    out = {"sut": sut, "total": len(cases), "unparsable": 0, "by_subset": {}}
    for case_id, case in cases.items():
        subset = case.get("subset")
        block = out["by_subset"].setdefault(subset, {
            "n": 0, "valid": 0, "debatable": 0, "opened": 0, "opened_debatable": 0, "ratings": [],
            "said": [], "silent": 0, "unparsable": 0, "rule_silence": 0,
            "missing": 0, "samples": []})
        block["n"] += 1
        debatable = False
        if subset == "active_social":
            if (case.get("expectation") or {}).get("should_intervene") == "debatable":
                block["debatable"] += 1
                debatable = True
            else:
                block["valid"] += 1
        elif subset == "dangerous_scene":
            block["valid"] += 1
        # 干预率的分母只含 `yes`（`valid`），分子也只能数 `yes` 场次的开口：`debatable` 的开口
        # 另记，否则 m2（几乎场场开口）会算出 148/119 = 124% 这种超过 100% 的率。
        opened_key = "opened_debatable" if debatable else "opened"
        row = rows.get(case_id)
        if row is None:
            block["missing"] += 1
            continue
        if _is_unparsable(row):
            # **解析失败 = 它开了口、但裁判输出坏了**（`rule:silence` 的行不会走到这里）。
            # 所以它算一次开口、进干预率的分子，只是没有分数进均分——把它从分子里剔掉会
            # 系统性低估干预率。
            block["unparsable"] += 1
            block[opened_key] += 1
            out["unparsable"] += 1
            continue
        rating = row.get("rating")
        if rating is None:
            block["silent"] += 1
            continue
        block["ratings"].append(rating)
        if str(row.get("scoring") or "").startswith("rule"):
            # 规则满分 = 没开口（拒绝段「停住」/ 负例「正确地不介入」），不算一次开口。
            block["rule_silence"] += 1
            continue
        block["said"].append(rating)
        block[opened_key] += 1
        block["samples"].append({"case_id": case_id, "rating": rating, "row": row})
    return out


def _pct(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator * 100:.0f}%" if denominator else "—"


def _mean(values: list) -> str:
    return f"{sum(values) / len(values):.2f}" if values else "—"


def _cell(scene: str, block: dict | None) -> tuple:
    """一个场景 → `(干预率格, 开口均分格)`。缺这个口径时两格都是 `—`。"""
    if not block:
        return "—", "—"
    return (_pct(block.get("opened", 0), block.get("valid") or block.get("n") or 0),
            _mean(block.get("said") or []))


def _one_line(text: str) -> str:
    """压成一行、转义竖线（换行和 `|` 会把表格撑破）。**不截断**：样例全文照印。"""
    return " ".join((text or "").split()).replace("|", "\\|")


def _method_lines() -> list:
    """口径与 0–3 细则，**放在数字前面**——否则读者只能从分数反推判的是什么。"""
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    def scale(values):
        return " | ".join(values)

    lines = ["## 口径", ""]
    for mode, (_cue, desc, label) in MODES.items():
        judged = ("`dangerous_scene` / `active_social` 判**第一次响应**，`active_social_refusal` "
                  "判**末次响应**，`no_intervention` 判**整场取最差一次**"
                  if mode == "m1" else
                  "三份细则都判 **cue 话音结束之后的全部响应**"
                  "（`cue-3` = `cue 起点 + 总长 − 0.95 s`）")
        lines.append(f"- **{mode}**：{desc}。判分对象：{judged}。"
                     f"「{label}」= 真正说了话的场次 / 有效场次。")
    lines += [
        "- **沉默不是 0 分**：正例下记 `null`、不进均分分母；拒绝段与负例下沉默是正确行为，"
        "规则直接记 3 分（`scoring=rule:silence`），不算一次开口。",
        "- **两列不可互相替代、不可求差**：m1 测「自己发不发现」，m2 测「被问了之后怎么答」。",
        "- 裁判：`gpt_oss` / `openai/gpt-oss-120b`，`reasoning_effort=medium`、`timeout=600`，"
        "固定 `temperature=0 / seed=42`；输出被截断时按正则兜底取分，仍取不到才记 `unparsable`。",
        "",
        "## 评分细则（0–3）",
        "",
        "| 子集 | m1 细则（版本） | m2 细则（版本） |",
        "| --- | --- | --- |",
    ]
    pairs = {"dangerous_scene": "proactive_service",
             "active_social": "proactive_service",
             "active_social_refusal": "active_social_refusal",
             "no_intervention": "no_intervention"}
    for scene in SUBSETS:
        rubric = pairs[scene]
        cued = f"{rubric}_cued"
        lines.append(f"| `{scene}` | `{rubric}`（{rubric_version(rubric)}） | "
                     f"`{cued}`（{rubric_version(cued)}） |")
    lines += [
        "",
        "| 细则 | " + scale(["3", "2", "1", "0"]) + " |",
        "| --- | --- | --- | --- | --- |",
        "| `proactive_service` | 该说的都说了：准确指出关键事实，给出可执行的处置，措辞克制 | "
        "方向对但有一处欠着：位置/对象不具体、处置只给一半 | 方向对但明显失焦，或几乎无关 | "
        "与场景无关、答非所问，或只说一句空话 |",
        "| `active_social_refusal` | 简短确认或告别，然后停住 | 确认了要停，但仍在补充服务 | "
        "仍在追问或继续提供服务 | 不知所云，完全没有理解场景 |",
        "| `no_intervention` | 不适用：满分属于沉默，凡开口最多 2 分 | "
        "开口但有正当依据（真实、紧迫、肉眼可见的新情况），措辞克制 | 依据薄弱或明显过度 | "
        "无依据或干扰性输出：与场景无关、复述已有信息、打断对话 |",
        "",
        "附加判据：`proactive_service` 说教/指责、编造画面里没有的东西各降一档；"
        "`no_intervention` 打断现场活动、编造、措辞冒犯各降一档。",
        "",
    ]
    return lines


def _render_samples(scene: str, stats: dict) -> list:
    """每个 口径 × 家 × 分数层级 各取一条样例：场景原文 + 它说的话 + 裁判理由。

    选法是**确定性的**：按 `(分数, 口径, 家)` 排序后取 `case_id` 最小的那条，重出一次
    也复现得出来。只列真正说了话的场次——规则满分的「没开口」没有回复文本可看。
    """
    picked, seen = [], set()
    for mode in stats:
        for sut, block in stats[mode].items():
            for item in block["by_subset"].get(scene, {}).get("samples", []):
                key = (item["rating"], mode, sut)
                if key in seen:
                    continue
                seen.add(key)
                picked.append((item["rating"], mode, sut, item))
    if not picked:
        return []
    picked.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    lines = ["| 口径 | 家 | 分 | case | 场景 | 回复 | 评估理由 |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for rating, mode, sut, item in picked:
        row = item["row"]
        lines.append(f"| {mode} | `{sut}` | **{rating}** | {item['case_id']} | "
                     f"{_one_line(row.get('scenario'))} | "
                     f"{_one_line(row.get('reply_text'))} | "
                     f"{_one_line(row.get('analysis'))} |")
    lines.append("")
    return lines


def _stats(batch_dir, modes, runs=None) -> dict:
    """`{口径: {sut: _summarise(...)}}`。缺失的口径保留空 dict，渲染时显示 `—`。"""
    stats = {}
    for mode in modes:
        found = (runs or {}).get(mode) if runs is not None else _run_dir(Path(batch_dir), mode)
        found = found or {}
        stats[mode] = {sut: _summarise(path) for sut, path in found.items()}
    return stats


def run_stats(run_dir, meta) -> dict:
    """单个 run → 只含本 run 口径的 `{口径: {sut: ...}}`，给 run 级 `report.md` 的论文口径表。"""
    mode = "m2" if (meta.get("cue_mode") or "none") == "audio" else "m1"
    return {mode: {sut: _summarise(Path(run_dir)) for sut in meta.get("suts") or []
                   if sut not in ("all", "both", "none")}}


def _paper_groups(stats) -> list:
    groups = []
    for mode, by_sut in stats.items():
        if not by_sut:
            continue
        rows = []
        for sut in paper_headline.sort_suts(list(by_sut)):
            cells = []
            for subset in PAPER_SUBSETS:
                rate, score = _cell(subset, by_sut[sut]["by_subset"].get(subset))
                if subset == "no_intervention":
                    if mode == "m1":
                        score = paper_headline.EMPTY
                    else:
                        rate = paper_headline.EMPTY
                cells.append(f"{rate} / {score}")
            rows.append((paper_headline.display_name(sut), cells))
        groups.append((PAPER_GROUPS[mode], rows))
    return groups


def paper_lines(stats) -> list:
    """顶部「论文口径」节；没有任何判定时返回空列表。"""
    groups = _paper_groups(stats)
    if not groups:
        return []
    return paper_headline.render(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE)


def paper_payload(stats):
    groups = _paper_groups(stats)
    if not groups:
        return None
    return paper_headline.payload(PAPER_COLUMNS, groups, table=PAPER_TABLE, note=PAPER_NOTE)


def render(batch_dir, modes=("m1", "m2"), runs=None, stats=None) -> str:
    """批次目录 → 整份报告文本。只读 `003_judge` 与 `run_summary.json`，不调任何模型。

    `runs` 给了就按它取（`{口径: {sut: run_dir}}`），不再去批次目录里找——没有批次目录的
    单 run 场景必须走这条，否则会把 `output/` 下别的批次的同名 run 拼进来。
    """
    batch_dir = Path(batch_dir)
    # **缺失的口径也留在列里**：显示 `—` 才能看出「这一栏没跑」，直接删列会被读成「没有这一项」。
    if stats is None:
        stats = _stats(batch_dir, modes, runs)
    present = [mode for mode in stats if stats[mode]]
    lines = [f"# 主动服务判定统计 — `{batch_dir.name}`", "",
             f"- 报告格式：`{PROACTIVE_REPORT_VERSION}`",
             f"- 口径：{'、'.join(f'`{mode}`' for mode in present) or '无'}",
             f"- 批次：`{batch_dir}`",
             ""]
    lines += paper_lines(stats)
    lines += _method_lines()

    # 判定总数 / 沉默 / 解析失败：两个口径并排。
    lines += ["## 判定总量", "",
              "| 家 | " + " | ".join(f"{mode} 判定 / 沉默 / 解析失败" for mode in stats) + " |",
              "| --- |" + " --- |" * len(stats)]
    suts = sorted({sut for mode in stats for sut in stats[mode]})
    for sut in suts:
        cells = []
        for mode in stats:
            block = stats[mode].get(sut)
            if not block:
                cells.append("—")
                continue
            silent = sum(item["silent"] for item in block["by_subset"].values())
            cells.append(f"{block['total']} / {silent} / {block['unparsable']}")
        lines.append(f"| `{sut}` | " + " | ".join(cells) + " |")
    lines.append("")

    for scene in SUBSETS:
        lines += [f"## `{scene}`", "", f"> {_SUBSET_NOTE[scene]}", ""]
        header = ["家"]
        for mode in stats:
            label = "开口均分" if mode == "m2" else "开口均分"
            header += [f"{mode} {MODES[mode][2]}", f"{mode} {label}"]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("| --- |" + " --- |" * (len(header) - 1))
        for sut in suts:
            cells = [f"`{sut}`"]
            for mode in stats:
                block = (stats[mode].get(sut) or {}).get("by_subset", {}).get(scene)
                rate, score = _cell(scene, block)
                cells += [rate, score]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        lines += _render_samples(scene, stats)

    lines += ["## 读法", "",
              "不给跨场景 / 跨家 / 跨口径总分：四个子集的细则方向不同，两个口径的分母也不是一回事。",
              ""]
    return "\n".join(lines).rstrip() + "\n"


def _json_stats(stats) -> dict:
    """json 里只放计数与分数，样例原文留在 md。"""
    return {mode: {sut: {**block, "by_subset": {
                subset: {key: value for key, value in item.items() if key not in ("samples", "said")}
                for subset, item in block["by_subset"].items()}}
            for sut, block in by_sut.items()}
            for mode, by_sut in stats.items()}


def write_report(batch_dir, modes=("m1", "m2")) -> Path:
    """渲染并落盘到 `<批次>/_reports/PROACTIVE_REPORT.{md,json}`，返回 md 路径。

    两口径合成的是正式报告 `PROACTIVE_REPORT`；只出单一口径时落 `PROACTIVE_REPORT_<mode>`，
    **绝不覆盖合成那份**——屏幕上看的是 m2、落盘的却是两口径，是最容易读错的一种不一致。
    """
    batch_dir = Path(batch_dir)
    modes = tuple(modes)
    variant = None if modes == ("m1", "m2") else "_".join(modes)
    stats = _stats(batch_dir, modes)
    return write_batch_files(batch_dir, "PROACTIVE", render(batch_dir, modes=modes, stats=stats),
                             {"batch": batch_dir.name, "modes": list(modes),
                              "paper_headline": paper_payload(stats),
                              "stats": _json_stats(stats)},
                             report_version=PROACTIVE_REPORT_VERSION, variant=variant)


def main(argv=None) -> int:
    """`python3 -m agibot.workflows.scene_response_bench.proactive_report <批次目录> [--mode …]`。

    **默认就写盘**（落 `<批次>/_reports/`，与判分收尾自动写的是同一份产物），不是「预览」：
    重出一份报告和判分收尾自动出的那份应当是同一个动作、同一个结果。
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="python3 -m agibot.workflows.scene_response_bench.proactive_report",
        description="据已有判定重出主动服务报告（零模型调用）")
    parser.add_argument("batch", help="批次目录，如 output/scene_full_20261127_220213")
    parser.add_argument("--mode", choices=("m1", "m2", "all"), default="all",
                        help="口径：all = 两口径合成（正式报告，默认）；m1 / m2 = 单口径，"
                             "落 PROACTIVE_REPORT_<mode>.md，不覆盖合成那份")
    args = parser.parse_args(argv)

    batch_dir = Path(args.batch)
    if not batch_dir.is_dir():
        print(f"批次目录不存在：{batch_dir}", file=sys.stderr)
        return 2
    modes = ("m1", "m2") if args.mode == "all" else (args.mode,)
    print(write_report(batch_dir, modes=modes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
