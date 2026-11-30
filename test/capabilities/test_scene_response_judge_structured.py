"""场景回复裁判的结构化输出分支：只换回答形状，不换评分标准。

钉三件事：

- 没有 `supports_json_schema` 的客户端（阿里云那两家）**不**被塞 `response_format`，
  行为与改动前一致；
- schema 的分数上限跟随细则（`active_social_refusal` 是 0–3，不是 0–5）；
- 结构化输出里的 `rating` / `analysis` / 诊断标签能被 `_parse_rating` 读回来。
"""

from agibot.capabilities.evaluation.scene_response_judge import judge as judge_mod
from agibot.providers.gpt_oss import GptOssClient


class _TextClient:
    """阿里云那条路的客户端：没有结构化输出能力。"""


def test_text_only_client_gets_no_response_format():
    assert judge_mod._response_format_of(_TextClient(), 5, "complex_request") is None


def test_json_capable_client_gets_a_schema_with_the_rubric_ceiling():
    client = GptOssClient.__new__(GptOssClient)
    response_format = judge_mod._response_format_of(client, 3, "active_social_refusal")
    schema = response_format["json_schema"]["schema"]
    assert response_format["type"] == "json_schema"
    assert schema["properties"]["rating"]["maximum"] == 3
    assert schema["required"] == ["rating", "analysis"]


def test_translation_schema_carries_diagnosis_and_label():
    client = GptOssClient.__new__(GptOssClient)
    schema = judge_mod._response_format_of(client, 2, "translation")["json_schema"]["schema"]
    assert "diagnosis" in schema["properties"]
    assert "label_check" in schema["properties"]
    assert schema["properties"]["rating"]["maximum"] == 2


def test_json_output_is_parsed_like_the_two_line_protocol():
    parsed = judge_mod._parse_rating('{"rating": 4, "analysis": "主干对，漏了乙的米饭"}', 5)
    assert parsed["rating"] == 4
    assert parsed["analysis"].startswith("主干对")


def test_json_output_keeps_translation_diagnosis():
    parsed = judge_mod._parse_rating(
        '{"rating": 2, "analysis": "翻对了", "diagnosis": "correct", "label_check": "可信"}', 2)
    assert parsed["diagnosis"] == "correct"
    assert parsed["label_check"] == "可信"


def test_json_out_of_range_is_an_error_not_a_clamp():
    import pytest

    with pytest.raises(judge_mod.SceneResponseJudgeError):
        judge_mod._parse_rating('{"rating": 5, "analysis": "x"}', 3)


def test_complex_request_is_scored_on_three_points_four_bands():
    """复杂任务 2026-11-28 起是 0–3 四档；判出 4 分必须报错，不能悄悄按 5 分尺子记。"""
    import pytest

    assert judge_mod.MAX_RATING["complex_request"] == 3
    assert judge_mod._parse_rating("Analysis: 都对\n我给它 3 分", 3)["rating"] == 3
    with pytest.raises(judge_mod.SceneResponseJudgeError):
        judge_mod._parse_rating("Analysis: 都对\n我给它 4 分", 3)


def test_complex_request_schema_ceiling_is_three():
    client = GptOssClient.__new__(GptOssClient)
    schema = judge_mod._response_format_of(client, 3, "complex_request")["json_schema"]["schema"]
    assert schema["properties"]["rating"]["maximum"] == 3


def test_complex_request_schema_requires_item_checks():
    """0–3 是计数规则，`checks` 是它的可审计形式：每条真值条目都得标对错。"""
    client = GptOssClient.__new__(GptOssClient)
    schema = judge_mod._response_format_of(client, 3, "complex_request")["json_schema"]["schema"]
    assert schema["required"] == ["rating", "analysis", "checks"]
    item = schema["properties"]["checks"]["items"]
    assert item["required"] == ["item", "ok", "quote"]
    assert item["properties"]["ok"]["type"] == "boolean"


def test_checks_survive_json_parsing():
    parsed = judge_mod._parse_rating(
        '{"rating": 2, "analysis": "少一碗饭", "checks": ['
        '{"item": "四人主食 4 饭 1 面", "ok": false, "quote": "三碗米饭加一碗青菜面"},'
        '{"item": "三道菜不辣无香菜", "ok": true, "quote": "都不辣、都不加香菜"}]}', 3)
    assert [c["ok"] for c in parsed["checks"]] == [False, True]
    assert parsed["checks"][0]["item"].startswith("四人主食")


def test_quote_is_checked_against_the_reply():
    parsed = {"checks": [{"item": "a", "ok": True, "quote": "都不辣、都不加香菜"},
                         {"item": "b", "ok": True, "quote": "打包带走"}]}
    judge_mod._attach_quote_checks(parsed, "四位：甲一份饭。菜都不辣、都不加香菜。")
    assert parsed["checks"][0]["quote_ok"] is True
    assert parsed["checks"][1]["quote_ok"] is False


def test_text_protocol_has_no_checks_key():
    parsed = judge_mod._parse_rating("Analysis: 都对\n我给它 3 分", 3)
    assert parsed.get("checks") is None


def test_complexity_process_section_never_reaches_the_judge():
    """`【15类】` 之后是过程与中间态；05 的「乙热无糖」就是这样压过终态「常温无糖」的。"""
    text = "高分：丙选无葱菜包。 【15类】高分：乙2肉包热无糖豆浆；两人都说完后再回应。"
    assert judge_mod._final_focus(text) == "高分：丙选无葱菜包。"
    assert judge_mod._final_focus("") == ""
    assert judge_mod._final_focus(None) == ""
