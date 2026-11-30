"""`GeminiStreamSession` 的驱动语义：没有 commit、靠 `clientContent` 邀请、文本只能从转写来。

**零网络**：假会话按脚本顺序 yield 合成事件。测的是「驱动口径」，不是协议本身——
协议形状由 `test_gemini_live.py` 覆盖。

三条实测事实决定了这份用例（`docs/principles/PROTOCOL_FACTS.md` F37–F39）：

1. 本家**只出音频**（`["AUDIO","TEXT"]` 被服务端拒绝），文本全靠 `outputTranscription`；
2. `outputTranscription` 是**增量**且比 `turnComplete` **晚 0.5–1.5 s**；
3. `clientContent(turnComplete=true)` 是唯一的邀请，且**会打断生成、进对话历史**。
"""

import asyncio

import agibot.workflows._shared.realtime_session.gemini_stream as module
from agibot.providers.gemini.credentials import GeminiCredentials

CREDENTIALS = GeminiCredentials(api_key="sentinel", api_host="generativelanguage.googleapis.com")


class _ScriptedSession:
    """按顺序吐预置事件；`sent` 记下所有上行调用。"""

    script = []

    def __init__(self, *args, **opts):
        type(self).sent = []
        type(self).options = opts

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        type(self).sent.append(("audio", len(pcm)))

    async def activity_start(self):
        type(self).sent.append(("activity_start", None))

    async def activity_end(self):
        type(self).sent.append(("activity_end", None))

    async def push_frame(self, image):
        type(self).sent.append(("frame", image))

    async def send_client_turn(self, text, turn_complete=True):
        type(self).sent.append(("invite", text))

    async def push_tool_result(self, call_id, output, *, name=None):
        type(self).sent.append(("tool_result", call_id))

    async def events(self):
        for kind, data in type(self).script:
            yield kind, data


def _session(monkeypatch, script, **kwargs):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GeminiLiveSession", _ScriptedSession)
    monkeypatch.setattr(module, "as_credentials", lambda _config: CREDENTIALS)
    return module.GeminiStreamSession(**kwargs)


def _drive(monkeypatch, script, *, body, **kwargs):
    """建会话 → 进上下文 → 跑 `body(session)` → 退出。返回 `body` 的返回值。"""
    session = _session(monkeypatch, script, **kwargs)
    return asyncio.run(_run(session, body))


async def _run(session, body):
    async with session:
        return await body(session)


# --- 口径 -------------------------------------------------------------------

def test_autonomous_never_invites(monkeypatch):
    """自主口径下 `create_response` 必须什么都不发——不催，模型自己决定开不开口。"""
    async def body(session):
        await session.create_response()
        await session.commit()
        return list(_ScriptedSession.sent)

    assert _drive(monkeypatch, [], body=body, autonomous=True) == []


def test_forced_mode_sends_exactly_one_invite(monkeypatch):
    """强制口径：`commit` 是空操作，真正发出去的是 `clientContent`（一句「继续」）。"""
    async def body(session):
        await session.commit()
        await session.create_response()
        return list(_ScriptedSession.sent)

    sent = _drive(monkeypatch, [], body=body)
    assert sent == [("invite", module.INVITE_TEXT)]


def test_the_invite_text_can_be_overridden_but_defaults_to_a_neutral_token(monkeypatch):
    """默认那句刻意不是问句：任务指令在 `setup` 里已经给过，这里只是一次「轮到你了」。"""
    async def body(session):
        await session.create_response("现在请回应")
        return list(_ScriptedSession.sent)

    assert _drive(monkeypatch, [], body=body) == [("invite", "现在请回应")]


def test_turn_detection_switches_with_the_window(monkeypatch):
    """强制口径要关自动 VAD（否则服务端自己起轮次，我方邀请就成了第二次）；自主口径反之。

    断言的是**provider 真的收到了哪个 turn_detection**，不是「两个对象不相等」——
    后者在任何情况下都成立，测不到东西。
    """
    async def body(session):
        return None

    _drive(monkeypatch, [], body=body)
    assert _ScriptedSession.options["turn_detection"] == "manual"

    _drive(monkeypatch, [], body=body, autonomous=True)
    assert _ScriptedSession.options["turn_detection"] == "server_vad"


# --- 读回复 ----------------------------------------------------------------

def test_read_response_waits_for_the_transcript_tail(monkeypatch):
    """**这是本家最关键的一条**：文本全在 `outputTranscription` 里，而它比 `turnComplete`
    晚到。`read_response` 一见到 done 就返回的话，整段回复会变成空字符串。"""
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.audio.delta", {"delta": "", "response_id": "g1"}),
        ("response.done", {"response_id": "g1", "response": {"id": "g1",
                                                             "status": "completed"}}),
        ("response.text.delta", {"delta": "迟到", "response_id": "g1"}),
        ("response.text.delta", {"delta": "的半句", "response_id": "g1"}),
    ]

    async def body(session):
        return await session.read_response()

    text, _ = _drive(monkeypatch, script, body=body)
    assert text == "迟到的半句"


def test_transcript_tail_stops_at_the_first_non_text_event(monkeypatch):
    """尾巴里遇到工具调用就停手，并**把它放回队首**——不放回去，那条调用就永远读不到了
    （它的 `call_id` 只出现一次，丢了这一拍的工具结果整个缺失）。"""
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.text.delta", {"delta": "第一句", "response_id": "g1"}),
        ("response.done", {"response_id": "g1", "response": {"id": "g1",
                                                             "status": "completed"}}),
        ("response.function_call_arguments.done", {"items": [{"name": "report_current_speaker", "call_id": "c1",
                                  "arguments": "{}", "response_id": "g1"}]}),
    ]

    async def body(session):
        text, _ = await session.read_response()
        # 尾巴停在工具调用上；下一条 `_next` 必须**立刻**拿到它（不还在后台泵里等）
        kind, data = await session._next(1.0)
        return text, kind, data

    text, kind, data = _drive(monkeypatch, script, body=body)
    assert text == "第一句"
    assert kind == "response.function_call_arguments.done"
    assert data["items"][0]["call_id"] == "c1"


def test_autonomous_collect_waits_a_beat_after_done(monkeypatch):
    """自主口径的 `read_response` 只给 0.1 s 宽限；`_collect` 的收尾仍要等转写静默，
    否则跨拍的回复会被截成前半句。"""
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.text.delta", {"delta": "前半", "response_id": "g1"}),
    ]

    async def body(session):
        return await session.read_response()

    text, _ = _drive(monkeypatch, script, body=body, autonomous=True)
    assert text == "前半"


def test_diagnostics_treat_speech_stop_as_the_turn_signal(monkeypatch):
    """`turn_created` 与另四家同一个近似：服务端判到「用户说完了」是起轮的条件之一。"""
    script = [
        ("input.speech.stopped", {"state": "ACTIVITY_END", "media_s": 3.32}),
        ("response.created", {"response_id": "g1"}),
        ("response.text.delta", {"delta": "在", "response_id": "g1"}),
    ]

    async def body(session):
        await session.read_response()
        return dict(session.last_diagnostics)

    diagnostics = _drive(monkeypatch, script, body=body, autonomous=True)
    assert diagnostics["turn_created"] is True
    assert diagnostics["speech_started"] is False
    assert diagnostics["spoke"] is True


# --- 工具回填 ---------------------------------------------------------------

def test_tool_results_are_acked_only_after_a_completed_turn(monkeypatch):
    """被打断的那一轮服务端已经把调用作废，回填会拿到 `INVALID_ARGUMENT`（与 omni/GPT 同坑）。"""
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.function_call_arguments.done", {"items": [{"name": "report_current_speaker", "call_id": "c1",
                                  "arguments": "{}", "response_id": "g1"}]}),
        ("response.done", {"response_id": "g1", "response": {"id": "g1",
                                                             "status": "completed"}}),
        ("response.created", {"response_id": "g2"}),
        ("response.function_call_arguments.done", {"items": [{"name": "report_current_speaker", "call_id": "c2",
                                  "arguments": "{}", "response_id": "g2"}]}),
        ("response.interrupted", {"response_id": "g2",
                                  "response": {"id": "g2", "status": "cancelled"}}),
        ("response.done", {"response_id": "g2",
                           "response": {"id": "g2", "status": "cancelled"}}),
    ]

    async def body(session):
        await session.read_response()
        await session.read_response()
        return list(_ScriptedSession.sent), session.dropped_acks

    sent, dropped = _drive(monkeypatch, script, body=body)
    acked = [item[1] for item in sent if item[0] == "tool_result"]
    assert acked == ["c1"], "只有正常结束那一轮能回填"
    assert dropped == 1


# --- 收尾 -------------------------------------------------------------------

def test_settle_is_a_noop_in_forced_mode(monkeypatch):
    """强制口径已经读到「这一轮结束了」，没有收尾可做——不能改变它的任何行为。"""
    async def body(session):
        return await session.settle()

    assert _drive(monkeypatch, [], body=body) == ("", False)


def test_settle_drains_the_transcript_tail_in_autonomous_mode(monkeypatch):
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.text.delta", {"delta": "整句", "response_id": "g1"}),
        ("response.done", {"response_id": "g1", "response": {"id": "g1",
                                                             "status": "completed"}}),
        ("response.text.delta", {"delta": "的后半", "response_id": "g1"}),
    ]

    async def body(session):
        text, continuation = await session.settle(wait_s=3.0, quiet_ms=300)
        return text, continuation

    text, _ = _drive(monkeypatch, script, body=body, autonomous=True)
    assert text == "整句的后半"


def test_manual_vad_wraps_speech_in_paired_activity_events(monkeypatch):
    """实测只发 `activityEnd` 会回 `1007 Unpaired realtime_input.activity_end`（F37）。
    成对关系由驱动层维护：调用方只知道「推一块音频」，不该知道这一家的边界语义。"""
    async def body(session):
        await session.push_audio(b"\x01\x00" * 160)
        await session.push_audio(b"\x00" * 320)      # 静音：关掉这一对
        await session.push_audio(b"\x01\x00" * 160)
        return [item[0] for item in _ScriptedSession.sent]

    assert _drive(monkeypatch, [], body=body) == [
        "activity_start", "audio", "activity_end", "audio", "activity_start", "audio"]


def test_autonomous_mode_never_opens_an_activity_boundary(monkeypatch):
    """自主口径交给服务端 VAD：我方不能自己标语音边界，否则那是**在邀请**。"""
    async def body(session):
        await session.push_audio(b"\x01\x00" * 160)
        return [item[0] for item in _ScriptedSession.sent]

    assert _drive(monkeypatch, [], body=body, autonomous=True) == ["audio"]


def test_generation_complete_also_closes_a_forced_turn(monkeypatch):
    """`end_only` 下服务端可能**只发 `generationComplete`、不发 `turnComplete`**
    （我方邀请后仍在推真实音频，VAD 认为用户还在说）。

    只认 `turnComplete` 会让这一拍卡满会话超时、整场记成 `no_reply`
    （2026-11-25 实测 `complex_conversation_01`）。
    """
    script = [
        ("response.created", {"response_id": "g1"}),
        ("response.text.delta", {"delta": "大家准备好了吗？", "response_id": "g1"}),
        ("response.generation_complete", {"response_id": "g1"}),
    ]

    async def body(session):
        return await session.read_response()

    text, _ = _drive(monkeypatch, script, body=body)
    assert text == "大家准备好了吗？"
