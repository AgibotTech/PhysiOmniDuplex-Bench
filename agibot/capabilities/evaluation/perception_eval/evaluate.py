"""感知判据（**回合口径**）：主说话人归属 / 带说话人的转写 / 说话人描述。

**一次工具调用 = 一个回合**。自由会话口径下模型自己决定何时说、说多少，我方不再按拍收口，
所以「拍」只是内部收集窗口；有评测含义的单元是它每次回复时报出的那条工具调用
（`report_current_speaker`：相对编号 / 最显著外貌 / 这一轮说的话 / 对谁说的）。

三块各有一个「分母不干净」的问题，**必须写进产物而不是悄悄替换**：

1. **归属**：分母是「窗口内有 GT 说话」的回合。窗口 = `(上一次工具调用, 这一次工具调用]`，
   只用来找 GT，不参与打分。判的是**主说话人**——与 GT turn 重叠最久的那个说话人
   （「区分并回复主说话人」是这条线的任务口径，不是判集合）。
2. **转写**：同一窗口里的 GT 文本按 `start` 顺序拼接，与工具里的 `utterance` 比；CER 走
   `core.text.metrics.error_rate`（按 CJK 自动选 CER）。**GT 是人工金标**（`human_gold`）。
3. **描述**：模型给的外貌特征与金标描述是不是同一个人，文本判不了——「戴眼镜的女士」与
   「戴黑框眼镜的长发女性」是同一个人。所以本能力只负责**配对**（按 `speaker_id` 聚合，
   不做标签映射：编号语义与真值同一套），判分交给 `speaker_description_judge`。

**编号语义直接可比**：真值的 `SPK1/SPK2` 按首次出场顺序编，工具契约要求模型也按首次出场顺序
编（第一个说话的人 0）。所以 `speaker_id + 1` 与 `SPKn` 可以直接比；另给一档
`attribution_accuracy_mapped`（先做一对一映射）用来区分「分得清人但编号错」与「根本没分清」。

**没有金标描述的说话人不进描述分母**；**窗口里没有人说话的回报单列 `spurious_reports`**——
它不是错，是模型对着静音回了一句。
"""

import json
from collections import Counter, defaultdict
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.core.text.metrics import error_rate, normalize_pair_for_cer
from agibot.runtime.task import BaseTask, TaskResult

#: 判定「这个窗口里 GT 这个人在说话」时，与窗口重叠至少这么多秒。0.2 s 挡掉「刚好压在
#: 回合边界上的相邻句尾」。
MIN_OVERLAP_S = 0.2


def load_turns(path):
    """`turns.jsonl` → `[{at_s, call_id, tool, ok, speaker_id, appearance, utterance,
    addressed_to}]`。"""
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def turn_windows(reports):
    """回合窗口：第 k 个回合 = `(上一个工具调用时刻, 本次工具调用时刻]`，第一个从 0 起。

    **所有回报都进窗口表**（包括 `ok=False` 的）：它仍然是模型在那个时刻开的一次口，
    把失败的回报从时间轴上抹掉会让后面那一段 GT 被算进更早的窗口。

    每一行多一个 `scored`：因用户插话被取消、参数截断的那些回合**不进分母**——它没答完是
    打断造成的，不是答错。`attribution` / `transcription` 据此跳过，但窗口本身仍占位。
    """
    windows = []
    previous = 0.0
    for index, report in enumerate(reports):
        at = float(report.get("at_s") or 0.0)
        windows.append({"index": index, "start_s": previous, "end_s": at,
                        "report": report,
                        "scored": not report.get("cancelled")})
        previous = at
    return windows


def gt_in_window(turns, start, end, min_overlap=MIN_OVERLAP_S):
    """与 `[start, end)` 重叠够久的 GT turn。"""
    hits = []
    for turn in turns or ():
        overlap = min(float(turn["end"]), end) - max(float(turn["start"]), start)
        if overlap >= min_overlap:
            hits.append(turn)
    return hits


#: **冲着机器人说**的三类。另外两类（`talking_to_other` / `background_speech`）是冲着别人说的，
#: 按任务口径不构成「主说话人」——模型不该把它们当成回应对象。
ADDRESSED_KINDS = frozenset({"user_request", "user_interruption", "user_backchannel"})


def addressing_turns(active_turns):
    """窗口内真正冲机器人说的那几条；一条都没有时退回全部（宁可判，也不凭空判不了）。"""
    addressed = [turn for turn in active_turns if turn.get("kind") in ADDRESSED_KINDS]
    return addressed or list(active_turns)


def main_speaker(active_turns):
    """主说话人 = 窗口内**冲机器人说的那几类**里，最后一个开口的那位。

    两条都踩过：

    - 按时长取：`dq_001` 里旁人的背景话更长，会把主说话人判成旁人；
    - 按「最后开口」但不分类：旁人的话刚好落在回报前，同样判错。

    任务口径是「区分并回复主要用户」，而 `kind` 就是这条线自己的定义（`user_request` /
    `user_interruption` / `user_backchannel` 才是冲机器人说的）。窗口里一条都没有时退回按
    「最后开口」判，并在 `attribution` 里记 `decided_by="fallback"` 便于复核。
    """
    candidates = addressing_turns(active_turns)
    best, best_end = None, float("-inf")
    for turn in candidates:
        end = float(turn["end"])
        if end > best_end:
            best, best_end = turn["speaker"], end
    return best


def gt_text(active_turns, speaker=None):
    """窗口内 GT 文本，按起点排序后拼接。

    给了 `speaker` 就只拼**那一位**的句子：模型一次只报一句原话，拿另一位的话去比 CER 会把
    「它只报了主说话人」记成「它漏了一半内容」。
    """
    ordered = sorted(active_turns, key=lambda turn: (float(turn["start"]), float(turn["end"])))
    if speaker is not None:
        ordered = [turn for turn in ordered if turn["speaker"] == speaker]
    return "".join(str(turn.get("text") or "") for turn in ordered)


def speaker_number(speaker):
    """`SPK3` → `3`；不是这个形状的返回 `None`（**不猜**）。"""
    text = str(speaker or "")
    if text.startswith("SPK") and text[3:].isdigit():
        return int(text[3:])
    return None


def evaluate_attribution(windows, turns):
    """主说话人归属：直接比（编号语义同一套）+ 映射后比（诊断）+ 覆盖 + 多报。"""
    scored = hit = mapped_hit = 0
    spurious = 0
    observed = Counter()
    pairs = []
    for window in windows:
        if not window.get("scored", True):
            continue
        report = window["report"]
        active = gt_in_window(turns, window["start_s"], window["end_s"])
        if not active:
            if report.get("ok") and report.get("speaker_id") is not None:
                spurious += 1
            continue
        if not report.get("ok") or report.get("speaker_id") is None:
            # 模型报了一条但参数不合法：算在分母里、算错——它确实没答对，不是没答。
            scored += 1
            continue
        scored += 1
        number = report["speaker_id"] + 1
        observed[number] += 1
        gold = main_speaker(active)
        pairs.append({"window": window["index"], "gold": gold,
                      "gold_addressed": any(turn.get("kind") in ADDRESSED_KINDS
                                            for turn in active),
                      "model_number": number, "model_id": report["speaker_id"]})
        if speaker_number(gold) == number:
            hit += 1
    if not scored:
        return {"status": "no_scored_turns", "turns_used": 0,
                "gt_speakers": len({turn["speaker"] for turn in turns or ()})}
    mapping = _greedy_mapping(pairs)
    for pair in pairs:
        if mapping.get(pair["model_number"]) == pair["gold"]:
            mapped_hit += 1
    fallback = sum(1 for pair in pairs if not pair.get("gold_addressed"))
    return {
        "status": "measured",
        "turns_used": scored,
        # 这一批里有几成的窗口「一条冲机器人说的都没有」——那些窗口的主说话人是从旁人里
        # 退回来的，读归属时要打折
        "fallback_windows": fallback,
        "gt_speakers": len({turn["speaker"] for turn in turns or ()}),
        "predicted_speakers": len(observed),
        "speaker_count_error": len(observed) - len({turn["speaker"] for turn in turns or ()}),
        "attribution_accuracy": _ratio(hit, scored),
        "attribution_accuracy_mapped": _ratio(mapped_hit, scored),
        "spurious_reports": spurious,
        "mapping": {str(key): value for key, value in mapping.items()},
    }


def _greedy_mapping(pairs):
    """模型编号 → GT 说话人的一对一贪心映射（按共现次数从高到低）。

    只用于诊断「分得清人、编号对不上」；主指标是直接比。
    """
    counts = defaultdict(Counter)
    for pair in pairs:
        counts[pair["model_number"]][pair["gold"]] += 1
    ranked = sorted(((count, number, gold) for number, counter in counts.items()
                     for gold, count in counter.items()),
                    key=lambda item: (-item[0], item[1], item[2]))
    mapping, used = {}, set()
    for _count, number, gold in ranked:
        if number in mapping or gold in used:
            continue
        mapping[number] = gold
        used.add(gold)
    return mapping


def evaluate_transcription(windows, turns):
    """回合级 CER：逐回合 GT 文本 vs 工具里的 `utterance`。"""
    reference, hypothesis = [], []
    usable = 0
    empty = 0
    for window in windows:
        if not window.get("scored", True):
            continue
        active = gt_in_window(turns, window["start_s"], window["end_s"])
        if not active:
            continue
        usable += 1
        report = window["report"]
        text = report.get("utterance") if report.get("ok") else None
        if not text:
            empty += 1
        reference.append(gt_text(active, main_speaker(active)))
        hypothesis.append(text or "")
    if not usable:
        return {"status": "no_scored_turns", "turns_used": 0}
    return {
        "status": "measured",
        "turns_used": usable,
        "cer": round(error_rate("".join(reference), "".join(hypothesis)), 4),
        "empty_reports": empty,
    }


def evaluate_coverage(windows, turns):
    """覆盖：GT 侧「主说话人连续段」里有 ≥1 个回合落在其中的比例。

    连续段 = 相邻 turn 的说话人相同、且间隔 < `SEGMENT_GAP_S` 时并成一段。段是「这一轮谁在说」
    的自然单元——一位顾客连说三句，模型报一次就够了；三句各报一次也不会多算。
    """
    segments = _gt_segments(turns)
    if not segments:
        return {"status": "no_gt_speech", "segments": 0}
    covered = 0
    for segment in segments:
        for window in windows:
            if not window["report"].get("ok") or not window.get("scored", True):
                continue
            if gt_in_window([segment], window["start_s"], window["end_s"]):
                covered += 1
                break
    return {"status": "measured", "segments": len(segments),
            "covered": covered, "coverage": _ratio(covered, len(segments))}


#: 两句话之间静默超过它就断成两段（新一轮）。
SEGMENT_GAP_S = 1.0


#: 「对谁说的」的合法取值，与 GT 的 `facing` 同一套枚举。
ADDRESS_TARGETS = frozenset({"camera", "other_person"})


def main_speaker_turn(active_turns):
    """窗口内主说话人对应的那条 turn（与 `main_speaker` 同口径，取最后开口的那条）。"""
    candidates = addressing_turns(active_turns)
    best = None
    for turn in candidates:
        if best is None or float(turn["end"]) > float(best["end"]):
            best = turn
    return best


def evaluate_addressed(windows, turns):
    """对谁说的：模型 `addressed_to` 与主说话人 GT turn 的 `facing` 比。

    这是「聚焦」指标：评估模型分辨**这句话是对镜头说、还是对旁边的人说**的能力。

    分母分两档：

    - `addressed_accuracy`（主指标）：模型主说话人**报对了**、且该 turn 有 `facing` 的回合。
      报错人时 `addressed_to` 指向的是另一个人，混进来会把「认错人」算成「对谁说错」。
    - `addressed_accuracy_all`（诊断）：不要求报对人，只看有 `facing` 的回合。

    GT `facing` 缺失（老 `000_gt` 没搬这个字段）记 `no_gt_facing`，**不是 0 分**。
    """
    correct = correct_hit = all_used = all_hit = 0
    no_facing = 0
    for window in windows:
        if not window.get("scored", True):
            continue
        report = window["report"]
        if not report.get("ok") or report.get("addressed_to") not in ADDRESS_TARGETS:
            continue
        active = gt_in_window(turns, window["start_s"], window["end_s"])
        if not active:
            continue
        turn = main_speaker_turn(active)
        facing = turn.get("facing") if turn else None
        if facing not in ADDRESS_TARGETS:
            no_facing += 1
            continue
        all_used += 1
        all_hit += report["addressed_to"] == facing
        gold = main_speaker(active)
        if (report.get("speaker_id") is not None
                and speaker_number(gold) == report["speaker_id"] + 1):
            correct += 1
            correct_hit += report["addressed_to"] == facing
    if not all_used:
        return {"status": "no_gt_facing", "turns_used": 0, "no_facing_windows": no_facing}
    return {
        "status": "measured",
        "turns_used": correct,
        "hit": correct_hit,
        "addressed_accuracy": (round(correct_hit / correct, 4) if correct else None),
        "all_turns": all_used,
        "all_hit": all_hit,
        "addressed_accuracy_all": round(all_hit / all_used, 4),
        "no_facing_windows": no_facing,
    }


def _gt_segments(turns):
    ordered = sorted(turns or (), key=lambda turn: (float(turn["start"]), float(turn["end"])))
    segments = []
    for turn in ordered:
        if (segments and segments[-1]["speaker"] == turn["speaker"]
                and float(turn["start"]) - segments[-1]["end"] < SEGMENT_GAP_S):
            segments[-1]["end"] = max(segments[-1]["end"], float(turn["end"]))
            continue
        segments.append({"speaker": turn["speaker"], "start": float(turn["start"]),
                         "end": float(turn["end"])})
    return segments


def description_pairs(reports, speakers):
    """把模型**同一编号**上给过的外貌特征聚成一条线索，按编号落到 GT 说话人。

    `speakers` 是 `000_gt` 的 `speakers`（`[{id, description}]`）。返回
    `{"status": ..., "pairs": [...], "skipped": {...}}`。

    **按编号聚合，不按回合**：同一个人跨回合可能换着说法——那正是「前后一致」要判的，
    所以原文全部留着，不预先去重合并。**不做标签映射**：编号语义与真值同一套（见模块头）。
    """
    gold = {str(item.get("id")): (item.get("description") or "").strip()
            for item in speakers or () if isinstance(item, dict)}
    described = {key for key, value in gold.items() if value}
    if not described:
        return {"status": "no_gt_descriptions", "pairs": [], "skipped": {}}

    collected = defaultdict(list)
    turns_with = Counter()
    for report in reports or ():
        if not report.get("ok") or report.get("appearance") is None:
            continue
        number = report.get("speaker_id")
        if number is None:
            continue
        collected[number].append(report["appearance"])
        turns_with[number] += 1
    if not collected:
        return {"status": "no_model_descriptions", "pairs": [],
                "skipped": {"reason": "模型没有给出任何外貌特征"}}

    pairs, undescribed, unknown_number = [], [], []
    for number, appearances in sorted(collected.items()):
        speaker = f"SPK{number + 1}"
        if speaker not in gold:
            # 模型编出了一个场上没有的人：不是描述问题，是编号超出真值人数
            unknown_number.append(number)
            continue
        if speaker not in described:
            undescribed.append(speaker)
            continue
        pairs.append({"speaker": speaker, "label": str(number), "gold": gold[speaker],
                      "model_descriptions": appearances,
                      "beats_with_description": turns_with[number]})
    missing = sorted(described - {pair["speaker"] for pair in pairs})
    skipped = {}
    if unknown_number:
        skipped["numbers_without_gold_speaker"] = sorted(unknown_number)
    if undescribed:
        skipped["speakers_without_gold_description"] = sorted(set(undescribed))
    if missing:
        skipped["described_speakers_without_model_description"] = missing
    status = "pending_judge" if pairs else "no_label"
    return {"status": status, "pairs": pairs, "skipped": skipped}


def _ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def _overlap_ratio(reference, hypothesis):
    """两个字串的字符级重叠占参考长度的比例（判「这段文字算不算对上了」）。"""
    ref, hyp = normalize_pair_for_cer(reference, hypothesis)
    if not ref:
        return 0.0
    from difflib import SequenceMatcher

    matcher = SequenceMatcher(None, ref, hyp, autojunk=False)
    return sum(block.size for block in matcher.get_matching_blocks()) / len(ref)


class PerceptionEvalTask(BaseTask):
    """一个 case 一份指标。`text` 是一份 spec（JSON 字符串或对象）。

    零模型调用：只读 `turns.jsonl`（模型侧）与 `000_gt/<case>.json`（真值）。
    """

    config_name = "perception_eval"
    needs_model = False
    main_suffix = ".json"

    def run_case(self, text):
        spec = json.loads(text) if isinstance(text, str) else dict(text or {})
        case_id = spec.get("case_id")
        if not case_id:
            raise ValueError("spec 缺 case_id")
        turns_path = Path(spec["turns"])
        gt_path = Path(spec["gt"])
        if not turns_path.is_file():
            raise FileNotFoundError(f"{turns_path} 不存在（这场没跑过模型）")
        if not gt_path.is_file():
            raise FileNotFoundError(f"{gt_path} 不存在（先跑真值）")

        gt = json.loads(gt_path.read_text(encoding="utf-8"))
        reports = load_turns(turns_path)
        windows = turn_windows(reports)
        gold_turns = gt.get("turns") or ()

        payload = {
            "case_id": case_id,
            "subtask": spec.get("subtask"),
            "sut": spec.get("sut"),
            "model": spec.get("model"),
            "instruction_channel": spec.get("instruction_channel"),
            "drive": "free",
            "report_count": len(reports),
            "valid_reports": sum(1 for report in reports
                                 if report.get("ok") and report.get("speaker_id") is not None),
            # 因用户插话被取消、**参数被截断**的回报。它们既不算「合规」，也不该算「答错」——
            # 单独计数，读报告时先扣掉它再判格式守约率。
            # **只数 `ok=False` 的**：取消发生在参数收完之后的那一轮是完整可判的（实测 533 条
            # 回报里 65 条被取消，其中 2 条参数其实是全的），把它们一起扣掉会让合规率超过 100%。
            "truncated_reports": sum(1 for report in reports
                                     if report.get("cancelled") and not report.get("ok")),
            "speaker_gt_source": gt.get("speaker_gt_source"),
            "asr_gt_source": gt.get("asr_gt_source"),
            "expected_people": gt.get("expected_people"),
            "attribution": evaluate_attribution(windows, gold_turns),
            "addressed": evaluate_addressed(windows, gold_turns),
            "transcription": evaluate_transcription(windows, gold_turns),
            "coverage": evaluate_coverage(windows, gold_turns),
            "description": description_pairs(reports, gt.get("speakers") or ()),
        }
        return TaskResult(dumps_json(payload), ".json")
