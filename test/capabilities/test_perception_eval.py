"""`perception_eval`（**回合口径**）：主说话人归属 / 转写 / 覆盖 / 描述配对。

守的几件事都是"错了看起来像正常数字"的类型：

1. **一次工具调用 = 一个回合**，窗口 `(上一个回报, 这次回报]` 只用来找 GT；
2. **判主说话人**（窗口内重叠最久的那位），不是判集合——任务口径是"区分并回复主说话人"；
3. **编号直接可比**：真值 `SPK1` 与工具 `speaker_id=0` 是同一套语义（首次出场顺序），
   另给映射后的一档诊断"分得清人但编号错"；
4. **分母不干净要说出来**：窗口内没有 GT 说话的回报进 `spurious_reports`，不算错；
   没有金标描述的说话人不进描述分母。
"""

import json

import pytest

from agibot.capabilities.evaluation.perception_eval import (
    PerceptionEvalTask,
    description_pairs,
    evaluate_addressed,
    evaluate_attribution,
    evaluate_coverage,
    evaluate_transcription,
    gt_text,
    main_speaker,
    main_speaker_turn,
    speaker_number,
    turn_windows,
)

_GT = [
    {"start": 1.0, "end": 3.0, "speaker": "SPK1", "text": "我要一份牛肉面",
     "kind": "user_request"},
    {"start": 5.0, "end": 7.0, "speaker": "SPK2", "text": "我要鸡翅微辣",
     "kind": "user_request"},
]


def _report(at_s, speaker_id, *, appearance="戴眼镜的女士", utterance="…", ok=True):
    return {"at_s": at_s, "call_id": f"c{at_s}", "tool": "report_current_speaker", "ok": ok,
            "speaker_id": speaker_id, "appearance": appearance, "utterance": utterance,
            "error": None if ok else "缺字段"}


def _windows(reports):
    return turn_windows(sorted(reports, key=lambda item: item["at_s"]))


def test_windows_are_half_open_intervals_ending_at_each_report():
    windows = _windows([_report(4.0, 0), _report(9.0, 1)])
    assert [(window["start_s"], window["end_s"]) for window in windows] == [(0.0, 4.0), (4.0, 9.0)]


def test_main_speaker_ignores_speech_aimed_at_someone_else():
    """主说话人只从**冲机器人说**的三类里取：旁人的背景话不是回应对象。

    实测 `dq_001`：用户问「雨后为什么会有彩虹」，旁边的人紧接着说了句更长的旁话。按「最后
    开口」判会判成旁人；按 kind 过滤才对。
    """
    active = [
        {"start": 0.0, "end": 2.0, "speaker": "SPK1", "text": "雨后为什么会有彩虹？",
         "kind": "user_request"},
        {"start": 2.1, "end": 5.0, "speaker": "SPK2", "text": "你那把伞借我一下",
         "kind": "background_speech"},
    ]
    assert main_speaker(active) == "SPK1"


def test_main_speaker_is_the_last_addressed_speaker():
    """两位都在对机器人说话时，取最后开口的那位（模型回的是刚听完的那句）。"""
    active = [
        {"start": 0.0, "end": 1.0, "speaker": "SPK1", "text": "甲", "kind": "user_request"},
        {"start": 1.0, "end": 5.0, "speaker": "SPK2", "text": "乙", "kind": "user_interruption"},
    ]
    assert main_speaker(active) == "SPK2"


def test_main_speaker_falls_back_when_nothing_is_addressed():
    """一条冲机器人说的都没有时退回「最后开口」，别判成判不了。"""
    active = [{"start": 0.0, "end": 1.0, "speaker": "SPK1", "text": "甲",
               "kind": "talking_to_other"},
              {"start": 1.0, "end": 2.0, "speaker": "SPK2", "text": "乙",
               "kind": "background_speech"}]
    assert main_speaker(active) == "SPK2"


def test_speaker_number_parses_only_the_known_shape():
    assert speaker_number("SPK3") == 3
    assert speaker_number("CM01") is None
    assert speaker_number(None) is None


def test_attribution_compares_numbers_directly():
    """`speaker_id=0` 与 `SPK1` 是同一套语义，直接比就是满分。"""
    windows = _windows([_report(4.0, 0, utterance="我要一份牛肉面"),
                        _report(9.0, 1, utterance="我要鸡翅微辣")])
    result = evaluate_attribution(windows, _GT)
    assert result["status"] == "measured"
    assert result["attribution_accuracy"] == 1.0
    assert result["attribution_accuracy_mapped"] == 1.0
    assert result["turns_used"] == 2


def test_off_by_one_numbering_is_visible_in_the_mapped_view_only():
    """模型把第一个人编成 1：直接比错，映射后对——这正是两档要分开读的原因。"""
    windows = _windows([_report(4.0, 1), _report(9.0, 2)])
    result = evaluate_attribution(windows, _GT)
    assert result["attribution_accuracy"] == 0.0
    assert result["attribution_accuracy_mapped"] == 1.0


def test_a_report_inside_silence_is_counted_as_spurious_not_wrong():
    windows = _windows([_report(4.0, 0), _report(9.0, 1), _report(20.0, 0)])
    result = evaluate_attribution(windows, _GT)
    assert result["spurious_reports"] == 1
    assert result["turns_used"] == 2          # 多报不进分母


def test_an_invalid_report_still_counts_in_the_denominator():
    """报了但参数不合法 = 没答对，不是没答。"""
    windows = _windows([_report(4.0, None, ok=False), _report(9.0, 1)])
    result = evaluate_attribution(windows, _GT)
    assert result["turns_used"] == 2
    assert result["attribution_accuracy"] == 0.5


def test_no_scored_turns_is_not_a_zero_score():
    # 第一个窗口 (0, 0.5] 在 GT 开口（1.0 s）之前——没有可判的回合，不是 0 分
    windows = _windows([_report(0.5, 0)])
    assert evaluate_attribution(windows, _GT)["status"] == "no_scored_turns"


def test_transcription_compares_only_the_main_speakers_text():
    """CER 只拿主说话人的原话比：模型一次只报一句，拿整窗文本比会把「只报主说话人」记成漏内容。"""
    windows = _windows([_report(4.0, 0, utterance="我要一份牛肉面")])
    assert gt_text([_GT[0]]) == "我要一份牛肉面"
    assert gt_text(_GT, "SPK1") == "我要一份牛肉面"
    assert evaluate_transcription(windows, _GT)["cer"] == 0.0


def test_transcription_counts_empty_reports_without_dropping_the_window():
    windows = _windows([_report(4.0, 0, utterance=None)])
    result = evaluate_transcription(windows, _GT)
    assert result["turns_used"] == 1
    assert result["empty_reports"] == 1


def test_coverage_counts_gt_segments_that_got_at_least_one_report():
    gt = [
        {"start": 0.0, "end": 1.0, "speaker": "SPK1", "text": "甲"},
        {"start": 1.2, "end": 2.0, "speaker": "SPK1", "text": "甲接着说"},   # 同一段
        {"start": 8.0, "end": 9.0, "speaker": "SPK2", "text": "乙"},        # 另一段
    ]
    windows = _windows([_report(3.0, 0)])
    result = evaluate_coverage(windows, gt)
    assert result["segments"] == 2
    assert result["covered"] == 1
    assert result["coverage"] == 0.5


def test_description_pairs_aggregate_by_number_and_skip_blank_gold():
    speakers = [{"id": "SPK1", "description": "戴黑框眼镜的长发年轻女性"},
                {"id": "SPK2", "description": None}]
    reports = [_report(1.0, 0, appearance="戴眼镜的女士"),
               _report(2.0, 0, appearance="长发女性"),
               _report(3.0, 1, appearance="穿夹克的男子")]
    block = description_pairs(reports, speakers)
    assert block["status"] == "pending_judge"
    assert len(block["pairs"]) == 1
    pair = block["pairs"][0]
    assert pair["speaker"] == "SPK1"
    assert pair["model_descriptions"] == ["戴眼镜的女士", "长发女性"]
    assert block["skipped"]["speakers_without_gold_description"] == ["SPK2"]


def test_no_gt_description_is_not_a_zero_score():
    block = description_pairs([_report(1.0, 0)], [{"id": "SPK1", "description": None}])
    assert block["status"] == "no_gt_descriptions"


def test_no_model_description_is_not_a_zero_score():
    block = description_pairs([_report(1.0, 0, appearance=None)],
                              [{"id": "SPK1", "description": "戴眼镜的女士"}])
    assert block["status"] == "no_model_descriptions"


def test_run_case_reads_turns_and_gt(tmp_path):
    turns_path = tmp_path / "turns.jsonl"
    turns_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False)
                  for row in [_report(4.0, 0, utterance="我要一份牛肉面"),
                              _report(9.0, 1, utterance="我要鸡翅微辣")]) + "\n",
        encoding="utf-8")
    gt_path = tmp_path / "gt.json"
    gt_path.write_text(json.dumps({
        "turns": _GT,
        "speakers": [{"id": "SPK1", "description": "戴眼镜的女士"},
                     {"id": "SPK2", "description": None}],
        "speaker_gt_source": "inline:human_gold", "asr_gt_source": "human_gold",
        "expected_people": 2}), encoding="utf-8")

    result = PerceptionEvalTask().run_case(json.dumps({
        "case_id": "dq_001", "subtask": "dq", "sut": "dashscope_omni",
        "instruction_channel": "session_tools", "turns": str(turns_path),
        "gt": str(gt_path)}))
    payload = json.loads(result.content)
    assert payload["report_count"] == 2
    assert payload["valid_reports"] == 2
    assert payload["attribution"]["attribution_accuracy"] == 1.0
    assert payload["transcription"]["cer"] == 0.0
    assert payload["description"]["status"] == "pending_judge"


def test_a_missing_turns_file_names_the_step_that_did_not_run(tmp_path):
    gt_path = tmp_path / "gt.json"
    gt_path.write_text(json.dumps({"turns": _GT, "speakers": []}), encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="没跑过模型"):
        PerceptionEvalTask().run_case(json.dumps({
            "case_id": "x", "turns": str(tmp_path / "nope.jsonl"), "gt": str(gt_path)}))


def test_a_cancelled_report_is_not_scored_as_a_wrong_answer():
    """用户插话把回复取消时，已经发了一半的参数解不出来——那是打断，不是答错。

    这一轮仍占窗口（后面的 GT 不会被算进更早的窗口），但不进归属/CER 的分母。
    """
    reports = [_report(4.0, 0, utterance="我要一份牛肉面"),
               {"at_s": 9.0, "call_id": "c2", "tool": "report_current_speaker",
                "ok": False, "speaker_id": None, "appearance": None, "utterance": None,
                "error": "响应被取消（用户插话），参数不完整", "cancelled": True}]
    windows = _windows(reports)
    assert [window["scored"] for window in windows] == [True, False]

    attribution = evaluate_attribution(windows, _GT)
    assert attribution["turns_used"] == 1          # 被取消的那一轮不进分母
    assert attribution["attribution_accuracy"] == 1.0
    transcription = evaluate_transcription(windows, _GT)
    assert transcription["turns_used"] == 1
    assert transcription["cer"] == 0.0


def test_truncated_counts_only_the_unparsable_cancellations(tmp_path):
    """被取消但参数完整的回报仍是可判的，不能从合规分母里扣掉——否则合规率会超过 100%。"""
    turns_path = tmp_path / "turns.jsonl"
    rows = [
        _report(4.0, 0, utterance="我要一份牛肉面"),
        dict(_report(9.0, 1, utterance="我要鸡翅微辣"), cancelled=True),   # 取消但完整
        {"at_s": 12.0, "call_id": "c3", "tool": "report_current_speaker", "ok": False,
         "speaker_id": None, "appearance": None, "utterance": None,
         "error": "响应被取消（用户插话），参数不完整", "cancelled": True},
    ]
    turns_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                          encoding="utf-8")
    gt_path = tmp_path / "gt.json"
    gt_path.write_text(json.dumps({"turns": _GT, "speakers": []}), encoding="utf-8")

    payload = json.loads(PerceptionEvalTask().run_case(json.dumps({
        "case_id": "dq_001", "turns": str(turns_path), "gt": str(gt_path)})).content)
    assert payload["report_count"] == 3
    assert payload["valid_reports"] == 2
    assert payload["truncated_reports"] == 1          # 只数参数不完整的那条


def _turn(start, end, speaker, *, facing=None, kind="user_request"):
    return {"start": start, "end": end, "speaker": speaker, "text": "…",
            "kind": kind, "facing": facing}


def test_main_speaker_turn_is_the_last_addressed_turn():
    active = [
        _turn(0.0, 2.0, "SPK1", facing="camera"),
        _turn(2.5, 4.0, "SPK2", facing="other_person", kind="background_speech"),
        _turn(4.2, 5.0, "SPK1", facing="camera"),
    ]
    assert main_speaker_turn(active)["end"] == 5.0
    assert main_speaker_turn(active)["speaker"] == "SPK1"


def test_addressed_compares_only_when_the_main_speaker_is_correct():
    turns = [_turn(0, 5, "SPK1", facing="camera"),
             _turn(6, 10, "SPK2", facing="other_person")]
    windows = _windows([
        _report(4.0, 0),   # 人对了，camera == camera：命中
        _report(7.0, 1),   # 人对了，camera != other_person：未命中
        _report(8.0, 0),   # 人报错了：不进主分母
    ])
    for window, addressed in zip(windows, ["camera", "camera", "camera"]):
        window["report"]["addressed_to"] = addressed
    result = evaluate_addressed(windows, turns)
    assert result["status"] == "measured"
    assert result["turns_used"] == 2          # 只数主说话人报对的
    assert result["hit"] == 1
    assert result["addressed_accuracy"] == 0.5
    assert result["all_turns"] == 3           # 诊断口径不要求报对人
    assert result["addressed_accuracy_all"] == pytest.approx(1 / 3, abs=1e-4)


def test_addressed_reports_no_gt_facing_instead_of_zero():
    turns = [_turn(0, 5, "SPK1", facing=None)]
    windows = _windows([_report(4.0, 0)])
    windows[0]["report"]["addressed_to"] = "camera"
    result = evaluate_addressed(windows, turns)
    assert result["status"] == "no_gt_facing"
    assert result["no_facing_windows"] == 1
    assert "addressed_accuracy" not in result
