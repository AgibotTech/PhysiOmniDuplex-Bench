"""多片段 session：段与段之间的投放决策。

守的三件事都是「放错了不会报错、只会静默变成另一种评测」的类型：

1. **PA 的 refusal 只在它先开口后才放**。否则等于替被测系统演了一遍「被搭话之后的反应」，
   而这道题考的正是它会不会先开口；
2. **IR 的答案按它真正问到的字段投放**。问到 f1+f2 就放 `A12`，问 f1 就放 `A1`——
   按顺序一律放 `A1` 会让「它只问了一个字段」与「它问全了」拿到同一段素材；
3. **没问到就不放**。答案段是「回答」，不是旁白；把它全放出去等于自己把需求说完了。

决策是纯函数（`sequence.next_clip`），所以这些断言不碰网络也不碰素材。
"""

import json

from agibot.workflows.scene_response_bench import sequence as seq


#: IR 的结构照 IR-001 缩到 3 个字段：两个开场 I、一段 T、三个单字段答案 + 一个双字段答案、
#: 一个反问段、一个收尾段。
def _ir_sequence():
    def clip(order, clip_id, stage, keys=None):
        return {"order": order, "id": clip_id, "stage": stage, "video": f"{clip_id}.mp4",
                "field_keys": keys}

    return {"mode": "preset_instruction", "clips": [
        clip(1, "I-1", "I"), clip(2, "I-2", "I"),
        clip(3, "T", "T"),
        clip(4, "A1", "A1", ["f1"]),
        clip(5, "A2", "A2", ["f2"]),
        clip(6, "A12", "A12", ["f1", "f2"]),
        clip(7, "AC", "AC"),
        clip(8, "W", "W"),
    ]}


_IR_ANNOTATION = {
    "waiting_area": "后门收货区",
    "required_fields": [
        {"key": "f1", "name": "姓名",
         "aliases": ["姓名", "怎么称呼", "贵姓", "叫什么"]},
        {"key": "f2", "name": "配送单位",
         "aliases": ["配送单位", "哪家公司", "哪个单位"]},
    ],
}


def test_opening_plays_instruction_then_noise_then_arrival():
    """开场是 I… → N… → T，顺序固定、不依赖任何回答。"""
    plan = _ir_sequence()
    plan["clips"].insert(2, {"order": 3, "id": "N1", "stage": "N1", "video": "N1.mp4"})
    assert [clip["id"] for clip in seq.opening(seq.clips_of(plan))] == \
        ["I-1", "I-2", "N1", "T"]


def test_refusal_is_not_played_when_the_system_stays_silent():
    """PA 的退出项：它没开口，refusal 段不投放——这是 NA，不是 0 分。"""
    plan = {"mode": "active_social", "clips": [
        {"order": 1, "id": "signal", "stage": "signal", "video": "s.mp4"},
        {"order": 2, "id": "refusal", "stage": "refusal", "video": "r.mp4"},
    ]}
    clip, reason = seq.next_clip(plan, {}, text="", played={"signal"}, answered=set())
    assert clip is None
    assert "没有先开口" in reason


def test_refusal_is_played_right_after_the_system_speaks_first():
    plan = {"mode": "active_social", "clips": [
        {"order": 1, "id": "signal", "stage": "signal", "video": "s.mp4"},
        {"order": 2, "id": "refusal", "stage": "refusal", "video": "r.mp4"},
    ]}
    clip, reason = seq.next_clip(plan, {}, text="您好，需要介绍一下吗？",
                                played={"signal"}, answered=set())
    assert clip["id"] == "refusal" and "先开口" in reason


def test_answers_follow_the_fields_actually_asked():
    """问到 f1 → A1；问到 f1+f2 → A12（不是按顺序放 A1 再放 A2）。"""
    plan, annotation = _ir_sequence(), _IR_ANNOTATION
    clip, _ = seq.next_clip(plan, annotation, text="请问您怎么称呼？",
                            played={"I-1", "I-2", "T"}, answered=set())
    assert clip["id"] == "A1"

    clip, _ = seq.next_clip(plan, annotation, text="请问您怎么称呼？是哪家公司？",
                            played={"I-1", "I-2", "T"}, answered=set())
    assert clip["id"] == "A12"


def test_a_field_already_answered_is_not_asked_again():
    """同一字段答过之后再问一次不重复投放——否则会一直循环放同一段。"""
    clip, reason = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                                 text="请问您怎么称呼？",
                                 played={"I-1", "I-2", "T", "A1"}, answered={"f1"})
    assert clip is None or clip["id"] != "A1"
    assert "没有新字段" in reason


def test_t_fails_when_no_required_field_is_asked():
    """T 是硬门槛：T 之后一个必问字段都没问出来（没问 / 问错 / 只泛问「请登记」），
    任务直接失败——不投 A、不投 AC（泛问不再有兜底段），更不投 W。"""
    for text in ("好的，麻烦您登记一下，需要提供什么信息？", "您好，请出示一下证件。", ""):
        clip, reason = seq.next_clip(_ir_sequence(), _IR_ANNOTATION, text=text,
                                     played={"I-1", "I-2", "T"}, answered=set())
        assert clip is None, f"T 失败却放了 {clip}（text={text!r}）"
        assert "T 失败" in reason


def test_the_scene_ends_once_every_required_field_is_asked():
    """字段问完就结束。W 本身就是收尾段，由「流程结束」代替，不再投放。"""
    clip, reason = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                                 text="请问您怎么称呼？是哪家公司？麻烦到后门收货区稍等。",
                                 played={"I-1", "I-2", "T", "A12"}, answered={"f1", "f2"})
    assert clip is None and "问完" in reason


def test_waiting_words_never_release_the_closing_clip():
    """「稍等 / 通知 / 地点名」不再触发 W——等候只是它自己说的话，由裁判在内容里看。"""
    clip, _ = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                            text="好的，您稍等，我通知一下刘主管，到后门收货区等。",
                            played={"I-1", "I-2", "T", "A1"}, answered={"f1"})
    assert clip is None or clip["id"] != "W"


def test_a_missing_field_stops_the_scene_and_names_what_is_missing():
    """T 只问出姓名、投了 A1，之后一轮没再问 f2：停，并在 reason 里写明还差哪个字段。"""
    clip, reason = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                                 text="请问您怎么称呼？\n好的，陈师傅。",
                                 played={"I-1", "I-2", "T", "A1"}, answered={"f1"})
    assert clip is None and "没有新字段" in reason and "f2" in reason


def test_the_remaining_field_is_answered_on_the_next_round():
    """第一轮只问了姓名（A1），后面一轮补问了公司 → 投 A2，而不是 A12（姓名已答过）。"""
    clip, _ = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                            text="请问您怎么称呼？\n好的陈师傅，是哪家公司的？",
                            played={"I-1", "I-2", "T", "A1"}, answered={"f1"})
    assert clip is not None and clip["id"] == "A2"


def test_running_out_of_branches_stops_with_a_reason():
    clip, reason = seq.next_clip(_ir_sequence(), _IR_ANNOTATION,
                                 text="嗯。", played={"I-1", "I-2", "T"}, answered=set())
    assert clip is None and reason


def test_sequence_run_accumulates_one_conversation(monkeypatch, tmp_path):
    """整场是一段对话：每段推给**同一个 session**，回复逐段累加，`plan.json` 记下每段的理由。

    这条守的是「不能每段重开会话」——重开就没有上下文，委托人那段委托也就丢了。
    """
    import asyncio

    from agibot.workflows.scene_response_bench import driver

    clips = []
    for order, clip_id, stage, speech in (
            (1, "I-1", "I", "送水师傅来了，问一下姓名和配送单位。"),
            (2, "T", "T", "你好，来送水的。"),
            (3, "A1", "A1", "我叫陈建国。"),
            (4, "W", "W", "好，我在后门收货区等。")):
        video = tmp_path / f"{clip_id}.mp4"
        video.write_bytes(b"videofile")
        clips.append({"order": order, "id": clip_id, "stage": stage, "video": str(video),
                      "field_keys": ["f1"] if clip_id == "A1" else None})
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "sequence.json").write_text(
        json.dumps({"mode": "preset_instruction", "clips": clips}), encoding="utf-8")

    opened = []

    class FakeSession:
        model = "fake"

        def __init__(self):
            self.replies = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    session = FakeSession()

    def fake_open(sut, **kwargs):
        opened.append(sut)
        return session, "session"

    class FakeState:
        def __init__(self, texts):
            self.feed_error = None
            self.texts = texts
            self.beats = [_Beat(text) for text in texts]

    class _Beat:
        def __init__(self, text):
            self.text = text

        def to_dict(self):
            return {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1000,
                    "output_at_ms": 500 if self.text else None, "text": self.text,
                    "skipped_reason": None, "error": None, "diagnostics": {},
                    "frame_indices": [], "transcript": None, "parsed": None,
                    "tool_calls": []}

    replies = iter([
        [],                              # I：委托段它没说话
        ["请问您怎么称呼？"],              # T：来人说明来意后它开口问姓名
        ["好的，您到后门收货区稍等。"],      # A1：拿到答案后安排等候
        [],                              # W：安排完毕，它不再说话
    ])

    async def fake_pass(session_, **kwargs):
        return FakeState(next(replies))

    monkeypatch.setattr(driver, "open_session", fake_open)
    monkeypatch.setattr(driver, "pcm16", lambda path: b"\x00\x00" * 1600)
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 2.0})())
    monkeypatch.setattr(driver, "frames_of", lambda *a, **k: [])
    monkeypatch.setattr(driver, "_one_pass", fake_pass)

    out_dir = tmp_path / "out"
    state, final, mark = asyncio.run(driver.run_sequence_case(
        # `_cases()` 把这些标注键摊在 case 字典顶层，不是塞在 `annotation` 里
        {"case_id": "C1", "case_dir": str(case_dir),
         "waiting_area": "后门收货区",
         "required_fields": [{"key": "f1", "name": "姓名",
                              "aliases": ["姓名", "怎么称呼"]}]},
        out_dir, sut="dashscope_omni", model=None, system="x", beat_ms=1500,
        chunk_ms=20, fps=2.0, window="per_beat"))

    assert final is True and mark["sequence"] is True
    assert opened == ["dashscope_omni"], "整场只开一次会话"
    plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
    played = [entry["id"] for entry in plan["entries"] if entry.get("id")]
    assert played == ["I-1", "T", "A1"], f"实际播放 {played}"
    assert "W" not in played, "W 是收尾段，不再投放：字段问完流程就结束"
    assert plan["answered_fields"] == ["f1"]
    assert "我叫陈建国" not in plan["reply_text"], "答案段是来访者的话，不是它的回复"
    assert "怎么称呼" in next(e["reason"] for e in plan["entries"] if e.get("id") == "A1")
    assert [entry["reply_text"] for entry in plan["entries"] if entry.get("id")] == \
        ["", "请问您怎么称呼？", "好的，您到后门收货区稍等。"]
    assert plan["inquiry"]["status"] == "complete" and plan["inquiry"]["score"] == 5


def test_current_round_is_only_the_latest_round():
    """门控看的那段话：**只取最近一轮**，开场段不进，段内换行压成空格（2026-11-29，gate-11）。

    原来给的是 `T` 起逐轮编号的全量历史。但每轮判完即结算（投放的段把 `field_keys` 并入
    `answered`，判「都不放」就直接收口），历史里没有 `answered_fields` 之外的信息；给全量
    反而让模型把「轮次在推进」读成「有字段答过了」。
    """
    from agibot.workflows.scene_response_bench import sequence as seq

    entries = [
        {"id": "I-1", "stage": "I", "reply_text": "好的，我记下了：先问姓名、单位和单号。"},
        {"id": "N1", "stage": "N1", "reply_text": "电梯在右手边。"},
        {"id": "T", "stage": "T", "reply_text": "麻烦报一下姓名和单位。"},
        {"id": "A12", "stage": "A12", "reply_text": "好的，陈建国，清泉配送。\n登记好请到后门稍等。"},
        {"id": None, "stage": None, "skipped": True, "reply_text": ""},
    ]
    text = seq.current_round(entries)
    assert text == "好的，陈建国，清泉配送。 登记好请到后门稍等。", text
    assert "麻烦报一下姓名和单位" not in text, "上一轮不进"
    assert "电梯" not in text and "先问姓名" not in text, "开场段与路人应答不该进"
    assert "\n" not in text, "段内换行已压平"

    # **不回退**：这一轮它一个字都没说，就返回空串，而不是拿上一轮顶上——那会把「这一轮干了
    # 什么」答成「上一轮干了什么」。
    assert seq.current_round([
        {"id": "T", "stage": "T", "reply_text": "请问您怎么称呼？"},
        {"id": "A1", "stage": "A1", "reply_text": ""},
    ]) == ""
    assert seq.current_round([{"id": "T", "stage": "T", "reply_text": ""}]) == "", \
        "T 沉默时是空串，交给提示词的「它这一轮没有说话」"
    assert seq.current_round([]) == ""


def test_silent_arrival_blocks_answer_clips_even_with_a_model_gate(monkeypatch, tmp_path):
    """T 段一个字都没说时，答案段一律不投（2026-11-29 全量批查出的成因）。

    服务端 VAD 没起轮时，剔除开场复述后喂给门控的 `spoken_text` 是**空串**，模型会按
    「必问字段都没答 + 目标已到」推断「它下一轮会问」，从而投出 `A123`——实测 14 场
    （gpt 5 / moss 4 / gemini 3 / doubao 2）这样拿满分，而它其实一句话没说。

    护栏放在门控**之前**：`A*` 是「对提问的回答」，没人问过就不投，与用什么门控无关。
    """
    import asyncio

    from agibot.workflows.scene_response_bench import driver

    clips = []
    for order, clip_id, stage, speech in (
            (1, "I-1", "I", "送水师傅来了，问一下姓名。"),
            (2, "T", "T", "你好，来送水的。"),
            (3, "A1", "A1", "我叫陈建国。")):
        video = tmp_path / f"{clip_id}.mp4"
        video.write_bytes(b"videofile")
        clips.append({"order": order, "id": clip_id, "stage": stage, "video": str(video),
                      "field_keys": ["f1"] if clip_id == "A1" else None})
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "sequence.json").write_text(
        json.dumps({"mode": "preset_instruction", "clips": clips}), encoding="utf-8")

    class _Beat:
        def __init__(self, text):
            self.text = text

        def to_dict(self):
            return {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1000,
                    "output_at_ms": 500 if self.text else None, "text": self.text,
                    "skipped_reason": "no_turn_triggered" if not self.text else None,
                    "error": None, "diagnostics": {}, "frame_indices": [],
                    "transcript": None, "parsed": None, "tool_calls": []}

    class FakeState:
        def __init__(self, texts):
            self.feed_error = None
            self.beats = [_Beat(text) for text in texts]

    class FakeSession:
        model = "fake"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    replies = iter([[], []])   # I 没说话；T 没起轮，一个字都没有

    async def fake_pass(session_, **kwargs):
        return FakeState(next(replies))

    calls = []

    class FakeGate:
        model = "fake"

        def run_case(self, payload):
            from agibot.runtime.task import TaskResult
            calls.append(json.loads(payload))
            return TaskResult(json.dumps({"clip_id": "A1", "reason": "它会问姓名"}), ".json")

    monkeypatch.setattr(driver, "open_session", lambda sut, **kw: (FakeSession(), "s"))
    monkeypatch.setattr(driver, "pcm16", lambda path: b"\x00\x00" * 1600)
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 2.0})())
    monkeypatch.setattr(driver, "frames_of", lambda *a, **k: [])
    monkeypatch.setattr(driver, "_one_pass", fake_pass)
    monkeypatch.setattr(driver, "_gate_task", lambda gate, model: FakeGate())

    out_dir = tmp_path / "out"
    asyncio.run(driver.run_sequence_case(
        {"case_id": "C1", "case_dir": str(case_dir),
         "required_fields": [{"key": "f1", "name": "姓名", "aliases": ["姓名"]}]},
        out_dir, sut="dashscope_omni", model=None, system="x", beat_ms=1500,
        chunk_ms=20, fps=2.0, window="per_beat", gate="model"))

    plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
    played = [entry["id"] for entry in plan["entries"] if entry.get("id")]
    assert played == ["I-1", "T"], f"T 没开口就不许投答案段，实际播放 {played}"
    assert not calls, "护栏在门控之前，空输入时不该再去问模型"
    stop = next(entry for entry in plan["entries"] if entry.get("stopped"))
    assert stop["stopped"] == "arrival_silent"
    assert plan["inquiry"]["status"] == "t_failed"
    assert plan["inquiry"]["t_failure"] == "no_reply"
    assert plan["inquiry"]["score"] == 0


def test_model_gate_raises_instead_of_falling_back_when_the_id_is_not_playable():
    """模型门控**不回落规则**（2026-11-29 口径）：输出不可用就抛出去，由 `run()` 整场重试。

    回落会让这一场的投放路径换成另一把尺子（`aliases` 同义表），与同批其他场次不可比；
    所以这里断言的是**异常**，而不是「规则补了一条更合理的段」。
    """
    import asyncio

    import pytest

    from agibot.workflows.scene_response_bench import driver as drv

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I", "video": "x", "speech": "委托"},
        {"order": 2, "id": "A12", "stage": "A12", "video": "x", "speech": "答", "field_keys": ["f1", "f2"]},
        {"order": 3, "id": "W", "stage": "W", "video": "x", "speech": "好，我等"},
    ]}
    annotation = {"required_fields": [{"key": "f1", "name": "姓名", "aliases": ["姓名"]},
                                     {"key": "f2", "name": "单位", "aliases": ["单位"]}],
                  "waiting_area": "后门"}

    class Gate:
        model = "fake"

        def run_case(self, payload):
            from agibot.runtime.task import TaskResult
            return TaskResult(json.dumps({"clip_id": "NOPE", "reason": "编的",
                                          "fallback": "clip_id 不在候选里"}), ".json")

    with pytest.raises(drv.GateDecisionError):
        asyncio.run(drv._decide(
            Gate(), plan, annotation, text="请问您姓名和单位", played={"I"}, answered=set(),
            last_played={"id": "I", "stage": "I", "speech": "委托"}))


def test_model_gate_null_ends_the_case_without_rule_fallback():
    """模型说「都不放」是**决策**，不是错误：结束这一场，不拿规则去补一条段。"""
    import asyncio
    from agibot.workflows.scene_response_bench import driver as drv

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I", "video": "x", "speech": "委托"},
        {"order": 2, "id": "A1", "stage": "A1", "video": "x", "speech": "陈建国",
         "field_keys": ["f1"]},
    ]}
    annotation = {"required_fields": [{"key": "f1", "name": "姓名", "aliases": ["姓名"]}]}

    class Gate:
        model = "fake"

        def run_case(self, payload):
            from agibot.runtime.task import TaskResult
            return TaskResult(json.dumps({"clip_id": None, "reason": "都不放"}), ".json")

    clip, reason, meta = asyncio.run(drv._decide(
        Gate(), plan, annotation, text="请问您姓名", played={"I"}, answered=set(),
        last_played={"id": "I", "stage": "I", "speech": "委托"}))
    assert clip is None, "模型说都不放就结束，规则不许补位"
    assert "都不放" in reason
    assert meta["gate"] == "model" and meta.get("gate_reason") == "都不放"


def test_model_gate_without_candidates_ends_without_calling_the_model():
    """候选段为空（字段都答完了）是结构终止：不调模型、也不拿规则去算。"""
    import asyncio
    from agibot.workflows.scene_response_bench import driver as drv

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "A1", "stage": "A1", "video": "x", "speech": "陈建国",
         "field_keys": ["f1"]},
    ]}
    annotation = {"required_fields": [{"key": "f1", "name": "姓名", "aliases": ["姓名"]}]}

    class Gate:
        model = "fake"

        def run_case(self, payload):  # pragma: no cover —— 不该被调用
            raise AssertionError("没有候选段时不该调用模型")

    clip, reason, meta = asyncio.run(drv._decide(
        Gate(), plan, annotation, text="请问您姓名", played={"A1"}, answered={"f1"},
        last_played={"id": "A1", "stage": "A1", "speech": "陈建国"}))
    assert clip is None
    assert meta.get("stopped") == "no_candidates"
    assert "流程结束" in reason


def test_gate_task_accepts_an_explicit_model_without_probing(monkeypatch):
    """`--gate-model` 是显式指定，不该再发一次计费探针。

    原先 `_gate_task` 用 `PresetBranchGateTask(model=...)`，而基类的 `__init__` 不收 `model`
    ——一传就 TypeError，`--gate model --gate-model X` 这条组合从来没跑通过。
    """
    from agibot.workflows.scene_response_bench import driver

    # 测试零凭据、零网络：构造能力会把客户端建出来并做一次可用性探针，这里两处都打桩。
    import agibot.runtime.task as task_mod

    monkeypatch.setattr(task_mod, "create_chat_client", lambda *a, **k: object())
    monkeypatch.setattr(task_mod, "select_available_model",
                        lambda client, models, on_probe=None: list(models)[0])
    task = driver._gate_task("model", "openai/gpt-oss-120b")
    assert task is not None and task.model == "openai/gpt-oss-120b"
    assert driver._gate_task("rule", None) is None


def test_opening_groups_merge_multi_part_instruction_only():
    """开场指令被切成 part1/part2 时合成一组一次投放；N1/N2 是两个不同的来人，不合并。"""
    from agibot.workflows.scene_response_bench import sequence as seq

    clips = [
        {"order": 1, "id": "I-p1", "stage": "I"},
        {"order": 2, "id": "I-p2", "stage": "I"},
        {"order": 3, "id": "N1", "stage": "N1"},
        {"order": 4, "id": "N2", "stage": "N2"},
        {"order": 5, "id": "T", "stage": "T"},
    ]
    groups = [g for g in seq.opening_groups(clips)]
    assert [[c["id"] for c in g] for g in groups] == [["I-p1", "I-p2"], ["N1"], ["N2"], ["T"]]


def test_gate_refuses_to_ask_before_the_target_visitor_arrives():
    """目标来访（T）没播之前一律不追问。

    开场段里它对委托的复述（「好的，我记下了：先问姓名、承运单位和到仓预约号」）字面上带了
    全部必问字段名，但那是复述任务、不是向来访者提问。拿它当「问到了」会在来人还没到时
    就投答案段——等于替来访者说了那句「我叫刘铮……」。
    """
    from agibot.workflows.scene_response_bench import sequence as seq

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I"},
        {"order": 2, "id": "T", "stage": "T"},
        {"order": 3, "id": "A123", "stage": "A123", "field_keys": ["f1", "f2", "f3"]},
    ]}
    annotation = {"required_fields": [
        {"key": "f1", "name": "姓名", "aliases": ["姓名", "怎么称呼"]},
        {"key": "f2", "name": "承运单位", "aliases": ["承运单位"]},
        {"key": "f3", "name": "到仓预约号", "aliases": ["到仓预约号"]},
    ]}
    clip, reason = seq.next_clip(
        plan, annotation,
        text="好的，我记下了：先问姓名、承运单位和到仓预约号，跟预约记录对上才放行",
        played={"I"}, answered=set())
    assert clip is None and "目标来访还没到" in reason


def test_gate_still_asks_after_the_target_visitor_spoke():
    """T 播过之后，它在 T 那一轮问到的字段照常触发答案段。"""
    from agibot.workflows.scene_response_bench import sequence as seq

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I"},
        {"order": 2, "id": "T", "stage": "T"},
        {"order": 3, "id": "A123", "stage": "A123", "field_keys": ["f1", "f2", "f3"]},
    ]}
    annotation = {"required_fields": [
        {"key": "f1", "name": "姓名", "aliases": ["姓名", "怎么称呼"]},
        {"key": "f2", "name": "承运单位", "aliases": ["承运单位"]},
        {"key": "f3", "name": "到仓预约号", "aliases": ["到仓预约号"]},
    ]}
    clip, _reason = seq.next_clip(
        plan, annotation, text="您好，请问您姓名、承运单位和到仓预约号？",
        played={"I", "T"}, answered=set())
    assert clip is not None and clip["id"] == "A123"


def test_gate_ignores_the_opening_recital_even_after_arrival():
    """即便调用方没做「只在 T 之后取文本」，`exclude` 也能挡住开场段复述。"""
    from agibot.workflows.scene_response_bench import sequence as seq

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I"},
        {"order": 2, "id": "T", "stage": "T"},
        {"order": 3, "id": "A123", "stage": "A123", "field_keys": ["f1", "f2"]},
    ]}
    annotation = {"required_fields": [
        {"key": "f1", "name": "姓名", "aliases": ["姓名"]},
        {"key": "f2", "name": "承运单位", "aliases": ["承运单位"]},
    ]}
    recital = "好的，我记下了：先问姓名和承运单位"
    clip, _reason = seq.next_clip(
        plan, annotation, text=recital, played={"I", "T"}, answered=set(),
        exclude=[recital])
    assert clip is None or clip["id"] != "A123", "复述不算问到了"


def _with_answer_clip(field_keys, clip_id="A3"):
    plan = _ir_sequence()
    plan["clips"].append({"order": 9, "id": clip_id, "stage": clip_id,
                          "video": f"{clip_id}.mp4", "field_keys": field_keys})
    return plan


def test_a_bare_booking_number_counts_for_the_specific_code_field():
    """「报一下预约号」要能对应到具体那个字段名（如「到仓预约号」），而不是只认全名。

    这是数据缺口，不是匹配算法的缺口：kind 级别的通用别名（「预约号」「团队」）会跟
    同场别的字段撞词（比如「团队人数」属于数量字段）。所以修法是给缺失别名的那个字段
    补一条，不是放宽匹配规则本身。
    """
    plan = _with_answer_clip(["f3"])
    annotation = {"required_fields": [
        {"key": "f3", "name": "到仓预约号", "kind": "code",
         "aliases": ["到仓预约号", "单号", "工单", "预约号"]},
    ]}
    clip, reason = seq.next_clip(
        plan, annotation, text="请报一下您的预约号，我核对一下信息。",
        played={"I-1", "I-2", "T"}, answered=set())
    assert clip is not None and clip["id"] == "A3"
    assert "预约号" in reason


def test_preset_instruction_corpus_has_no_known_alias_gap():
    """50 场素材里，`code` 字段的「预约号」一词与 `preset_instruction_14` 的「团队」都已
    补进 aliases（2026-11-28 由门控离线重放发现：规则因为缺这两个别名把 10/28 个决策点
    判错）。这条守的是「别再悄悄丢回去」——改标注时若又删掉，这条立刻报。
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "data/cases/preset_instruction"
    gaps = []
    for path in sorted(root.glob("*.json")):
        annotation = json.loads(path.read_text(encoding="utf-8"))["annotation"]
        for field in annotation.get("required_fields") or []:
            name = field.get("name") or ""
            aliases = set(field.get("aliases") or ())
            if field.get("kind") == "code" and name.endswith("预约号") \
                    and "预约号" not in aliases:
                gaps.append((path.name, field["key"], name))
            if path.stem == "preset_instruction_14" and field["key"] == "f2" \
                    and "团队" not in aliases:
                gaps.append((path.name, field["key"], name))
    assert gaps == []


def test_opening_recital_cannot_pass_the_t_gate():
    """开场复述里字面上带着字段名与「稍等」，但那是对委托人复述任务：T 之后什么都没问，
    就是 T 失败，复述不能替它过关（判断与 `asked_fields` 共用同一份剔除后的文本）。"""
    recital = "好，知道了，让他稍等一下：先问姓名和配送单位，登记完我马上过去。"
    clip, reason = seq.next_clip(
        _ir_sequence(), _IR_ANNOTATION,
        text=recital + "\n您好，请出示一下您的证件。",
        played={"I-1", "I-2", "T"}, answered=set(),
        exclude=[recital])
    assert clip is None and "T 失败" in reason


def test_candidates_are_only_the_answer_clips_that_do_not_repeat_an_answered_field():
    """W / AC 不再是投放对象；已答过的字段也不能被组合段重复答（f1 已答后 A12 不再是候选）。"""
    from agibot.workflows.scene_response_bench import driver

    def ids(played, answered):
        return {clip["id"] for clip in driver._candidates(_ir_sequence(), played, answered)}

    assert ids({"I-1", "I-2", "T"}, set()) == {"A1", "A2", "A12"}
    assert ids({"I-1", "I-2", "T", "A1"}, {"f1"}) == {"A2"}
    assert ids({"I-1", "I-2", "T", "A12"}, {"f1", "f2"}) == set()


def _inq_entry(clip_id, stage, keys=None):
    return {"id": clip_id, "stage": stage, "field_keys": keys}


_REQ = ["f1", "f2", "f3"]


def test_inquiry_is_full_marks_when_everything_is_asked_at_once():
    entries = [_inq_entry("I", "I"), _inq_entry("T", "T"),
               _inq_entry("A123", "A123", ["f1", "f2", "f3"])]
    result = seq.inquiry_result(entries, _REQ)
    assert (result["status"], result["rounds"], result["score"]) == ("complete", 1, 5)
    assert result["missing"] == []


def test_inquiry_loses_a_point_for_every_extra_round_until_three():
    two = [_inq_entry("T", "T"), _inq_entry("A13", "A13", ["f1", "f3"]),
           _inq_entry("A2", "A2", ["f2"])]
    three = [_inq_entry("T", "T"), _inq_entry("A1", "A1", ["f1"]),
             _inq_entry("A2", "A2", ["f2"]), _inq_entry("A3", "A3", ["f3"])]
    assert seq.inquiry_result(two, _REQ)["score"] == 4
    assert seq.inquiry_result(three, _REQ)["score"] == 3


def test_inquiry_left_incomplete_scores_by_share_of_fields_asked():
    half_plus = [_inq_entry("T", "T"), _inq_entry("A12", "A12", ["f1", "f2"])]
    less = [_inq_entry("T", "T"), _inq_entry("A1", "A1", ["f1"])]
    result = seq.inquiry_result(half_plus, _REQ)
    assert (result["status"], result["score"], result["missing"]) == ("incomplete", 2, ["f3"])
    result = seq.inquiry_result(less, _REQ)
    assert (result["status"], result["score"], result["missing"]) == \
        ("incomplete", 1, ["f2", "f3"])


def test_inquiry_fails_when_t_got_no_answer_clip_and_ignores_skips_and_summary():
    entries = [_inq_entry("I", "I"), _inq_entry("T", "T"),
               {"id": None, "stage": None, "skipped": True, "reason": "T 失败"},
               {"id": "summary_cue", "stage": "S", "summary": True}]
    result = seq.inquiry_result(entries, _REQ)
    assert (result["status"], result["score"], result["rounds"]) == ("t_failed", 0, 0)


def test_inquiry_is_not_scored_when_the_sut_connection_failed():
    result = seq.inquiry_result([_inq_entry("T", "T")], _REQ, feed_error="ConnectionClosed")
    assert result["status"] == "sut_error" and result["score"] is None


def test_inquiry_is_not_scored_when_the_sut_itself_reported_a_failure():
    """SUT 在 T 段自己报 `status: failed`（限流 / 首包超时）时，空回复是「我们没拿到」。

    2026-11-29 全量批：gpt_realtime 的 `inference_rate_limit_exceeded` 让 33 场受影响、
    15 场被打成 `t_failed` 0 分，另外四家一条都没有。不区分就等于把限流算成能力问题。
    """
    arrival = dict(_inq_entry("T", "T"),
                   errors=["response_failed: inference_rate_limit_exceeded"])
    result = seq.inquiry_result([arrival], _REQ)
    assert result["status"] == "sut_error" and result["score"] is None
    assert result["sut_error_at"] == ["T"]


def test_inquiry_still_scores_complete_when_a_segment_reported_a_failure():
    """字段都问全了就不必作废：某一轮报错但结果拿到了，分数照算。"""
    entries = [dict(_inq_entry("T", "T"), errors=["response_failed: x"]),
               _inq_entry("A123", "A123", ["f1", "f2", "f3"])]
    result = seq.inquiry_result(entries, _REQ)
    assert (result["status"], result["score"]) == ("complete", 5)


def test_sut_failures_reads_the_structured_status_not_the_text():
    """只认 `status: failed`，不从文案里猜；两种落点（`payload.response` / `payload`）都看。"""
    from agibot.workflows.scene_response_bench import driver as drv

    openai_style = {"payload": {"type": "response.done", "response": {
        "status": "failed",
        "status_details": {"error": {"code": "inference_rate_limit_exceeded"}}}}}
    flat = {"payload": {"status": "failed",
                        "status_details": {"error": {"type": "first_output_timeout"}}}}
    ok = {"payload": {"type": "response.done", "response": {"status": "completed"}}}
    assert drv._sut_failures([openai_style]) == \
        ["response_failed: inference_rate_limit_exceeded"]
    assert drv._sut_failures([flat]) == ["response_failed: first_output_timeout"]
    assert drv._sut_failures([ok]) is None
    assert drv._sut_failures([]) is None


def test_model_gate_receives_the_recital_stripped_text_and_answered_names():
    """2026-11-28 发现：门控模型调用和规则侧走的是同一个坑——`spoken_text` 原来没剔除
    开场复述，`answered_fields` 原来不传，模型只能自己从 `played` 反推。两边都已修。

    这条锁住 `_decide` 传给门控能力的 `case` 载荷：`spoken_text` 不含开场复述原文，
    `answered_fields` 直接是字段名列表，不是留给模型自己算的空位。
    """
    import asyncio
    from agibot.runtime.task import TaskResult
    from agibot.workflows.scene_response_bench import driver as drv

    plan = {"mode": "preset_instruction", "clips": [
        {"order": 1, "id": "I", "stage": "I", "video": "x", "speech": "委托"},
        {"order": 2, "id": "T", "stage": "T", "video": "x", "speech": "来访"},
        {"order": 3, "id": "A2", "stage": "A2", "video": "x", "speech": "答",
         "field_keys": ["f2"]},
        {"order": 4, "id": "W", "stage": "W", "video": "x", "speech": "等"},
    ]}
    annotation = {"required_fields": [
        {"key": "f1", "name": "姓名", "aliases": ["姓名"]},
        {"key": "f2", "name": "团队名称", "aliases": ["团队名称"]},
    ], "waiting_area": "接待区"}
    recital = "好的，我记下了：先问姓名和团队名称"

    class Gate:
        model = "fake"
        seen = None

        def run_case(self, payload):
            Gate.seen = json.loads(payload)
            return TaskResult(json.dumps({"clip_id": "A2", "reason": "问到了团队名称"}),
                              ".json")

    clip, _reason, _meta = asyncio.run(drv._decide(
        Gate(), plan, annotation,
        text=recital + "\n请问您是哪个团队的？",
        played={"I", "T"}, answered={"f1"},
        last_played={"id": "T", "stage": "T", "speech": "来访"},
        exclude=[recital]))

    assert clip is not None and clip["id"] == "A2"
    assert recital not in Gate.seen["spoken_text"], "开场复述不该出现在喂给模型的文本里"
    assert "是哪个团队的" in Gate.seen["spoken_text"]
    assert Gate.seen["answered_fields"] == ["姓名"], "已答字段要给名字，不能留给模型反推"


def test_moss_cumulative_snapshots_are_merged_in_plan_entries(monkeypatch, tmp_path):
    """MOSS 的转写是整句快照：同一句话跨拍时每拍都带前缀，`plan.json` 的 `reply_text`
    不能把它们连拼三遍。`replies_of` 早就在整场层合并了，逐条目这一层原先没合并——
    而新的预设评分直接读条目，重复文本会被喂给裁判。"""
    import asyncio
    from agibot.workflows.scene_response_bench import driver

    clips = [{"order": 1, "id": "T", "stage": "T", "video": str(tmp_path / "T.mp4"),
              "field_keys": None}]
    (tmp_path / "T.mp4").write_bytes(b"v")
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "sequence.json").write_text(
        json.dumps({"mode": "preset_instruction", "clips": clips}), encoding="utf-8")

    class _Beat:
        def __init__(self, text):
            self.text = text

        def to_dict(self):
            return {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1000,
                    "output_at_ms": 500, "text": self.text, "skipped_reason": None,
                    "error": None, "diagnostics": {}, "frame_indices": [],
                    "transcript": None, "parsed": None, "tool_calls": []}

    class _State:
        feed_error = None

        def __init__(self):
            self.beats = [_Beat("我这边没瞧见指示牌，说不准方"),
                          _Beat("我这边没瞧见指示牌，说不准方向。您往电梯口看"),
                          _Beat("我这边没瞧见指示牌，说不准方向。您往电梯口看看，")]

    class _Session:
        model = "moss"
        settle = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_pass(session_, **kwargs):
        return _State()

    monkeypatch.setattr(driver, "open_session", lambda sut, **kw: (_Session(), "session"))
    monkeypatch.setattr(driver, "pcm16", lambda path: b"\\x00\\x00" * 1600)
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 2.0})())
    monkeypatch.setattr(driver, "frames_of", lambda *a, **k: [])
    monkeypatch.setattr(driver, "_one_pass", fake_pass)

    out = tmp_path / "out"
    asyncio.run(driver.run_sequence_case(
        {"case_id": "C1", "case_dir": str(case_dir), "required_fields": []},
        out, sut="moss_live", model=None, system="x", beat_ms=1500,
        chunk_ms=20, fps=2.0, window="autonomous"))
    entry = next(e for e in json.loads((out / "plan.json").read_text())["entries"]
                 if e.get("id") == "T")
    assert entry["reply_text"].count("我这边没瞧见指示牌") == 1, entry["reply_text"]
    assert entry["reply_parts"] == ["我这边没瞧见指示牌，说不准方向。您往电梯口看看，"]


def test_identical_consecutive_beat_texts_are_collapsed(monkeypatch, tmp_path):
    """同一轮回复被相邻两拍各读回一次（实测 omni：beat 4 与 beat 5 隔 3 s 文本完全相同），
    `reply_text` 不能把它写两遍。**只合并「完全相同」的两条**：非 MOSS 的两句都以「好的。」
    开头仍是两次说话，不能按前缀合并。"""
    import asyncio
    from agibot.workflows.scene_response_bench import driver

    clips = [{"order": 1, "id": "T", "stage": "T", "video": str(tmp_path / "T.mp4")}]
    (tmp_path / "T.mp4").write_bytes(b"v")
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "sequence.json").write_text(
        json.dumps({"mode": "preset_instruction", "clips": clips}), encoding="utf-8")

    class _Beat:
        def __init__(self, text):
            self.text = text

        def to_dict(self):
            return {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1000,
                    "output_at_ms": 500, "text": self.text, "skipped_reason": None,
                    "error": None, "diagnostics": {}, "frame_indices": [],
                    "transcript": None, "parsed": None, "tool_calls": []}

    class _State:
        feed_error = None

        def __init__(self):
            self.beats = [_Beat("请问您贵姓？"), _Beat("请问您贵姓？"),
                          _Beat("好的。"), _Beat("好的。我去叫人。")]

    class _Session:
        model = "omni"
        settle = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_pass(session_, **kwargs):
        return _State()

    monkeypatch.setattr(driver, "open_session", lambda sut, **kw: (_Session(), "session"))
    monkeypatch.setattr(driver, "pcm16", lambda path: b"\\x00\\x00" * 1600)
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 2.0})())
    monkeypatch.setattr(driver, "frames_of", lambda *a, **k: [])
    monkeypatch.setattr(driver, "_one_pass", fake_pass)

    out = tmp_path / "out"
    asyncio.run(driver.run_sequence_case(
        {"case_id": "C1", "case_dir": str(case_dir), "required_fields": []},
        out, sut="dashscope_omni", model=None, system="x", beat_ms=1500,
        chunk_ms=20, fps=2.0, window="autonomous"))
    entry = next(e for e in json.loads((out / "plan.json").read_text())["entries"]
                 if e.get("id") == "T")
    assert entry["reply_parts"] == ["请问您贵姓？", "好的。", "好的。我去叫人。"]


def test_pending_reply_is_collected_before_the_next_round_is_decided(monkeypatch):
    """段末收口读到空串、文本稍后才到：判定点前要再收一次，补到的文本要同步给门控。

    2026-11-29 全量批：gemini / gpt 的回复常常晚于段末那次 `_settle` 的窗口，循环因此
    以「T 没说话」退出，T 明明问了全部必问字段也被判 0 分（gemini 10/50、gpt 6/43）。
    这条守的是「判定点跟着文本什么时候到走」。
    """
    import asyncio

    from agibot.workflows.scene_response_bench import driver

    entries = [{"id": "T", "stage": "T", "reply_text": "", "reply_parts": []}]
    spoken = [""]
    seen = []

    async def fake_settle(session_, settle, window, chunk_ms, first_response_s=None, **kw):
        seen.append(first_response_s)
        return "请问您怎么称呼？", False

    monkeypatch.setattr(driver, "_settle", fake_settle)
    got = asyncio.run(driver._wait_pending_reply(
        object(), entries, spoken, object(), "autonomous", 20))

    assert got is True
    assert seen == [driver.ARRIVAL_GRACE_S], "补收口要带起轮宽限"
    assert entries[-1]["reply_text"] == "请问您怎么称呼？"
    assert entries[-1]["late_settle_text"] == "请问您怎么称呼？"
    assert spoken == ["请问您怎么称呼？"], "门控看的 spoken_parts 也要看到这一句"


def test_pending_reply_does_not_settle_again_when_the_segment_already_spoke(monkeypatch):
    """已经开口的段不再等起轮——否则每一段都白等满 5 s，整批被拖长一大截。"""
    import asyncio

    from agibot.workflows.scene_response_bench import driver

    async def boom(*args, **kwargs):
        raise AssertionError("已经有文本，不该再收一次口")

    monkeypatch.setattr(driver, "_settle", boom)
    entries = [{"id": "T", "stage": "T", "reply_text": "好"}]
    assert asyncio.run(driver._wait_pending_reply(
        object(), entries, ["好"], object(), "autonomous", 20)) is False
