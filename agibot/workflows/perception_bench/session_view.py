"""单场会话的整场摊开：GT 原话与模型回报按时刻交错，**没被回复到的 GT 也要在**。

一段会话有两件事要同时看见：

1. **哪些回报判对了**——每条回报落在哪个回合窗口、窗口里的主说话人是谁、报的编号对不对；
2. **哪些话说出去没有回应**——落在所有回报窗口之外、或只压到不合规回报的 GT 句。
   只列回报会让读表的人以为「模型没报的话不存在」，那种漏报恰恰是覆盖率掉下去的原因。

判据不在这里重写：窗口、主说话人、编号语义全部复用
`agibot.capabilities.evaluation.perception_eval.evaluate` 的同一套函数。

命令行（排查单场时用）：

    python3 -m agibot.workflows.perception_bench.session_view <run_dir> <sut> <case_id>
"""

import json
import sys
from pathlib import Path

from agibot.capabilities.evaluation.perception_eval.evaluate import (
    gt_in_window,
    load_turns,
    main_speaker,
    speaker_number,
    turn_windows,
)


def _load(run_dir, sut, case_id):
    run_dir = Path(run_dir)
    gt_path = run_dir / "000_gt" / f"{case_id}.json"
    turns_path = run_dir / "001_beats" / sut / case_id / "turns.jsonl"
    if not gt_path.is_file():
        raise FileNotFoundError(f"{gt_path} 不存在（先跑真值）")
    if not turns_path.is_file():
        raise FileNotFoundError(f"{turns_path} 不存在（这场没跑过模型）")
    gold = json.loads(gt_path.read_text(encoding="utf-8"))
    return gold, load_turns(turns_path)


def render_session(run_dir, sut, case_id):
    """返回 markdown 行列表。"""
    gold, reports = _load(run_dir, sut, case_id)
    turns = sorted(gold.get("turns") or (), key=lambda turn: float(turn["start"]))
    windows = turn_windows(reports)
    speakers = {str(item.get("id")): item.get("description")
                for item in gold.get("speakers") or ()}

    lines = [f"### 会话 `{sut}` / `{case_id}`", ""]
    lines.append(f"{len(turns)} 句 GT、{len(reports)} 条回报。"
                 "窗口 = `(上一次回报, 这一次回报]`，只用来找 GT，不参与打分。")
    lines.append("")
    if speakers:
        lines.append("**真值说话人**")
        lines.append("")
        for key, text in speakers.items():
            lines.append(f"- `{key}`：{text or '（无人工描述）'}")
        lines.append("")

    # ---- 时间轴 ----
    events = [(float(turn["start"]), 0, "GT", turn) for turn in turns]
    events += [(win["end_s"], 1, "MODEL", win) for win in windows]
    events.sort(key=lambda item: (item[0], item[1]))

    lines.append("**时间轴**（GT 行是句子起点；回报行是这次回报的时刻，即窗口右端）")
    lines.append("")
    lines.append("| 时刻 s | 事件 | 说话人 | 内容 | 类别 / 朝向 | 判定 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for at, _order, kind, obj in events:
        if kind == "GT":
            text = (obj.get("text") or "").replace("|", "\\|")
            lines.append(f"| {at:.2f} | GT | {obj['speaker']} "
                         f"[{float(obj['start']):.2f}–{float(obj['end']):.2f}] | {text} | "
                         f"{obj.get('kind') or '—'} / {obj.get('facing') or '—'} | — |")
            continue
        report = obj["report"]
        active = gt_in_window(turns, obj["start_s"], obj["end_s"])
        gold_main = main_speaker(active) if active else None
        number = report.get("speaker_id")
        if gold_main is None:
            verdict = "窗内无 GT"
        elif not report.get("ok") or number is None:
            verdict = "**不符合规**" if not obj.get("scored", True) else "**报错（不合规）**"
        elif speaker_number(gold_main) == number + 1:
            verdict = "**对**"
        else:
            verdict = "**错**"
        utterance = (report.get("utterance") or "").replace("|", "\\|")
        lines.append(f"| {at:.2f} | 回报 | — | 窗{obj['index']} "
                     f"({obj['start_s']:.2f}–{obj['end_s']:.2f}] "
                     f"`speaker_id={number}` 「{utterance}」 | "
                     f"主说话人 `{gold_main or '—'}` / 报 `{report.get('addressed_to') or '—'}` | "
                     f"{verdict} |")
    lines.append("")

    # ---- 没被回报到的 GT ----
    uncovered = []
    for index, turn in enumerate(turns):
        hit_ok = False
        hit_any = False
        for win in windows:
            if not gt_in_window([turn], win["start_s"], win["end_s"]):
                continue
            hit_any = True
            if win["report"].get("ok") and win.get("scored", True):
                hit_ok = True
                break
        if not hit_ok:
            uncovered.append((index, turn, hit_any))

    lines.append("**系统没回复到的 GT**")
    lines.append("")
    if not uncovered:
        lines.append("> 每一句 GT 都落在至少一条合规回报的窗口里。")
    else:
        lines.append("| # | 说话人 | 起–止 s | GT 原话 | 类别 / 朝向 | 情况 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for index, turn, hit_any in uncovered:
            text = (turn.get("text") or "").replace("|", "\\|")
            state = ("窗口压到了，但那条回报不合规/被打断" if hit_any
                     else "落在所有回报窗口之后（或者模型根本没开口）")
            lines.append(f"| {index} | {turn['speaker']} | "
                         f"{float(turn['start']):.2f}–{float(turn['end']):.2f} | {text} | "
                         f"{turn.get('kind') or '—'} / {turn.get('facing') or '—'} | {state} |")
        lines.append("")
        lines.append(f"> 共 {len(uncovered)}/{len(turns)} 句没被合规回报覆盖。"
                     "这些句子不参与归属与 CER 的分母，但**在覆盖指标里照样占段**。")
    lines.append("")
    return lines


def main(argv):
    if len(argv) != 4:
        raise SystemExit("用法：python3 -m agibot.workflows.perception_bench.session_view "
                         "<run_dir> <sut> <case_id>")
    print("\n".join(render_session(argv[1], argv[2], argv[3])))


if __name__ == "__main__":
    main(sys.argv)
