"""预设指令服务整场收口：真 session 有 `settle`，收口那段会读 `cue_mode`。

2026-11-28 首次真跑预设指令（omni + doubao × 3 场）全部 `NameError: cue_mode`：11-27 的
`c2d9288` 在 `run_sequence_case` 的整场收口里引用了 `cue_mode`，签名里却没有这个参数。
`test_scene_sequence` 里的假 session 没有 `settle`，整场收口那段从没被走到，单测因此一直是绿的。
这里给假 session 一个 `settle`，并走 `run_case` 入口，守住 `cue_mode` 一路传到收口；
再守住「一场没跑成（没有 plan.json）不该带崩整个 run」。
"""

import asyncio
import importlib
import json

from agibot.workflows.scene_response_bench import driver

run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")


class _FakeSession:
    model = "fake"
    settle = object()  # 真 session 才有；没有它，整场收口那段不会执行
    last_settle = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Beat:
    def __init__(self, text):
        self.text = text

    def to_dict(self):
        return {"beat_index": 0, "media_start_ms": 0, "media_end_ms": 1000,
                "output_at_ms": 500 if self.text else None, "text": self.text,
                "skipped_reason": None, "error": None, "diagnostics": {},
                "frame_indices": [], "transcript": None, "parsed": None,
                "tool_calls": []}


class _FakeState:
    def __init__(self, texts):
        self.feed_error = None
        self.beats = [_Beat(text) for text in texts]


def test_final_settle_runs_with_a_real_session_that_has_settle(monkeypatch, tmp_path):
    clips = []
    for order, clip_id, stage in ((1, "I-1", "I"), (2, "T", "T"), (3, "A1", "A1")):
        video = tmp_path / f"{clip_id}.mp4"
        video.write_bytes(b"videofile")
        clips.append({"order": order, "id": clip_id, "stage": stage, "video": str(video),
                      "field_keys": ["f1"] if clip_id == "A1" else None})
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "sequence.json").write_text(
        json.dumps({"mode": "preset_instruction", "clips": clips}), encoding="utf-8")

    replies = iter([[], ["请问您怎么称呼？"], []])
    seen = []

    async def fake_pass(session_, **kwargs):
        return _FakeState(next(replies))

    async def fake_settle(session_, settle, window, chunk_ms, first_response_s=None, **kwargs):
        seen.append(first_response_s)
        return "好的。", False

    monkeypatch.setattr(driver, "open_session", lambda sut, **kw: (_FakeSession(), "session"))
    monkeypatch.setattr(driver, "pcm16", lambda path: b"\\x00\\x00" * 1600)
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 2.0})())
    monkeypatch.setattr(driver, "frames_of", lambda *a, **k: [])
    monkeypatch.setattr(driver, "_one_pass", fake_pass)
    monkeypatch.setattr(driver, "_settle", fake_settle)

    out_dir = tmp_path / "out"
    _state, final, _mark = asyncio.run(driver.run_case(
        {"case_id": "C1", "case_dir": str(case_dir),
         "required_fields": [{"key": "f1", "name": "姓名", "aliases": ["姓名", "怎么称呼"]}]},
        out_dir, sut="dashscope_omni", model=None, system="x", beat_ms=1500,
        chunk_ms=20, fps=2.0, window="autonomous", cue_mode="none"))

    assert final is True
    # 2026-11-29 改：起轮宽限**只给这一段一个字都没有的时候**。原先段末收口只等
    # `pending_s`（3 s），gemini / gpt 的回复晚于这个窗口就被读成空串，T 明明问了字段
    # 也被判沉默（全量批 gemini 10/50、gpt 6/43、doubao 1/50 踩到）。但已经开口的段再等
    # 5 s 只是白等（`_is_generating` 此时为假，宽限一定走满），整批会被拖长一大截。
    #
    # 调序：I-1（无文本）→ 宽限；T（有文本）→ 无；A1（无文本）→ 宽限；整场最后
    # （A1 已收到「好的。」）→ 无。
    assert seen == [driver.ARRIVAL_GRACE_S, None, driver.ARRIVAL_GRACE_S, None], \
        "起轮宽限只给没有文本的段"
    plan = json.loads((out_dir / "plan.json").read_text(encoding="utf-8"))
    last = [entry for entry in plan["entries"] if entry.get("id")][-1]
    assert last["final_settle_text"] == "好的。"
    assert plan["inquiry"]["status"] == "complete"


def test_a_case_that_never_wrote_plan_json_has_no_segments_instead_of_crashing(tmp_path):
    assert run_mod._segment_entries(tmp_path / "never_ran") == []


def test_distractor_judge_skips_a_case_without_a_plan(monkeypatch, tmp_path):
    import agibot.capabilities.evaluation.scene_response_judge as judge_pkg

    monkeypatch.setattr(judge_pkg, "SceneResponseJudgeTask", lambda: object())
    result = run_mod.judge_distractors(
        [{"case_id": "X"}], tmp_path / "replies", tmp_path / "judge",
        sut="sutx", rubric="preset_distractor")
    assert result["ran"] == [] and result["skipped"] == 1
