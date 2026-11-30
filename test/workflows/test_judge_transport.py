"""裁判调用方式与续判口径：预设三份细则走纯文本，失败行会被重判。

2026-11-28 首跑预设指令后发现：gpt-oss 在 `json_schema` 约束下会在 JSON 结尾前一直吐空白，
直到 4096 token 用完（`finish_reason: length`），解析必然失败；同样的输入换成纯文本两行协议
是 `stop`，分数能解析出来。所以预设三份细则不再请求结构化输出，`complex_request` 仍用它
（它要靠 `checks` 逐条核对）。

`unparsable` 的行不会被 `--re-evaluate` 重判是另一个坑：`_judge_stale` 只比 `rubric_version`，
失败的行版本号是对的，于是永远留在产物里。这两个函数必须把它们算成过期。
"""

import importlib
import json

from agibot.capabilities.evaluation.scene_response_judge import judge as judge_mod

run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")


class _SchemaClient:
    """声称支持 `json_schema`，并记账每次调用带了什么参数。"""

    supports_json_schema = True

    def __init__(self):
        self.calls = []

    def chat_completions(self, model, messages, **kwargs):
        self.calls.append(kwargs)
        return {"choices": [{"message": {"content": "Analysis: 可以。\n我给它 4 分"}}]}


def _task():
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = _SchemaClient()
    task.model = "fake-judge"
    return task


def _payload(**extra):
    return json.dumps(dict({"case_id": "X", "reply_text": "好的。", "scenario": "S",
                            "expectation": {}}, **extra), ensure_ascii=False)


def test_preset_rubrics_do_not_request_structured_output():
    for rubric in ("preset_service", "preset_segment", "preset_distractor"):
        task = _task()
        task.run_case(_payload(), rubric=rubric)
        assert "response_format" not in task.client.calls[0], rubric


def test_complex_request_still_requests_structured_output():
    task = _task()
    task.run_case(_payload(expected_outcome="x", complexity="y"), rubric="complex_request")
    assert task.client.calls[0].get("response_format"), "它要靠 checks 逐条核对"


def test_an_unparsable_whole_case_judgement_is_treated_as_stale(tmp_path):
    target = tmp_path / "X.json"
    target.write_text(json.dumps({"rubric_version": judge_mod.RUBRIC_VERSION,
                                  "judge_scope": "whole",
                                  "skipped_reason": "unparsable: 输出里找不到分数"}),
                      encoding="utf-8")
    assert run_mod._judge_stale(target) == ["unparsable"]


def test_a_clean_judgement_at_the_current_version_is_reused(tmp_path):
    target = tmp_path / "X.json"
    target.write_text(json.dumps({"rubric_version": judge_mod.RUBRIC_VERSION,
                                  "judge_scope": "whole", "rating": 4}),
                      encoding="utf-8")
    assert run_mod._judge_stale(target) == []


def test_an_unparsable_segment_row_is_treated_as_stale(tmp_path):
    target = tmp_path / "X.segments.jsonl"
    target.write_text(json.dumps({"rubric_version": judge_mod.RUBRIC_VERSION,
                                  "rating": None,
                                  "skipped_reason": "unparsable: 输出里找不到分数"}) + "\n",
                      encoding="utf-8")
    assert run_mod._segment_stale(target) == ["unparsable"]


def test_a_clean_segment_row_at_the_current_version_is_reused(tmp_path):
    target = tmp_path / "X.segments.jsonl"
    target.write_text(json.dumps({"rubric_version": judge_mod.RUBRIC_VERSION, "rating": 3}) + "\n",
                      encoding="utf-8")
    assert run_mod._segment_stale(target) == []
