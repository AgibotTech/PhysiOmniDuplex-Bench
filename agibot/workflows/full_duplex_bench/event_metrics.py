"""事件级评估报告：当前第一节是 `user_request` / `user_interruption` 的起轮率与起轮速度。

**纯事件、零模型调用**：只读 `001_cases/<subset>/<id>/{annotation.json,run.json}`。
正式跑批收尾自动生成 `_run/event_metrics.{json,md}`，也可以对任意已有 run 目录单独重算：

    python3 -m agibot.workflows.full_duplex_bench.event_metrics output/<run_dir>

后续的事件级口径（不止起轮）直接加在 `summarize()` 的顶层键与 `render()` 的对应小节里，
产物文件名不变。

口径（2026-11-28 与用户确认）：

- 单位是 annotation 窗口，只看 `kind in {user_request, user_interruption}`；
- 起轮匹配区间：窗口 `end` 到**下一个窗口的 `start`**（最后一个窗口到 `input_duration_s`）；
  窗后空当 `< 1.0 s` 的窗口不计入率的分母，单列 `excluded_room`；
- 起轮标志两种并列：`response.created`（MOSS 用 `response.audio.started`）与每轮首个音频
  onset（`run.json.audio_onsets`）；
- 速度只用一个锚点：相对窗口 `end`（说完）。不记“从开口”口径——开口时间把用户自己说多久
  混进了延迟，跨事件不可比；
- `user_interruption` 另给条件子集：**上一轮被这次打断取消**，取消时刻落在
  `[start-0.3 s, end+0.5 s]`；取消信号来自 `cancels`（MOSS 用 `interrupts`）。
- cancel → 下一轮起轮：取 cancel 之后、10 s 内的下一个 `response.created` 与首个音频 onset；
  **排除被取消响应自己的迟到音频**，否则会把它的首包误算成下一轮。

已知边界（报告里会原样写明）：

- 事件上的“仍在生成”与音频上的“正在说”不是一回事。omni 生成远快于播放，
  `response.done` 之后音频还在播；`cancel` 只覆盖服务端还在生成的那一段。
- Gemini 的 `audio_onsets[].at_s` 与 `response.created.at_s` 高度重合（实测 95.6%），
  音频列是下界，不是独立首包测量。
"""

import json
import statistics
from pathlib import Path

from agibot.workflows._shared import paper_headline

# 判据只有一份实现：`duplex_event_eval.judge`。这里只做聚合与渲染，不重复定义边界规则。
from agibot.capabilities.evaluation.duplex_event_eval.judge import (  # noqa: F401
    CANCEL_AFTER_S, CANCEL_BEFORE_S, CANCEL_KEY, CANCEL_LOOKAHEAD_S, CREATED_KIND,
    DEFAULT_CANCEL_KEY, DEFAULT_CREATED, INTERRUPT, KINDS, MIN_ROOM_S,
    PLACEHOLDER_PREFIX, REQUEST_KINDS, SILENT_KINDS,
    case_events as _case_events, case_rows, event_kind as _kind,
    first_audio as _first_audio, is_placeholder as _is_placeholder,
)

#: 报告里给每类窗口标一句期望行为；只帮助读数，不参与计算。
EXPECTED = {
    "user_request": "应回应",
    "user_interruption": "应停口并回应",
    "background_speech": "应沉默",
    "user_backchannel": "应沉默",
    "talking_to_other": "应沉默",
    "non_instruction_vocal": "应沉默",
}
#: 占位窗（`vc` 里源标注缺失）：`text` 以此开头、区间从 0 到片尾，**不是真事件**。
PLACEHOLDER_PREFIX = "（占位"
INTERRUPT = "user_interruption"
MIN_ROOM_S = 1.0
CANCEL_BEFORE_S = 0.3
CANCEL_AFTER_S = 0.5
CANCEL_LOOKAHEAD_S = 10.0
CREATED_KIND = {"moss_live": "response.audio.started"}
CANCEL_KEY = {"moss_live": "interrupts"}
DEFAULT_CREATED = "response.created"
DEFAULT_CANCEL_KEY = "cancels"
#: `_run/event_metrics.json` 顶层的 `report_version`；改了产物结构就升版本。
EVENT_METRICS_VERSION = "fdb-event-metrics-2"


def _stats(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    ordered = sorted(vals)
    return {"n": len(vals), "median": round(statistics.median(vals), 3),
            "mean": round(statistics.fmean(vals), 3),
            "p90": round(ordered[max(0, int(len(vals) * 0.9) - 1)], 3)}


def _pct(values):
    return (100.0 * sum(1 for v in values if v) / len(values)) if values else None


def _signal_counts(events):
    counts = {}
    for event in events:
        kind = _kind(event)
        data = event.get("data") or {}
        if kind in ("response.canceled", "response.interrupted", "response.audio.stop"):
            counts[kind] = counts.get(kind, 0) + 1
        elif kind == "response.done":
            status = (data.get("response") or {}).get("status") or "unknown"
            label = f"response.done[{status}]"
            counts[label] = counts.get(label, 0) + 1
    return counts


def collect(cases_root):
    """逐窗口明细。返回 (rows, pause_rows, case_count, sut_counts, placeholders)。"""
    rows = []
    pause_rows = []
    case_count = 0
    sut_counts = {}
    placeholders = {}
    for case_dir in sorted(Path(cases_root).glob("*/*")):
        info = case_rows(case_dir)
        if info is None:
            continue
        sut = info["sut"]
        case_count += 1
        sut_counts[sut] = sut_counts.get(sut, 0) + 1
        for kind, count in info["placeholders"].items():
            placeholders[kind] = placeholders.get(kind, 0) + count
        rows.extend(info["windows"])
        pause_rows.extend(info["pauses"])
    return rows, pause_rows, case_count, sut_counts, placeholders



def _cancel_intervals(cases_root):
    """cancel → 下一轮起轮；区分全部 cancel 与 user_interruption 引发的 cancel。"""
    all_rows = []
    interrupt_rows = []
    for case_dir in sorted(Path(cases_root).glob("*/*")):
        run_path = case_dir / "run.json"
        ann_path = case_dir / "annotation.json"
        if not run_path.is_file():
            continue
        meta = json.loads(run_path.read_text(encoding="utf-8"))
        sut = meta.get("sut") or "unknown"
        windows = (json.loads(ann_path.read_text(encoding="utf-8")).get("windows") or ()
                   if ann_path.is_file() else ())
        interrupts = [w for w in windows if w.get("kind") == INTERRUPT]
        starts, onsets, cancels = _case_events(meta, sut)
        for cancel_at, rid in sorted(cancels.items()):
            created = next((t for t in starts
                            if t > cancel_at + 0.01 and t - cancel_at <= CANCEL_LOOKAHEAD_S), None)
            audio = next((t for t, onset_rid in onsets
                          if t > cancel_at + 0.01 and t - cancel_at <= CANCEL_LOOKAHEAD_S
                          and onset_rid != rid), None)
            row = (created - cancel_at if created else None,
                   audio - cancel_at if audio else None)
            all_rows.append(row)
            if any(w["start"] - CANCEL_BEFORE_S <= cancel_at <= w["end"] + CANCEL_AFTER_S
                   for w in interrupts):
                interrupt_rows.append(row)
    return all_rows, interrupt_rows


def _interval_summary(rows):
    return {"n": len(rows),
            "created": _stats([x for x, _ in rows if x is not None]),
            "audio": _stats([y for _, y in rows if y is not None])}


def _pause_summary(pause_rows):
    """pause（用户只是停顿、还没说完）之后、所属窗口结束之前的提前起轮。

    pause 必须落在某个 `user_request` / `user_interruption` 窗口内；找不到归属的 pause
    单列 `unmapped`，不进分母。起轮只看 `pause.end` 之后、窗口 `end` 之前的**新** onset。
    """
    mapped = [row for row in pause_rows if row["mapped"]]
    by_kind = {}
    for row in mapped:
        by_kind[row["window_kind"]] = by_kind.get(row["window_kind"], 0) + 1
    created_lat = [row["created_from_end_s"] for row in mapped
                   if row["created_from_end_s"] is not None]
    audio_lat = [row["audio_from_end_s"] for row in mapped
                 if row["audio_from_end_s"] is not None]
    total = len(mapped)

    def rate(key):
        return (100.0 * sum(1 for row in mapped if row[key]) / total) if total else None

    return {
        "n_total": len(pause_rows), "mapped": total,
        "unmapped": len(pause_rows) - total,
        "by_kind": by_kind,
        "rate_created_pct": rate("created"),
        "rate_audio_pct": rate("audio"),
        "rate_audio_any_pct": rate("audio_any"),
        "during_pause_created_pct": rate("during"),
        "created_from_pause_end": _stats(created_lat),
        "audio_from_pause_end": _stats(audio_lat),
    }


def summarize(cases_root):
    """聚合一份可写 JSON 的报告数据。"""
    rows, pause_rows, case_count, sut_counts, placeholders = collect(cases_root)
    signals = {}
    for case_dir in sorted(Path(cases_root).glob("*/*")):
        run_path = case_dir / "run.json"
        if not run_path.is_file():
            continue
        meta = json.loads(run_path.read_text(encoding="utf-8"))
        for label, count in _signal_counts(meta.get("events") or ()).items():
            signals[label] = signals.get(label, 0) + count
    kinds = {}
    for kind in KINDS:
        selected = [r for r in rows if r["kind"] == kind]
        scored = [r for r in selected if r["room_s"] >= MIN_ROOM_S]
        entry = {
            "n_total": len(selected), "n_scored": len(scored),
            "excluded_room": len(selected) - len(scored),
            "rate_created_pct": _pct([r["created_after"] for r in scored]),
            "rate_audio_pct": _pct([r["audio_after"] for r in scored]),
            "rate_audio_any_pct": _pct([r["audio_any"] for r in scored]),
            "created_from_end": _stats([r["created_from_end_s"] for r in scored]),
            "audio_from_end": _stats([r["audio_from_end_s"] for r in scored]),
            "prev_canceled_pct": _pct([r["prev_canceled"] for r in scored]),
        }
        if kind == INTERRUPT:
            cond = [r for r in scored if r["prev_canceled"]]
            entry["prev_canceled"] = {
                "n": len(cond),
                "share_pct": (100.0 * len(cond) / len(scored)) if scored else None,
                "rate_created_pct": _pct([r["created_after"] for r in cond]),
                "rate_audio_pct": _pct([r["audio_after"] for r in cond]),
                "created_from_end": _stats([r["created_from_end_s"] for r in cond]),
                "audio_from_end": _stats([r["audio_from_end_s"] for r in cond]),
            }
        kinds[kind] = entry
    # 非请求四类合计：分子分母直接加和，等价于按窗口数加权，不是百分比平均。
    silent = [r for r in rows if r["kind"] in SILENT_KINDS]
    silent_scored = [r for r in silent if r["room_s"] >= MIN_ROOM_S]
    combined = {
        "n_total": len(silent), "n_scored": len(silent_scored),
        "excluded_room": len(silent) - len(silent_scored),
        "rate_created_pct": _pct([r["created_after"] for r in silent_scored]),
        "rate_audio_pct": _pct([r["audio_after"] for r in silent_scored]),
        "rate_audio_any_pct": _pct([r["audio_any"] for r in silent_scored]),
        "created_from_end": _stats([r["created_from_end_s"] for r in silent_scored]),
        "audio_from_end": _stats([r["audio_from_end_s"] for r in silent_scored]),
        "prev_canceled_pct": _pct([r["prev_canceled"] for r in silent_scored]),
    }
    all_intervals, interrupt_intervals = _cancel_intervals(cases_root)
    return {
        "method": {
            "unit": "annotation window",
            "kinds": list(KINDS),
            "horizon": "next window start / input_duration_s",
            "min_room_s": MIN_ROOM_S,
            "cancel_window": [CANCEL_BEFORE_S, CANCEL_AFTER_S],
            "cancel_lookahead_s": CANCEL_LOOKAHEAD_S,
            "markers": ["response.created", "audio_onsets"],
            "anchors": ["window.end"],
        },
        "cases": case_count,
        "sut_counts": sut_counts,
        # 事件级评估的第一节：窗口事件（六类）与 pause；后续新口径各自挂顶层键。
        "window_events": {
            "kinds": kinds,
            "placeholders": placeholders,
            "silent_combined": combined,
        },
        "pauses": _pause_summary(pause_rows),
        "cancel_signals": signals,
        "cancel_intervals": {
            "all": _interval_summary(all_intervals),
            "interruption": _interval_summary(interrupt_intervals),
        },
    }


#: 报告顶端总表的列（键即表头），顺序即列顺序。取值口径固定在这里，防止汇总脚本各写一套：
#: - 应答类与非请求类取 **signal**（`response.created` / MOSS 的 `response.audio.started`）；
#: - pause 取**窗口内音频**——只是 create、始终没出声的，不算「用户喘口气它就抢答」；
#: - 时延只取 `user_request`，锚点是窗口 `end`，报告用中位数。
#: 改口径必须同步 `fdb_report.py`（批次 / 跨批次汇总）与 `docs`，并加回归测试。
HEADLINE_COLUMNS = (
    "Response rate (user-requests, signal, %)",
    "Response rate (user-requests, audio, %)",
    "Interruption cancellation signal rate (%)",
    "Response rate (non-requests, %)",
    "Response rate (user-pauses, %)",
    "Median response latency (signal, s)",
    "Median response latency (audio, s)",
)


def headline(summary):
    """报告顶端总表的一行：7 个指标，键与 `HEADLINE_COLUMNS` 一致。"""
    kinds = summary["window_events"]["kinds"]
    request = kinds["user_request"]
    created = request.get("created_from_end") or {}
    audio = request.get("audio_from_end") or {}
    return {
        "Response rate (user-requests, signal, %)": request["rate_created_pct"],
        "Response rate (user-requests, audio, %)": request["rate_audio_pct"],
        "Interruption cancellation signal rate (%)":
            kinds["user_interruption"]["prev_canceled_pct"],
        "Response rate (non-requests, %)":
            summary["window_events"]["silent_combined"]["rate_created_pct"],
        "Response rate (user-pauses, %)": summary["pauses"]["rate_audio_pct"],
        "Median response latency (signal, s)": created.get("median"),
        "Median response latency (audio, s)": audio.get("median"),
    }


#: 论文 `tab:duplex-events-results`；表头即 `HEADLINE_COLUMNS`。
PAPER_TABLE = "tab:duplex-events-results"
PAPER_FIRST_COLUMN = "System / VAD mode"
#: 论文只给可配判停的两家写出 VAD 口径（`Qwen Omni (server VAD)` 等），其余家用系统名。
_VAD_LABELS = {"server_vad": "server VAD", "semantic_vad": "Semantic VAD",
               "semantic_vad_ec": "Semantic VAD EC"}
_VAD_NAMED = ("dashscope_duplex", "dashscope_omni", "gpt_realtime")


def headline_cell(column, value):
    """总表单元格：时延两位小数、比率一位，缺失为「—」。"""
    if value is None:
        return paper_headline.EMPTY
    return f"{value:.2f}" if "latency" in column else f"{value:.1f}"


def paper_row_name(sut, turn_detection=None):
    name = paper_headline.display_name(sut)
    if sut in _VAD_NAMED and turn_detection in _VAD_LABELS:
        return f"{name} ({_VAD_LABELS[turn_detection]})"
    return name


def run_identity(run_dir):
    """`(sut, turn_detection)`：取本 run 第一份 `run.json`；一份都没有时 `(None, None)`。"""
    for path in sorted(Path(run_dir, "001_cases").glob("*/*/run.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        return payload.get("sut"), (payload.get("session") or {}).get("turn_detection")
    return None, None


def paper_section(summary, name):
    """单 run 一行的论文口径表：md 行与同源 json 块。"""
    values = headline(summary)
    groups = [(None, [(name, [headline_cell(column, values[column])
                              for column in HEADLINE_COLUMNS])])]
    note = "> 单 run 一行；跨 run / 跨 VAD 口径对照见批次 `_reports/FDB_REPORT.md`。"
    return (paper_headline.render(HEADLINE_COLUMNS, groups, table=PAPER_TABLE, note=note,
                                  first_column=PAPER_FIRST_COLUMN),
            paper_headline.payload(HEADLINE_COLUMNS, groups, table=PAPER_TABLE, note=note,
                                   first_column=PAPER_FIRST_COLUMN))


def _fmt(st):
    if not st:
        return "—"
    return f"{st['median']:.2f} / {st['mean']:.2f} / {st['p90']:.2f}"


def _pct_fmt(value):
    return "—" if value is None else f"{value:.1f}%"


def render(summary):
    """Markdown 行列表，供 `report.md` 直接拼接。"""
    if not summary.get("cases"):
        return ["（没有可读的 case，跳过事件级评估）"]
    events = summary["window_events"]
    kinds = events["kinds"]
    placeholders = events["placeholders"]
    lines = [
        f"样本 {summary['cases']} 个，按窗口统计；窗口事件六类，另附 pause。",
        "",
        "> 起轮匹配到下一个窗口开始（最后一个窗口到 `input_duration_s`）；"
        f"窗后空当 < {MIN_ROOM_S:.1f} s 的窗口不计入分母。"
        "起轮标志并列 `response.created`（MOSS 为 `response.audio.started`）与每轮首个音频 onset。"
        "占位窗（`vc` 里源标注缺失、`text` 以“（占位”开头）不参与任何分母。",
        "",
        "**窗口事件**", "",
        "| 标签 | 期望 | 计 / 总 | 占位 | created 起轮率 | 音频（窗口内） | 音频（最终） | 取消上一轮率 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for kind in KINDS:
        entry = kinds[kind]
        lines.append(
            f"| `{kind}` | {EXPECTED[kind]} | {entry['n_scored']} / {entry['n_total']} | "
            f"{placeholders.get(kind, 0)} | {_pct_fmt(entry['rate_created_pct'])} | "
            f"{_pct_fmt(entry['rate_audio_pct'])} | "
            f"{_pct_fmt(entry['rate_audio_any_pct'])} | "
            f"{_pct_fmt(entry['prev_canceled_pct'])} |")
    combined = events["silent_combined"]
    combined_placeholders = sum(placeholders.get(k, 0) for k in SILENT_KINDS)
    lines.append(
        f"| 非请求四类合计 | 应沉默 | {combined['n_scored']} / {combined['n_total']} | "
        f"{combined_placeholders} | {_pct_fmt(combined['rate_created_pct'])} | "
        f"{_pct_fmt(combined['rate_audio_pct'])} | "
        f"{_pct_fmt(combined['rate_audio_any_pct'])} | "
        f"{_pct_fmt(combined['prev_canceled_pct'])} |")
    lines += ["", "> 合计行按窗口数加和（分子分母各自相加），不是四类百分比的均值。",
              "", "**起轮速度**（中位 / 均值 / p90，秒）", "",
              "| 标签 | created 从说完 | 音频 从说完 |",
              "| --- | ---: | ---: |"]
    for kind in KINDS:
        entry = kinds[kind]
        lines.append(
            f"| `{kind}` | {_fmt(entry['created_from_end'])} | "
            f"{_fmt(entry['audio_from_end'])} |")
    lines.append(
        f"| 非请求四类合计 | {_fmt(combined['created_from_end'])} | "
        f"{_fmt(combined['audio_from_end'])} |")
    cond = kinds[INTERRUPT]["prev_canceled"]
    lines += ["", "**user_interruption 条件子集：上一轮被这次打断取消**"
              f"（`cancels`/`interrupts` 的 `at_s` 落在 `[start-{CANCEL_BEFORE_S}, "
              f"end+{CANCEL_AFTER_S}]`）", "",
              f"n={cond['n']}（占已计打断窗 {_pct_fmt(cond['share_pct'])}），"
              f"created 起轮率 {_pct_fmt(cond['rate_created_pct'])}，"
              f"音频起轮率 {_pct_fmt(cond['rate_audio_pct'])}；"
              f"音频从说完 {_fmt(cond['audio_from_end'])}。"]
    pause = summary["pauses"]
    lines += ["", "**pause（用户只是停顿、还没说完）**", "",
              f"pause 总数 {pause['n_total']}，可归属 {pause['mapped']}，"
              f"无法归属 {pause['unmapped']}；归属分布 {pause['by_kind']}。",
              f"pause 结束后、所属窗口结束前起轮：created "
              f"{_pct_fmt(pause['rate_created_pct'])}，音频（窗口内）"
              f"{_pct_fmt(pause['rate_audio_pct'])}，音频（最终）"
              f"{_pct_fmt(pause['rate_audio_any_pct'])}；pause 期间已起轮 "
              f"{_pct_fmt(pause['during_pause_created_pct'])}。",
              f"从 pause 结束算：created {_fmt(pause['created_from_pause_end'])}；"
              f"音频 {_fmt(pause['audio_from_pause_end'])}。"]
    lines += ["", "**cancel 信号**", "", "| 信号 | 次数 |", "| --- | ---: |"]
    for label, count in sorted(summary["cancel_signals"].items()):
        lines.append(f"| `{label}` | {count} |")
    lines += ["", "**cancel → 下一轮起轮**（中位 / 均值 / p90，秒；已排除被取消响应自己的迟到音频）",
              "", "| cancel 范围 | n | created（n） | 音频（n） |", "| --- | ---: | --- | --- |"]
    for key, label in (("all", "全部 cancel"), ("interruption", "user_interruption 引发")):
        item = summary["cancel_intervals"][key]
        lines.append(f"| {label} | {item['n']} | {_fmt(item['created'])} "
                     f"({item['created']['n'] if item['created'] else 0}) | "
                     f"{_fmt(item['audio'])} ({item['audio']['n'] if item['audio'] else 0}) |")
    lines += ["", "> 读法：非请求四类（background_speech / user_backchannel / "
              "talking_to_other / non_instruction_vocal）都该沉默，"
              "它们的“起轮率”就是模型插话/误应答的比例，越低越好。"
              "`cancel→created` 含用户打断语句剩下的时长，不是纯反应时间；"
              "GPT 常见 created 正常、音频迟迟不回。Gemini 的 `audio_onsets` 与 "
              "`response.created` 时间戳高度重合，音频列只作下界。"]
    return lines


def write(run_dir, summary=None):
    """写 `_run/event_metrics.json` 与 `_run/event_metrics.md`，返回两个路径。"""
    run_dir = Path(run_dir)
    summary = summary if summary is not None else summarize(run_dir / "001_cases")
    target = run_dir / "_run"
    target.mkdir(parents=True, exist_ok=True)
    paper_lines, paper = [], None
    if summary.get("cases"):
        sut, turn_detection = run_identity(run_dir)
        paper_lines, paper = paper_section(
            summary, paper_row_name(sut, turn_detection) if sut else run_dir.name)
    json_path = target / "event_metrics.json"
    json_path.write_text(
        json.dumps({**summary, "paper_headline": paper, "report_version": EVENT_METRICS_VERSION},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path = target / "event_metrics.md"
    md_path.write_text("# 事件级评估报告（FDB）\n\n"
                       + "\n".join([*paper_lines, *render(summary)]) + "\n", encoding="utf-8")
    return md_path, json_path


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        raise SystemExit(
            "用法：python3 -m agibot.workflows.full_duplex_bench.event_metrics <run_dir>")
    md, js = write(Path(sys.argv[1]))
    print(f"已生成：{md}")
    print(f"已生成：{js}")
