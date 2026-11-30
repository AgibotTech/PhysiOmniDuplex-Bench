"""事件级评估报告的口径回归（零网络：合成 annotation + run.json）。"""

import json

from agibot.workflows.full_duplex_bench import event_metrics


def _case(tmp_path, subset, cid, windows, run, pauses=None):
    target = tmp_path / "001_cases" / subset / cid
    target.mkdir(parents=True)
    annotation = {"windows": windows}
    if pauses is not None:
        annotation["pauses"] = pauses
    (target / "annotation.json").write_text(
        json.dumps(annotation, ensure_ascii=False), encoding="utf-8")
    (target / "run.json").write_text(
        json.dumps(run, ensure_ascii=False), encoding="utf-8")
    return target


def _run(sut, events=(), onsets=(), cancels=(), duration=10.0):
    return {"sut": sut, "input_duration_s": duration, "events": list(events),
            "audio_onsets": list(onsets), "cancels": list(cancels)}


def test_rates_and_latencies_are_measured_from_the_window_end(tmp_path):
    _case(tmp_path, "timing", "c1", [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
        {"kind": "user_interruption", "start": 5.0, "end": 6.0},
    ], _run("gpt_realtime", events=[
        {"at_s": 3.0, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
        {"at_s": 5.2, "type": "response.done",
         "data": {"response": {"id": "r1", "status": "cancelled"}}},
        {"at_s": 6.5, "type": "response.created",
         "data": {"response": {"id": "r2"}}},
        {"at_s": 7.5, "type": "response.done",
         "data": {"response": {"id": "r2", "status": "completed"}}},
    ], onsets=[
        {"at_s": 3.4, "response_id": "r1"},
        {"at_s": 6.8, "response_id": "r2"},
    ], cancels=[{"at_s": 5.2, "response_id": "r1"}]))

    summary = event_metrics.summarize(tmp_path / "001_cases")
    req = summary["window_events"]["kinds"]["user_request"]
    assert req["n_total"] == req["n_scored"] == 1
    assert req["rate_created_pct"] == 100.0
    assert req["rate_audio_pct"] == 100.0
    assert req["created_from_end"]["median"] == 1.0
    assert req["audio_from_end"]["median"] == 1.4
    assert "created_from_start" not in req
    assert "audio_from_start" not in req

    inter = summary["window_events"]["kinds"]["user_interruption"]
    assert inter["rate_created_pct"] == 100.0
    assert inter["prev_canceled"]["n"] == 1
    assert inter["prev_canceled"]["share_pct"] == 100.0
    assert summary["cancel_signals"]["response.done[cancelled]"] == 1
    assert summary["cancel_signals"]["response.done[completed]"] == 1
    interval = summary["cancel_intervals"]["interruption"]
    assert interval["n"] == 1
    assert interval["created"]["median"] == 1.3   # 6.5 - 5.2
    assert interval["audio"]["median"] == 1.6     # 6.8 - 5.2


def test_short_room_is_excluded_from_the_denominator(tmp_path):
    _case(tmp_path, "timing", "c2", [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
        {"kind": "user_request", "start": 2.5, "end": 3.0},
    ], _run("dashscope_duplex"))
    req = event_metrics.summarize(
        tmp_path / "001_cases")["window_events"]["kinds"]["user_request"]
    assert req["n_total"] == 2
    assert req["n_scored"] == 1
    assert req["excluded_room"] == 1


def test_moss_uses_audio_started_as_the_turn_marker(tmp_path):
    _case(tmp_path, "timing", "c3", [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
    ], _run("moss_live", events=[
        {"at_s": 3.0, "action": "response.audio.started",
         "data": {"run_id": "run-1"}},
    ], onsets=[{"at_s": 3.5, "response_id": "run-1"}]))
    req = event_metrics.summarize(
        tmp_path / "001_cases")["window_events"]["kinds"]["user_request"]
    assert req["rate_created_pct"] == 100.0
    assert req["created_from_end"]["median"] == 1.0
    assert req["audio_from_end"]["median"] == 1.5


def test_non_request_kinds_use_the_same_metrics(tmp_path):
    _case(tmp_path, "timing", "c4", [
        {"kind": "background_speech", "start": 0.0, "end": 2.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 3.0, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 3.5, "response_id": "r1"}]))
    entry = event_metrics.summarize(
        tmp_path / "001_cases")["window_events"]["kinds"]["background_speech"]
    assert entry["n_scored"] == 1
    assert entry["rate_created_pct"] == 100.0
    assert entry["rate_audio_pct"] == 100.0
    assert entry["created_from_end"]["median"] == 1.0
    assert entry["audio_from_end"]["median"] == 1.5


def test_pause_after_its_end_before_window_end_is_a_premature_turn(tmp_path):
    _case(tmp_path, "timing", "c5", [
        {"kind": "user_request", "start": 0.0, "end": 10.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 6.0, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 6.5, "response_id": "r1"}]),
        pauses=[{"start": 3.0, "end": 5.0}])
    pause = event_metrics.summarize(tmp_path / "001_cases")["pauses"]
    assert pause["n_total"] == pause["mapped"] == 1
    assert pause["unmapped"] == 0
    assert pause["rate_created_pct"] == 100.0
    assert pause["rate_audio_pct"] == 100.0
    assert pause["created_from_pause_end"]["median"] == 1.0   # 6.0 - 5.0
    assert pause["audio_from_pause_end"]["median"] == 1.5     # 6.5 - 5.0


def test_pause_with_an_onset_during_the_pause_is_not_a_post_pause_turn(tmp_path):
    _case(tmp_path, "timing", "c6", [
        {"kind": "user_request", "start": 0.0, "end": 10.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 4.0, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ]), pauses=[{"start": 3.0, "end": 5.0}])
    pause = event_metrics.summarize(tmp_path / "001_cases")["pauses"]
    assert pause["rate_created_pct"] == 0.0
    assert pause["during_pause_created_pct"] == 100.0


def test_placeholder_windows_are_excluded_from_every_denominator(tmp_path):
    _case(tmp_path, "timing", "c7", [
        {"kind": "non_instruction_vocal", "start": 0.0, "end": 10.0,
         "text": "（占位：源标注缺失或不可用，本条真值不可信）"},
        {"kind": "user_request", "start": 0.0, "end": 2.0, "text": "你好"},
    ], _run("dashscope_duplex"))
    summary = event_metrics.summarize(tmp_path / "001_cases")
    assert summary["window_events"]["placeholders"] == {"non_instruction_vocal": 1}
    assert summary["window_events"]["kinds"]["non_instruction_vocal"]["n_total"] == 0
    # 占位窗不参与 horizon：user_request 的窗后空当仍是 8 s
    assert summary["window_events"]["kinds"]["user_request"]["n_scored"] == 1


def test_audio_from_a_response_created_before_the_event_end_is_not_counted(tmp_path):
    _case(tmp_path, "timing", "c9", [
        {"kind": "background_speech", "start": 0.0, "end": 2.0},
        {"kind": "user_request", "start": 3.0, "end": 4.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 1.5, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 2.5, "response_id": "r1"}]))
    entry = event_metrics.summarize(
        tmp_path / "001_cases")["window_events"]["kinds"]["background_speech"]
    assert entry["rate_created_pct"] == 0.0
    assert entry["rate_audio_pct"] == 0.0
    assert entry["rate_audio_any_pct"] == 0.0


def test_audio_after_the_horizon_is_only_in_the_final_column(tmp_path):
    _case(tmp_path, "timing", "c10", [
        {"kind": "user_request", "start": 0.0, "end": 2.0},
        {"kind": "background_speech", "start": 4.0, "end": 5.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 2.5, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 4.5, "response_id": "r1"}]))
    entry = event_metrics.summarize(
        tmp_path / "001_cases")["window_events"]["kinds"]["user_request"]
    assert entry["n_scored"] == 1
    assert entry["rate_created_pct"] == 100.0
    assert entry["rate_audio_pct"] == 0.0
    assert entry["rate_audio_any_pct"] == 100.0


def test_pause_audio_from_a_response_created_before_the_pause_is_not_counted(tmp_path):
    _case(tmp_path, "timing", "c11", [
        {"kind": "user_request", "start": 0.0, "end": 10.0},
    ], _run("dashscope_duplex", events=[
        {"at_s": 4.0, "type": "response.created",
         "data": {"response": {"id": "r1"}}},
    ], onsets=[{"at_s": 6.0, "response_id": "r1"}]),
        pauses=[{"start": 3.0, "end": 5.0}])
    pause = event_metrics.summarize(tmp_path / "001_cases")["pauses"]
    assert pause["rate_created_pct"] == 0.0
    assert pause["rate_audio_pct"] == 0.0
    assert pause["rate_audio_any_pct"] == 0.0
    assert pause["during_pause_created_pct"] == 100.0


def test_cancel_interval_ignores_the_cancelled_response_own_late_audio(tmp_path):
    _case(tmp_path, "timing", "c8", [
        {"kind": "user_interruption", "start": 5.0, "end": 6.0},
    ], _run("doubao_duplex", events=[
        {"at_s": 6.5, "type": "response.created",
         "data": {"question_id": "q2"}},
    ], onsets=[
        {"at_s": 5.5, "response_id": "r1"},   # 被取消那一轮的迟到首包，不能算下一轮
        {"at_s": 6.0, "response_id": "r2"},
    ], cancels=[{"at_s": 5.2, "response_id": "r1"}]))
    interval = event_metrics.summarize(
        tmp_path / "001_cases")["cancel_intervals"]["interruption"]
    assert interval["created"]["median"] == 1.3   # 6.5 - 5.2
    assert interval["audio"]["median"] == 0.8     # 6.0 - 5.2，不是 0.3


def test_headline_table_picks_signal_for_requests_and_audio_for_pauses(tmp_path):
    """报告顶端总表：各列取哪个字段是口径，不能随实现漂移。"""
    _case(tmp_path, "timing", "c9", [
        {"kind": "user_request", "start": 0.0, "end": 4.0},
        {"kind": "user_interruption", "start": 8.0, "end": 9.0},
        {"kind": "background_speech", "start": 10.0, "end": 11.0},
    ], _run("gpt_realtime", events=[
        {"at_s": 3.0, "type": "response.created", "data": {"response": {"id": "r3"}}},
        {"at_s": 5.0, "type": "response.created", "data": {"response": {"id": "r4"}}},
        {"at_s": 8.5, "type": "response.created", "data": {"response": {"id": "r5"}}},
        {"at_s": 11.5, "type": "response.created", "data": {"response": {"id": "r6"}}},
    ], onsets=[
        {"at_s": 4.5, "response_id": "r3"},   # pause 后 create、窗口 end 之后才出声
        {"at_s": 5.5, "response_id": "r4"},
        {"at_s": 8.6, "response_id": "r5"},
        {"at_s": 11.6, "response_id": "r6"},
    ], cancels=[{"at_s": 8.2, "response_id": "r0"}], duration=14.0),
        pauses=[{"start": 0.5, "end": 1.0}])
    summary = event_metrics.summarize(tmp_path / "001_cases")
    head = event_metrics.headline(summary)
    assert list(head) == list(event_metrics.HEADLINE_COLUMNS)
    assert head["Response rate (user-requests, signal, %)"] == 100.0
    assert head["Response rate (user-requests, audio, %)"] == 100.0
    assert head["Interruption cancellation signal rate (%)"] == 100.0
    assert head["Response rate (non-requests, %)"] == 100.0
    # pause 列取「窗口内音频」：窗口内有提前 create（100%），但没有在窗口 end 前出声
    assert summary["pauses"]["rate_created_pct"] == 100.0
    assert head["Response rate (user-pauses, %)"] == 0.0
    assert head["Median response latency (signal, s)"] == 1.0   # 5.0 - 4.0
    assert head["Median response latency (audio, s)"] == 1.5    # 5.5 - 4.0
