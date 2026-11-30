"""C15 的感知线 schema_version 2：真值只有一层（`annotation.speakers` + `annotation.turns`）。

守的几类都是「错了不会在跑批时报错」的：`speaker` 指了个没登记的人、区间倒置、kind 拼错、
旧键残留、`subset` 与 case_id 前缀不一致。`build_gt` 只读这些字段，读不到就整场没有真值。
"""

from agibot.checks import Report
from agibot.checks import cases as c15


def _case(**overrides):
    payload = {
        "schema_version": "2", "version": "1.0.0", "case_id": "raw_001",
        "eval_line": "multimodal_perception", "subtask": "raw", "subset": "raw",
        "media": {"video": "media/x/a.mp4"},
        "annotation": {
            "truth_status": "derived_pending_review", "review": [],
            "scene": "雨和彩虹", "category": "用户附和抗干扰", "task_family": "双工问答与讲解",
            "speakers": [{"id": "SPK1", "description": "戴眼镜的女士", "source_speaker_id": 0}],
            "turns": [{"start": 0.5, "end": 2.0, "speaker": "SPK1", "text": "你好",
                       "kind": "user_request", "facing": "camera", "evidence": "面向镜头"}],
        },
        "provenance": {"source_id": "1"},
    }
    payload.update(overrides)
    return payload


def _run(payload):
    """只跑感知那段子检查（不反推 `CASE_ROOT` 目录结构，临时路径不携带评测线信息）。"""
    report = Report()
    c15._check_perception_v2(payload["case_id"], payload, report)
    return report


def _messages(report):
    return " ".join(line.message for line in report.findings)


def test_a_well_formed_case_passes():
    assert not _run(_case()).findings


def test_a_turn_speaker_must_be_registered():
    payload = _case()
    payload["annotation"]["turns"][0]["speaker"] = "SPK9"
    assert "不在 annotation.speakers" in _messages(_run(payload))


def test_an_inverted_interval_is_an_error():
    payload = _case()
    payload["annotation"]["turns"][0].update(start=3.0, end=2.0)
    assert "区间非法" in _messages(_run(payload))


def test_an_unknown_kind_is_an_error():
    payload = _case()
    payload["annotation"]["turns"][0]["kind"] = "user_requst"
    assert "kind" in _messages(_run(payload))


def test_a_leftover_speaker_gt_is_an_error():
    """旧键残留等于两个真值来源：`build_gt` 读新的，复核页可能读旧的。"""
    payload = _case()
    payload["speaker_gt"] = {"turns": [{"start": 0.0, "end": 1.0, "speaker": "CM01", "text": "x"}]}
    assert "speaker_gt" in _messages(_run(payload))


def test_subset_must_match_the_case_id_prefix():
    payload = _case(case_id="raw_001", subtask="raw", subset="denoised")
    assert "case_id 的前缀" in _messages(_run(payload))


def test_blank_turn_text_is_an_error():
    payload = _case()
    payload["annotation"]["turns"][0]["text"] = "  "
    assert "text 为空" in _messages(_run(payload))


def test_schema_dispatch_picks_the_perception_schema():
    """按 `eval_line` + 版本分派：感知 v2 不能拿通用 schema 校验（那份要求 task）。"""
    from agibot.core.schema import validate

    errors = validate(_case(), c15._load_schema("perception"))
    assert errors == []
    assert validate(_case(), c15._load_schema(None))


def test_raw_and_denoised_variants_are_valid_prefixes():
    """原声/降噪比对批：前缀就是变体名，subset 必须跟着它。"""
    from agibot.core.schema import validate

    for subset in ("raw", "denoised"):
        payload = _case(case_id=f"{subset}_a003", subtask=subset, subset=subset)
        assert not _run(payload).findings, subset
        assert validate(payload, c15._load_schema("perception")) == [], subset


def test_a_variant_subset_must_match_its_prefix():
    payload = _case(case_id="raw_a003", subtask="denoised", subset="denoised")
    assert "case_id 的前缀" in _messages(_run(payload))
