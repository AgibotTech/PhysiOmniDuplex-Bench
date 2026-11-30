"""`OmniStreamSession`（`stream.py` 驱动用的 omni 适配）的两种口径（零网络：换掉
`OmniLiveSession` 用的 `connect`，用假 websocket 走真实的握手，不手搓会话）。

**自主口径**（`autonomous=True`）要验的：

1. `session.update` 发的是 `server_vad`，不是强制口径的 `None`——这是自主口径存在的理由；
2. `commit()` / `create_response()` 不发任何消息——轮次完全交给服务端判定；
3. 生成窗口内推的帧会被压住，`response.done` 后才补发（F9）；
4. `read_response` 拼接增量文本，`settle()` 的 `continuation` 判定正确，等得到迟起的一轮；
5. `raw_events` 在事件到达时就打点，不依赖 `read_response` 被调用过。

**强制口径**（默认）要验的：每拍的 `commit` / `response.create` 是真实协议调用，`read_response`
读到 `response.done` 才返回，`settle()` 是空操作且不留 `last_settle`（驱动方靠它判断没有尾巴）。
"""

import asyncio
import base64
import json

import pytest

from agibot.providers.omni import OmniCredentials, OmniLiveError
from agibot.providers.omni import live_session as live_module
from agibot.workflows._shared.realtime_session.omni_stream import OmniStreamSession

CREDENTIALS = OmniCredentials(api_key="k", api_host="example.invalid")


class _FakeWS:
    """假 websocket：`send` 记账，`recv` 从一个队列里取；`push` 由测试注入服务端事件。"""

    def __init__(self):
        self.sent = []
        self._inbox = asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def push(self, event):
        self._inbox.put_nowait(json.dumps(event))

    async def recv(self):
        return await self._inbox.get()

    async def close(self):
        return None


class _FakeConnect:
    def __init__(self, ws):
        self._ws = ws

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _opened(ws, monkeypatch, autonomous=True, **kwargs):
    """patch 掉 `connect`、灌好握手事件，返回还没进入的会话。"""
    monkeypatch.setattr(live_module, "connect", lambda *a, **k: _FakeConnect(ws))
    ws.push({"type": "session.created"})
    ws.push({"type": "session.updated"})
    return OmniStreamSession(model="m", instructions="i", autonomous=autonomous,
                             config=CREDENTIALS, **kwargs)


async def _close(session):
    await session.__aexit__(None, None, None)


def _of(sent, kind):
    return [item for item in sent if item.get("type") == kind]


# ---------------------------------------------------------------- 构造与握手

def test_a_missing_model_falls_back_to_the_default_instead_of_dialing_model_none():
    """`model=None` 会拼出 `?model=None`，握手后立刻断链（看起来像网络问题）。"""
    from agibot.providers.omni import DEFAULT_MODEL

    assert OmniStreamSession(model=None, instructions="i").model == DEFAULT_MODEL


def test_the_session_exposes_model_instructions_and_the_mode():
    session = OmniStreamSession(model="m", instructions="i", autonomous=True)
    assert (session.model, session.instructions, session.autonomous) == ("m", "i", True)
    assert OmniStreamSession(model="m", instructions="i").autonomous is False


def test_autonomous_handshake_requests_server_vad_text_only(monkeypatch):
    """握手必须发 `turn_detection: server_vad`，不是强制口径的 `None`。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        await _close(session)
        return ws.sent

    session = _of(asyncio.run(go()), "session.update")[0]["session"]
    assert session["turn_detection"]["type"] == "server_vad"
    assert session["turn_detection"]["interrupt_response"] is False
    assert session["modalities"] == ["text"]


def test_forced_handshake_has_no_turn_detection(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        await _close(session)
        return ws.sent

    session = _of(asyncio.run(go()), "session.update")[0]["session"]
    assert session["turn_detection"] is None
    assert session["modalities"] == ["text"]
    assert session["instructions"] == "i"


# ---------------------------------------------------------------- 自主口径

def test_autonomous_commit_and_create_response_send_nothing(monkeypatch):
    """轮次全由服务端判定：这两个方法必须是空操作，不发任何协议消息。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        before = len(ws.sent)
        await session.commit()
        await session.create_response()
        after = len(ws.sent)
        await _close(session)
        return before, after

    before, after = asyncio.run(go())
    assert before == after, "commit()/create_response() 不应该发任何消息"


def test_frames_during_generation_window_are_sent_immediately(monkeypatch):
    """帧按名义素材时刻正常推：生成窗口内也立即发送，不排队、不重复。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)  # F2：图之前要有音

        ws.push({"type": "response.created", "response": {"id": "r1"}})
        await asyncio.sleep(0.05)  # 让后台泵先消费 response.created

        await session.push_frame(b"frame-during-window")
        await asyncio.sleep(0.02)
        mid = _of(ws.sent, "input_image_buffer.append")

        ws.push({"type": "response.done"})
        await asyncio.sleep(0.05)
        after = _of(ws.sent, "input_image_buffer.append")

        await _close(session)
        return mid, after

    mid, after = asyncio.run(go())
    assert len(mid) == 1, "生成窗口内也要立即发"
    assert len(after) == 1, "窗口关闭后不该重复补发"
    assert base64.b64decode(after[0]["image"]) == b"frame-during-window"


def test_frame_sent_immediately_outside_generation_window(monkeypatch):
    """窗口外同样是立即发送。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)
        await session.push_frame(b"frame-idle")
        await _close(session)
        return ws.sent

    images = _of(asyncio.run(go()), "input_image_buffer.append")
    assert len(images) == 1
    assert base64.b64decode(images[0]["image"]) == b"frame-idle"


def test_read_response_concatenates_text_deltas(monkeypatch):
    """增量文本直接拼接，不需要 MOSS 那套按 run_id 去重。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "response.text.delta", "delta": "你好，"})
        ws.push({"type": "response.text.delta", "delta": "需要帮忙吗？"})
        out = await session.read_response(timeout=0.3)
        await _close(session)
        return out

    assert asyncio.run(go()) == ("你好，需要帮忙吗？", None)


def test_settle_marks_continuation_when_still_generating(monkeypatch):
    """收口开始时若仍在生成（`_generating=True`），说明是在继续同一句话。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "response.created", "response": {"id": "r1"}})
        await asyncio.sleep(0.05)
        ws.push({"type": "response.text.delta", "delta": "这边着火了"})
        out = await session.settle(wait_s=0.2, quiet_ms=50)
        await _close(session)
        return out

    text, continuation = asyncio.run(go())
    assert "这边着火了" in text
    assert continuation is True


def test_settle_marks_fresh_when_idle_before_settle(monkeypatch):
    """收口开始时不在生成中，之后的任何新文本都是全新发言。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        out = await session.settle(wait_s=0.1, quiet_ms=50)
        await _close(session)
        return out

    assert asyncio.run(go()) == ("", False)


def test_last_diagnostics_reports_speech_and_turn_signals(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "input_audio_buffer.speech_started"})
        ws.push({"type": "input_audio_buffer.speech_stopped"})
        ws.push({"type": "response.created", "response": {"id": "r1"}})
        await session.read_response(timeout=0.3)
        diagnostics = session.last_diagnostics
        await _close(session)
        return diagnostics

    diagnostics = asyncio.run(go())
    assert diagnostics["speech_started"] is True
    assert diagnostics["turn_created"] is True
    assert diagnostics["spoke"] is True


def test_settle_waits_through_quiet_gap_until_response_done(monkeypatch):
    """用户刚说完、服务端 0.3 s 后才起轮：静默 50 ms 不能收尾，要等到这一轮 `response.done`。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "input_audio_buffer.speech_stopped"})
        await asyncio.sleep(0.05)

        async def server():
            await asyncio.sleep(0.3)
            ws.push({"type": "response.created", "response": {"id": "r1"}})
            ws.push({"type": "response.text.delta", "delta": "好，我在后场等。"})
            await asyncio.sleep(0.3)
            ws.push({"type": "response.done", "response": {"id": "r1", "status": "completed"}})

        task = asyncio.ensure_future(server())
        text, _ = await session.settle(wait_s=5.0, quiet_ms=50, pending_s=1.0)
        await task
        info = session.last_settle
        await _close(session)
        return text, info

    text, info = asyncio.run(go())
    assert text == "好，我在后场等。"
    assert info["ended_by"] == "turn_end"
    assert info["waited_s"] < 2.0


def test_autonomous_read_response_raises_when_the_connection_dies(monkeypatch):
    """断线不能被吞成"服务端没说话"：那会把故障写进评测数据。"""
    import websockets

    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "error", "error": {"type": "boom", "message": "bad"}})
        try:
            await session.read_response(timeout=0.3)
        finally:
            await _close(session)

    with pytest.raises(OmniLiveError):
        asyncio.run(go())


# ---------------------------------------------------------------- 强制口径

def test_forced_commit_and_create_response_are_real_protocol_calls(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)
        await session.commit()
        await session.create_response(instructions="只回 JSON")
        await _close(session)
        return ws.sent

    sent = asyncio.run(go())
    assert len(_of(sent, "input_audio_buffer.commit")) == 1
    created = _of(sent, "response.create")
    assert created[0]["response"] == {"modalities": ["text"], "instructions": "只回 JSON"}


def test_forced_frames_are_sent_straight_away_even_inside_a_response(monkeypatch):
    """会话层不压帧；共享驱动的帧也按名义素材时刻正常推（2026-11-27 起统一）。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)
        ws.push({"type": "response.created", "response": {"id": "r1"}})
        await asyncio.sleep(0.05)
        await session.push_frame(b"f")
        await _close(session)
        return ws.sent

    assert len(_of(asyncio.run(go()), "input_image_buffer.append")) == 1


def test_forced_read_response_returns_at_response_done_with_the_asr_transcript(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        ws.push({"type": "conversation.item.input_audio_transcription.completed",
                 "transcript": "点一杯咖啡"})
        ws.push({"type": "response.text.delta", "delta": "好的，"})
        ws.push({"type": "response.text.delta", "delta": "马上。"})
        ws.push({"type": "response.done"})
        ws.push({"type": "response.text.delta", "delta": "下一拍的内容"})
        out = await session.read_response()
        await _close(session)
        return out

    assert asyncio.run(go()) == ("好的，马上。", "点一杯咖啡")


def test_forced_read_response_falls_back_to_text_done_when_there_were_no_deltas(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        ws.push({"type": "response.text.done", "text": "整段文本"})
        ws.push({"type": "response.done"})
        out = await session.read_response()
        await _close(session)
        return out

    assert asyncio.run(go()) == ("整段文本", None)


def test_forced_read_response_raises_on_a_server_error(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        ws.push({"type": "error", "error": {"type": "quota", "message": "no quota"}})
        try:
            await session.read_response()
        finally:
            await _close(session)

    with pytest.raises(OmniLiveError) as caught:
        asyncio.run(go())
    assert caught.value.code == "quota"


def test_forced_settle_is_a_no_op_and_leaves_no_settle_record(monkeypatch):
    """强制口径 `read_response` 已读到结论，没有尾巴可收；驱动方靠 `last_settle is None`
    判断不写 `settle.json`，所以这里不能给它赋值。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        out = await session.settle()
        await _close(session)
        return out, session.last_settle, session.last_diagnostics

    out, last_settle, diagnostics = asyncio.run(go())
    assert out == ("", False)
    assert last_settle is None
    assert diagnostics == {}, "强制口径每拍必答，没有「起没起轮次」的诊断"


# ---------------------------------------------------------------- raw_events

def test_raw_events_are_stamped_on_arrival_not_when_read_response_is_called(monkeypatch):
    """`raw_events` 必须在底层读循环里打点，不依赖 `read_response` 被调用过——这正是它与
    `beats.jsonl` 的区别：后者要等拍边界，前者在事件到达的那一刻就已经记下了。
    """
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "response.created", "response": {"id": "r1"}})
        ws.push({"type": "response.text.delta", "delta": "你好"})
        await asyncio.sleep(0.05)  # 让读循环消费完，不调用 read_response/settle
        events = session.raw_events
        await _close(session)
        return events

    events = asyncio.run(go())
    kinds = [event["type"] for event in events]
    assert kinds[-2:] == ["response.created", "response.text.delta"]
    assert kinds[:2] == ["session.created", "session.updated"], "握手事件也是证据"
    assert all(isinstance(event["t_s"], float) and event["t_s"] >= 0 for event in events)
    stamps = [event["t_s"] for event in events]
    assert stamps == sorted(stamps), "时间戳必须按到达顺序单调不减"
    assert events[-1]["payload"]["delta"] == "你好"


def test_forced_mode_records_raw_events_too(monkeypatch):
    """四家会话的产物格式对称（`docs/shared/raw_events.md`）：强制口径也要有 `raw_events`。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, autonomous=False)
        await session.__aenter__()
        ws.push({"type": "response.text.delta", "delta": "你好"})
        ws.push({"type": "response.done"})
        await session.read_response()
        events = session.raw_events
        await _close(session)
        return events

    kinds = [event["type"] for event in asyncio.run(go())]
    assert kinds[-2:] == ["response.text.delta", "response.done"]


def test_raw_events_redact_audio_bytes(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "response.audio.delta",
                 "delta": base64.b64encode(b"\x00" * 64).decode()})
        await asyncio.sleep(0.05)
        events = session.raw_events
        await _close(session)
        return events

    assert asyncio.run(go())[-1]["payload"]["delta"] == {"bytes": 64}
