"""`object_box_eval`：物品感知逐 case 判据的能力接口。

判据本体（IoU、取哪一次回报、坐标换算）由 `test/workflows/test_object_perception_bench.py`
覆盖；这里只守接口：产物与 `evaluate_file` 同源、缺输入时抛错而不是写一份空产物。
"""

import json

import pytest

from agibot.capabilities.evaluation.object_box_eval import ObjectBoxEvalTask, evaluate_file

TRUTH = {"case_id": "001-q1", "bbox_xyxy": [160, 100, 320, 200], "width": 640, "height": 400}


def _inputs(tmp_path, reports):
    gt = tmp_path / "gt.json"
    gt.write_text(json.dumps(TRUTH), encoding="utf-8")
    turns = tmp_path / "turns.jsonl"
    turns.write_text("".join(json.dumps(row) + "\n" for row in reports), encoding="utf-8")
    return gt, turns


def test_task_matches_evaluate_file_and_tags_sut_and_model(tmp_path):
    gt, turns = _inputs(tmp_path, [{"at_s": 10.0, "ok": True, "bbox_xyxy": [250, 250, 500, 500]}])
    spec = {"case_id": "001-q1", "gt": str(gt), "turns": str(turns), "cue_start_s": 5.0,
            "sut": "gemini_live", "model": "m"}

    result = ObjectBoxEvalTask().run_case(json.dumps(spec))
    payload = json.loads(result.content)

    assert result.suffix == ".json"
    assert payload == evaluate_file(gt, turns, cue_start_s=5.0) | {"sut": "gemini_live", "model": "m"}
    assert payload["status"] == "measured" and payload["iou"] == 1.0


def test_missing_turns_raises_instead_of_writing_an_empty_metric(tmp_path):
    gt, _ = _inputs(tmp_path, [])
    spec = {"case_id": "001-q1", "gt": str(gt), "turns": str(tmp_path / "nope.jsonl"),
            "cue_start_s": None}
    with pytest.raises(FileNotFoundError):
        ObjectBoxEvalTask().run_case(spec)


def test_spec_without_case_id_is_rejected(tmp_path):
    gt, turns = _inputs(tmp_path, [])
    with pytest.raises(ValueError):
        ObjectBoxEvalTask().run_case({"gt": str(gt), "turns": str(turns)})
