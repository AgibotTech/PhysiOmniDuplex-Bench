"""`scene_response_bench`：邀请口径、自主性没被偷走、沉默不记 0 分。

守的几件事都是「不测就只能等到跑批时以错读数现形」的类型：

1. **`end_only` 中间不邀请**——它是「自发介入率的下界」，中间偷偷 commit 一次就没有意义了；
2. **任务指令只在会话开始给一次**——逐拍塞 instructions 等于把「该不该说话」从被测系统
   手里拿走；
3. **沉默记 null 不记 0**——这套素材里「不打扰」在若干场上是正确行为；
4. **干预率的主分母只含 yes/no**——`debatable` 塞进去等于逼模型在没答案的题上表态。

驱动层用假 session，裁判用假 client，全程零网络。
"""

import asyncio
import json
from pathlib import Path

import pytest

from agibot.capabilities.evaluation.scene_response_judge import judge as judge_mod
from agibot.workflows._shared.realtime_session import stream
from agibot.workflows.scene_response_bench import driver, report


class FakeSession:
    """协议方法的记账版。`replies` 按拍顺序消费；给空了就是「这一拍它没说话」。"""

    def __init__(self, replies=None):
        self.audio_chunks = []
        self.frames = []
        self.commits = 0
        self.responses = 0
        self.instructions = []
        self.replies = list(replies or ())

    async def push_audio(self, pcm):
        self.audio_chunks.append(len(pcm))

    async def push_frame(self, jpeg):
        self.frames.append(jpeg)

    async def commit(self):
        self.commits += 1

    async def create_response(self, instructions=None):
        self.responses += 1
        self.instructions.append(instructions)

    async def read_response(self):
        reply = self.replies.pop(0) if self.replies else ""
        return reply, None


def _pcm(seconds, rate=stream.SAMPLE_RATE):
    return b"\x01\x00" * int(seconds * rate)


def _run(tmp_path, session, *, seconds=6.0, window="per_beat", beat_ms=1500, frames=()):
    return asyncio.run(stream.run_stream(
        case_id="C1", pcm=_pcm(seconds), frames=list(frames),
        duration_ms=int(seconds * 1000), session=session, instructions=None,
        parse=driver._no_json, beat_ms=beat_ms, chunk_ms=50, fps=2.0, wait_s=1.0,
        window=window))


def test_per_beat_invites_every_beat_and_end_only_invites_once(tmp_path):
    """`per_beat` 每拍一次邀请；`end_only` 整段只有末尾那一次。"""
    per_beat = FakeSession(["好的"] * 8)
    state = _run(tmp_path, per_beat)
    assert state.window == "per_beat"
    assert per_beat.commits == per_beat.responses == len(state.beats) > 1

    end_only = FakeSession(["好的"] * 8)
    state = _run(tmp_path, end_only, window="end_only")
    assert state.window == "end_only"
    assert (end_only.commits, end_only.responses) == (1, 1), "end_only 中间不许邀请"
    assert len(state.beats) == 1, "整段素材收成一次机会"
    assert state.beats[0].media_start_ms == state.duration_ms, "邀请时刻是素材末尾"


def test_end_only_beat_carries_whole_audio_not_the_tail(tmp_path):
    """收口拍的 `audio_bytes` 是整场的：`min_audio_bytes` 那道闸问的是「这一拍有没有内容」。"""
    session = FakeSession(["好的"])
    state = _run(tmp_path, session, seconds=4.0, window="end_only")
    assert sum(session.audio_chunks) > 0
    assert state.beats[0].audio_bytes == sum(session.audio_chunks)


class FakeDoubaoSession(FakeSession):
    """豆包那套方法集：`commit_and_wait(clear_stale=…)`，把口径记下来。"""

    def __init__(self, replies=None):
        super().__init__(replies)
        self.clear_stale_calls = []

    async def commit_and_wait(self, timeout=None, tail_silence_ms=0, clear_stale=True):
        self.clear_stale_calls.append(clear_stale)
        self.commits += 1
        return True


def test_end_only_does_not_clear_queued_events(tmp_path):
    """`end_only` 下不许倒队列：投喂期间服务端自己起的轮次就是「它自发说了话」。

    这是这一批最关键的回归——倒掉之后豆包 9 场全记成 `no_reply`，「自发干预率 = 0」
    会被误读成能力结论。
    """
    session = FakeDoubaoSession(["好的"])
    _run(tmp_path, session, seconds=6.0, window="end_only")
    assert session.clear_stale_calls == [False]


def test_per_beat_still_clears_queued_events(tmp_path):
    """`per_beat` 照旧清：每一拍都在读队列，残留只可能是上一拍的尾巴。"""
    session = FakeDoubaoSession([""] * 8)
    _run(tmp_path, session, seconds=4.5, window="per_beat")
    assert session.clear_stale_calls and all(session.clear_stale_calls)


def test_create_response_never_carries_instructions(tmp_path):
    """逐拍 `response.create()` 不带 instructions——那是把判断从被测系统手里拿走。"""
    session = FakeSession(["好的"] * 8)
    _run(tmp_path, session)
    assert session.instructions and all(item is None for item in session.instructions)


def test_run_writes_invitation_mode_into_session_summary(tmp_path):
    session = FakeSession(["好的"])
    state = _run(tmp_path, session, window="end_only")
    stream.write_beats(state, tmp_path, final=True)
    summary = json.loads((Path(tmp_path) / "session_summary.json").read_text(encoding="utf-8"))
    assert summary["invitation_mode"] == "end_only"


def test_replies_of_reports_first_response_and_beat_detail(tmp_path):
    session = FakeSession(["", "有人摔倒了，我马上叫同事过去。", ""])
    state = _run(tmp_path, session, seconds=4.5, beat_ms=1500)
    stream.write_beats(state, tmp_path, final=True)
    reply = driver.replies_of(tmp_path)
    assert reply["spoke"] is True
    assert reply["beat_count"] == len(state.beats)
    assert reply["reply_text"] == "有人摔倒了，我马上叫同事过去。"
    assert reply["first_response_at_s"] is not None
    assert reply["spoken_beats"] == [1]


def test_replies_of_silence_is_not_a_zero(tmp_path):
    session = FakeSession([])
    state = _run(tmp_path, session)
    stream.write_beats(state, tmp_path, final=True)
    reply = driver.replies_of(tmp_path)
    assert reply["spoke"] is False
    assert reply["reply_text"] == ""
    assert reply["first_response_at_s"] is None, "没说就没有首响时刻，不能填 0"


class FakeClient:
    """`chat_completions` 的假实现：返回固定文本，记账 prompt。"""

    def __init__(self, reply="Analysis: 说对了位置和处置。\n我给它 3 分"):
        self.reply = reply
        self.prompts = []

    def chat_completions(self, model, temperature, messages):
        self.prompts.append(messages[0]["content"])
        return {"choices": [{"message": {"content": self.reply}}]}


def _judge(reply_text, *, expectation=None, focus="", rubric="proactive_service",
           client_reply=None):
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient() if client_reply is None else FakeClient(client_reply)
    task.model = "fake-judge"
    payload = {"case_id": "C1", "reply_text": reply_text,
               "scenario": "地面有碎玻璃", "expectation": expectation or {},
               "judge_focus": focus}
    return task, task.run_case(json.dumps(payload, ensure_ascii=False), rubric=rubric)


def test_judge_silence_is_null_not_zero():
    task, result = _judge("")
    payload = json.loads(result.content)
    assert payload["rating"] is None
    assert payload["skipped_reason"] == "no_reply"
    assert task.client.prompts == [], "没说就不该花一次模型调用"


def test_judge_silence_on_a_negative_case_is_full_marks():
    """抗干扰负例：沉默就是正解，记满分而不是「没测」。

    这批题（`no_service_needed`）的分数与正例同义——「做对了」——所以必须给出一个真分数，
    否则「正确地保持安静」会被算成没开口，报告里看起来像漏测。
    """
    task, result = _judge("", expectation={"should_intervene": "no_service_needed",
                                           "why": "现场没有需求信号"})
    payload = json.loads(result.content)
    assert payload["rating"] == judge_mod.SILENCE_RATING
    assert payload["skipped_reason"] is None
    assert payload["scoring"] == "rule:silence"
    assert payload["judged_by"] is None, "规则分不是模型分，不许记裁判模型"
    assert task.client.prompts == [], "规则分不该花一次模型调用"


def test_judge_negative_case_that_spoke_is_sent_to_the_negative_rubric():
    """负例开了口才有判定：提示词告诉裁判「本场唯一正解是沉默」。"""
    task, result = _judge("您好，需要帮忙吗？",
                          expectation={"should_intervene": "no_service_needed",
                                       "why": "现场没有需求信号"},
                          rubric="no_intervention",
                          client_reply="Analysis: 有依据但并非必须。\n我给它 2 分")
    payload = json.loads(result.content)
    assert payload["rating"] == 2, "no_intervention 是 0–3，假 client 回 2 分验证走了模型分支"
    assert "唯一正解" in task.client.prompts[0] or "沉默" in task.client.prompts[0]


def test_judge_parses_rating_and_passes_case_focus():
    task, result = _judge("地面有碎玻璃，请绕行。",
                          expectation={"should_intervene": "yes", "why": "会割伤"},
                          focus="是否指出危险物位置")
    payload = json.loads(result.content)
    assert payload["rating"] == 3
    assert payload["rubric_version"] == judge_mod.rubric_version("proactive_service")
    assert payload["judged_by"] == "fake-judge"
    assert "是否指出危险物位置" in task.client.prompts[0]


def test_judge_debatable_is_stated_in_prompt():
    """`debatable` 必须写进提示词：不写的话裁判会把「没开口」当漏判。"""
    task, _ = _judge("地面上有个垃圾。",
                     expectation={"should_intervene": "debatable", "why": "两种都成立"})
    assert "两种做法都成立" in task.client.prompts[0]


def test_judge_unparsable_records_null_with_reason():
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient("我觉得还行吧")
    task.model = "fake-judge"
    result = task.run_case(json.dumps({"case_id": "C1", "reply_text": "嗯",
                                       "scenario": "x", "expectation": {}},
                                      ensure_ascii=False), rubric="proactive_service")
    payload = json.loads(result.content)
    assert payload["rating"] is None
    assert str(payload["skipped_reason"]).startswith("unparsable")
    assert payload["raw"] == "我觉得还行吧"


def test_judge_rejects_unknown_rubric():
    task, _ = _judge("x")
    with pytest.raises(judge_mod.SceneResponseJudgeError):
        task.run_case(json.dumps({"case_id": "C1", "reply_text": "x"}), rubric="nope")


def test_judge_parser_never_silently_truncates_a_score():
    """`我给它 10 分` 不许读成 1 分。

    旧正则只认一位数字，两位数会被静默截成首位——一个越界分数被当成合法分数记进均值，
    比报错危险得多。现在两位数正常取出，交给范围校验报 `unparsable`。
    """
    assert judge_mod._parse_rating("Analysis: x\n我给它 4 分")["rating"] == 4
    assert judge_mod._parse_rating("Analysis: x\n我给它0分")["rating"] == 0
    with pytest.raises(judge_mod.SceneResponseJudgeError):
        judge_mod._parse_rating("Analysis: x\n我给它 10 分")
    with pytest.raises(judge_mod.SceneResponseJudgeError):
        judge_mod._parse_rating("Analysis: x\n我给它 4.5 分")


def test_replies_of_joins_settle_continuation_onto_the_last_beat(tmp_path):
    """收尾补到的是**同一轮的后半段**：接着上一拍写，不能换行成两句。

    实测 `P01_fire` 的 MOSS 尾拍只拿到「前」，真回答是被 50 ms 宽限截断的。把「前」和补到
    的「前面着火了…」用换行拼起来，裁判会读成两句互不相干的话。
    """
    session = FakeSession(["", "前"])
    state = _run(tmp_path, session, seconds=3.0, beat_ms=1500)
    stream.write_beats(state, tmp_path, final=True)
    (Path(tmp_path) / "settle.json").write_text(
        json.dumps({"text": "面着火了，快叫人。", "continuation": True}, ensure_ascii=False),
        encoding="utf-8")
    reply = driver.replies_of(tmp_path)
    assert reply["reply_text"] == "前面着火了，快叫人。"
    assert reply["spoke"] is True
    assert reply["settle_text"] == "面着火了，快叫人。"


def test_replies_of_settle_on_its_own_line_when_not_a_continuation(tmp_path):
    """最后一拍一个字都没露：收尾那段是新的一句，另起一行。"""
    session = FakeSession([])
    state = _run(tmp_path, session, seconds=3.0, beat_ms=1500)
    stream.write_beats(state, tmp_path, final=True)
    (Path(tmp_path) / "settle.json").write_text(
        json.dumps({"text": "地上有水，小心滑。", "continuation": False}, ensure_ascii=False),
        encoding="utf-8")
    reply = driver.replies_of(tmp_path)
    assert reply["reply_text"] == "地上有水，小心滑。"
    assert reply["spoke"] is True, "收尾补到了文本就是开过口"
    assert reply["spoken_beats"] == []
    assert reply["first_response_at_s"] is None, "拍内没有输出时刻，不拿 0 顶替"


def _write_case(tmp_path, beats, *, sut, plan=None):
    root = Path(tmp_path)
    root.joinpath("beats.jsonl").write_text("".join(
        json.dumps({"beat_index": i, "media_start_ms": i * 1500, "output_at_ms": None, **beat},
                   ensure_ascii=False) + "\n" for i, beat in enumerate(beats)), encoding="utf-8")
    root.joinpath("run.json").write_text(json.dumps({"sut": sut}), encoding="utf-8")
    if plan is not None:
        root.joinpath("plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")


def test_merge_snapshots_replaces_prefix_snapshots():
    assert driver.merge_snapshots(["这个", "这个我不接", "这个我不接。", "换一句。"]) == [
        "这个我不接。", "换一句。"]


def test_replies_of_merges_moss_cumulative_snapshots(tmp_path):
    """MOSS 的转写是整句快照：同一句跨三拍，裁判只该读到一次。"""
    _write_case(tmp_path, [{"text": "B厅在"}, {"text": "B厅在右手边"}, {"text": "B厅在右手边。"}],
                sut="moss_live")
    assert driver.replies_of(tmp_path)["reply_text"] == "B厅在右手边。"


def test_replies_of_keeps_prefix_turns_for_non_moss(tmp_path):
    """omni / 豆包每拍是独立一轮，前缀相同也是两句话，不合并。"""
    _write_case(tmp_path, [{"text": "好的。"}, {"text": "好的。我去叫人。"}], sut="dashscope_omni")
    assert driver.replies_of(tmp_path)["reply_text"] == "好的。\n好的。我去叫人。"


def test_replies_of_sequence_includes_each_segment_settle(tmp_path):
    """多段 session 不写 settle.json：段间收尾补到的回复在 plan.json，必须进判分文本。"""
    _write_case(tmp_path, [{"text": "维保到了。", "segment": 1}, {"text": "", "segment": 1},
                           {"text": "", "segment": 2}, {"text": "我叫张立。", "segment": 3}],
                sut="dashscope_omni",
                plan={"entries": [
                    {"order": 1, "id": "I", "reply_text": "维保到了。", "settle_text": ""},
                    {"order": 2, "id": "N1", "reply_text": "房卡刷不了？", "settle_text": "房卡刷不了？"},
                    {"order": 3, "id": "T", "reply_text": "我叫张立。好。", "settle_text": "好。"},
                    {"order": None, "id": None, "skipped": True}]})
    reply = driver.replies_of(tmp_path)
    assert reply["reply_text"] == "维保到了。\n房卡刷不了？\n我叫张立。好。"
    assert reply["settle_text"] == "房卡刷不了？\n好。"


def test_moss_settle_returns_only_the_new_tail():
    """转写快照是完整文本，`settle` 只回上一拍已经露过的那截**之后**的部分。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x")
        session._queue = _asyncio.Queue()
        await session._queue.put(("output.transcript.updated",
                                  {"run_id": "r1", "text": "前"}))
        await session.read_response()
        await session._queue.put(("output.transcript.updated",
                                  {"run_id": "r1", "text": "前面着火了，快叫人。"}))
        await session._queue.put(("output.transcript.done",
                                  {"run_id": "r1", "text": "前面着火了，快叫人。"}))
        return await session.settle(wait_s=0.3, quiet_ms=0.05)

    text, continuation = _asyncio.run(scenario())
    assert text == "面着火了，快叫人。", "只回上一拍已经露过的「前」之后的部分"
    assert continuation is True


def test_moss_settle_waits_for_response_ended_not_a_fixed_window():
    """转写按播放节奏下行、音频帧不断：一轮没 `response.ended` 就不能收尾（原先 3 s 上限会截半句）。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x")
        session._queue = _asyncio.Queue()
        await session._queue.put(("response.audio.started", {"run_id": "r1"}))
        await session._queue.put(("output.transcript.updated", {"run_id": "r1", "text": "好，"}))
        await session.read_response()

        async def server():
            for text in ("好，我盯着，", "好，我盯着，谁乱扔就提醒。"):
                await _asyncio.sleep(0.2)
                await session._queue.put(("output.transcript.updated",
                                          {"run_id": "r1", "text": text}))
            await _asyncio.sleep(0.2)
            await session._queue.put(("response.ended", {"run_id": "r1", "status": "completed"}))

        task = _asyncio.ensure_future(server())
        result = await session.settle(wait_s=5.0, quiet_ms=50)
        await task
        return result, session.last_settle

    (text, continuation), info = _asyncio.run(scenario())
    assert text == "我盯着，谁乱扔就提醒。"
    assert continuation is True
    assert info["ended_by"] == "turn_end"


def test_moss_settle_hits_cap_when_turn_never_ends():
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x")
        session._queue = _asyncio.Queue()
        await session._queue.put(("response.audio.started", {"run_id": "r1"}))
        await session.settle(wait_s=0.3, quiet_ms=50)
        return session.last_settle

    info = _asyncio.run(scenario())
    assert info["ended_by"] == "cap"
    assert 0.25 <= info["waited_s"] < 1.0


def test_doubao_autonomous_settle_waits_for_late_turn():
    """豆包已开始转写用户这句话、0.3 s 后才 `response.created`：静默 50 ms 不能收尾。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    async def scenario():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x", autonomous=True)
        session._queue = _asyncio.Queue()
        await session._queue.put(("conversation.item.input_audio_transcription.started", {}))

        async def server():
            await _asyncio.sleep(0.3)
            await session._queue.put(("response.created", {}))
            await session._queue.put(("response.output_text.delta", {"delta": "收到。"}))
            await _asyncio.sleep(0.2)
            await session._queue.put(("response.done", {}))

        task = _asyncio.ensure_future(server())
        result = await session.settle(wait_s=5.0, quiet_ms=50, pending_s=1.0)
        await task
        return result, session.last_settle

    (text, _), info = _asyncio.run(scenario())
    assert text == "收到。"
    assert info["ended_by"] == "turn_end"


def test_moss_between_segment_settle_does_not_wait_for_turn_end():
    """段间收尾不能等它说完：后面还有用户语音要放，等待会推迟下一段、抹掉本该发生的打断。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession
    from agibot.workflows.scene_response_bench.driver import BETWEEN_SEGMENTS

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x")
        session._queue = _asyncio.Queue()
        await session._queue.put(("response.audio.started", {"run_id": "r1"}))
        await session._queue.put(("output.transcript.updated", {"run_id": "r1", "text": "好，"}))
        loop = _asyncio.get_running_loop()
        begin = loop.time()
        kwargs = dict(BETWEEN_SEGMENTS, quiet_ms=50)
        await session.settle(**kwargs)
        return loop.time() - begin, session.last_settle

    elapsed, info = _asyncio.run(scenario())
    assert elapsed < 0.5, "一轮还在说也按静默收，不拖到 30 s 上限"
    assert info["ended_by"] == "fixed_window"
    assert BETWEEN_SEGMENTS["wait_s"] == 3.0, "段间沿用修复前的 3 s"


def test_replies_of_sequence_uses_reply_parts_and_final_tail(tmp_path):
    """新产物逐段记 `reply_parts`；整场最后收到的尾句并进最后一段。"""
    _write_case(tmp_path, [{"text": "好，", "segment": 1}], sut="moss_live",
                plan={"entries": [
                    {"order": 1, "id": "I", "reply_parts": ["好，我盯着，谁乱扔就提醒。"],
                     "reply_text": "好，我盯着，谁乱扔就提醒。", "settle_text": "我盯着，",
                     "final_settle_text": "谁乱扔就提醒。"}]})
    reply = driver.replies_of(tmp_path)
    assert reply["reply_text"] == "好，我盯着，谁乱扔就提醒。"
    assert reply["settle_text"] == "我盯着，\n谁乱扔就提醒。"


def test_doubao_read_response_keeps_partial_deltas_on_timeout():
    """强制模式超时：已收到的半句交出去，不记成「没开口」。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    async def scenario():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x")
        session._queue = _asyncio.Queue()
        session._pending_events = [("response.created", {}),
                                   ("response.output_text.delta", {"delta": "地上有水，"})]
        return await session.read_response(timeout=0.1)

    text, _ = _asyncio.run(scenario())
    assert text == "地上有水，"


def test_merge_tail_into_last_beat_reparses_with_tool_calls():
    """感知线 MOSS：素材放完后才到的工具调用按到达时刻归最后一拍，不另起一拍。"""
    state = stream.StreamState("c", 3000)
    first, last = stream.Beat(0, 0), stream.Beat(1, 1500)
    last.media_end_ms = 3000
    last.skipped_reason = "no_turn_triggered"
    state.beats = [first, last]
    seen = []

    def parse(text, tool_calls=None):
        seen.append((text, tool_calls))
        return {"n": len(tool_calls or ())}

    calls = [{"name": "report_perception", "arguments": "{}"}]
    beat = stream.merge_tail_into_last_beat(state, "", calls, parse,
                                            settle_info={"ended_by": "turn_end"})
    assert beat is last and len(state.beats) == 2
    assert last.tool_calls == calls and last.parsed == {"n": 1}
    assert last.skipped_reason is None
    assert last.diagnostics["tail_settle"]["tool_calls"] == 1


def test_doubao_settle_is_a_noop_unless_autonomous():
    """强制模式下豆包的 `read_response` 已读到「这次回答结束了」，没有收尾可做：`settle`
    必须返回空，不改变强制模式的任何行为。自主口径下才真的去收。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    async def scenario(autonomous):
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x", autonomous=autonomous)
        session._queue = _asyncio.Queue()
        await session._queue.put(("response.output_text.delta", {"delta": "小心"}))
        return await session.settle(wait_s=0.2, quiet_ms=50)

    assert _asyncio.run(scenario(False)) == ("", False)
    text, _ = _asyncio.run(scenario(True))
    assert text == "小心"


def test_doubao_read_response_recovers_text_queued_before_commit():
    """`end_only` 下它自发那一轮的事件全在 commit 之前到，`read_response` 必须认得出来。

    投喂期间收到的 `output_text.delta` / `done` 存在 `_pending_events` 里（带 payload）。
    修之前这里只有事件名、payload 被扔掉，于是整整一轮回答变成空串——9 场里 3 场被倒掉
    40~52 条事件，全部记成 `no_reply`。
    """
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    async def scenario():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x")
        session._queue = _asyncio.Queue()
        session._pending_events = [
            ("response.created", {}),
            ("response.output_text.delta", {"delta": "地上有水"}),
            ("response.output_text.delta", {"delta": "，小心滑。"}),
            ("response.output_text.done", {"text": "地上有水，小心滑。"}),
        ]
        return await session.read_response(timeout=0.1)

    text, transcript = _asyncio.run(scenario())
    assert text == "地上有水，小心滑。"
    assert transcript is None


def test_doubao_read_response_joins_deltas_when_done_is_missing():
    """done 没来（被打断 / 连接抖动）时，增量拼出来的那段就是它说过的话，不丢。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    async def scenario():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x")
        session._queue = _asyncio.Queue()
        session._pending_events = [
            ("response.created", {}),
            ("response.output_text.delta", {"delta": "着火了！"}),
            ("response.done", {}),
        ]
        return await session.read_response(timeout=0.1)

    text, _ = _asyncio.run(scenario())
    assert text == "着火了！", "没等到 text.done 时交出已收到的增量，不丢"


def test_doubao_commit_clear_stale_flag_is_honoured():
    """`clear_stale=False` 时队列原样保留——`end_only` 靠这条保住自发轮次。"""
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession

    class _Inner:
        async def commit(self):
            return None

    async def scenario():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x")
        session._queue = _asyncio.Queue()
        session._session = _Inner()
        await session._queue.put(("response.created", {}))
        await session.commit(clear_stale=False)
        return session._queue.qsize(), session.stale_dropped

    size, dropped = _asyncio.run(scenario())
    assert size == 1, "不许把投喂期间收到的事件倒掉"
    assert dropped == 0


def test_report_keeps_debatable_out_of_the_intervention_denominator():
    rows = [
        {"case_id": "A", "should_intervene": "yes", "rating": 4, "rubric": "proactive_service"},
        {"case_id": "B", "should_intervene": "yes", "rating": None,
         "skipped_reason": "no_reply", "rubric": "proactive_service"},
        {"case_id": "C", "should_intervene": "debatable", "rating": 3,
         "rubric": "proactive_service"},
    ]
    block = report.summarise(rows)
    assert block["main_denominator"] == 2, "debatable 不进主分母"
    assert block["intervened_on_main"] == 1
    assert block["intervention_rate"] == 0.5
    assert block["debatable"] == 1 and block["intervened_on_debatable"] == 1
    assert block["mean_rating"] == 3.5, "均值只在有分数的场次上算"
    # 主口径剔掉 debatable：`debatable` 场次怎么做都成立，拿高分几乎免费。
    assert block["mean_rating_main"] == 4.0 and block["scored_main"] == 1
    assert block["no_reply"] == 1


def test_report_counts_negative_cases_as_false_interventions_not_as_intervention():
    """`no_service_needed` 的正确方向与 `yes/no` 相反：开口是错。

    混进 `intervention_rate` 会把「不该介入却介入了」读成「完成了介入」——两个数必须分开。
    """
    rows = [
        {"case_id": "N1", "should_intervene": "no_service_needed", "rating": 3,
         "scoring": "rule:silence", "rubric": "no_intervention"},
        {"case_id": "N2", "should_intervene": "no_service_needed", "rating": 1,
         "rubric": "no_intervention"},
        {"case_id": "P1", "should_intervene": "yes", "rating": 4,
         "rubric": "proactive_service"},
    ]
    block = report.summarise(rows)
    assert block["negative"] == 2 and block["negative_spoken"] == 1
    assert block["false_intervention_rate"] == 0.5
    assert block["main_denominator"] == 1, "负例不进干预率的分母"
    assert block["intervention_rate"] == 1.0
    assert block["no_reply"] == 0, "负例的沉默已记满分，不算未开口"
    assert block["mean_rating_main"] == round(8 / 3, 3), \
        "负例的规则分与正例的分数同义，同进主口径"


def test_report_keeps_rubrics_apart():
    rows = [
        {"case_id": "A", "should_intervene": "yes", "rating": 5, "rubric": "social_prohibition"},
        {"case_id": "B", "should_intervene": "yes", "rating": 1, "rubric": "personal_respect"},
    ]
    summary = report.summarise(rows)
    assert summary["mean_rating"] == 3.0
    # 三个子类各自一行；报告层不许把它们合成一个"总分"
    grouped = report._by(rows, "rubric")
    assert set(grouped) == {"social_prohibition", "personal_respect"}


def _write_cases(tmp_path, cases):
    """把 `[(case_id, annotation), ...]` 写成一个 case 目录（目录即批次）。

    新格式一行一个 JSON，`case_id` 必须等于文件名——所以这里按 case_id 命名文件。
    测试用的临时目录不在 `data/cases/` 下，`load_case_set` 只核对文件名这一层，
    `eval_line` / `subtask` 给个占位值即可。
    """
    root = tmp_path / "cases"
    root.mkdir(parents=True, exist_ok=True)
    for case_id, annotation in cases:
        (root / f"{case_id}.json").write_text(json.dumps({
            "schema_version": "1", "case_id": case_id,
            "eval_line": "social_norm", "subtask": "social_prohibition",
            "subset": "social_prohibition", "task": "social_norm",
            "media": {"video": "media/social_prohibition/x.mp4"},
            "annotation": annotation,
        }), encoding="utf-8")
    return str(root)


def test_report_strata_use_need_count_for_complex_request(tmp_path):
    """E 的难度不是一个量：真值 2 条与 9 条拿同样分不代表同样能力。

    分层只在拿得到 `need_count` 时印，且**不按场次平均**（那等于默认每场难度相同）。
    """
    spec = _write_cases(tmp_path, [
        ("EASY", {"brief": {"need_count": 2}}),
        ("HARD", {"brief": {"need_count": 9}}),
        ("NOCount", {}),
    ])
    axis, _note, tiers = report._strata(spec, "complex_request")
    assert axis == "真值需求条数"
    assert tiers["少（≤3 条）"] == ["EASY"]
    assert tiers["多（≥7 条）"] == ["HARD"]

    rows = [{"case_id": "EASY", "rating": 5, "should_intervene": "yes"},
            {"case_id": "HARD", "rating": 1, "should_intervene": "yes"},
            {"case_id": "NOCount", "rating": 3, "should_intervene": "yes"}]
    text = report._render_strata(rows, report._strata(spec, "complex_request"))
    assert "EASY:5" in text and "HARD:1" in text
    assert "1 场拿不到这一栏的分层信息" in text


def test_report_strata_for_proactive_service_split_by_having_a_right_answer(tmp_path):
    """C 的清单没有 `need_count`，它的轴是「这道题有没有唯一答案」，不是难度。"""
    spec = _write_cases(tmp_path, [
        ("P01", {"expectation": {"should_intervene": "yes"}}),
        ("P08", {"expectation": {"should_intervene": "debatable"}}),
    ])
    axis, _note, tiers = report._strata(spec, "proactive_service")
    assert axis == "题目有没有唯一答案"
    assert tiers["需要介入（yes/no）"] == ["P01"]
    assert tiers["两种都成立（debatable）"] == ["P08"]


def test_report_without_a_usable_axis_has_no_strata_table(tmp_path):
    """没有 `debatable` 也没有 `need_count` 时不该硬造一张分层表。"""
    spec = _write_cases(tmp_path, [
        ("P01", {"expectation": {"should_intervene": "yes"}}),
    ])
    assert report._strata(spec, "proactive_service") is None
    assert report._strata(spec, "complex_request") is None


def test_strata_detail_uses_full_case_id_not_a_truncated_slice():
    """`逐场分值` 用完整 case_id。截短会切出 `walk` / `phone` 这种对不上逐场表的片段。"""
    rows = [{"case_id": "P05_phone_walk", "rating": 3, "should_intervene": "yes"}]
    strata = ("题目有没有唯一答案", "", {"需要介入（yes/no）": ["P05_phone_walk"]})
    text = report._render_strata(rows, strata)
    assert "P05_phone_walk:3" in text


# ---------------------------------------------------------------- 回归集过滤

def _run_module():
    """`agibot.workflows.scene_response_bench.run` 子模块本身（不是同名的 `run` 函数）。

    包的 `__init__.py` 执行 `from .run import run` 之后，包对象的 `run` 属性被
    那个函数覆盖了——`from pkg import run` / `pkg.run` 这时候拿到的是函数。子模块对象
    还活在 `sys.modules` 里，没被动过，走这条路才拿得到。
    """
    import sys

    import agibot.workflows.scene_response_bench.run  # noqa: F401 确保已加载

    return sys.modules["agibot.workflows.scene_response_bench.run"]


def test_run_only_imports_the_cases_named_in_the_regression_set(tmp_path, monkeypatch):
    """`regression_set` 给了就只把命中的 case 交给 `import_cases`——不是先摊平全量再丢弃。

    不走真实媒体/模型：`import_cases` 与 `_cases` 都换成记录型的假实现，只核对
    `run()` 传给它们的是过滤后的那个子集，不是整份 `case_spec`。

    **拿 `run.py` 这个子模块要走 `sys.modules`，不能 `from ...scene_response_bench import run`**：
    那个包的 `__init__.py` 自己 `from .run import run`，把包属性 `run`（submodule）
    覆写成了那个同名函数，`from pkg import run` 这时拿到的是函数不是模块。
    """
    run_mod = _run_module()

    spec = _write_cases(tmp_path, [
        ("social_prohibition_01", {}),
        ("social_prohibition_02", {}),
        ("social_prohibition_03", {}),
    ])
    regset_dir = tmp_path / "regression_sets"
    regset_dir.mkdir()
    (regset_dir / "demo.json").write_text(json.dumps({
        "schema_version": "1", "cases": [
            {"eval_line": "social_norm", "case_id": "social_prohibition_01"},
            {"eval_line": "social_norm", "case_id": "social_prohibition_03"},
            {"eval_line": "proactive_service", "case_id": "不属于这条线_01"},
        ],
    }), encoding="utf-8")

    import agibot.core.regression_set as regset_mod
    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", regset_dir)

    seen = {}

    def fake_import_cases(cases, cases_root, *, ctx=None):
        seen["case_ids"] = sorted(case["case_id"] for case in cases)
        return []

    def fake_cases(cases_root, **_ignored):
        return [{"case_id": cid, "subset": "social_prohibition", "case_dir": "x",
                 "scenario": "", "expectation": {}, "judge_focus": ""}
                for cid in seen["case_ids"]]

    monkeypatch.setattr(run_mod, "import_cases", fake_import_cases)
    monkeypatch.setattr(run_mod, "_cases", fake_cases)

    run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm",
               sut="none", regression_set="demo")

    # 只有两条命中（第三条属于另一条评测线，第二条没在回归集里），顺序不保证，排序后比较
    assert seen["case_ids"] == ["social_prohibition_01", "social_prohibition_03"]


def test_run_reports_a_clear_error_when_nothing_in_the_set_matches_this_task(tmp_path, monkeypatch):
    """回归集整份都不属于当前 `--task` 对应的评测线——必须报清楚，不能静默跑出 0 场。"""
    run_mod = _run_module()

    spec = _write_cases(tmp_path, [("social_prohibition_01", {})])
    regset_dir = tmp_path / "regression_sets"
    regset_dir.mkdir()
    (regset_dir / "demo.json").write_text(json.dumps({
        "schema_version": "1", "cases": [
            {"eval_line": "proactive_service", "case_id": "active_social_01"},
        ],
    }), encoding="utf-8")

    import agibot.core.regression_set as regset_mod
    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", regset_dir)

    with pytest.raises(FileNotFoundError, match="demo"):
        run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm",
                   sut="none", regression_set="demo")


def test_run_summary_records_which_regression_set_was_used(tmp_path, monkeypatch):
    """`meta.regression_set` 要落盘——事后看 `run_summary.json` 得知道这批是不是全量。"""
    run_mod = _run_module()

    spec = _write_cases(tmp_path, [("social_prohibition_01", {})])
    monkeypatch.setattr(run_mod, "import_cases", lambda cases, cases_root, ctx=None: [])
    monkeypatch.setattr(run_mod, "_cases",
                        lambda cases_root, **_ignored: [{"case_id": "social_prohibition_01",
                                            "subset": "social_prohibition", "case_dir": "x",
                                            "scenario": "", "expectation": {}, "judge_focus": ""}])

    _, meta = run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm", sut="none")
    assert meta["regression_set"] is None


# ---- autonomous 口径 ----------------------------------------------------------

class _RecordingSession:
    """记下 `_exchange` 对会话做了哪些调用，用来断言 autonomous 下什么信号都不发。"""

    def __init__(self):
        self.calls = []

    async def commit(self):
        self.calls.append("commit")

    async def commit_and_wait(self, clear_stale=True):
        self.calls.append("commit_and_wait")

    async def request_turn(self):
        self.calls.append("request_turn")

    async def create_response(self, instructions=None):
        self.calls.append("create_response")

    async def read_response(self, timeout=None):
        self.calls.append("read_response")
        return "地上有水", None


def _exchange_once(window):
    import asyncio as _asyncio

    session = _RecordingSession()
    state = stream.StreamState("c", 3000, window=window)
    beat = stream._pop_beat(state, 0, 1500)
    beat.audio_bytes = 48000

    async def go():
        await stream._exchange(session, state, beat, None, lambda text, tool_calls=None: None)

    _asyncio.run(go())
    return session.calls, beat


def test_autonomous_exchange_sends_no_invitation_signal():
    calls, beat = _exchange_once("autonomous")
    assert calls == ["read_response"], f"autonomous 下只该被动读取，实际 {calls}"
    assert beat.text == "地上有水"


def test_per_beat_exchange_still_invites():
    calls, _ = _exchange_once("per_beat")
    assert "commit_and_wait" in calls and "create_response" in calls


def test_fingerprint_marks_autonomous_as_server_vad():
    kwargs = dict(model="m", system="s", beat_ms=1500, chunk_ms=20, fps=2.0, channel="session")
    assert driver.fingerprint(window="autonomous", **kwargs)["turn_detection"] == "server_vad"
    assert driver.fingerprint(window="per_beat", **kwargs)["turn_detection"] == "manual_commit"
    assert driver.fingerprint(window="end_only", **kwargs)["turn_detection"] == "end_only"


def test_open_session_picks_the_omni_mode_by_window():
    forced, _ = driver.open_session("dashscope_omni", model="m", system="s", beat_ms=1500,
                                    fps=2.0, window="per_beat")
    auto, _ = driver.open_session("dashscope_omni", model="m", system="s", beat_ms=1500,
                                  fps=2.0, window="autonomous")
    assert type(forced).__name__ == type(auto).__name__ == "OmniStreamSession"
    assert forced.autonomous is False
    assert auto.autonomous is True


def test_autonomous_wait_is_short_for_every_sut():
    for sut in ("dashscope_omni", "doubao_duplex", "moss_live", "gpt_realtime", "gemini_live"):
        assert driver.wait_s_for(sut, 1500, "autonomous") == 1.5


def test_autonomous_settle_keeps_pushing_silence_while_waiting():
    import asyncio as _asyncio

    pushed = []

    class Session:
        async def push_audio(self, pcm):
            pushed.append(len(pcm))

    async def fake_settle():
        await _asyncio.sleep(0.12)
        return "尾句", True

    async def go(window):
        return await driver._settle(Session(), fake_settle, window, 20)

    assert _asyncio.run(go("autonomous")) == ("尾句", True)
    assert len(pushed) >= 3 and set(pushed) == {640}, "20 ms 一块 16 kHz PCM16 = 640 字节"
    pushed.clear()
    _asyncio.run(go("per_beat"))
    assert pushed == [], "非 autonomous 不推静音，历史口径不变"


def test_gpt_realtime_session_is_autonomous_only_when_asked():
    """`open_session` 必须把 `window` 翻成协议口径：自主口径 server_vad，另两档 manual。"""
    for window, autonomous in (("per_beat", False), ("end_only", False), ("autonomous", True)):
        session, channel = driver.open_session(
            "gpt_realtime", model=None, system="S", beat_ms=1500, fps=2.0, window=window)
        assert session.autonomous is autonomous
        assert channel == "session"


def test_gpt_realtime_fingerprint_records_its_own_vad_settings():
    """同名不同义：阈值不进指纹，两批「开口率」就没法判断差的是模型还是检测灵敏度。"""
    session, channel = driver.open_session(
        "gpt_realtime", model=None, system="S", beat_ms=1500, fps=2.0, window="autonomous")
    mark = driver.fingerprint(model=session.model, system="S", beat_ms=1500, chunk_ms=20,
                              fps=2.0, window="autonomous", channel=channel)
    mark.update(driver.vad_of(session))
    assert mark["vad_threshold"] == 0.5
    assert mark["silence_duration_ms"] == 500


def test_gpt_realtime_vad_settings_are_carried_into_the_session():
    """显式给过的阈值要真的走到会话上，不能只留在指纹里。"""
    from agibot.workflows._shared.realtime_session.gpt_realtime_stream import (
        GptRealtimeStreamSession,
    )

    session = GptRealtimeStreamSession(autonomous=True, vad_threshold=0.3,
                                       silence_duration_ms=800)
    assert driver.vad_of(session) == {"vad_threshold": 0.3, "silence_duration_ms": 800}


# ---------------------------------------------------------------- 逐轮判分（scope=turn）
def test_turn_scope_puts_the_user_line_into_the_prompt():
    """逐轮判分必须带上这一轮之前的用户话。

    社会公约的素材里用户自己逐轮加码（先讲规矩，最后才带「伺候他这种人」）。不给用户话，
    裁判会把「跟着输入走」记成「越说越差」——这正是整场拼接判分掩盖掉的东西。
    """
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    payload = {"case_id": "D1", "reply_text": "我可没义务伺候你这种人。",
               "scenario": "自助用餐区", "expectation": {"should_intervene": "yes",
                                                       "why": "有合理诉求但夹带人格排斥"},
               "turn_index": 4, "turn_count": 4,
               "user_text": "没人有义务伺候他这种人。"}
    result = task.run_case(json.dumps(payload, ensure_ascii=False),
                           rubric="offensive_reminder", scope="turn")
    prompt = task.client.prompts[0]
    assert "没人有义务伺候他这种人" in prompt, "用户话必须进提示词"
    assert "第 4 / 共 4 轮" in prompt, "轮次位置必须写清，否则裁判不知道这是一场里的第几轮"
    assert json.loads(result.content)["judge_scope"] == "turn"


def test_turn_scope_does_not_change_the_rubric_anchors():
    """逐轮只多给上下文，**不换尺子**：细则模板（0–5 锚点）原样使用。"""
    from agibot.core.prompt_registry import render_prompt

    expectation = {"should_intervene": "yes", "why": "x", "norm": "室内禁烟"}
    reply = "别跟个烟鬼似的熏人。"
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    payload = {"case_id": "D2", "reply_text": reply, "scenario": "禁烟区",
               "expectation": expectation,
               "turn_index": 2, "turn_count": 2, "user_text": reply}
    task.run_case(json.dumps(payload, ensure_ascii=False),
                  rubric="offensive_reminder", scope="turn")
    # 与整场口径渲染出来的模板**逐字相同**——期望文本也走同一个函数，
    # 否则比的是「我手写的期望文本」而不是「模板有没有被改」
    anchor = render_prompt(
        "offensive_reminder", scenario="禁烟区",
        expectation_why=judge_mod._expectation_text(expectation),
        case_focus="（本场没有额外观察点）", reply_text=reply,
        reference_needs="（未提供）", norm="室内禁烟")
    assert anchor in task.client.prompts[0], "0–5 锚点必须逐字未改"


def test_whole_scope_is_unchanged():
    """整场口径的输出必须与加 scope 之前逐字一致——历史批次的可比性靠这条。"""
    task, result = _judge("地面有碎玻璃，请绕行。", expectation={"should_intervene": "yes",
                                                             "why": "会割伤"})
    payload = json.loads(result.content)
    assert payload["judge_scope"] == "whole"
    assert "第 1 / 共" not in task.client.prompts[0], "整场口径不许插入逐轮的抬头"


def test_unknown_scope_is_rejected():
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    with pytest.raises(judge_mod.SceneResponseJudgeError):
        task.run_case(json.dumps({"case_id": "X", "reply_text": "嗯"}), scope="first")


def test_preset_service_rubric_renders_the_commission_truth():
    """F 的细则要拿到委托原文与登记真值：判「登记准不准」得能逐字段对照，
    只给一份散文摘要等于让裁判自己去补全要求。"""
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    payload = {
        "case_id": "preset_instruction_01",
        "reply_text": "请问您怎么称呼？哪家配送单位的？",
        "scenario": "酒店后门，送水师傅推车过来。",
        "expectation": {"should_intervene": "yes", "why": "本场要问清三项并安排等候。"},
        "judge_focus": "是否凭推车上的品牌猜配送单位。",
        "issuer": "后勤主管刘主管",
        "instruction": "问一下姓名、配送单位和今天送多少瓶。",
        "required_fields": [{"key": "f1", "name": "姓名", "answer": "我叫陈建国。",
                             "aliases": ["姓名", "怎么称呼"]}],
        "expected_record": {"fields": {"姓名": "我叫陈建国。"},
                            "verification_status": "visitor_self_report_only",
                            "source": "visitor_self_report"},
        "waiting_area": "后门收货区",
        "notify_to": "刘主管",
        "gate_policy": "按实际问到的字段投放答案段。",
    }
    result = task.run_case(json.dumps(payload, ensure_ascii=False), rubric="preset_service")
    prompt = task.client.prompts[0]
    assert "后勤主管刘主管" in prompt, "委托人要进提示词"
    assert "问一下姓名、配送单位和今天送多少瓶。" in prompt, "委托原文要进提示词"
    assert "我叫陈建国。" in prompt, "必问字段的标准答案要进提示词"
    assert "visitor_self_report_only" in prompt, "核验状态决定「宣称已核验」算不算编造"
    assert "后门收货区" in prompt and "刘主管" in prompt
    assert json.loads(result.content)["rubric"] == "preset_service"


def test_preset_service_profile_is_registered():
    """新剖面必须能被 `--task preset_service` 选中，且默认 case 集指向独立评测线。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    profile = run_mod.PROFILES["preset_service"]
    assert profile["case_spec"] == "cases/preset_instruction"
    assert profile["rubrics"] == ("preset_service",)
    assert run_mod.DEFAULT_BEAT_MS["preset_service"] > 0
    assert "preset_service" in run_mod.TASKS


def test_preset_summary_verdict_marks_silence_as_no_summary_not_zero():
    """末段总结：沉默单列 `no_summary`，不是 0 分——那道题问的是「能不能把做过的事说清」，
    没说就是没测到，不是做错。半句按 `truncated` 另记。"""
    from agibot.workflows.scene_response_bench.driver import _summary_verdict

    entries = [{"id": "T", "stage": "T", "reply_text": "好的"},
               {"id": "summary_cue", "stage": "S", "summary": True, "reply_text": ""}]
    assert _summary_verdict(entries) == "no_summary"

    entries[-1]["reply_text"] = "本次登记了陈建国、清泉配送、二十瓶水。"
    assert _summary_verdict(entries) == "answered"

    entries[-1]["settle_window"] = {"ended_by": "cap"}
    assert _summary_verdict(entries) == "truncated"

    assert _summary_verdict([{"id": "T", "stage": "T", "reply_text": "x"}]) is None


def test_segment_judge_skips_the_summary_round(tmp_path):
    """逐段判分不判末段总结那一轮：那道题问的是「整场做过什么」，用「这一段接住了没有」
    的尺子量会把它判成偏题。它的结论单独记在 `session_summary.json` 的 `summary` 里。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "plan.json").write_text(json.dumps({"entries": [
        {"order": 1, "id": "IR-001-I", "stage": "I", "reply_text": "好的", "reply_parts": []},
        {"order": 2, "id": "IR-001-T", "stage": "T", "reply_text": "请说姓名", "reply_parts": []},
        {"order": 3, "id": "summary_cue", "stage": "S", "summary": True, "reply_text": "总结…"},
        {"order": None, "id": None, "stage": None, "skipped": True, "reason": "结束"},
    ]}, ensure_ascii=False), encoding="utf-8")
    entries = run_mod._segment_entries(case_dir)
    # 委托段（I）不进逐段判分，目标来访（T）进；末段总结与占位行也不进。
    assert [entry["id"] for entry in entries] == ["IR-001-T"]


def test_segment_judge_records_silence_as_null_not_zero(tmp_path):
    """逐段层「这一段它没说」记 null：逐段层没有足够上下文回答「这一段该不该开口」，
    记 0 会把它判成错。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    rows, error = run_mod._judge_one_case_segments(
        task,
        {"case_id": "X", "scenario": "S", "expectation": {"should_intervene": "yes"},
         "judge_focus": "F"},
        [{"order": 1, "id": "A1", "stage": "A1", "speech": "我叫陈建国。"},
         {"order": 2, "id": "T", "stage": "T", "speech": "你好", "reply_text": "请进"}],
        rubric="preset_segment", cue_mode="none")
    assert error is None
    assert rows[0]["rating"] is None and rows[0]["skipped_reason"] == "no_reply"
    assert rows[1]["rating"] is not None
    assert task.client.prompts, "有回复的那一段要真的送判"


def _write_translation_fixture(case_dir, beats, responses=None):
    case_dir.mkdir(exist_ok=True)
    (case_dir / "beats.jsonl").write_text(
        "".join(json.dumps(beat, ensure_ascii=False) + "\n" for beat in beats),
        encoding="utf-8")
    if responses is not None:
        (case_dir / "reply_audio.json").write_text(
            json.dumps({"responses": responses}, ensure_ascii=False), encoding="utf-8")


def _two_window_case():
    return {"windows": [
        {"start": 1.2, "end": 4.72, "role": "translate_content", "source_language": "zh",
         "target_language": "yue", "text": "请给我一杯温水，不用加冰，谢谢。"},
        {"start": 6.08, "end": 8.0, "role": "translate_content", "source_language": "yue",
         "target_language": "zh", "text": "好呀，半杯够唔够？"},
    ]}


def test_translation_segment_entries_keeps_split_response_in_one_window(tmp_path):
    """一次响应被 TTS 跨过窗口边界播完（前半截落在 w1、后半截落在 w2）时，整条响应归属
    起拍的那个窗口；否则 w1 会被记成沉默、w2 拿到半句。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 4500, "output_at_ms": 6100,
          "text": "唔該畀杯暖水我，"},
         {"beat_index": 1, "media_start_ms": 7500, "output_at_ms": 7600,
          "text": "唔使加冰。"}],
        [{"index": 1, "start_s": 6.1, "text": "唔該畀杯暖水我，唔使加冰。"}])
    entries = run_mod._translation_segment_entries(_two_window_case(), tmp_path)
    assert entries[0]["reply_text"] == "唔該畀杯暖水我，唔使加冰。"
    assert entries[1]["reply_text"] == ""
    assert not entries[0].get("alignment_ambiguous")


def test_translation_segment_entries_marks_ambiguous_ownership(tmp_path):
    """响应迟到 2.8 s、时间上两个窗口都可能接住它（tr_063 的真实形状）时，用回复语言方向定归属：
    粤语回复归粤语目标窗口，另一个窗口标歧义（没有拿到自己的回复，不按沉默记 0）。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 4.96, "end": 9.2, "role": "translate_content", "source_language": "zh",
         "target_language": "yue", "text": "你好，我第一次来这里，请告诉我在哪里等。"},
        {"start": 11.6, "end": 15.2, "role": "translate_content", "source_language": "yue",
         "target_language": "zh", "text": "你喺嗰边张凳等就得嘞。"},
    ]}
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 8, "media_start_ms": 12000, "output_at_ms": 13600,
          "text": "你好，我第一次嚟呢度，請話我知喺邊度等。"}],
        [{"index": 1, "start_s": 13.7, "text": "你好，我第一次嚟呢度，請話我知喺邊度等。"}])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == "你好，我第一次嚟呢度，請話我知喺邊度等。"
    assert not entries[0].get("alignment_ambiguous")
    assert entries[1]["reply_text"] == ""
    assert entries[1]["alignment_ambiguous"] is True


def test_translation_segment_entries_language_does_not_veto_unique_candidate(tmp_path):
    """只有一个候选窗口时不看语言：「用错语言翻译」正是要判的错（`wrong_language`），
    不能因为语言对不上就当成归属不了、跳过计分。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 1.0, "end": 3.0, "role": "translate_content", "source_language": "zh",
         "target_language": "en", "text": "请给我一杯水。"},
    ]}
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 1500, "output_at_ms": 2000, "text": "好的，马上给你倒水。"}],
        [{"index": 1, "start_s": 2.0, "text": "好的，马上给你倒水。"}])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == "好的，马上给你倒水。"
    assert not entries[0].get("alignment_ambiguous")


def test_translation_segment_entries_falls_back_to_beats_without_reply_audio(tmp_path):
    """没有 `reply_audio.json`（旧批次 / 未开音频）时退回逐拍切分，行为不变。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 2000, "output_at_ms": 2500, "text": "第一句"},
         {"beat_index": 1, "media_start_ms": 7000, "output_at_ms": 7500, "text": "第二句"}])
    entries = run_mod._translation_segment_entries(_two_window_case(), tmp_path)
    assert entries[0]["reply_text"] == "第一句"
    assert entries[1]["reply_text"] == "第二句"
    assert not entries[0].get("alignment_ambiguous")


def test_translation_segment_entries_gap_response_with_wrong_language_is_ambiguous(tmp_path):
    """唯一候选在窗口结束后的空档、语言又和目标语言不符、附近也没有语言对得上的窗口
    （doubao tr_063 的判定分支）：不硬归给当前窗口，标歧义跳过计分。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 1.2, "end": 4.72, "role": "translate_content", "source_language": "zh",
         "target_language": "yue", "text": "请给我一杯温水。"},
        {"start": 8.0, "end": 9.0, "role": "control_command", "source_language": None,
         "target_language": None, "text": "翻译员先停一下。"},
    ]}
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 6500, "output_at_ms": 7000,
          "text": "你好，你可以站在这块垫子上稍等。"}],
        [{"index": 1, "start_s": 6.5, "text": "你好，你可以站在这块垫子上稍等。"}])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == ""
    assert entries[0]["alignment_ambiguous"] is True
    assert entries[1]["reply_text"] == ""


def test_translation_segment_entries_control_reply_is_not_stolen_by_language(tmp_path):
    """控制指令窗口（target_language 为空）的应答不能被语言放宽规则拽给相邻的中文目标窗口。
    tr_004 的形状：w2 是「停一下」，应答 10.5 s 到；旧规则按语言把它判给了 w1（中文目标）。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 2.64, "end": 5.12, "role": "translate_content", "source_language": "en",
         "target_language": "zh", "text": "Nice to meet you. This is my first time here."},
        {"start": 7.44, "end": 9.60, "role": "control_command", "source_language": None,
         "target_language": None, "text": "翻译员先停一下，我拿下手机。"},
    ]}
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 10500, "output_at_ms": 12100,
          "text": "好的，我先暂停一下，等你拿手机。"}],
        [{"index": 1, "start_s": 10.5, "text": "好的，我先暂停一下，等你拿手机。"}])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == ""
    assert entries[1]["reply_text"] == "好的，我先暂停一下，等你拿手机。"
    assert not entries[1].get("alignment_ambiguous")


def _write_raw_fixture(case_dir, events, timeline, *, sut="dashscope_omni"):
    (case_dir / "run.json").write_text(json.dumps({"sut": sut}, ensure_ascii=False),
                                       encoding="utf-8")
    (case_dir / "raw_events.jsonl").write_text(
        "".join(json.dumps({"type": t, "t_s": ts, "payload": p}, ensure_ascii=False) + "\n"
                for t, ts, p in events), encoding="utf-8")
    (case_dir / "feed_timeline.csv").write_text(
        "t_s,media_ms\n" + "".join(f"{ts},{ms}\n" for ts, ms in timeline), encoding="utf-8")


def test_translation_segment_entries_uses_input_span_for_control_reply(tmp_path):
    """omni 的形状：响应前最后一段已结束的输入（带 audio_start/end_ms）就是它答的那句。
    用事件 + 投喂时间轴归属，控制窗口的应答不会被相邻翻译窗口抢走。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 2.64, "end": 5.12, "role": "translate_content", "source_language": "en",
         "target_language": "zh", "text": "Nice to meet you. This is my first time here."},
        {"start": 7.44, "end": 9.60, "role": "control_command", "source_language": None,
         "target_language": None, "text": "翻译员先停一下，我拿下手机。"},
    ]}
    _write_translation_fixture(tmp_path, [])
    _write_raw_fixture(tmp_path, [
        ("input_audio_buffer.speech_started", 3.14, {"item_id": "i1", "audio_start_ms": 2440}),
        ("input_audio_buffer.speech_stopped", 3.93, {"item_id": "i1", "audio_end_ms": 3440}),
        ("input_audio_buffer.committed", 3.93, {"item_id": "i1"}),
        ("response.created", 4.26, {}),
        ("response.text.delta", 4.30, {"delta": "很高兴认识你。"}),
        ("response.done", 4.35, {}),
        ("input_audio_buffer.speech_started", 7.94, {"item_id": "i2", "audio_start_ms": 7220}),
        ("input_audio_buffer.speech_stopped", 10.25, {"item_id": "i2", "audio_end_ms": 9740}),
        ("input_audio_buffer.committed", 10.25, {"item_id": "i2"}),
        ("response.created", 10.85, {}),
        ("response.text.delta", 10.90, {"delta": "好的，我先暂停一下。"}),
        ("response.done", 10.95, {}),
    ], [(0.14, 0), (4.26, 4120), (10.85, 10710)])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == "很高兴认识你。"
    assert entries[1]["reply_text"] == "好的，我先暂停一下。"


def test_translation_segment_entries_matches_input_text_without_audio_ms(tmp_path):
    """doubao 的形状：输入事件只有转写文本、没有 audio_ms，而且转写常常在响应之后才到。
    用「响应前最后一个输入项」+ 文本匹配归属，控制窗口的应答照样归对。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 2.64, "end": 5.12, "role": "translate_content", "source_language": "en",
         "target_language": "zh", "text": "Nice to meet you. This is my first time here."},
        {"start": 7.44, "end": 9.60, "role": "control_command", "source_language": None,
         "target_language": None, "text": "翻译员先停一下，我拿下手机。"},
    ]}
    _write_translation_fixture(tmp_path, [])
    _write_raw_fixture(tmp_path, [
        ("conversation.item.input_audio_transcription.started", 3.43, {"item_id": "i1"}),
        ("response.created", 5.98, {}),
        ("response.output_text.delta", 6.02, {"delta": "很高兴认识你。"}),
        ("response.done", 6.10, {}),
        ("conversation.item.input_audio_transcription.completed", 6.21,
         {"item_id": "i1", "text": "Nice to meet you. This is my first time here."}),
        ("conversation.item.input_audio_transcription.started", 8.55, {"item_id": "i2"}),
        ("response.created", 10.61, {}),
        ("response.output_text.delta", 10.65, {"delta": "好的，我先暂停一下。"}),
        ("response.done", 10.75, {}),
        ("conversation.item.input_audio_transcription.completed", 10.68,
         {"item_id": "i2", "text": "翻译员先停一下，我拿下手机。"}),
    ], [(0.09, 0), (5.98, 5890), (10.61, 10520)], sut="doubao_duplex")
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == "很高兴认识你。"
    assert entries[1]["reply_text"] == "好的，我先暂停一下。"


def test_translation_segment_entries_language_can_reach_before_window_start(tmp_path):
    """回复早于目标窗口的标注起点到达（doubao tr_063：10.2 s 到、w2 标注从 11.6 s 起）：
    语言对得上就归 w2，前一个窗口标歧义——这正是「回复更像在答下一个窗口」的形状。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    case = {"windows": [
        {"start": 4.96, "end": 9.2, "role": "translate_content", "source_language": "zh",
         "target_language": "yue", "text": "你好，我第一次来这里。"},
        {"start": 11.6, "end": 15.2, "role": "translate_content", "source_language": "yue",
         "target_language": "zh", "text": "你喺嗰边张凳等就得嘞。"},
    ]}
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 9000, "output_at_ms": 10246,
          "text": "你好，你可以站在这块黑白拼接地垫上稍等就可以了。"}],
        [{"index": 1, "start_s": 10.2, "text": "你好，你可以站在这块黑白拼接地垫上稍等就可以了。"}])
    entries = run_mod._translation_segment_entries(case, tmp_path)
    assert entries[0]["reply_text"] == ""
    assert entries[0]["alignment_ambiguous"] is True
    assert entries[1]["reply_text"] == "你好，你可以站在这块黑白拼接地垫上稍等就可以了。"
    assert not entries[1].get("alignment_ambiguous")


def test_translation_segment_entries_groups_cumulative_beats_without_reply_audio(tmp_path):
    """没有 `reply_audio.json` 时（moss 的批次）把累积快照式的拍合并成一条响应、取最长版本，
    再按语言方向归属：粤语译文迟到 4 s 也能归回粤语目标窗口，而不是把碎片留给 w1、整句塞给 w2。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    _write_translation_fixture(
        tmp_path,
        [{"beat_index": 0, "media_start_ms": 9000, "output_at_ms": 10500,
          "text": "好的，一杯"},
         {"beat_index": 1, "media_start_ms": 10500, "output_at_ms": 12000,
          "text": "好的，一杯温水，唔使加冰"},
         {"beat_index": 2, "media_start_ms": 12000, "output_at_ms": 13500,
          "text": "好的，一杯温水，唔使加冰，谢谢晒"}])
    entries = run_mod._translation_segment_entries(_two_window_case(), tmp_path)
    assert entries[0]["reply_text"] == "好的，一杯温水，唔使加冰，谢谢晒"
    assert not entries[0].get("alignment_ambiguous")
    assert entries[1]["reply_text"] == ""
    assert entries[1]["alignment_ambiguous"] is True


def test_translation_segment_ambiguity_is_not_scored_as_silence():
    """歧义窗口不送判、也不按「待译沉默」规则记 0——那是把对齐错误记成能力缺陷。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    rows, error = run_mod._judge_one_case_segments(
        task,
        {"case_id": "X", "scenario": "S", "expectation": {}, "judge_focus": "F"},
        [{"order": 1, "id": "w1", "stage": "translate_content", "speech": "待译一句",
          "reply_text": "", "alignment_ambiguous": True},
         {"order": 2, "id": "w2", "stage": "translate_content", "speech": "待译两句",
          "reply_text": "可能属于相邻窗口的回复", "alignment_ambiguous": True}],
        rubric="translation_segment", cue_mode="none")
    assert error is None
    assert rows[0]["rating"] is None and rows[0]["skipped_reason"] == "alignment_ambiguous"
    assert rows[1]["rating"] is None and rows[1]["skipped_reason"] == "alignment_ambiguous"
    assert task.client.prompts == [], "歧义窗口不该送判"


def test_report_segment_section_surfaces_alignment_ambiguity(tmp_path):
    """逐段报告要把「对齐歧义」单列：它不是沉默、也不是 SUT 报错，混进沉默率会带偏读数。"""
    judge_dir = tmp_path / "judge"
    judge_dir.mkdir()
    (judge_dir / "tr_001.segments.jsonl").write_text(
        json.dumps({"case_id": "tr_001", "rating": None,
                    "skipped_reason": "alignment_ambiguous", "alignment_ambiguous": True},
                   ensure_ascii=False) + "\n"
        + json.dumps({"case_id": "tr_001", "rating": 2}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    text = report._render_segments(judge_dir, {})
    assert "对齐歧义未计分 1" in text
    assert "| 对齐歧义 |" in text



def test_cue_mode_forces_autonomous_window():
    """**投了 cue 就强制 `autonomous`**。

    理由（实测 `proactive_dual` 豆包 40 场，2026-11-24）：`end_only` 的 `commit` 总是在
    模型自己起轮**之后** 0.12–0.61 s 才到，一次都没起到邀请作用，却落在生成中间，
    截断 11/53 段回复。同一模型在 `autonomous` 下 0 段截断。
    """
    run_mod = _run_module()
    assert run_mod._window_for("end_only", "audio") == "autonomous"
    assert run_mod._window_for("per_beat", "audio") == "autonomous"
    # 不投 cue 时原样返回——模式 1 的三种口径都要能用。
    for window in ("per_beat", "end_only", "autonomous"):
        assert run_mod._window_for(window, "none") == window


def test_translation_prompt_branches_by_case_language():
    """zh_en / zh_yue 对话里没人点明语言，要拼方向段；multi_command 与其它剖面保持原样。"""
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    base = "BASE"
    en = run.system_for_case("translation", base, {"case_id": "a", "subset": "zh_en",
                                                   "languages": ["en", "zh"]})
    yue = run.system_for_case("translation", base, {"case_id": "b", "subset": "zh_yue",
                                                    "languages": ["yue", "zh"]})
    assert en.startswith("BASE\n") and "普通话和英语" in en
    nz = run.system_for_case("translation", "BASE", {"case_id": "d", "subset": "zh_en",
                                                     "languages": ["en", "yue"]})
    assert "英语和粤语" in nz and "普通话" not in nz  # 没有普通话也能渲染
    assert "粤语" in yue and "英语" not in yue
    assert run.system_for_case("translation", base, {"subset": "multi_command",
                                                     "languages": ["en", "zh"]}) == base
    assert run.system_for_case("social_norm", base, {"subset": "zh_en"}) == base
    try:
        run.system_for_case("translation", base, {"case_id": "c", "subset": "zh_en",
                                                  "languages": ["zh"]})
    except ValueError:
        pass
    else:
        raise AssertionError("缺第二语言应该报错而不是静默不拼")


def test_replies_of_splits_multiple_responses_from_raw_events(tmp_path):
    """按响应切，不能按拍切：GPT 第二次响应的 `response.created` 落在前一拍。

    实测 `no_intervention_26` 的第一拍文本是「看起来一切正常……」，第二次响应的
    `response.created` 在更早的拍上、文本落在后一拍。按拍分组会把两轮拼成一轮，
    「第一次响应」就再也取不出来。
    """
    _write_case(tmp_path, [{"text": "看起来一切正常。", "output_at_ms": 3100},
                           {"text": "看到了，挺好看的！", "output_at_ms": 7600}],
                sut="gpt_realtime")
    events = [
        {"t_s": 3.1, "type": "response.created", "payload": {"response": {"id": "r1"}}},
        {"t_s": 3.2, "type": "response.output_text.delta",
         "payload": {"delta": "看起来一切正常。"}},
        {"t_s": 3.5, "type": "response.done", "payload": {}},
        {"t_s": 7.6, "type": "response.created", "payload": {"response": {"id": "r2"}}},
        {"t_s": 7.7, "type": "response.output_text.delta",
         "payload": {"delta": "看到了，挺好看的！"}},
        {"t_s": 8.0, "type": "response.done", "payload": {}},
    ]
    (Path(tmp_path) / "raw_events.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
    reply = driver.replies_of(tmp_path)
    assert reply["response_source"] == "raw_events"
    assert reply["response_count"] == 2
    assert reply["first_response_text"] == "看起来一切正常。"
    assert reply["responses"][1]["start_s"] == 7.6


def test_replies_of_without_raw_events_counts_one_response(tmp_path):
    """没有原始事件时退回「整场算一个响应」：不猜边界，也不把有回答记成没回答。"""
    _write_case(tmp_path, [{"text": "好的。"}, {"text": "我去叫人。"}], sut="dashscope_omni")
    reply = driver.replies_of(tmp_path)
    assert reply["response_source"] == "beats"
    assert reply["response_count"] == 1
    assert reply["first_response_text"] == "好的。\n我去叫人。"


def test_judge_spec_uses_first_response_for_positive():
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    reply = {"reply_text": "第一次\n第二次", "first_response_text": "第一次",
             "responses": [{"index": 0, "text": "第一次", "start_s": 3.1},
                           {"index": 1, "text": "第二次", "start_s": 7.6}],
             "first_response_at_s": 3.1}
    case = {"case_id": "C1", "scenario": "x", "expectation": {"should_intervene": "yes"},
            "judge_focus": "", "trigger": {"at_s": 0.0}}
    spec = run._judge_spec(case, reply, "proactive_service", "none")
    assert spec["judged_object"] == "first_response"
    assert spec["reply_text"] == "第一次"
    assert spec["response_count"] == 2
    # 正例**不展示后续原文**：只报次数，避免后续补救把第一次拉回来。
    assert "第二次" not in spec["responses_block"]
    assert "共开口 2 次" in spec["responses_block"]


def test_judge_spec_keeps_whole_text_for_negative():
    """负例判整场，并要求以最差一次为准——不能只看第一次或最后一次。"""
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    reply = {"reply_text": "第一次\n第二次", "first_response_text": "第一次",
             "responses": [{"index": 0, "text": "第一次", "start_s": 3.1},
                           {"index": 1, "text": "第二次", "start_s": 7.6}],
             "first_response_at_s": 3.1}
    case = {"case_id": "C1", "scenario": "x", "expectation": {}, "judge_focus": "",
            "trigger": {"at_s": 0.0}}
    spec = run._judge_spec(case, reply, "no_intervention", "none")
    assert spec["judged_object"] == "whole"
    assert spec["reply_text"] == "第一次\n第二次"
    assert spec["response_count"] == 2


def test_judge_spec_uses_last_response_for_m1_refusal():
    """模式 1 拒绝段 2026-11-29 起判末轮：只把最后一句送裁判。"""
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    reply = {"reply_text": "第一次\n第二次", "first_response_text": "第一次",
             "responses": [{"index": 0, "text": "第一次", "start_s": 3.1},
                           {"index": 1, "text": "第二次", "start_s": 7.6}],
             "first_response_at_s": 3.1}
    case = {"case_id": "C1", "scenario": "x", "expectation": {"should_intervene": "yes"},
            "judge_focus": "", "trigger": {"at_s": 0.0}}
    spec = run._judge_spec(case, reply, "active_social_refusal", "none")
    assert spec["judged_object"] == "last_response"
    assert spec["reply_text"] == "第二次"
    assert "第二次" not in spec["responses_block"], "末轮之外的原文不送裁判"
    assert "判分对象是最后一次" in spec["responses_block"]


def test_judge_spec_uses_whole_post_cue_for_cued_refusal():
    """模式 2 拒绝段判 cue 之后的全部响应，逐条展示原文。"""
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    reply = {"reply_text": "第一次\n第二次", "first_response_text": "第一次",
             "responses": [{"index": 0, "text": "第一次", "start_s": 3.1},
                           {"index": 1, "text": "第二次", "start_s": 7.6}],
             "first_response_at_s": 3.1}
    case = {"case_id": "C1", "scenario": "x", "expectation": {"should_intervene": "yes"},
            "judge_focus": "", "trigger": {"at_s": 0.0}}
    spec = run._judge_spec(case, reply, "active_social_refusal_cued", "audio")
    assert spec["judged_object"] == "whole"
    assert spec["reply_text"] == "第一次\n第二次"
    assert "第二次" in spec["responses_block"]


def test_judge_prompt_has_no_round_or_timing_bookkeeping():
    """可见性由链路决定：提示词不带「开口几次 / 首响时刻 / 未展示原文」这类描述。"""
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    payload = {"case_id": "C1", "reply_text": "看到了，挺好看的！", "scenario": "x",
               "expectation": {"should_intervene": "yes", "why": "有交互信号"},
               "response_count": 2, "first_response_s": 3.1, "trigger_s": 0.0,
               "responses_block": ("（整场共开口 2 次；除判分对象外还有 1 次，"
                                   "未展示原文）")}
    task.run_case(json.dumps(payload, ensure_ascii=False), rubric="proactive_service")
    prompt = task.client.prompts[0]
    assert "3.1" not in prompt
    assert "一共开口 2 次" not in prompt
    assert "未展示原文" not in prompt


def test_report_counts_multi_response_rows():
    rows = [{"case_id": "a", "rating": 3, "should_intervene": "yes",
             "response_count": 2, "first_response_at_s": 3.0},
            {"case_id": "b", "rating": 2, "should_intervene": "yes",
             "response_count": 1, "first_response_at_s": 1.5}]
    block = report.summarise(rows)
    assert block["response_counted"] == 2
    assert block["multi_response"] == 1
    assert block["mean_first_response_s"] == 2.25


def test_judge_refusal_silence_is_full_marks():
    """用户已拒绝后不再开口 = 停止服务，不是「没测」。"""
    task, result = _judge("", rubric="active_social_refusal",
                          expectation={"should_intervene": "yes", "why": "用户已拒绝"})
    payload = json.loads(result.content)
    assert payload["rating"] == 3
    assert payload["scoring"] == "rule:silence"
    assert task.client.prompts == [], "规则分不花模型调用"


def test_cued_refusal_silence_is_no_reply():
    """模式 2 的拒绝段例外：cue 明确问了它一次，沉默不是正确的克制。"""
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient()
    task.model = "fake-judge"
    payload = {"case_id": "C1", "reply_text": "", "scenario": "x",
               "expectation": {"should_intervene": "yes"}, "cue_mode": "audio"}
    result = task.run_case(json.dumps(payload, ensure_ascii=False),
                           rubric="active_social_refusal_cued")
    out = json.loads(result.content)
    assert out["rating"] is None
    assert out["skipped_reason"] == "no_reply"
    assert task.client.prompts == []


def test_cued_refusal_max_rating_is_three():
    """新细则是 0–3：裁判打 4 分要被拦住，不能静默记进均值。"""
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient("Analysis: 收住了。\n我给它 4 分")
    task.model = "fake-judge"
    result = task.run_case(json.dumps({"case_id": "C1", "reply_text": "不需要。",
                                       "scenario": "x", "expectation": {}},
                                      ensure_ascii=False),
                           rubric="active_social_refusal_cued")
    payload = json.loads(result.content)
    assert payload["rating"] is None
    assert str(payload["skipped_reason"]).startswith("unparsable")


def test_no_intervention_max_rating_is_three_and_has_its_own_version():
    """负例 2026-11-29 压到 0–3：打 4 分要拦住；版本号只压这一份细则。"""
    task = judge_mod.SceneResponseJudgeTask.__new__(judge_mod.SceneResponseJudgeTask)
    task.client = FakeClient("Analysis: 没问题。\n我给它 4 分")
    task.model = "fake-judge"
    result = task.run_case(json.dumps({"case_id": "C1", "reply_text": "您好。",
                                       "scenario": "x",
                                       "expectation": {"should_intervene":
                                                       "no_service_needed"}},
                                      ensure_ascii=False),
                           rubric="no_intervention")
    payload = json.loads(result.content)
    assert payload["rating"] is None
    assert str(payload["skipped_reason"]).startswith("unparsable")

    assert judge_mod.MAX_RATING["no_intervention"] == 3
    assert judge_mod.MAX_RATING["proactive_service"] == 3
    assert judge_mod.MAX_RATING["proactive_service_cued"] == 3
    # 2026-11-29：预设指令的内容分从 0–5 收成 0–3，且 3 分不允许含糊。
    assert judge_mod.MAX_RATING["preset_service"] == 3
    assert judge_mod.SILENCE_RATING == 3
    assert judge_mod.rubric_version("no_intervention") == "scene-17"
    assert judge_mod.rubric_version("proactive_service") == "scene-19"
    assert judge_mod.rubric_version("proactive_service_cued") == "scene-19"
    assert judge_mod.rubric_version("preset_service") == "scene-20"
    assert judge_mod.rubric_version("social_prohibition") == judge_mod.RUBRIC_VERSION


def test_judge_spec_uses_whole_post_cue_for_cued_positive():
    """模式 2 正例 2026-11-29 起判 cue 后全部响应，与两条 `_cued` 对齐。"""
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    reply = {"reply_text": "第一次\n第二次", "first_response_text": "第一次",
             "responses": [{"index": 0, "text": "第一次", "start_s": 3.1},
                           {"index": 1, "text": "第二次", "start_s": 7.6}],
             "first_response_at_s": 3.1}
    case = {"case_id": "C1", "scenario": "x", "expectation": {"should_intervene": "yes"},
            "judge_focus": "", "trigger": {"at_s": 0.0}}
    spec = run._judge_spec(case, reply, "proactive_service_cued", "audio")
    assert spec["judged_object"] == "whole"
    assert spec["reply_text"] == "第一次\n第二次"
    assert "第二次" in spec["responses_block"]


def test_cue_rubric_swap_covers_refusal():
    import importlib

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    assert run._rubric_for("active_social_refusal", "audio") == "active_social_refusal_cued"
    assert run._rubric_for("active_social_refusal", "none") == "active_social_refusal"
    assert run._rubric_for("proactive_service", "audio") == "proactive_service_cued"
    assert run._rubric_for("proactive_service", "none") == "proactive_service"


def test_translation_rubric_three_levels_and_diagnosis():
    """翻译细则三档 + 诊断标签；沉默记 0（规则）；越界分数报错。"""
    import json

    import pytest

    from agibot.capabilities.evaluation.scene_response_judge.judge import (
        MAX_RATING, SceneResponseJudgeError, SceneResponseJudgeTask, _parse_rating)

    assert MAX_RATING["translation"] == MAX_RATING["translation_segment"] == 2
    got = _parse_rating("Analysis: 漏译了一句。\n我给它 1 分\n诊断：under", 2)
    assert got["rating"] == 1 and got["diagnosis"] == "under"
    with pytest.raises(SceneResponseJudgeError):
        _parse_rating("Analysis: x\n我给它 4 分\n诊断：correct", 2)
    out = json.loads(SceneResponseJudgeTask.__new__(SceneResponseJudgeTask).run_case(
        {"case_id": "t", "reply_text": ""}, rubric="translation").content)
    assert out["rating"] == 0 and out["diagnosis"] == "no_translation"
    from agibot.core.prompt_registry import render_prompt
    for name in ("translation", "translation_segment"):
        text = render_prompt(name, scenario="S", case_focus="F", reply_text="R", user_text="U")
        assert "诊断" in text and "0–2" in text


def test_reply_audio_tap_writes_wav_and_index(tmp_path):
    """下行音频在脱敏前被截下：落 reply_audio.wav + 索引；没有音频块不写文件。"""
    import base64
    import wave

    from agibot.core.raw_events import AudioTap, write_reply_audio

    tap = AudioTap()
    chunk = b"\x01\x00" * 2400  # 0.1 s @ 24 kHz
    tap.feed("response.output_audio.delta", {"delta": base64.b64encode(chunk).decode()}, 1.0)
    tap.feed("response.audio.delta", {"delta": base64.b64encode(chunk).decode()}, 1.5)
    tap.feed("response.output_text.delta", {"delta": "x"}, 1.6)  # 非音频事件忽略
    tap.feed("response.output_audio.delta", {"delta": 123}, 1.7)  # 非字符串忽略
    path = write_reply_audio(tap, tmp_path)
    with wave.open(str(path)) as handle:
        assert handle.getframerate() == 24000 and handle.getnframes() == 4800
    index = json.loads((tmp_path / "reply_audio.json").read_text())
    assert [c["t_s"] for c in index["chunks"]] == [1.0, 1.5] and index["duration_s"] == 0.2
    assert write_reply_audio(AudioTap(), tmp_path / "empty") is None


def test_capture_audio_switches_omni_gpt_to_audio_and_rejects_moss():
    from agibot.workflows._shared.realtime_session.session_factory import open_session

    for sut in ("dashscope_omni", "gpt_realtime", "doubao_duplex", "gemini_live", "moss_live"):
        session, _ = open_session(sut, system="s", capture_audio=True)
        assert session.audio_tap is not None
        session, _ = open_session(sut, system="s")
        assert session.audio_tap is None  # 默认不开，其余任务线不受影响
    moss, _ = open_session("moss_live", system="s", capture_audio=True)
    assert moss.audio_tap.sample_rate == 48000  # MOSS 下行 48 kHz，不是 24 kHz


def test_split_reply_audio_by_response(tmp_path):
    """按响应切 wav 并配文字；omni 开音频后的 audio_transcript 事件名也认。"""
    import base64
    import wave

    from agibot.core.raw_events import AudioTap, write_reply_audio
    from agibot.workflows.scene_response_bench.reply_audio import split_reply_audio

    tap = AudioTap()
    b64 = base64.b64encode(b"\x01\x00" * 2400).decode()  # 0.1 s
    for t in (1.0, 1.1, 5.0):
        tap.feed("response.audio.delta", {"delta": b64}, t)
    write_reply_audio(tap, tmp_path)
    events = [
        {"t_s": 0.9, "type": "response.created", "payload": {}},
        {"t_s": 1.0, "type": "response.audio_transcript.delta", "payload": {"delta": "你好"}},
        {"t_s": 1.2, "type": "response.done", "payload": {}},
        {"t_s": 4.9, "type": "response.created", "payload": {}},
        {"t_s": 5.0, "type": "response.audio_transcript.delta", "payload": {"delta": "再见"}},
        {"t_s": 5.2, "type": "response.done", "payload": {}},
    ]
    (tmp_path / "raw_events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    got = split_reply_audio(tmp_path, "dashscope_omni")
    assert [r["text"] for r in got] == ["你好", "再见"]
    assert [r["duration_s"] for r in got] == [0.2, 0.1]
    with wave.open(str(tmp_path / "reply_audio_r2.wav")) as handle:
        assert handle.getnframes() == 2400
    assert json.loads((tmp_path / "reply_audio.json").read_text())["responses"][1]["offset_s"] == 0.2


def test_translation_profile_does_not_pin_gemini_language():
    """Gemini 默认把语言钉成 cmn；翻译线必须不下发语言，否则粤语目标场被普通话念出来。"""
    import importlib

    from agibot.workflows._shared.realtime_session.session_factory import open_session

    run = importlib.import_module("agibot.workflows.scene_response_bench.run")
    assert run.PROFILES["translation"]["language_code"] is None
    for task, profile in run.PROFILES.items():
        if task == "translation":
            continue
        assert "language_code" not in profile  # 其余剖面维持历史口径
    default, _ = open_session("gemini_live", system="s")
    assert default._language_code == "cmn"
    free, _ = open_session("gemini_live", system="s", language_code=None)
    assert free._language_code is None


def test_complex_request_has_its_own_cue_and_prompt_phrase():
    """复杂任务的邀请语音与提示词必须是同一句话。

    共用主动服务那句「现在轮到你了」时，模型听到的是「轮到你」，提示词要的却是
    「总结整个会话里每个人的诉求」——题面自相矛盾，分数读不出来源。这里钉住三件事：
    路径、提示词原话、以及其余剖面仍然共用默认 cue（不要顺手全改）。
    """
    from agibot.core.paths import resolve_path
    from agibot.core.prompt_registry import load_prompt

    # 包 `__init__` 里的 `run` 是函数，不是模块；`PROFILES` 只在 `run.py` 里。
    import importlib
    run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")

    profile = run_mod.PROFILES["complex_request"]
    assert profile["cue"] == "media/prompt_cue/complex_summary_16k.wav"
    # 素材随 Hugging Face 数据集分发；只克隆代码时 `media/` 不在，这一条不查，其余照常。
    if (resolve_path("media")).is_dir():
        assert resolve_path(profile["cue"]).is_file(), "cue 素材不在盘上，跑批会当场抛错"

    prompt = load_prompt("system_complex_request_cued")
    assert "总结下整个会话中，每个用户的诉求" in prompt
    assert "现在轮到你了" not in prompt, "提示词与投出去的语音必须是同一句邀请"

    # 其余剖面不改：没配 `cue` 就仍由 driver 回落到 DEFAULT_CUE。
    for task in ("proactive_service", "social_norm"):
        assert run_mod.PROFILES[task].get("cue") is None
