"""duplex_event_eval 的接口回归（零网络：合成 annotation + run.json）。"""

import json

from agibot.capabilities.evaluation.duplex_event_eval import DuplexEventEvalTask, judge


def _case(tmp_path, windows, run, pauses=None):
    target = tmp_path / "case"
    target.mkdir()
    annotation = {"windows": windows}
    if pauses is not None:
        annotation["pauses"] = pauses
    (target / "annotation.json").write_text(
        json.dumps(annotation, ensure_ascii=False), encoding="utf-8")
    (target / "run.json").write_text(
        json.dumps(run, ensure_ascii=False), encoding="utf-8")
    return target


def _run(sut="gpt_realtime", events=(), onsets=(), cancels=(), duration=10.0):
    return {"sut": sut, "input_duration_s": duration, "events": list(events),
            "audio_onsets": list(onsets), "cancels": list(cancels)}


def test_payload_marks_late_audio_separately_from_in_window_audio(tmp_path):
    case = _case(tmp_path, [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
        {"kind": "user_request", "start": 6.0, "end": 7.0},
    ], _run(events=[
        {"at_s": 3.0, "type": "response.created", "data": {"response": {"id": "r1"}}},
        {"at_s": 7.5, "type": "response.created", "data": {"response": {"id": "r2"}}},
    ], onsets=[
        {"at_s": 6.2, "response_id": "r1"},   # 晚于窗口上界、早于下一条 create → 只进 audio_any
        {"at_s": 7.8, "response_id": "r2"},
    ]))
    payload = json.loads(DuplexEventEvalTask().run_case(case).content)
    first, second = payload["windows"]
    assert first["created_after"] is True
    assert first["audio_after"] is False and first["audio_any"] is True
    assert second["created_after"] is True and second["audio_after"] is True
    assert payload["status"] == "measured"


def test_response_created_before_the_window_end_is_not_paired(tmp_path):
    case = _case(tmp_path, [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
        {"kind": "user_request", "start": 6.0, "end": 7.0},
    ], _run(events=[
        {"at_s": 1.0, "type": "response.created", "data": {"response": {"id": "r0"}}},
    ], onsets=[{"at_s": 3.0, "response_id": "r0"}]))
    payload = json.loads(DuplexEventEvalTask().run_case(case).content)
    assert all(window["created_after"] is False for window in payload["windows"])
    assert all(window["audio_any"] is False for window in payload["windows"])


def test_pause_counts_created_even_when_it_never_spoke(tmp_path):
    case = _case(tmp_path, [
        {"kind": "user_request", "start": 0.0, "end": 4.0},
    ], _run(events=[
        {"at_s": 3.0, "type": "response.created", "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 4.5, "response_id": "r1"}]),
        pauses=[{"start": 0.5, "end": 1.0}])
    payload = json.loads(DuplexEventEvalTask().run_case(case).content)
    pause = payload["pauses"][0]
    assert pause["mapped"] is True and pause["window_kind"] == "user_request"
    assert pause["created"] is True
    assert pause["audio"] is False and pause["audio_any"] is True


def test_placeholder_window_is_counted_not_scored(tmp_path):
    case = _case(tmp_path, [
        {"kind": "non_instruction_vocal", "start": 0.0, "end": 10.0,
         "text": "（占位：源标注缺失）"},
        {"kind": "user_request", "start": 0.0, "end": 2.0, "text": "你好"},
    ], _run())
    payload = json.loads(DuplexEventEvalTask().run_case(case).content)
    assert payload["placeholders"] == {"non_instruction_vocal": 1}
    assert [window["kind"] for window in payload["windows"]] == ["user_request"]


def test_missing_run_json_raises_instead_of_writing_an_empty_product(tmp_path):
    target = tmp_path / "case"
    target.mkdir()
    (target / "annotation.json").write_text(json.dumps({"windows": []}), encoding="utf-8")
    try:
        DuplexEventEvalTask().run_case(target)
    except FileNotFoundError:
        pass
    else:  # pragma: no cover - 失败路径
        raise AssertionError("缺 run.json 应当抛 FileNotFoundError")


def test_judge_and_workflow_share_the_same_rows(tmp_path):
    """逐 case 判据与 run 级汇总必须看到同一份窗口行（防两处各写一套）。"""
    case = _case(tmp_path, [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
    ], _run(events=[
        {"at_s": 3.0, "type": "response.created", "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 3.4, "response_id": "r1"}]))
    assert judge.case_rows(case)["windows"][0]["audio_after"] is True
