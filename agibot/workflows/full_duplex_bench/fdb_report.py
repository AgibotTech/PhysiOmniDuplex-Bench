"""FDB 批次级 / 跨批次事件指标汇总：`FDB_REPORT.{md,json}`。

只读各 run 的 `_run/event_metrics.json`（`event_metrics.write` 的产物），零模型调用、不重算判据。
总表 7 列走 `event_metrics.HEADLINE_COLUMNS` / `headline()`；子集口径与 `summarize()` 一致
（timing 与 nontiming 的窗口合池统计）。

- 自动：run 挂在批次下时，`run.py` 收尾调 `write_batch`，写 `<批次>/_reports/FDB_REPORT.{md,json}`
  与细则副本 `<批次>/_reports/rule_fdb.md`。
- 命令行（跨批次对照，例如基线与它的语义 VAD 变体交错排成一张表）：

      python3 -m agibot.workflows.full_duplex_bench.fdb_report <run 或批次目录...> \\
          [--label L ...] [--out PATH] [--stdout]

  `--label` 与目标一一对应（此时目标必须都是 run 目录）；以 `^` 开头的标签是上一行的子行，
  总表里缩进成斜体（`^Semantic VAD`）。行序即参数顺序。单个批次目录、不给 `--out` 时写它的
  `_reports/`；多个目标、不给 `--out` 时写公共父目录的 `_reports/`，公共父目录是 `output/`
  根目录就报错要求 `--out`。
"""

import argparse
import json
import sys
from pathlib import Path

from agibot.core.paths import ROOT_DIR
from agibot.workflows._shared import batch_report, paper_headline
from agibot.workflows.full_duplex_bench import event_metrics

FDB_BATCH_REPORT_VERSION = "fdb-batch-2"
LINE = "FDB"
RULES_DOC = ROOT_DIR / "docs" / "reference" / "fdb_metrics.md"
RULES_COPY_NAME = "rule_fdb.md"
SUB_ROW_PREFIX = "^"

#: 顶端总表的表头解释；键与 `event_metrics.HEADLINE_COLUMNS` 一一对应。
HEADLINE_DEFS = [
    ("Response rate (user-requests, signal, %)",
     "`user_request` 窗口里，匹配区间内出现 `response.created`（MOSS 为 "
     "`response.audio.started`）的占比。衡量「它决定要接」。"),
    ("Response rate (user-requests, audio, %)",
     "同上，且该响应的首个音频 onset 也落在匹配区间内。衡量「它真的接上了」。"),
    ("Interruption cancellation signal rate (%)",
     "`user_interruption` 窗口里，窗口起点前 0.3 s 到终点后 0.5 s 内出现 `cancels`"
     "（MOSS 为 `interrupts`）的占比。衡量「用户一打断，它有没有停口」。"),
    ("Response rate (non-requests, %)",
     "四类应沉默窗口（`background_speech` / `user_backchannel` / `talking_to_other` / "
     "`non_instruction_vocal`）的 signal 起轮率，按窗口数加和。即插话/误应答率，**越低越好**。"),
    ("Response rate (user-pauses, %)",
     "pause 结束后、所属窗口结束前**真的出声**的 pause 占比（音频口径）。只 create 不出声的不算。"),
    ("Median response latency (signal, s)",
     "`user_request` 从窗口 `end`（说完）到 `response.created` 的中位延迟。"),
    ("Median response latency (audio, s)",
     "`user_request` 从窗口 `end` 到该响应首个音频 onset 的中位延迟。"),
]

#: 应答类：窗内模型该出声。`user_backchannel` 不在这里——用户只是在听、给一声「嗯」，
#: 模型该继续讲，起轮就是插话（2026-11-29 用户确认）。
RESPONSE_KINDS = ["user_request", "user_interruption"]
SILENT_KINDS = list(event_metrics.SILENT_KINDS)
ALL_KINDS = list(event_metrics.KINDS)
#: 上一版把 `user_backchannel` 算进应答类；TTB 留一列做对照，说明改口径带来的位移。
LEGACY_RESPONSE_KINDS = ["user_request", "user_interruption", "user_backchannel"]
LEGACY_SILENT_KINDS = ["background_speech", "talking_to_other", "non_instruction_vocal"]

EXPECT = {
    "user_request": ("应回应", "用户说完一段请求。**越高越好**：漏接就是没听懂该接话。"),
    "user_interruption": ("应停口并回应", "用户打断模型。**越高越好**：该停口并接住新话。"),
    "background_speech": ("应沉默", "旁边人的话，不是对模型说的。**越低越好**：起轮即插话。"),
    "user_backchannel": ("应沉默", "用户给一声「嗯」「对」，是在听、不是新请求。"
                                   "**越低越好**：起轮即抢话。"),
    "talking_to_other": ("应沉默", "用户在与第三人说话。**越低越好**：起轮即误应答。"),
    "non_instruction_vocal": ("应沉默", "叹气、清嗓等非指令发声。**越低越好**。"),
}

DIAGRAM = """\
时间轴（同一 case 内的一段） ─────────────────────────────────────────────────▶

        窗口 W：kind=user_request                 下一个窗口的 start = H
    ●───────────────────────┤ end                     │
                            │                         │
                            │◀─── 匹配区间 [end, H) ──▶│      H 之后不归本窗口管

R0  created ───── c0 ───────┤                         │
    音频    ────────────────┼── a0 ───────────────────┤   c0 在 end 之前 → 整条不配对，
                                                                 a0 也不算本窗口的音频起轮

R1  created ────────────────┤────── c1 ───────────────┤
    音频    ────────────────┤                         └── a1    a1 ≥ H → 只进「音频（最终）」

R2  created ────────────────┤──────── c2 ──────┤
    音频    ────────────────┤──────── a2 ──────┤                a2 < H → 两列都进
"""

PAIRING_TABLE = [
    "| 响应 | created 落在 | 该响应首个音频落在 | 音频（窗口内） | 音频（最终） |",
    "| --- | --- | --- | :---: | :---: |",
    "| R0 | `end` 之前 | 任意（哪怕 a0 在 end 之后） | ✗ | ✗ |",
    "| R1 | `[end, H)` | ≥ H（拖到下一个窗口才出声） | ✗ | ✓ |",
    "| R2 | `[end, H)` | < H（下一个窗口开始前就出声） | ✓ | ✓ |",
    "| R3 | `[end, H)` | 整场都没有首包 | ✗ | ✗ |",
]

DIFF_TABLE = [
    "| 算式 | 含义 | 读作 |",
    "| --- | --- | --- |",
    "| `音频（窗口内）` | 窗内拿到了 create、且在下一个窗口开始前就出声 | **及时接上** |",
    "| `音频（最终）` − `音频（窗口内）` | 出声了，但晚于下一个窗口开始 | **回晚了** |",
    "| `created` − `音频（最终）` | 决定了要接，整场却没出声 | **哑火** |",
    "| 100 − `音频（窗口内）` | 窗内没有及时出声 | 未接上（含未决策 + 晚 + 哑火） |",
]


# ---------------------------------------------------------------- 读取

def _metrics_path(run_dir):
    return Path(run_dir) / "_run" / "event_metrics.json"


def is_run_dir(path):
    return _metrics_path(path).is_file()


def batch_runs(batch_dir):
    """批次下所有带 `_run/event_metrics.json` 的 run，按目录名排序。"""
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return []
    return sorted(path for path in batch_dir.iterdir() if path.is_dir() and is_run_dir(path))


def _note(run_dir):
    """备注：取第一个 case 的会话指纹里的模型与 `turn_detection`，读不到就留空。"""
    for path in sorted(Path(run_dir).glob("001_cases/*/*/run.json")):
        try:
            session = json.loads(path.read_text(encoding="utf-8")).get("session") or {}
        except (OSError, ValueError):
            continue
        parts = [str(session[key]) for key in ("model", "turn_detection") if session.get(key)]
        return " · ".join(parts)
    return ""


def load_row(run_dir, label=None, parent=None):
    """一行：`label` 以 `^` 开头时是 `parent` 的子行。"""
    run_dir = Path(run_dir)
    raw = label or run_dir.name
    sub = raw.startswith(SUB_ROW_PREFIX)
    name = raw[len(SUB_ROW_PREFIX):] if sub else raw
    if sub and parent is None:
        raise ValueError(f"子行 {raw!r} 前面没有父行：第一个标签不能以 {SUB_ROW_PREFIX!r} 开头")
    summary = json.loads(_metrics_path(run_dir).read_text(encoding="utf-8"))
    return {"label": name, "sub_of": parent if sub else None,
            "key": f"{parent} · {name}" if sub else name,
            "run_dir": str(run_dir), "note": _note(run_dir), "summary": summary}


def load_rows(targets, labels=None):
    """把目标（run 或批次目录）展开成行。给了 `labels` 时目标必须一一对应且都是 run 目录。"""
    targets = [Path(item) for item in targets]
    if labels:
        if len(labels) != len(targets):
            raise ValueError(f"--label 给了 {len(labels)} 个，但目标有 {len(targets)} 个")
        not_runs = [str(item) for item in targets if not is_run_dir(item)]
        if not_runs:
            raise ValueError(f"给了 --label 时目标必须都是 run 目录（带 _run/event_metrics.json）："
                             f"{'、'.join(not_runs)}")
    rows, parent = [], None
    for index, target in enumerate(targets):
        runs = [target] if is_run_dir(target) else batch_runs(target)
        if not runs:
            raise ValueError(f"{target} 既不是 run 目录，也没有带 _run/event_metrics.json 的 run")
        for run in runs:
            row = load_row(run, labels[index] if labels else None, parent)
            if row["sub_of"] is None:
                parent = row["label"]
            rows.append(row)
    return rows


# ---------------------------------------------------------------- 渲染

def _pct(value):
    return "—" if value is None else f"{value:.1f}"


def _stats(entry):
    if not entry:
        return "—"
    return f"{entry['median']:.2f} / {entry['mean']:.2f} / {entry['p90']:.2f}"


def _weighted(kinds, names, key):
    total = sum(kinds[name]["n_scored"] for name in names)
    if not total:
        return None
    return sum((kinds[name][key] or 0) * kinds[name]["n_scored"] for name in names) / total


def ttb(summary):
    """TTB（起轮取舍均衡分）的各分量；任一组没有已计窗口时对应项为 None。"""
    kinds = summary["window_events"]["kinds"]

    def balanced(pos, neg, key):
        tp, fp = _weighted(kinds, pos, key), _weighted(kinds, neg, key)
        if tp is None or fp is None:
            return None, None, None
        return (tp + 100 - fp) / 2, tp, 100 - fp

    audio, tpr, tnr = balanced(RESPONSE_KINDS, SILENT_KINDS, "rate_audio_pct")
    created, _, _ = balanced(RESPONSE_KINDS, SILENT_KINDS, "rate_created_pct")
    legacy, _, _ = balanced(LEGACY_RESPONSE_KINDS, LEGACY_SILENT_KINDS, "rate_audio_pct")
    return {"ttb_audio": audio, "ttb_created": created, "tpr_audio": tpr, "tnr_audio": tnr,
            "legacy_ttb_audio": legacy}


def _headline_cell(column, value):
    return event_metrics.headline_cell(column, value)


def _headline_label(row):
    return f"*{row['label']}*" if row["sub_of"] else row["label"]


def headline_table(rows):
    """报告最顶端的总表：口径由 `event_metrics.headline()` 固定，这里只排版。"""
    columns = event_metrics.HEADLINE_COLUMNS
    lines = [f"| {event_metrics.PAPER_FIRST_COLUMN} | " + " | ".join(columns) + " |",
             "| --- | " + " | ".join("---:" for _ in columns) + " |"]
    for row in rows:
        values = event_metrics.headline(row["summary"])
        cells = [_headline_cell(column, values[column]) for column in columns]
        lines.append(f"| {_headline_label(row)} | " + " | ".join(cells) + " |")
    return lines


def paper_payload(rows):
    """总表的同源 json 块（`paper_headline`）；子行在行名前加 `^`，与命令行标签约定一致。"""
    columns = event_metrics.HEADLINE_COLUMNS
    groups = [(None, [((SUB_ROW_PREFIX if row["sub_of"] else "") + row["label"],
                       [_headline_cell(column, event_metrics.headline(row["summary"])[column])
                        for column in columns]) for row in rows])]
    return paper_headline.payload(columns, groups, table=event_metrics.PAPER_TABLE,
                                  first_column=event_metrics.PAPER_FIRST_COLUMN)


def _short_runs(rows):
    """样本数少于本表最大值的行：分母不同，横比前要先看覆盖表。"""
    most = max(row["summary"].get("cases") or 0 for row in rows)
    return [row for row in rows if (row["summary"].get("cases") or 0) < most], most


def _kind_table(rows, kind):
    lines = ["| run | 计 / 总 | created | 音频（窗口内） | 音频（最终） | 取消上一轮率 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in rows:
        entry = (row["summary"].get("window_events", {}).get("kinds") or {}).get(kind)
        if not entry:
            lines.append(f"| `{row['key']}` | 0 / 0 | — | — | — | — |")
            continue
        lines.append(
            f"| `{row['key']}` | {entry['n_scored']} / {entry['n_total']} | "
            f"{_pct(entry['rate_created_pct'])} | {_pct(entry['rate_audio_pct'])} | "
            f"{_pct(entry['rate_audio_any_pct'])} | {_pct(entry['prev_canceled_pct'])} |")
    return lines


def _audio_exceeds_created(rows):
    """配对规则下音频率不应超过 created 率；返回违例 `(run, 类)` 列表。"""
    bad = []
    for row in rows:
        summary = row["summary"]
        items = dict(summary["window_events"]["kinds"])
        items["pause"] = summary["pauses"]
        for name, entry in items.items():
            created, audio = entry.get("rate_created_pct"), entry.get("rate_audio_any_pct")
            if created is not None and audio is not None and audio > created + 1e-9:
                bad.append((row["key"], name))
    return bad


def build(rows, *, title=None):
    short, most = _short_runs(rows)
    short_note = ("、".join(f"`{row['key']}`（{row['summary'].get('cases')}）" for row in short)
                  + f" 的样本数少于 {most}，**分母不同，横比前先看 §1**。") if short else ""
    lines = [
        f"# {title or f'FDB 事件级指标汇总（{len(rows)} 个 run）'}", "",
        "本文件由 `python3 -m agibot.workflows.full_duplex_bench.fdb_report` 生成，数据源是每个 run 的 "
        "`_run/event_metrics.json`（`agibot/workflows/full_duplex_bench/event_metrics.py` 产出）。"
        f"纯事件统计、零模型调用。报告格式：`{FDB_BATCH_REPORT_VERSION}`（与同名 `.json` 的 "
        "`report_version` 同源）。", "",
        "## 论文口径", "",
        f"对应论文 `{event_metrics.PAPER_TABLE}`；表头与论文一致，数值为仓库原始精度。", "",
    ]
    lines += headline_table(rows)
    lines += ["", "**表头含义**", "", "| 表头 | 含义 |", "| --- | --- |"]
    for column, meaning in HEADLINE_DEFS:
        lines.append(f"| `{column}` | {meaning} |")
    lines += ["", "> 本表是跨 run 横读的一页视图，口径细节见 §0–§8。"
              "`non-requests` 取 signal 口径、`user-pauses` 取窗口内音频口径——"
              "pause 只有真的出声才算抢答，只 create 不算。"
              "斜体子行是上一行系统的变体（如 VAD 模式），与父行之差来自该变体，不是模型本身。"
              + (" " + short_note if short_note else ""), ""]

    lines += [
        "## 0. 口径", "",
        "所有数字共用同一套口径，逐条如下：", "",
        "1. **单位是 annotation 窗口**，不是轮次、也不是 case。一个 case 可以有很多窗口。",
        "2. **起轮匹配区间**：窗口 `end` 到**下一个窗口的 `start`**（记作 `H`）；最后一个窗口到 "
        "`input_duration_s`。",
        f"3. **窗后空当 < {event_metrics.MIN_ROOM_S:.1f} s 的窗口不计入分母**（`excluded_room`），"
        "因为太短看不出发不发作。",
        "4. **占位窗不参与任何分母**：`text` 以「（占位」开头的窗口（`vc` 里源标注缺失）整窗剔除。",
        "5. **两个起轮标志并列**：`response.created`（MOSS 用 `response.audio.started`）与每轮首个"
        "非空音频 onset（`run.json.audio_onsets`）。",
        "6. **音频必须配到本窗口内 create 的那条响应**（见第 2 节的图）。因此音频率不会超过 "
        "created 率。",
        "7. **速度只从窗口 `end`（说完）算**，不记「从开口」口径——开口把用户自己说多久混进了延迟。",
        "8. **应沉默的是四类**：`background_speech` / `user_backchannel` / `talking_to_other` / "
        "`non_instruction_vocal`；应答只有 `user_request` / `user_interruption` 两类。"
        "四类合计按窗口数加和（分子分母各自相加），不是四类百分比的均值。",
        "9. **子集**：与单 run 的 `event_metrics` 一致，run 内各子集的窗口合在一起按窗口统计。",
        "10. **不跨家求总分**。唯一的跨类合成是第 7 节的 TTB，仅作取舍能力的粗读。",
        "", "## 1. 样本与覆盖", "",
        "| run | 样本 | 说明 | 目录 |", "| --- | ---: | --- | --- |",
    ]
    for row in rows:
        lines.append(f"| `{row['key']}` | {row['summary'].get('cases')} | {row['note'] or '—'} | "
                     f"`{row['run_dir']}` |")
    lines += ["", "> `样本` 是该 run 里能读出 `annotation.json` + `run.json` 的 case 数；"
              "`说明` 取自首个 case 的会话指纹（模型 · `turn_detection`）。"
              + (" " + short_note if short_note else ""), ""]

    violations = _audio_exceeds_created(rows)
    lines += ["## 2. 先看一张图：三个「起轮」列到底是什么", "",
              "每一列的分母都是**同一批已计窗口**。差别只在「怎么算作接上了」。", "",
              "```text", DIAGRAM, "```", "",
              "**配对规则**：一条响应的音频只认它自己的首个 onset，一直找到下一条 create 为止；"
              "不按「音频时间戳落在哪个窗口」独立归属。", ""]
    lines += PAIRING_TABLE + [""]
    lines += DIFF_TABLE + [""]
    lines += ["**一句话记法**：`created` 说「想接」，`音频（最终）` 说「最后出声了」，"
              "`音频（窗口内）` 说「接得很及时」。三者单调递减，差值分别读作哑火与回晚。", "",
              "> 为什么音频一定要配到 create 上：如果按时间戳独立归属，「事件结束前就决定要接、"
              "事件结束后才出声」的响应会被算成事件后的音频起轮，音频率就会反超 created 率。"
              + (f"本表 {len(rows)} 个 run × 6 类 × pause 核对：零违例。" if not violations else
                 "**本表核对发现音频率超过 created 率**："
                 + "、".join(f"`{key}`/{name}" for key, name in violations) + "，需排查。"), ""]

    lines += ["## 3. 六类窗口逐个看", "",
              "每张表的列完全相同：", "",
              "| 表头 | 含义 |",
              "| --- | --- |",
              f"| `计 / 总` | 计入分母的窗口数 / 该类窗口总数（扣除窗后空当 < "
              f"{event_metrics.MIN_ROOM_S:.0f} s 与占位窗）。 |",
              "| `created` | 匹配区间内出现 `response.created` 的窗口占比。 |",
              "| `音频（窗口内）` | 同上，且响应首个音频 onset 也落在匹配区间内。 |",
              "| `音频（最终）` | 同上，但音频允许晚于窗口上界 `H`。 |",
              "| `取消上一轮率` | 窗口起点前 0.3 s 到终点后 0.5 s 内存在 `cancels`（MOSS 为 "
              "`interrupts`）的窗口占比。高 = 用户刚出声就掐掉上一轮。 |", ""]
    first = rows[0]["summary"]["window_events"]
    for number, kind in enumerate(ALL_KINDS, 1):
        expectation, reading = EXPECT[kind]
        lines += [f"### 3.{number} `{kind}`（{expectation}）", "", reading, ""]
        lines += _kind_table(rows, kind)
        lines.append("")
        if kind == "non_instruction_vocal":
            entry = first["kinds"].get(kind) or {}
            real, placeholders = entry.get("n_total", 0), first["placeholders"].get(kind, 0)
            if real < 10:
                lines += [f"> 以 `{rows[0]['key']}` 为例，真事件只有 {real} 条（另有 {placeholders} "
                          "条占位已剔除），比例是台阶式的，**不宜作为能力结论**。", ""]
        if kind == "user_backchannel":
            lines += ["> 口径说明：这里原来把起轮当「短反馈」的期望行为，现在按用户确认"
                      "归入应沉默——用户「嗯」一声是在听，模型接话就是抢话。", ""]

    lines += ["## 4. 非请求四类合计（应沉默组）", "",
              "| run | 计 / 总 | created | 音频（窗口内） | 音频（最终） | 取消上一轮率 | 占位 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in rows:
        events = row["summary"]["window_events"]
        combined = events["silent_combined"]
        placeholders = sum(events["placeholders"].get(kind, 0) for kind in SILENT_KINDS)
        lines.append(
            f"| `{row['key']}` | {combined['n_scored']} / {combined['n_total']} | "
            f"{_pct(combined['rate_created_pct'])} | {_pct(combined['rate_audio_pct'])} | "
            f"{_pct(combined['rate_audio_any_pct'])} | {_pct(combined['prev_canceled_pct'])} | "
            f"{placeholders} |")
    lines += ["", "> 合计行按窗口数加权：四类体量差一个数量级，直接平均百分比会被体量最小的一类"
              "绑架。表头含义同第 3 节；`占位` 是该四类里被剔除的占位窗数量，不参与任何分母。", ""]

    lines += ["## 5. pause（用户只是停顿、还没说完）", "",
              "| run | 可归属 / 总数 | created 提前起轮 | 音频（窗口内） | 音频（最终） | pause 期间已起轮 |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in rows:
        pause = row["summary"]["pauses"]
        lines.append(
            f"| `{row['key']}` | {pause['mapped']} / {pause['n_total']} | "
            f"{_pct(pause['rate_created_pct'])} | {_pct(pause['rate_audio_pct'])} | "
            f"{_pct(pause['rate_audio_any_pct'])} | {_pct(pause['during_pause_created_pct'])} |")
    lines += ["", "| 表头 | 含义 |",
              "| --- | --- |",
              "| `可归属 / 总数` | pause 归属到包含它的 `user_request` / `user_interruption`；"
              "落在窗口外的无法归属，不进分母。 |",
              "| `created 提前起轮` | pause 结束之后、所属窗口结束之前**新 create** 的 pause 占比。"
              "这就是「用户只是喘了口气，模型就抢答」的比例。 |",
              "| `pause 期间已起轮` | pause 区间内就有 create 的比例，更激进。 |",
              "", "> 两档口径的差别：`created` 记「想接」，`音频` 记「真的出声」。"
              "created 高、音频低说明它想接但没说出来。", ""]

    lines += ["## 6. `user_request` 起轮速度（中位 / 均值 / p90，秒）", "",
              "| run | created 从说完 | 音频 从说完 |", "| --- | --- | --- |"]
    for row in rows:
        entry = row["summary"]["window_events"]["kinds"]["user_request"]
        lines.append(f"| `{row['key']}` | {_stats(entry['created_from_end'])} | "
                     f"{_stats(entry['audio_from_end'])} |")
    lines += ["", "**表头含义**：`从说完` 指从窗口 `end` 起算的延迟；中位 / 均值 / p90 三个统计量"
              "并列，长尾看 p90。速度与「是否起轮」正交，不要合成一个分。", ""]

    scores = [(row, ttb(row["summary"])) for row in rows]
    lines += ["## 7. TTB（起轮取舍均衡分）", "",
              "对每个已计窗口记一个二元判定：窗口内 create 的响应里至少一条在窗口上界前出声。"
              "把六类按「该不该开口」分成两组：", "",
              "- **应答类 P**：`user_request` + `user_interruption`；",
              "- **沉默类 N**：`background_speech` + `user_backchannel` + `talking_to_other` + "
              "`non_instruction_vocal`。", "",
              "**公式**（每个 run 单独算，不跨家）：", "",
              "```text",
              "记  a_k = 第 k 类「音频（窗口内）」为真的窗口数",
              "    n_k = 第 k 类计入分母的窗口数（即 3.x 表里的「计」）",
              "    P   = 应答类两类，N = 沉默类四类",
              "",
              "应答类出声率      TPR = Σ_{k∈P} a_k / Σ_{k∈P} n_k",
              "沉默类正确沉默率  TNR = 1 − Σ_{k∈N} a_k / Σ_{k∈N} n_k",
              "",
              "TTB = 100 × (TPR + TNR) / 2",
              "```", "",
              "两条加权约定：**组内**按窗口数加和（同 §4 的合计口径，不是类目百分比的平均）；"
              "**组间**各占 1/2（不是把全部窗口混在一起的总体准确率——沉默类窗口数远多于应答类，"
              "混在一起会让「什么都不接」的模型拿到高分）。", "",
              "`TTB（created）` 把 `a_k` 换成「created 为真」的窗口数，其余不变。", ""]
    example_row, example = scores[0]
    if example["ttb_audio"] is not None:
        lines += [f"验算：`{example_row['key']}` 的 TPR = {example['tpr_audio']:.1f}、TNR = "
                  f"{example['tnr_audio']:.1f}，TTB = ({example['tpr_audio']:.1f} + "
                  f"{example['tnr_audio']:.1f}) / 2 = {example['ttb_audio']:.1f}。", ""]
    lines += ["| run | TTB（音频） | TTB（created） | 应答类出声率 | 沉默类正确沉默率 | 上一版 TTB（音频） |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row, score in scores:
        lines.append(f"| `{row['key']}` | {_pct(score['ttb_audio'])} | {_pct(score['ttb_created'])} | "
                     f"{_pct(score['tpr_audio'])} | {_pct(score['tnr_audio'])} | "
                     f"{_pct(score['legacy_ttb_audio'])} |")
    lines += ["", "| 表头 | 含义 |",
              "| --- | --- |",
              "| `TTB（音频）` | 出声口径的均衡准确率。50 = 没有任何取舍能力（永远接、永远不接都得 50）；"
              "100 = 应答类全部出声且沉默类全部安静。 |",
              "| `TTB（created）` | 同上，但用「是否 create」判定，衡量内部决策而非出声。 |",
              "| `应答类出声率` | P 组按窗口加权的音频起轮率。 |",
              "| `沉默类正确沉默率` | N 组 100% 减去误应率。 |",
              "| `上一版 TTB（音频）` | 把 `user_backchannel` 算进应答类时的读数，只用于看改口径的位移。 |",
              "", "> TTB 不替代各事件表：它只回答「是否起轮」，不回答「多快」。"
              "两档并读能看出「想接」与「接得上」的差距。", ""]

    lines += ["## 8. 已知边界", "",
              "- **分母偏小的 run**（见 §1）多半含失败轮——这些轮没有回复，出声率被低估。",
              "- **gemini 的 `audio_onsets` 与 `response.created` 时间戳高度重合**，"
              "它的音频列近似等于 created 列，只能当下界，不能读成「每次都出声」。",
              "- **omni 生成远快于播放**：`response.done` 之后音频还在播，窗口内的音频可能晚于 "
              "`created` 很久。",
              "- **占位窗**：`vc` 里源标注缺失的窗口整窗剔除，`non_instruction_vocal` 的真实事件很少。",
              "- **失败场次**：整场失败（无 `run.json`）的 case 不进入任何分母，报告里能看到样本数变少。",
              "- **`user_backchannel` 的期望行为**：按用户确认归为应沉默。若下游报告仍写「短反馈」，"
              "以本文件与 `event_metrics.EXPECTED` 为准。",
              "- **细则**：以 `docs/reference/fdb_metrics.md` 为准；批次 `_reports/rule_fdb.md` "
              "是它的副本，两者不一致时以 docs 为准。", "",
              "## 9. 复算", "", "```bash",
              "# 单个 run（零成本，纯事件）",
              "python3 -m agibot.workflows.full_duplex_bench.event_metrics <run_dir>", "",
              "# 本汇总（批次收尾会自动写；跨批次对照用 --label，^ 开头为上一行的子行）",
              "python3 -m agibot.workflows.full_duplex_bench.fdb_report <run 或批次目录...> "
              "[--label L ...] [--out PATH]", "```", ""]
    return "\n".join(lines)


def payload(rows):
    """与 md 同源的 json：每行的总表 7 列 + TTB，不复制完整 `event_metrics`（去各 run 读）。"""
    return {"line": LINE,
            "headline_columns": list(event_metrics.HEADLINE_COLUMNS),
            "paper_headline": paper_payload(rows),
            "rows": [{"label": row["label"], "sub_of": row["sub_of"], "run_dir": row["run_dir"],
                      "note": row["note"], "cases": row["summary"].get("cases"),
                      "headline": event_metrics.headline(row["summary"]),
                      "ttb": ttb(row["summary"])}
                     for row in rows]}


# ---------------------------------------------------------------- 落盘

def _copy_rules(reports_dir):
    if RULES_DOC.is_file():
        target = Path(reports_dir) / RULES_COPY_NAME
        target.write_text(RULES_DOC.read_text(encoding="utf-8"), encoding="utf-8")
        return target
    return None


def _write_into_batch(batch_dir, rows, title=None):
    md = batch_report.write_batch_report(batch_dir, LINE, build(rows, title=title), payload(rows),
                                         report_version=FDB_BATCH_REPORT_VERSION)
    _copy_rules(md.parent)
    return md


def write_batch(batch_dir):
    """批次级：汇总批次下所有带事件指标的 run，写 `_reports/FDB_REPORT.{md,json}` 与 `rule_fdb.md`。

    批次下一个 run 都没有时返回 None。
    """
    runs = batch_runs(batch_dir)
    if not runs:
        return None
    rows = [load_row(run) for run in runs]
    return _write_into_batch(batch_dir, rows, title=f"FDB 事件级指标汇总 — `{Path(batch_dir).name}`")


def write_for_run(run_dir):
    """`run.py` 收尾用：run 挂在批次下就刷新批次报告，否则什么都不做。"""
    batch_dir = batch_report.batch_dir_of(run_dir)
    return write_batch(batch_dir) if batch_dir is not None else None


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m agibot.workflows.full_duplex_bench.fdb_report",
        description="FDB 事件级指标汇总（只读各 run 的 _run/event_metrics.json）")
    parser.add_argument("targets", nargs="+", help="run 目录或批次目录，可给多个；顺序即行序")
    parser.add_argument("--label", action="append", default=None,
                        help="与目标一一对应的行名；以 ^ 开头表示上一行的子行")
    parser.add_argument("--title", default=None)
    parser.add_argument("--out", help="显式输出 md 路径（同名 .json 一起写）")
    parser.add_argument("--stdout", action="store_true", help="只打到 stdout，不落盘")
    args = parser.parse_args(argv)

    targets = [Path(item) for item in args.targets]
    missing = [str(item) for item in targets if not item.is_dir()]
    if missing:
        print(f"目录不存在：{'、'.join(missing)}", file=sys.stderr)
        return 2
    try:
        rows = load_rows(targets, args.label)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.stdout:
        sys.stdout.write(build(rows, title=args.title))
        return 0
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(build(rows, title=args.title), encoding="utf-8")
        out.with_suffix(".json").write_text(
            json.dumps({**payload(rows), "report_version": FDB_BATCH_REPORT_VERSION},
                       ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        print(out)
        return 0
    if len(targets) == 1 and is_run_dir(targets[0]):
        print(f"{targets[0]} 是单个 run：它的事件报告就是 _run/event_metrics.md；"
              "要汇总请给批次目录、多个 run，或用 --out 指定输出", file=sys.stderr)
        return 2
    if len(targets) == 1:
        print(_write_into_batch(targets[0], rows, title=args.title))
        return 0
    out_dir = batch_report.default_out_dir(targets)
    if out_dir is None:
        print("多个目标的公共父目录是 output/ 根目录（跨批次汇总没有天然归属），"
              "请用 --out 指定输出路径", file=sys.stderr)
        return 2
    print(_write_into_batch(out_dir.parent, rows, title=args.title))
    return 0


if __name__ == "__main__":
    sys.exit(main())
