"""`speaker_description_judge`：判「描述是不是同一个人」，重点守解析与两条纪律。

三条要守的（都是"错了看起来像正常数字"的类型）：

1. **解析不出分数报 null，不猜**——猜一个中位数会被下游当成真分数算进均值；
2. **`same_person` 由 `score >= 3` 派生，不单独解析**——两处各判一次迟早会分叉；
3. **空输入直接报错**——金标描述为空的对由 `perception_eval` 提前剔除，不该送到这里。
"""

import json

import pytest

from agibot.capabilities.evaluation.speaker_description_judge import (
    RUBRIC_VERSION,
    SAME_PERSON_MIN_SCORE,
    SpeakerDescriptionJudgeError,
    SpeakerDescriptionJudgeTask,
)

_CASE = {
    "case_id": "dq_001",
    "speaker": "SPK1",
    "label": "0",
    "gold": "戴黑框眼镜的长发年轻女性，身穿黑白拼色V领毛衣，下穿浅色花纹裤子。",
    "model_descriptions": ["一位穿毛衣的女士", "戴眼镜的长发女性"],
}


class StubClient:
    """只回一条固定文本，不联网。"""

    def __init__(self, content):
        self.content = content
        self.calls = []

    def chat_completions(self, **kwargs):
        self.calls.append(kwargs)
        return {"choices": [{"message": {"content": self.content}}]}


def task_with(content):
    """跳过 `__init__`（它会建 client、发计费探针），只装一个假 client。"""
    client = StubClient(content)
    task = SpeakerDescriptionJudgeTask.__new__(SpeakerDescriptionJudgeTask)
    task.client = client
    task.model = "stub-judge"
    return task, client


def test_score_is_parsed_and_same_person_is_derived():
    task, client = task_with("Analysis: 发型、眼镜与上衣都对上了，只漏了裤子。\n我给它 4 分")
    payload = json.loads(task.run_case(_CASE).content)

    assert payload["score"] == 4
    assert payload["same_person"] is True            # 4 >= 3
    assert payload["analysis"].startswith("发型")
    assert payload["rubric_version"] == RUBRIC_VERSION
    assert payload["judged_by"] == "stub-judge"
    assert payload["gold"] == _CASE["gold"]
    assert payload["model_descriptions"] == _CASE["model_descriptions"]
    # temperature=0 写死：换温度就是换了一把尺子
    assert client.calls[0]["temperature"] == 0


def test_json_verdict_carries_missing_and_contradicted():
    verdict = {"score": 2, "analysis": "只说了泛泛的「一位女士」",
               "missing": ["黑框眼镜", "长发"], "contradicted": [], "consistent": True}
    task, _ = task_with(json.dumps(verdict, ensure_ascii=False))
    payload = json.loads(task.run_case(_CASE).content)

    assert payload["score"] == 2
    assert payload["same_person"] is False
    assert payload["missing"] == ["黑框眼镜", "长发"]
    assert payload["contradicted"] == []
    assert payload["consistent"] is True


def test_unparsable_output_is_null_not_a_guess():
    """模型跑题时记 null + skipped_reason；猜一个分数比没有分数危险得多。"""
    task, _ = task_with("我看了一下画面，这位女士穿的是毛衣。")
    payload = json.loads(task.run_case(_CASE).content)

    assert payload["score"] is None
    assert payload["same_person"] is None
    assert payload["skipped_reason"].startswith("unparsable")
    assert payload["raw"]


def test_out_of_range_score_is_rejected_and_recorded():
    task, _ = task_with("Analysis: 很像。\n我给它 10 分")
    payload = json.loads(task.run_case(_CASE).content)

    assert payload["score"] is None
    assert "越界" in payload["skipped_reason"]


def test_empty_gold_is_rejected():
    """金标为空的对不该送进来——`perception_eval` 已经剔掉了，送进来就是调用方的 bug。"""
    task, client = task_with("Analysis: x\n我给它 3 分")
    with pytest.raises(SpeakerDescriptionJudgeError, match="gold 为空"):
        task.run_case(dict(_CASE, gold="  "))
    assert client.calls == []


def test_empty_model_descriptions_is_rejected():
    task, client = task_with("Analysis: x\n我给它 3 分")
    with pytest.raises(SpeakerDescriptionJudgeError, match="model_descriptions 为空"):
        task.run_case(dict(_CASE, model_descriptions=[]))
    assert client.calls == []


def test_threshold_is_the_single_source_of_truth():
    """`same_person` 就是 `score >= SAME_PERSON_MIN_SCORE`，报告与测试都引用它。"""
    assert SAME_PERSON_MIN_SCORE == 3
    for score, expected in ((0, False), (2, False), (3, True), (5, True)):
        task, _ = task_with(f"Analysis: 判。\n我给它 {score} 分")
        assert json.loads(task.run_case(_CASE).content)["same_person"] is expected
