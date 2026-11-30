"""`OmniLiveSession` 的协议行为（零网络：换掉 `connect`，用假 websocket 走真实的
`__aenter__`/`__aexit__`，不手搓握手逻辑）。

要验的几条，都是协议事实或评测口径决定的：

1. **`session.update` 的载荷按口径变**：全双工是 `server_vad` + 音频输出（带 `voice`），
   强制口径是 `turn_detection: None`，纯文本输出不发 `voice`；
2. **服务端 `error` 事件在握手阶段抛 `OmniLiveError`**，带上 `error.type`；
3. **音必须先于图**（F2）：没推过音频就推帧，本地直接拒绝，不让上游去拒；
4. **`on_event` 在送进队列之前触发**（`docs/shared/raw_events.md`：时间戳要打在最贴近真实到达的点）；
5. 连接关闭后 `events()` 先吐完队列里剩下的，再产出一条 `closed` 并结束。
"""

import asyncio
import base64
import json

import pytest

from agibot.providers.omni import live_session as module
from agibot.providers.omni import OmniCredentials, OmniLiveError, OmniLiveSession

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
        item = await self._inbox.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        return None


class _FakeConnect:
    """站在 `connect(url, headers, **kwargs)` 的位置：`__aenter__` 直接给出假 ws。"""

    def __init__(self, ws, seen=None, args=()):
        self._ws = ws
        if seen is not None:
            seen["url"], seen["headers"] = args

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _opened(ws, monkeypatch, handshake=True, seen=None, **kwargs):
    monkeypatch.setattr(module, "connect",
                        lambda url, headers, **k: _FakeConnect(ws, seen, (url, headers)))
    if handshake:
        ws.push({"type": "session.created"})
        ws.push({"type": "session.updated"})
    kwargs.setdefault("model", "m")
    kwargs.setdefault("instructions", "i")
    return OmniLiveSession(CREDENTIALS, **kwargs)


def _update(sent):
    updates = [item for item in sent if item.get("type") == "session.update"]
    assert len(updates) == 1
    return updates[0]["session"]


def test_credentials_must_be_omni_credentials():
    with pytest.raises(TypeError):
        OmniLiveSession(object())


def test_endpoint_and_headers_come_from_the_credentials(monkeypatch):
    seen = {}

    async def go():
        session = _opened(_FakeWS(), monkeypatch, seen=seen, model="qwen-x")
        await session.__aenter__()
        await session.__aexit__(None, None, None)

    asyncio.run(go())
    assert seen["url"] == "wss://example.invalid/api-ws/v1/realtime?model=qwen-x"
    assert seen["headers"] == {"Authorization": "Bearer k"}


def test_duplex_handshake_asks_for_server_vad_and_audio_output(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, voice="Tina", silence_duration_ms=700)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    session = _update(asyncio.run(go()))
    assert session["modalities"] == ["text", "audio"]
    # `interrupt_response` 默认 true：全双工要测的就是打断（见 provider 模块注释）
    assert session["turn_detection"] == {"type": "server_vad", "threshold": 0.5,
                                         "silence_duration_ms": 700,
                                         "interrupt_response": True}
    # 3.8 的字段树：音色在 `audio.output.voice`，输入格式在 `audio.input.format`。
    # 旧写法（顶层 `voice`）3.8 也收，但回显里只留 `audio.output`，两个模型生效的东西不一样。
    assert session["audio"]["output"]["voice"] == "Tina"
    assert session["audio"]["input"]["format"] == {"type": "pcm", "sample_rate": 16000}
    assert session["audio"]["output"]["format"] == {"type": "pcm", "sample_rate": 24000}
    assert "voice" not in session and "input_audio_format" not in session
    assert session["instructions"] == "i"


def test_manual_text_only_handshake_has_no_vad_and_no_voice(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, modalities=("text",), turn_detection="manual")
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    session = _update(asyncio.run(go()))
    assert session["modalities"] == ["text"]
    assert session["turn_detection"] is None
    # 输入格式照发（协议要 16 kHz PCM）；输出那一侧整块不出现
    assert session["audio"]["input"]["format"] == {"type": "pcm", "sample_rate": 16000}
    assert "output" not in session["audio"]


def test_interrupt_response_defaults_on_and_can_be_turned_off(monkeypatch):
    """默认 true（要测打断）；显式 false 仍能关掉，用于「不许打断」的对照批。"""
    async def go(**kwargs):
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, **kwargs)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    assert _update(asyncio.run(go()))["turn_detection"]["interrupt_response"] is True
    assert _update(asyncio.run(go(interrupt_response=False)))["turn_detection"][
        "interrupt_response"] is False


def test_no_session_finish_is_sent_on_exit(monkeypatch):
    """**不发 `session.finish`**：3.5 与 3.8 都回 `invalid_value`（2026-11-25 实测）。

    那一条发出去换来的只有一条 `error` 事件，然后还是直接关连接；官方 SDK 的 `close()`
    也写明「不发送 `session.finish`」。这条测试锁住「别再有人加回去」。
    """
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    assert "session.finish" not in [item["type"] for item in asyncio.run(go())]


def test_a_server_error_during_handshake_raises_with_the_error_type(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, handshake=False)
        ws.push({"type": "session.created"})
        ws.push({"type": "error", "error": {"type": "invalid_request_error",
                                           "message": "voice not supported"}})
        await session.__aenter__()

    with pytest.raises(OmniLiveError) as caught:
        asyncio.run(go())
    assert caught.value.code == "invalid_request_error"
    assert "voice not supported" in str(caught.value)


def test_unknown_turn_detection_is_rejected():
    with pytest.raises(ValueError):
        OmniLiveSession(CREDENTIALS, turn_detection="none")


@pytest.mark.parametrize("vad_type", ["semantic_vad", "semantic_vad_ec"])
def test_semantic_vad_only_changes_the_type(monkeypatch, vad_type):
    """语义档与 server_vad 的载荷只差 type：其余字段照发，保证单变量对照。"""
    async def go(**kwargs):
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, silence_duration_ms=700, **kwargs)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    baseline = _update(asyncio.run(go()))["turn_detection"]
    semantic = _update(asyncio.run(go(turn_detection=vad_type)))["turn_detection"]
    assert baseline["type"] == "server_vad"
    assert semantic["type"] == vad_type
    assert {k: v for k, v in semantic.items() if k != "type"} == {
        k: v for k, v in baseline.items() if k != "type"}
    assert semantic["silence_duration_ms"] == 700


def test_push_frame_before_any_audio_is_refused_locally(monkeypatch):
    """F2：图像先于音频会被上游拒绝（`Error append image before append audio`）。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        with pytest.raises(RuntimeError):
            await session.push_frame(b"jpeg")
        await session.push_audio(b"\x01\x00" * 160)
        await session.push_frame(b"jpeg")
        await session.__aexit__(None, None, None)
        return ws.sent, session.frames_sent

    sent, frames_sent = asyncio.run(go())
    kinds = [item["type"] for item in sent if item["type"].startswith("input_")]
    assert kinds == ["input_audio_buffer.append", "input_image_buffer.append"]
    assert frames_sent == 1


def test_commit_resets_the_audio_before_image_rule(monkeypatch):
    """强制口径每拍一次 commit：commit 之后的第一张图之前必须再有音频。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, modalities=("text",), turn_detection="manual")
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)
        await session.commit()
        with pytest.raises(RuntimeError):
            await session.push_frame(b"jpeg")
        await session.__aexit__(None, None, None)

    asyncio.run(go())


def test_create_response_carries_instructions_and_modalities(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, modalities=("text",), turn_detection="manual")
        await session.__aenter__()
        await session.create_response(instructions="只回 JSON")
        await session.__aexit__(None, None, None)
        return ws.sent

    created = [item for item in asyncio.run(go()) if item["type"] == "response.create"]
    assert created[0]["response"] == {"modalities": ["text"], "instructions": "只回 JSON"}


def test_audio_is_base64_on_the_wire(monkeypatch):
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        await session.push_audio(b"\x01\x02\x03\x04")
        await session.__aexit__(None, None, None)
        return ws.sent

    audio = [item for item in asyncio.run(go()) if item["type"] == "input_audio_buffer.append"]
    assert base64.b64decode(audio[0]["audio"]) == b"\x01\x02\x03\x04"


def test_on_event_fires_for_every_event_before_events_is_consumed(monkeypatch):
    """回调在 `_read_loop()` 里触发，不依赖消费端——消费端会被拍切片推迟。"""
    seen = []

    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, on_event=lambda kind, data: seen.append(kind))
        await session.__aenter__()
        ws.push({"type": "response.created", "response": {"id": "r1"}})
        ws.push({"type": "response.text.delta", "delta": "你好"})
        await asyncio.sleep(0.05)
        before_consuming = list(seen)
        await session.__aexit__(None, None, None)
        return before_consuming

    before = asyncio.run(go())
    assert before[-2:] == ["response.created", "response.text.delta"]


def test_events_drains_the_queue_then_yields_closed_and_stops(monkeypatch):
    import websockets

    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch)
        await session.__aenter__()
        ws.push({"type": "response.text.delta", "delta": "最后一句"})
        ws._inbox.put_nowait(websockets.exceptions.ConnectionClosedOK(None, None))
        got = [item async for item in session.events()]
        await session.__aexit__(None, None, None)
        return got, session.closed

    got, closed = asyncio.run(go())
    assert [kind for kind, _ in got] == ["response.text.delta", "closed"]
    assert closed is not None
