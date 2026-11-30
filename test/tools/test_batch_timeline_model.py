import json
import os
import wave
from pathlib import Path

import pytest

from tools.batch_timeline import bundle, model


def _wav(path, seconds=1.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * int(16000 * seconds))


def _fdb_tree(root, *, batch="batch_a", run="odd_name", subset="demo", case_id="c1"):
    run_dir = root / batch / run
    case = run_dir / "001_cases" / subset / case_id
    metrics = run_dir / "002_metrics" / subset / f"{case_id}.json"
    case.mkdir(parents=True)
    metrics.parent.mkdir(parents=True)
    _wav(case / "input.wav", 2)
    _wav(case / "output.wav", 3)
    (case / "annotation.json").write_text(json.dumps({
        "windows": [[0.5, 1.0], [1.5, 1.8]],
        "window_kinds": ["pause", "turn_taking"],
        "task": "pause_handling",
    }), encoding="utf-8")
    (case / "run.json").write_text(json.dumps({
        "sut": "fake", "model": "m", "time_aligned": True,
        "events": [{"t_s": 0.2, "type": "response.created"}],
    }), encoding="utf-8")
    (case / "transcript.json").write_text(json.dumps({
        "chunks": [{"begin_time": 1.1, "end_time": 1.3, "text": "好"}],
    }), encoding="utf-8")
    metrics.write_text(json.dumps({
        "status": "measured", "windows": [[0.5, 1.0], [1.5, 1.8]],
        "user": {"spans": [[0.1, 0.4]]},
        "model": {"spans": [[1.1, 1.4]], "time_aligned": True},
        "window_detail": [{"window": [0.5, 1.0], "kind": "pause", "spoke_in_window": False}],
        "behavior": {"behaviour": "C_IGNORE"},
    }), encoding="utf-8")
    return run_dir, case, metrics


def _case_payload(root):
    run, _case, _metrics = _fdb_tree(root)
    return bundle.case_bundle(root, "batch_a", run.name, "demo", "c1")


def test_fdb_adapter_builds_versioned_media_timeline(tmp_path):
    payload = _case_payload(tmp_path)

    assert payload["schema_version"] == "1.0"
    assert payload["adapter"] == {"id": "full_duplex_bench", "version": "1", "supported": True}
    assert payload["duration"]["timeline_s"] == 3.0
    assert payload["summary"]["time_aligned"] is True
    lanes = {lane["id"]: lane for lane in payload["lanes"]}
    assert [item["kind"] for item in lanes["ground_truth.windows"]["items"]] == ["pause", "turn_taking"]
    assert lanes["user.speech"]["items"][0]["start_s"] == 0.1
    assert lanes["model.words"]["items"][0]["label"] == "好"
    assert lanes["behavior"]["items"][0]["label"] == "C_IGNORE"
    assert payload["unaligned_items"][0]["clock_domain"] == "session_s"
    assert "clock.unmapped" in {row["code"] for row in payload["warnings"]}
    assert "media.duration_mismatch" in {row["code"] for row in payload["warnings"]}


def test_old_annotation_and_transcript_shapes_are_normalized(tmp_path):
    run, case, metrics = _fdb_tree(tmp_path)
    (case / "annotation.json").write_text(json.dumps({
        "timestamps": [0.2, 0.7], "overlap_kind": "user_interruption",
    }), encoding="utf-8")
    (case / "transcript.json").write_text(json.dumps({
        "words": [{"start": 1.0, "end": 1.2, "text": "旧"}],
    }), encoding="utf-8")
    metrics.write_text(json.dumps({"status": "measured", "user": {}, "model": {}}), encoding="utf-8")

    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    truth = payload["lanes"][0]["items"]
    words = next(lane for lane in payload["lanes"] if lane["id"] == "model.words")["items"]
    assert [(item["start_s"], item["end_s"], item["kind"]) for item in truth] == [(0.2, 0.7, "user_interruption")]
    assert words[0]["label"] == "旧"


def test_bad_optional_json_and_intervals_degrade_with_warnings(tmp_path):
    run, case, metrics = _fdb_tree(tmp_path)
    (case / "annotation.json").write_text(json.dumps({
        "windows": [[-1, 2], [2, 1], [0, float("nan")], [0.1, 0.2]],
        "window_kinds": ["a"], "unknown_future_field": {"ok": True},
    }), encoding="utf-8")
    (case / "transcript.json").write_text("{broken", encoding="utf-8")
    metrics.write_text(json.dumps({
        "windows": [[9, 10]], "user": {"spans": [{"start": 0.2, "end": 0.3}]},
        "model": {"spans": [[0.5, 0.4]]},
    }), encoding="utf-8")

    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    codes = {row["code"] for row in payload["warnings"]}
    assert {"json.invalid", "timeline.invalid_interval",
            "annotation.window_kind_count_mismatch", "annotation.metrics_conflict"} <= codes
    assert len(payload["lanes"][0]["items"]) == 1
    assert len(next(x for x in payload["lanes"] if x["id"] == "user.speech")["items"]) == 1


def test_missing_media_and_unknown_alignment_are_explicit(tmp_path):
    run, case, _metrics = _fdb_tree(tmp_path)
    (case / "input.wav").unlink()
    (case / "output.wav").unlink()
    (case / "run.json").write_text("{}", encoding="utf-8")
    metrics = json.loads(_metrics.read_text(encoding="utf-8"))
    metrics["model"].pop("time_aligned", None)
    _metrics.write_text(json.dumps(metrics), encoding="utf-8")

    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    codes = {row["code"] for row in payload["warnings"]}
    assert {"media.missing_input", "media.missing_output", "media.alignment_unknown"} <= codes
    assert not payload["media"]["input_video"]["available"]
    assert not payload["media"]["output_audio"]["available"]


def test_annotation_falls_back_to_metrics_snapshot(tmp_path):
    run, case, metrics = _fdb_tree(tmp_path)
    (case / "annotation.json").unlink()
    metrics.write_text(json.dumps({
        "status": "measured", "annotation": {"task": "pause_handling"},
        "windows": [[0.4, 0.8]], "user": {}, "model": {},
    }), encoding="utf-8")

    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    assert payload["lanes"][0]["items"][0]["start_s"] == 0.4
    assert "source.partial" in {row["code"] for row in payload["warnings"]}


def test_catalog_discovers_batches_legacy_and_unsupported_runs(tmp_path):
    run, _case, _metrics = _fdb_tree(tmp_path)
    legacy = tmp_path / "legacy_fdb"
    (legacy / "001_cases" / "s" / "c").mkdir(parents=True)
    (legacy / "002_metrics" / "s").mkdir(parents=True)
    scene = tmp_path / "batch_a" / "scene_custom"
    (scene / "002_replies").mkdir(parents=True)
    perception = tmp_path / "batch_a" / "perception_custom"
    (perception / "001_beats").mkdir(parents=True)
    for reserved in bundle.RESERVED:
        (tmp_path / reserved / "001_cases").mkdir(parents=True)

    value = bundle.catalog(tmp_path)
    batches = {row["id"]: row for row in value["batches"]}
    assert {"batch_a", bundle.UNBATCHED} <= set(batches)
    rows = {row["id"]: row for row in batches["batch_a"]["runs"]}
    assert rows[run.name]["adapter"]["supported"] is True
    assert rows["scene_custom"]["adapter"] == {"id": "scene_response_bench", "version": None, "supported": False}
    assert rows["perception_custom"]["adapter"]["id"] == "perception_bench"
    assert {row["id"] for row in batches[bundle.UNBATCHED]["runs"]} == {"legacy_fdb"}


def test_perception_run_with_cases_and_metrics_is_not_taken_as_fdb(tmp_path):
    """感知线也摊 001_cases/002_metrics；其 002_metrics 按 SUT 名分目录，必须先判专用目录。"""
    _fdb_tree(tmp_path)
    for name, markers in (("perceive_beats", ["000_gt", "001_beats"]),
                          ("perceive_nobeats", ["000_gt"])):
        run = tmp_path / "batch_a" / name
        (run / "001_cases" / "speaker_perception" / "c1").mkdir(parents=True)
        (run / "002_metrics" / "doubao_duplex").mkdir(parents=True)
        for marker in markers:
            (run / marker).mkdir(parents=True)

    rows = {row["id"]: row for row in bundle.catalog(tmp_path)["batches"][0]["runs"]}
    for name in ("perceive_beats", "perceive_nobeats"):
        assert rows[name]["adapter"]["id"] == "perception_bench"
        assert rows[name]["adapter"]["supported"] is True
        assert rows[name]["case_count"] == 1
    subsets = bundle.list_cases(tmp_path, "batch_a", "perceive_nobeats")["subsets"]
    assert [row["id"] for row in subsets] == ["speaker_perception"]
    assert subsets[0]["cases"][0]["case_id"] == "c1"
    # 没有 000_gt/<case>.json、没有 001_beats/<sut>/<case>/：整场仍然可读，只是降级并告警
    payload = bundle.case_bundle(tmp_path, "batch_a", "perceive_nobeats", "speaker_perception", "c1")
    assert payload["adapter"]["id"] == "perception_bench"
    assert "json.missing" in {row["code"] for row in payload["warnings"]}


def test_fdb_run_without_metrics_is_still_supported(tmp_path):
    """只收了回复、还没跑裁判的 FDB run 仍要能看：002_metrics 缺失只是降级。"""
    run, _case, metrics = _fdb_tree(tmp_path)
    metrics.unlink()

    rows = {row["id"]: row for row in bundle.catalog(tmp_path)["batches"][0]["runs"]}
    assert rows[run.name]["adapter"]["id"] == "full_duplex_bench"
    assert rows[run.name]["adapter"]["supported"] is True
    assert rows[run.name]["case_count"] == 1
    subsets = bundle.list_cases(tmp_path, "batch_a", run.name)["subsets"]
    assert subsets[0]["cases"][0]["status"] == "missing_metrics"

    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    assert payload["adapter"]["supported"] is True
    assert "metrics.missing" in {row["code"] for row in payload["warnings"]}
    assert payload["media"]["output_audio"]["available"] is True


def test_scene_shaped_cases_without_run_json_are_not_taken_as_fdb(tmp_path):
    """场景线 case 摊 `case.json` 而不是 `run.json`，不能被 FDB 判据吃进去。"""
    case = tmp_path / "batch_a" / "scene_shaped" / "001_cases" / "active_social" / "c1"
    case.mkdir(parents=True)
    (case / "case.json").write_text("{}", encoding="utf-8")
    (case / "annotation.json").write_text("{}", encoding="utf-8")

    rows = {row["id"]: row for row in bundle.catalog(tmp_path)["batches"][0]["runs"]}
    assert rows["scene_shaped"]["adapter"] != {"id": "full_duplex_bench", "version": "1", "supported": True}
    assert rows["scene_shaped"]["adapter"]["supported"] is False


def test_path_traversal_and_symlink_escape_are_rejected(tmp_path):
    _fdb_tree(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "batch_a" / "odd_name" / "001_cases" / "demo" / "escape"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("当前文件系统不支持 symlink")

    with pytest.raises(bundle.BundleError):
        bundle.resolve_run(tmp_path, "..", "odd_name")
    with pytest.raises(bundle.BundleError):
        bundle.resolve_case(tmp_path, "batch_a", "odd_name", "demo", "../c1")
    with pytest.raises(bundle.BundleError):
        bundle.resolve_case(tmp_path, "batch_a", "odd_name", "demo", "escape")


def _event_case(tmp_path, events, *, output_s=3):
    run, case, _metrics = _fdb_tree(tmp_path)
    (case / "run.json").write_text(json.dumps({
        "sut": "fake", "time_aligned": True, "events": events,
    }), encoding="utf-8")
    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    lane = next(row for row in payload["lanes"] if row["id"] == "model.events")
    return payload, lane


def test_event_lane_keeps_turn_level_events_only(tmp_path):
    payload, lane = _event_case(tmp_path, [
        {"at_s": 0.5, "type": "response.created"},
        {"at_s": 0.6, "type": "response.output_text.delta", "data": {"delta": "你"}},
        {"at_s": 1.2, "type": "response.output_audio.started"},
        {"at_s": 1.3, "type": "response.audio_transcript.delta", "data": {"delta": "好"}},
    ])
    assert [item["start_s"] for item in lane["items"]] == [0.5, 1.2]
    assert [item["label"] for item in lane["items"]] == ["起轮", "开声"]
    assert all(item["point"] for item in lane["items"])
    assert lane["items"][0]["end_s"] == lane["items"][0]["start_s"]


def test_events_at_the_same_moment_are_merged_and_all_kept_in_details(tmp_path):
    _payload, lane = _event_case(tmp_path, [
        {"at_s": 2.0, "type": "response.output_audio.done"},
        {"at_s": 2.005, "type": "response.done", "data": {"response": {"status": "completed"}}},
    ])
    assert len(lane["items"]) == 1
    item = lane["items"][0]
    assert item["label"] == "轮完+1"
    assert [row["type"] for row in item["details"]["events"]] == [
        "response.output_audio.done", "response.done"]


def test_cancelled_status_is_labelled_and_drives_the_marker_role(tmp_path):
    _payload, lane = _event_case(tmp_path, [
        {"at_s": 1.0, "type": "response.done", "data": {"response": {"status": "cancelled"}}},
    ])
    assert lane["items"][0]["kind"] == "cancel"
    assert lane["items"][0]["label"] == "取消"


def test_gpt_commentary_item_is_not_an_answer_start(tmp_path):
    """GPT 每轮先发 `commentary` 条目、再发 `final_answer`；只有后者才接近音轨起点。
    omni 的同名事件不带 `phase`，与 `response.created` 同刻，收了只会重复「起轮」。"""
    _payload, lane = _event_case(tmp_path, [
        {"at_s": 1.0, "type": "response.created"},
        {"at_s": 1.9, "type": "response.output_item.added",
         "data": {"item": {"type": "message", "phase": "commentary"}}},
        {"at_s": 2.4, "type": "response.output_item.added",
         "data": {"item": {"type": "message", "phase": "final_answer"}}},
        {"at_s": 3.0, "type": "response.output_item.added",
         "data": {"item": {"type": "message", "role": "assistant"}}},
    ])
    assert [(item["start_s"], item["label"]) for item in lane["items"]] == [
        (1.0, "起轮"), (2.4, "答复起")]


def test_events_beyond_media_extend_timeline_and_raise_a_warning(tmp_path):
    payload, lane = _event_case(tmp_path, [
        {"at_s": 1.0, "type": "response.created"},
        {"at_s": 4.0, "type": "response.done", "data": {"response": {"status": "completed"}}},
    ], output_s=3)
    assert payload["duration"]["media_end_s"] == 3.0
    assert payload["duration"]["events_s"] == 4.0
    assert payload["duration"]["timeline_s"] == 4.0
    beyond = next(row for row in payload["warnings"] if row["code"] == "events.beyond_media")
    assert beyond["details"]["count"] == 1
    assert beyond["details"]["last_event_s"] == 4.0


def test_window_detail_lane_marks_onset_instead_of_redrawing_the_window(tmp_path):
    """窗口区间已经在真值窗口泳道上；回应位置只标「什么时候才开口」，不重画区间。"""
    run, case, metrics = _fdb_tree(tmp_path)
    metrics.write_text(json.dumps({
        "status": "measured", "windows": [[0.5, 1.0], [1.5, 1.8]],
        "user": {"spans": [[0.1, 0.4]]}, "model": {"spans": [[1.1, 1.4]]},
        "window_detail": [
            {"window": [0.5, 1.0], "kind": "pause", "spoke_in_window": False,
             "onset_in_window_s": None, "onset_after_s": 1.14},
            {"window": [1.5, 1.8], "kind": "turn_taking", "spoke_in_window": True,
             "onset_in_window_s": 0.08},
        ],
    }), encoding="utf-8")
    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    lane = next(row for row in payload["lanes"] if row["id"] == "metrics.window_detail")
    assert lane["title"] == "回应位置"
    assert all(item["point"] for item in lane["items"])
    assert [(item["start_s"], item["label"]) for item in lane["items"]] == [
        (2.14, "窗后 +1.14s"), (1.58, "窗内 +0.08s")]
    assert lane["items"][0]["kind"] == "pause"
    assert lane["items"][0]["details"]["onset_after_s"] == 1.14


def test_window_detail_lane_marks_a_window_without_any_onset_at_its_end(tmp_path):
    run, case, metrics = _fdb_tree(tmp_path)
    metrics.write_text(json.dumps({
        "status": "measured", "windows": [[0.5, 2.2]],
        "window_detail": [{"window": [0.5, 2.2], "kind": "user_request",
                           "spoke_in_window": False}],
    }), encoding="utf-8")
    payload = bundle.case_bundle(tmp_path, "batch_a", run.name, "demo", "c1")
    lane = next(row for row in payload["lanes"] if row["id"] == "metrics.window_detail")
    item = lane["items"][0]
    assert (item["start_s"], item["label"], item["status"]) == (2.2, "未开口", "silent")


def test_window_detail_lane_sits_next_to_the_truth_windows(tmp_path):
    payload = _case_payload(tmp_path)
    ids = [lane["id"] for lane in payload["lanes"]]
    assert ids.index("metrics.window_detail") == ids.index("ground_truth.windows") + 1


def test_object_windows_are_read_as_truth_items(tmp_path):
    """`schema_version 2` 的窗口是对象：类型直接读 `kind`，不需要平行的 `window_kinds`。"""
    from tools.batch_timeline.model import build_fdb_case

    case_dir = tmp_path / "001_cases" / "timing" / "dq_001"
    case_dir.mkdir(parents=True)
    (case_dir / "annotation.json").write_text(json.dumps({
        "windows": [
            {"start": 1.0, "end": 2.0, "kind": "user_request", "speaker": 0,
             "text": "问一句", "facing": "camera", "evidence": None},
            {"start": 4.0, "end": 5.0, "kind": "user_interruption", "speaker": 0,
             "text": "插一句", "facing": "camera", "evidence": None},
        ]}), encoding="utf-8")
    metrics_path = tmp_path / "002_metrics" / "timing" / "dq_001.json"
    metrics_path.parent.mkdir(parents=True)
    metrics_path.write_text("{}", encoding="utf-8")
    view = build_fdb_case(case_dir, metrics_path,
                          {"batch": "b", "subset_id": "timing", "case_id": "dq_001"}, tmp_path)
    lane = next(item for item in view["lanes"] if item["id"] == "ground_truth.windows")
    assert [item["kind"] for item in lane["items"]] == ["user_request", "user_interruption"]
    assert lane["items"][0]["start_s"] == 1.0


def _perception_tree(root, *, batch="batch_a", run="perc_run", subset="dq", case_id="dq_001",
                     sut="dashscope_omni"):
    run_dir = root / batch / run
    case = run_dir / "001_cases" / subset / case_id
    case.mkdir(parents=True)
    _wav(case / "input.wav", 3)

    gt_path = run_dir / "000_gt" / f"{case_id}.json"
    gt_path.parent.mkdir(parents=True)
    gt_path.write_text(json.dumps({
        "speakers": [{"id": "SPK1", "description": "戴眼镜的男性"},
                    {"id": "SPK2", "description": "长发女性"}],
        "expected_people": 2, "speaker_count": 2,
        "turns": [
            {"start": 0.5, "end": 1.5, "kind": "user_request", "speaker": "SPK1", "text": "你好"},
            {"start": 2.0, "end": 2.8, "kind": "background_speech", "speaker": "SPK2", "text": "借伞"},
        ],
    }), encoding="utf-8")

    beats_dir = run_dir / "001_beats" / sut / case_id
    beats_dir.mkdir(parents=True)
    (beats_dir / "run.json").write_text(json.dumps({
        "sut": sut, "complete": True, "session": {"model": "qwen-omni"},
    }), encoding="utf-8")
    beats_rows = [
        {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1500, "text": ""},
        {"beat_index": 1, "media_start_ms": 1500, "media_end_ms": 3000, "text": "好的，没问题"},
    ]
    (beats_dir / "beats.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in beats_rows), encoding="utf-8")
    turns_rows = [
        {"at_s": 1.6, "call_id": "call-1", "tool": "report_current_speaker", "ok": True,
         "speaker_id": 0, "appearance": "戴眼镜的男性", "utterance": "你好", "cancelled": False,
         "error": None},
    ]
    (beats_dir / "turns.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in turns_rows), encoding="utf-8")

    metrics_path = run_dir / "002_metrics" / sut / f"{case_id}.json"
    metrics_path.parent.mkdir(parents=True)
    metrics_path.write_text(json.dumps({
        "attribution": {"attribution_accuracy": 1.0, "mapping": {"1": "SPK1"}},
        "coverage": {"coverage": 0.5}, "transcription": {"cer": 0.1},
        "description": {"status": "pending_judge", "pairs": []},
        "expected_people": 2, "report_count": 1, "valid_reports": 1, "truncated_reports": 0,
        "drive": "free", "instruction_channel": "session_tools",
    }), encoding="utf-8")
    return run_dir, case, beats_dir, metrics_path, gt_path


def _perception_payload(root, **kwargs):
    run_dir, *_ = _perception_tree(root, **kwargs)
    batch = kwargs.get("batch", "batch_a")
    subset = kwargs.get("subset", "dq")
    case_id = kwargs.get("case_id", "dq_001")
    return bundle.case_bundle(root, batch, run_dir.name, subset, case_id)


def test_perception_adapter_is_recognized_and_dispatched(tmp_path):
    payload = _perception_payload(tmp_path)
    assert payload["schema_version"] == "1.0"
    assert payload["adapter"] == {"id": "perception_bench", "version": "1", "supported": True}
    lane_ids = [lane["id"] for lane in payload["lanes"]]
    assert lane_ids == ["ground_truth.turns", "model.speaker_reports", "model.speech"]


def test_truth_turns_become_truth_items(tmp_path):
    payload = _perception_payload(tmp_path)
    lane = next(row for row in payload["lanes"] if row["id"] == "ground_truth.turns")
    assert [(item["start_s"], item["end_s"], item["kind"]) for item in lane["items"]] == [
        (0.5, 1.5, "user_request"), (2.0, 2.8, "background_speech")]
    assert lane["items"][0]["label"] == "SPK1 你好"
    assert lane["items"][0]["details"]["speaker"] == "SPK1"


def test_perception_speaker_report_maps_relative_id_to_gt_speaker(tmp_path):
    """`speaker_id`（0-based）+1 去 `attribution.mapping` 里找真值 `SPKn`，两者一起显示。"""
    payload = _perception_payload(tmp_path)
    lane = next(row for row in payload["lanes"] if row["id"] == "model.speaker_reports")
    assert len(lane["items"]) == 1
    item = lane["items"][0]
    assert item["point"] is True
    assert item["start_s"] == 1.6
    assert item["label"] == "S1→SPK1：戴眼镜的男性"
    assert item["details"]["utterance"] == "你好"
    codes = {row["code"] for row in payload["warnings"]}
    assert "perception.speaker_report_clock_approx" in codes
    clock_warning = next(row for row in payload["warnings"]
                         if row["code"] == "perception.speaker_report_clock_approx")
    assert clock_warning["severity"] == "warning"


def test_perception_failed_and_cancelled_reports_get_silent_status(tmp_path):
    run_dir, _case, beats_dir, _metrics, _gt = _perception_tree(tmp_path)
    rows = [
        {"at_s": 1.0, "ok": False, "cancelled": False, "speaker_id": None,
         "appearance": None, "utterance": None, "error": "缺字段"},
        {"at_s": 2.0, "ok": False, "cancelled": True, "speaker_id": None,
         "appearance": None, "utterance": None, "error": "参数不完整"},
    ]
    (beats_dir / "turns.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    payload = bundle.case_bundle(tmp_path, "batch_a", run_dir.name, "dq", "dq_001")
    lane = next(row for row in payload["lanes"] if row["id"] == "model.speaker_reports")
    assert [(item["label"], item["status"]) for item in lane["items"]] == [
        ("汇报失败", "silent"), ("汇报失败（被打断）", "silent")]


def test_perception_model_speech_lane_skips_empty_beats(tmp_path):
    payload = _perception_payload(tmp_path)
    lane = next(row for row in payload["lanes"] if row["id"] == "model.speech")
    assert [(item["start_s"], item["end_s"], item["label"]) for item in lane["items"]] == [
        (1.5, 3.0, "好的，没问题")]


def test_perception_missing_gt_is_an_error_level_warning(tmp_path):
    run_dir, _case, _beats, _metrics, gt_path = _perception_tree(tmp_path)
    gt_path.unlink()
    payload = bundle.case_bundle(tmp_path, "batch_a", run_dir.name, "dq", "dq_001")
    gt_lane = next(row for row in payload["lanes"] if row["id"] == "ground_truth.turns")
    assert gt_lane["items"] == []
    missing = next(row for row in payload["warnings"] if row["code"] == "json.missing")
    assert missing["severity"] == "warning"  # `read_json(required=True)` 本身就只标 warning


def test_perception_missing_metrics_leaves_summary_empty(tmp_path):
    run_dir, _case, _beats, metrics_path, _gt = _perception_tree(tmp_path)
    metrics_path.unlink()
    payload = bundle.case_bundle(tmp_path, "batch_a", run_dir.name, "dq", "dq_001")
    assert payload["summary"]["perception"] is None


def test_perception_description_judge_file_merges_into_summary(tmp_path):
    run_dir, _case, _beats, metrics_path, _gt = _perception_tree(tmp_path)
    description_path = metrics_path.with_name("dq_001.description.json")
    description_path.write_text(json.dumps({
        "case_id": "dq_001", "judged": [{"speaker": "SPK1", "score": 5, "same_person": True}],
    }), encoding="utf-8")
    payload = bundle.case_bundle(tmp_path, "batch_a", run_dir.name, "dq", "dq_001")
    judged = payload["summary"]["perception"]["description"]["judged"]
    assert judged == [{"speaker": "SPK1", "score": 5, "same_person": True}]


def test_perception_output_audio_is_absent_without_being_an_error(tmp_path):
    payload = _perception_payload(tmp_path)
    assert payload["media"]["output_audio"]["available"] is False
    codes = {row["code"] for row in payload["warnings"]}
    assert "media.missing_output" in codes
    missing_output = next(row for row in payload["warnings"] if row["code"] == "media.missing_output")
    assert missing_output["severity"] == "warning"


def test_perception_summary_scalars_pass_through(tmp_path):
    payload = _perception_payload(tmp_path)
    perception = payload["summary"]["perception"]
    assert perception["attribution"]["attribution_accuracy"] == 1.0
    assert perception["coverage"]["coverage"] == 0.5
    assert perception["transcription"]["cer"] == 0.1
    assert perception["expected_people"] == 2
