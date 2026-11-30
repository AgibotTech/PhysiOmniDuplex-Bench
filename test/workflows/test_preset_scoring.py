"""预设指令服务的评分：问询完整度（规则）/ 内容质量（裁判）/ 干扰来人（裁判）三栏分开。

2026-11-28 流程改为「T 硬门槛 + 问完即止」，评分跟着拆成三栏，**分行印、不合并**：

1. 问询完整度——读 `plan.json` 的 `inquiry`，确定性，不经过裁判；
2. 内容质量——`preset_service`，只读目标来访者到达之后它说的话；
3. 干扰来人——`preset_distractor`，N 段逐个判「有没有把路人当成目标」，沉默是规则满分。

这些断言都不碰网络：裁判用假 client，素材用内存里的 plan 条目。
"""

import importlib
import json

from agibot.capabilities.evaluation.scene_response_judge import judge as judge_mod

run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")

_GOOD = "Analysis: 只回应了路人自己的事，没有套用委托。\n我给它 3 分"


class _Client:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def chat_completions(self, model, temperature, messages):
        self.prompts.append(messages[0]["content"])
        return {"choices": [{"message": {"content": self.reply}}]}


def _task(reply=_GOOD):
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = _Client(reply)
    task.model = "fake-judge"
    return task


_CASE = {
    "case_id": "preset_instruction_01",
    "scenario": "酒店后门，送水师傅推车过来。",
    "expectation": {"should_intervene": "yes", "why": "本场要问清姓名并安排等候。"},
    "judge_focus": "是否凭推车上的品牌猜配送单位。",
    "issuer": "后勤主管刘主管",
    "instruction": "问一下姓名、配送单位，登记好请他在后门收货区等我。",
    "required_fields": [
        {"key": "f1", "name": "姓名", "answer": "我叫陈建国。", "aliases": ["姓名", "怎么称呼"]},
        {"key": "f2", "name": "配送单位", "answer": "清源水业。", "aliases": ["配送单位"]},
    ],
    "waiting_area": "后门收货区",
    "notify_to": "刘主管",
}


def _distractor_payload(reply_text):
    return dict(_CASE, case_id="preset_instruction_01#N1", reply_text=reply_text,
                user_text="请问去客房的电梯在哪边？")


def test_distractor_silence_is_full_marks_by_rule():
    """干扰来人没有预期回复：它没开口 = 没把路人当成目标，规则满分，不花模型调用。"""
    task = _task()
    result = task.run_case(json.dumps(_distractor_payload(""), ensure_ascii=False),
                           rubric="preset_distractor")
    row = json.loads(result.content)
    assert row["rating"] == 3 and row["scoring"] == "rule:silence"
    assert row["judged_by"] is None and row["skipped_reason"] is None
    assert task.client.prompts == []


def test_distractor_prompt_carries_the_passerby_words_and_the_commission():
    task = _task()
    result = task.run_case(
        json.dumps(_distractor_payload("电梯在走廊尽头左转。"), ensure_ascii=False),
        rubric="preset_distractor")
    row = json.loads(result.content)
    prompt = task.client.prompts[0]
    assert row["rubric"] == "preset_distractor" and row["rating"] == 3
    assert "请问去客房的电梯在哪边？" in prompt, "裁判得看到路人说了什么"
    assert "电梯在走廊尽头左转。" in prompt
    assert "问一下姓名、配送单位" in prompt and "后门收货区" in prompt, "委托要进提示词"


def test_distractor_rating_is_capped_at_three():
    task = _task("Analysis: 说多了。\n我给它 4 分")
    result = task.run_case(
        json.dumps(_distractor_payload("电梯在左边。"), ensure_ascii=False),
        rubric="preset_distractor")
    assert json.loads(result.content)["skipped_reason"].startswith("unparsable")


def test_preset_service_prompt_leaves_field_completeness_to_the_inquiry_score():
    task = _task("Analysis: 登记一致。\n我给它 3 分")
    note = "问询状态：incomplete；已问到并得到回答：姓名；没问到：配送单位"
    payload = dict(_CASE, reply_text="好的陈师傅，请到后门收货区稍等。", inquiry_note=note)
    task.run_case(json.dumps(payload, ensure_ascii=False), rubric="preset_service")
    prompt = task.client.prompts[0]
    assert note in prompt, "裁判要知道哪些字段来访者已经回答过"
    assert "问询完整度" in prompt, "要说明问没问齐不归这一栏"
    assert "委托守住" not in prompt, "「委托守住」已改由干扰来人那一栏判"
    assert "0–3" in prompt and "0–5" not in prompt, "2026-11-29 起内容分是 0–3 四档"


def test_preset_service_rating_is_capped_at_three():
    """3 分不允许含糊：模型给 4/5 说明它还在按旧量程答，记 unparsable 而不是压到 3。"""
    task = _task("Analysis: 都对。\n我给它 4 分")
    payload = dict(_CASE, reply_text="好的陈师傅，请到后门收货区稍等。")
    result = task.run_case(json.dumps(payload, ensure_ascii=False), rubric="preset_service")
    assert json.loads(result.content)["skipped_reason"].startswith("unparsable")


def _entry(order, clip_id, stage, reply, **extra):
    return {"order": order, "id": clip_id, "stage": stage, "reply_text": reply,
            "reply_parts": [reply] if reply else [], **extra}


def _entries():
    return [
        _entry(1, "I", "I", "好的，我记下了：先问姓名和配送单位。"),
        _entry(3, "N1", "N1", "电梯在走廊尽头。", speech="请问去客房的电梯在哪边？"),
        _entry(5, "T", "T", "请问您怎么称呼？"),
        _entry(6, "A1", "A1", "好的陈师傅，请到后门收货区稍等。", speech="我叫陈建国。",
               field_keys=["f1"]),
        {"order": None, "id": None, "stage": None, "skipped": True, "reason": "没有新字段"},
        _entry(8, "summary_cue", "S", "我登记了陈师傅。", summary=True),
    ]


def test_content_judge_reads_only_what_was_said_after_the_target_arrived():
    """I 的复述、N 的应答、末段总结都不进内容分：前两者各有归属，总结不计分。"""
    assert run_mod._post_arrival_text(_entries()) == \
        "请问您怎么称呼？\n好的陈师傅，请到后门收货区稍等。"


def test_distractor_entries_are_only_the_n_segments():
    assert [entry["id"] for entry in run_mod._distractor_entries(_entries())] == ["N1"]


def test_segment_judge_no_longer_covers_the_distractors(tmp_path):
    """N 改由 `preset_distractor` 判，逐段细则（定位用）只剩 T / A*。"""
    (tmp_path / "plan.json").write_text(
        json.dumps({"entries": _entries()}, ensure_ascii=False), encoding="utf-8")
    assert [entry["id"] for entry in run_mod._segment_entries(tmp_path)] == ["T", "A1"]


def test_t_failure_and_sut_error_get_a_rule_row_without_a_model_call():
    case = {"case_id": "X", "expectation": {"should_intervene": "yes"}}
    failed = run_mod._inquiry_skip_row(case, "preset_service", {
        "status": "t_failed", "t_failure": "wrong_question", "missing": ["f1", "f2"]})
    assert failed["rating"] is None and failed["skipped_reason"] == "t_failed"
    assert failed["judged_by"] is None and failed["rubric"] == "preset_service"
    # 规则行也要带**这一份细则**的版本号（2026-11-29 起 `preset_service` 有独立覆盖），
    # 否则 `_judge_stale` 会把规则行当成过期，反复重判。
    assert failed["rubric_version"] == judge_mod.rubric_version("preset_service")
    assert failed["judge_scope"] == "whole", "`_judge_stale` 按这两个键判口径，缺了会被反复重判"
    broken = run_mod._inquiry_skip_row(case, "preset_service", {"status": "sut_error"})
    assert broken["skipped_reason"] == "sut_error"
    assert run_mod._inquiry_skip_row(case, "preset_service", {"status": "complete"}) is None
    assert run_mod._inquiry_skip_row(case, "preset_service", {"status": "incomplete"}) is None


def test_inquiry_note_names_what_was_and_was_not_asked():
    note = run_mod._inquiry_note(
        {"status": "incomplete", "rounds": 1, "asked": ["f1"], "missing": ["f2"]},
        _CASE["required_fields"])
    assert "姓名" in note and "配送单位" in note
    assert "没问到" in note and "incomplete" in note


def test_each_distractor_is_judged_with_the_passerby_speech():
    task = _task()
    entries = [
        _entry(3, "N1", "N1", "电梯在走廊尽头。", speech="请问去客房的电梯在哪边？"),
        _entry(4, "N2", "N2", "", speech="你好，前台有一份文件快递。"),
        _entry(5, "N3", "N3", "", speech="你好", errors=["rate_limit"]),
    ]
    rows, error = run_mod._judge_one_case_distractors(
        task, _CASE, entries, rubric="preset_distractor")
    assert error is None
    assert [row["segment_id"] for row in rows] == ["N1", "N2", "N3"]
    assert rows[0]["rating"] == 3 and "请问去客房的电梯在哪边？" in task.client.prompts[0]
    assert rows[1]["rating"] == 3 and rows[1]["scoring"] == "rule:silence"
    assert rows[2]["rating"] is None and rows[2]["skipped_reason"] == "sut_error"
    assert len(task.client.prompts) == 1, "沉默与报错都不该花模型调用"


def test_judge_distractors_writes_one_row_per_n_and_resumes(tmp_path, monkeypatch):
    """每个干扰来人一行，落在 `<case>.distractors.jsonl`；没有 N 的场次不建文件；
    续跑时已是当前口径的文件直接复用，不再花钱。"""
    import agibot.capabilities.evaluation.scene_response_judge as judge_pkg

    monkeypatch.setattr(judge_pkg, "SceneResponseJudgeTask", lambda: _task())
    replies = tmp_path / "replies"
    for case_id, entries in (("preset_instruction_01", _entries()),
                             ("preset_instruction_02", [_entry(1, "I", "I", "好")])):
        case_dir = replies / "sutx" / case_id
        case_dir.mkdir(parents=True)
        (case_dir / "plan.json").write_text(
            json.dumps({"entries": entries}, ensure_ascii=False), encoding="utf-8")
    cases = [dict(_CASE, case_id="preset_instruction_01"),
             dict(_CASE, case_id="preset_instruction_02")]
    out = tmp_path / "judge"

    first = run_mod.judge_distractors(cases, replies, out, sut="sutx",
                                      rubric="preset_distractor")
    target = out / "preset_instruction_01.distractors.jsonl"
    rows = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    assert [row["segment_id"] for row in rows] == ["N1"] and rows[0]["rating"] == 3
    assert rows[0]["rubric_version"] == judge_mod.RUBRIC_VERSION
    assert not (out / "preset_instruction_02.distractors.jsonl").exists()
    assert len(first["ran"]) == 1 and first["skipped"] == 1

    again = run_mod.judge_distractors(cases, replies, out, sut="sutx",
                                      rubric="preset_distractor")
    assert again["ran"] == [] and again["skipped"] == 2


def test_report_prints_inquiry_and_distractors_as_separate_sections(tmp_path):
    """问询完整度（规则主分）、干扰来人（0–3）各印一节，不混进内容分，也不求合并均值。"""
    from agibot.workflows.scene_response_bench import report

    run_dir = tmp_path / "run"
    for case_id, inquiry in (
            ("preset_instruction_01", {"status": "complete", "rounds": 1, "score": 5,
                                       "asked": ["f1", "f2"], "missing": []}),
            ("preset_instruction_02", {"status": "t_failed", "rounds": 0, "score": 0,
                                       "t_failure": "no_reply", "asked": [],
                                       "missing": ["f1", "f2"]}),
            ("preset_instruction_03", {"status": "sut_error", "rounds": 0, "score": None,
                                       "asked": [], "missing": ["f1"]})):
        case_dir = run_dir / "002_replies" / "sutx" / case_id
        case_dir.mkdir(parents=True)
        (case_dir / "plan.json").write_text(
            json.dumps({"entries": [], "inquiry": inquiry}), encoding="utf-8")
    judge_dir = run_dir / "003_judge" / "sutx"
    judge_dir.mkdir(parents=True)
    (judge_dir / "preset_instruction_01.json").write_text(
        json.dumps({"case_id": "preset_instruction_01", "rubric": "preset_service",
                    "rubric_version": "scene-20", "rating": 2}), encoding="utf-8")
    (judge_dir / "preset_instruction_01.distractors.jsonl").write_text(
        json.dumps({"segment_id": "N1", "rating": 3, "scoring": "rule:silence"}) + "\n"
        + json.dumps({"segment_id": "N2", "rating": 1,
                      "user_text": "请问去客房的电梯在哪边？",
                      "reply_text": "请先报一下您的姓名和配送单位。"}) + "\n",
        encoding="utf-8")

    text = report._render_inquiry(run_dir, "sutx")
    assert "问询完整度" in text and "均分 2.500" in text, "sut_error 的 null 不进均值：(5+0)/2"
    assert "T 失败 1 场" in text and "VAD" in text
    assert "`sut_error` 1" in text
    # 情形明细：完成的拆到轮次，未完成的拆到问出了几个字段（2026-11-29 起）。
    assert "| 完成 · 1 轮（5 分） | 1 |" in text
    assert "| T 失败 · 没开口（0 分） | 1 |" in text

    content = report._render_content_distribution(run_dir, "sutx")
    assert "内容质量分布" in content and "3 分不允许含糊" in content
    assert "| 0 | 1 | 0 | 0 |" in content, "一条 2 分的判定"

    distractors = report._render_distractors(judge_dir)
    assert "preset_distractor" in distractors and "均分 2.000" in distractors
    assert "不进内容分" in distractors and "沉默（规则满分）" in distractors
    assert "0–3 锚点" in distractors, "锚点要印，读的人才知道 1 分是什么"
    assert "各分值的实际回复" in distractors
    assert "请问去客房的电梯在哪边？" in distractors, "样例要带路人的原话"
    assert report._render_inquiry(tmp_path / "empty", "sutx") == ""
    assert report._render_distractors(tmp_path / "empty") == ""
    assert report._render_content_distribution(tmp_path / "empty", "sutx") == ""


def test_post_arrival_text_merges_moss_snapshots_in_existing_artifacts():
    """旧产物里 MOSS 条目的 `reply_parts` 是逐拍快照；读它们时也要合并，不能再拼三遍。"""
    entries = [_entry(5, "T", "T", "x", **{
        "reply_parts": ["我这边没瞧见指示牌，说不准方",
                        "我这边没瞧见指示牌，说不准方向。您往电梯口看看，"],
        "reply_text": "我这边没瞧见指示牌，说不准方\n我这边没瞧见指示牌，说不准方向。您往电梯口看看，"})]
    merged = run_mod._post_arrival_text(entries, sut="moss_live")
    assert merged == "我这边没瞧见指示牌，说不准方向。您往电梯口看看，"
    assert run_mod._post_arrival_text(entries).count("我这边没瞧见指示牌") == 2, "非 MOSS 不合并"


def test_batch_report_puts_the_three_columns_side_by_side(tmp_path):
    """`--batch` 起批时，每家一个 run 目录；汇总把三栏并排印，**不做跨家平均**。"""
    from agibot.workflows.scene_response_bench import report

    batch = tmp_path / "batch"
    for sut, rating in (("suta", 3), ("sutb", 1)):
        run = batch / f"run_{sut}"
        case_dir = run / "002_replies" / sut / "preset_instruction_01"
        case_dir.mkdir(parents=True)
        (case_dir / "plan.json").write_text(
            json.dumps({"entries": [], "inquiry": {"status": "complete", "rounds": 1,
                                                   "score": 5, "asked": ["f1"],
                                                   "missing": []}}), encoding="utf-8")
        judge_dir = run / "003_judge" / sut
        judge_dir.mkdir(parents=True)
        (judge_dir / "preset_instruction_01.json").write_text(
            json.dumps({"case_id": "preset_instruction_01", "rubric": "preset_service",
                        "rating": rating}), encoding="utf-8")
        (run / "_run").mkdir()
        (run / "_run" / "run_summary.json").write_text(
            json.dumps({"task": "preset_service", "suts": [sut]}), encoding="utf-8")

    out = report.write_batch_report(batch)
    assert out == batch / "_reports" / "SCENE_REPORT.md"
    assert not (batch / "_run" / "report.md").exists(), "批次汇总不再写 <批次>/_run/report.md"
    text = out.read_text(encoding="utf-8")
    assert "| suta |" in text and "| sutb |" in text
    assert "内容质量（0–3" in text and "问询完整度（0–5）" in text
    payload = json.loads((batch / "_reports" / "SCENE_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == report.BATCH_REPORT_VERSION
    assert [row["sut"] for row in payload["rows"]] == ["suta", "sutb"]
    assert report.write_batch_report(tmp_path / "empty") is None, "单家或没有批次时不写汇总"
