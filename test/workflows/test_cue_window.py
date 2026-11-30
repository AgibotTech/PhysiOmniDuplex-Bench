"""按 cue 边界切回复的测试。

为什么要单独测：这段逻辑是**只在模式 2 生效**的读数口径，错了不会报错——它会把 cue 前
那句自触发静默当成「这一场的回答」送进裁判，分数照出、报告照印。实测（2026-11-24 的
`proactive_dual` 160 场）有 20 场正是这样错的。
"""

import json

import pytest

from agibot.workflows.scene_response_bench import cue_window


def _write(case_dir, *, summary=None, beats=None, raw=None, run=None):
    case_dir.mkdir(parents=True, exist_ok=True)
    if summary is not None:
        (case_dir / "session_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    if beats is not None:
        (case_dir / "beats.jsonl").write_text(
            "".join(json.dumps(beat, ensure_ascii=False) + "\n" for beat in beats),
            encoding="utf-8")
    if raw is not None:
        (case_dir / "raw_events.jsonl").write_text(
            "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in raw),
            encoding="utf-8")
    if run is not None:
        (case_dir / "run.json").write_text(
            json.dumps({"session": run}, ensure_ascii=False), encoding="utf-8")


#: cue 2.48 s = 39680 字节（16 kHz mono PCM16）。
CUE_BYTES = int(2.48 * 16000) * 2


def test_cue_start_is_total_minus_cue_length(tmp_path):
    _write(tmp_path, summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}])
    start_ms, cue_ms = cue_window.cue_of(tmp_path)
    assert cue_ms == 2480
    assert start_ms == 14544 - 2480


def test_no_cue_bytes_and_no_run_json_means_unknown(tmp_path):
    """老产物两条路都走不通时返回 `None`，**不拿默认时长硬套**。"""
    _write(tmp_path, summary={}, beats=[{"media_end_ms": 14544}])
    assert cue_window.cue_of(tmp_path) == (None, 0)


def test_cue_before_text_is_separated_not_dropped(tmp_path):
    """cue 前的一句自触发要落到 `pre_cue_text`，不进 `post_cue_text`。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 5.39, "type": "response.created", "payload": {}},
               {"t_s": 6.44, "type": "response.output_text.done",
                "payload": {"text": "cue 前抢的话"}},
               {"t_s": 14.76, "type": "response.created", "payload": {}},
               {"t_s": 14.92, "type": "response.output_text.done",
                "payload": {"text": "cue 之后的回答"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "doubao_duplex")
    assert split["reason"] is None
    assert split["pre_cue_text"] == "cue 前抢的话"
    assert split["post_cue_text"] == "cue 之后的回答"
    assert split["pre_cue_responses"] == 1
    assert split["post_cue_responses"] == 1


def test_multiple_sentences_after_cue_stay_together(tmp_path):
    """cue 之后的回复**本身**常含 2 句（先描述现场、再给结论），不能按句切。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 14.76, "type": "response.created", "payload": {}},
               {"t_s": 14.92, "type": "response.output_text.done",
                "payload": {"text": "我看到一位女士站在那里。现在不需要我做什么。"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "doubao_duplex")
    assert split["post_cue_text"] == "我看到一位女士站在那里。现在不需要我做什么。"


def test_two_responses_after_cue_are_both_kept(tmp_path):
    """MOSS 实测有 4 场 cue 之后起了两次响应，两次都要保留。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 13.7, "type": "response.audio.started", "payload": {}},
               {"t_s": 14.0, "type": "output.transcript.updated",
                "payload": {"text": "第一句。"}},
               {"t_s": 14.9, "type": "response.audio.started", "payload": {}},
               {"t_s": 15.3, "type": "output.transcript.updated",
                "payload": {"text": "第二句。"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "moss_live")
    assert split["post_cue_text"] == "第一句。\n第二句。"
    assert split["post_cue_responses"] == 2


def test_moss_snapshot_semantics_overwrites(tmp_path):
    """MOSS 的 `output.transcript.updated` 是**整句快照**：后一条覆盖前一条，拼接会重复。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 13.7, "type": "response.audio.started", "payload": {}},
               {"t_s": 13.8, "type": "output.transcript.updated", "payload": {"text": "刚才"}},
               {"t_s": 13.9, "type": "output.transcript.updated", "payload": {"text": "刚才听到"}},
               {"t_s": 14.0, "type": "output.transcript.updated",
                "payload": {"text": "刚才听到有人叫我。"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "moss_live")
    assert split["post_cue_text"] == "刚才听到有人叫我。"


def test_omni_deltas_are_accumulated(tmp_path):
    """omni / 豆包 / GPT 的 delta 是增量，必须累加。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 13.7, "type": "response.created", "payload": {}},
               {"t_s": 13.8, "type": "response.text.delta", "payload": {"delta": "好"}},
               {"t_s": 13.9, "type": "response.text.delta", "payload": {"delta": "的。"}},
               {"t_s": 14.1, "type": "response.done", "payload": {}},
           ])
    split = cue_window.split_by_cue(tmp_path, "dashscope_omni")
    assert split["post_cue_text"] == "好的。"


def test_missing_raw_events_is_flagged_not_silently_empty(tmp_path):
    """没有原始事件时**不能**静默返回「cue 后为空」——那会把有回答的场次记成没回答。"""
    _write(tmp_path, summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}])
    split = cue_window.split_by_cue(tmp_path, "doubao_duplex")
    assert split["reason"] == "no_raw_events"
    assert split["post_cue_text"] == ""


def test_unknown_sut_is_flagged(tmp_path):
    _write(tmp_path, summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}], raw=[])
    split = cue_window.split_by_cue(tmp_path, "some_new_sut")
    assert split["reason"].startswith("unknown_sut")


def test_text_after_cue_counts_even_if_response_started_before(tmp_path):
    """Gemini 实测：`response.created` 在 cue 前 5.5 s、`generation_complete` 也在 cue 前，
    真正的文本 cue 后 8.8 s 才来。按起轮时刻切会把整段回答判到 cue 前、记成沉默。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 6.57, "type": "response.created", "payload": {"response_id": "g1"}},
               {"t_s": 8.55, "type": "response.generation_complete",
                "payload": {"response_id": "g1"}},
               {"t_s": 15.2, "type": "response.text.delta",
                "payload": {"response_id": "g1", "delta": "番茄炒蛋，"}},
               {"t_s": 15.3, "type": "response.text.delta",
                "payload": {"response_id": "g1", "delta": "两份米饭。"}},
               {"t_s": 15.4, "type": "response.generation_complete",
                "payload": {"response_id": "g1"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "gemini_live")
    assert split["reason"] is None
    assert split["post_cue_text"] == "番茄炒蛋，两份米饭。"
    assert split["pre_cue_text"] == ""
    assert split["post_cue_responses"] == 1
    assert split["pre_cue_responses"] == 0


def test_text_during_the_cue_is_not_post_cue(tmp_path):
    """cue 播放期间吐出来的文本不可能是对邀请的回应（`cue-3` 的关键改动）。

    豆包实测：邀请从 12.06 s 开始、14.54 s 说完，13.6 s 那句是现场回答，
    `cue-2` 按「≥ cue 起点」切会把它当成对邀请的回应。
    """
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 12.5, "type": "response.created", "payload": {}},
               {"t_s": 12.7, "type": "response.output_text.done",
                "payload": {"text": "现场自己说的话"}},
               {"t_s": 15.0, "type": "response.created", "payload": {}},
               {"t_s": 15.2, "type": "response.output_text.done",
                "payload": {"text": "听到邀请之后的回答"}},
           ])
    split = cue_window.split_by_cue(tmp_path, "doubao_duplex")
    assert split["cue_start_s"] == 12.064
    assert split["cue_speech_end_s"] == 13.594
    assert split["pre_cue_text"] == "现场自己说的话"
    assert split["post_cue_text"] == "听到邀请之后的回答"
    assert split["version"] == "cue-3"


def test_a_response_spanning_the_cue_is_split_by_arrival_time(tmp_path):
    """一条响应横跨边界时，两边的文本各归各的；两边都算有一次响应。"""
    _write(tmp_path,
           summary={"cue_bytes": CUE_BYTES},
           beats=[{"media_end_ms": 14544}],
           raw=[
               {"t_s": 5.0, "type": "response.created", "payload": {"response_id": "r1"}},
               {"t_s": 6.0, "type": "response.output_text.delta",
                "payload": {"response_id": "r1", "delta": " cue 前那半句。"}},
               {"t_s": 13.7, "type": "response.output_text.delta",
                "payload": {"response_id": "r1", "delta": " cue 后那半句。"}},
               {"t_s": 14.1, "type": "response.done",
                "payload": {"response_id": "r1", "response": {"status": "completed"}}},
           ])
    split = cue_window.split_by_cue(tmp_path, "doubao_duplex")
    assert split["pre_cue_text"] == "cue 前那半句。"
    assert split["post_cue_text"] == "cue 后那半句。"
    assert split["pre_cue_responses"] == 1
    assert split["post_cue_responses"] == 1

