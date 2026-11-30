"""GPT Realtime 凭证与 Azure GA v1 裸协议（全离线）。"""

import asyncio
import base64
import json

import pytest

from agibot.providers.gpt_realtime import (
    GptRealtimeCredentials,
    GptRealtimeError,
    GptRealtimeLiveSession,
    load_gpt_realtime_credentials,
)
from agibot.providers.gpt_realtime import live_session as module

CREDENTIALS = GptRealtimeCredentials(
    api_key="sentinel-secret", base_url="https://example.invalid/openai/v1")


class _FakeWS:
    def __init__(self):
        self.sent = []
        self.inbox = asyncio.Queue()

    def push(self, payload):
        self.inbox.put_nowait(json.dumps(payload))

    async def recv(self):
        return await self.inbox.get()

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    async def close(self):
        return None


class _Connect:
    def __init__(self, ws, seen, url, headers):
        self.ws = ws
        seen.update(url=url, headers=headers)

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *exc):
        return False


def _opened(monkeypatch, **kwargs):
    ws, seen = _FakeWS(), {}
    monkeypatch.setattr(
        module, "connect",
        lambda url, headers, **opts: _Connect(ws, seen, url, headers))
    ws.push({"type": "session.created", "session": {"type": "realtime"}})
    ws.push({"type": "session.updated", "session": {"type": "realtime"}})
    return ws, seen, GptRealtimeLiveSession(CREDENTIALS, **kwargs)


def test_credentials_env_endpoint_header_and_repr(tmp_path):
    path = tmp_path / ".env"
    path.write_text("GPT_REALTIME_API_KEY=sentinel-secret\n"
                    "GPT_REALTIME_BASE_URL=https://example.invalid/openai/v1\n", encoding="utf-8")
    credentials = load_gpt_realtime_credentials(path)
    assert credentials.headers == {"api-key": "sentinel-secret"}
    assert credentials.endpoint("GPT Realtime/2.1") == (
        "wss://example.invalid/openai/v1/realtime?model=GPT+Realtime%2F2.1")
    assert "sentinel-secret" not in repr(credentials)


def test_credentials_reject_empty_key_and_deployment():
    with pytest.raises(ValueError, match="GPT_REALTIME_API_KEY"):
        GptRealtimeCredentials(api_key="", base_url="https://example.invalid/openai/v1")
    with pytest.raises(ValueError, match="GPT_REALTIME_BASE_URL"):
        GptRealtimeCredentials(api_key="k", base_url="")
    with pytest.raises(ValueError, match="deployment"):
        CREDENTIALS.endpoint("")


def test_ga_session_schema_endpoint_and_auth(monkeypatch):
    async def go():
        ws, seen, session = _opened(monkeypatch, model="deployment-x", voice="marin")
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent, seen

    sent, seen = asyncio.run(go())
    assert seen == {
        "url": "wss://example.invalid/openai/v1/realtime?model=deployment-x",
        "headers": {"api-key": "sentinel-secret"},
    }
    update = next(item["session"] for item in sent if item["type"] == "session.update")
    assert update["type"] == "realtime"
    assert update["output_modalities"] == ["text", "audio"]
    assert update["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert update["audio"]["input"]["turn_detection"]["type"] == "server_vad"
    assert update["audio"]["output"] == {
        "format": {"type": "audio/pcm", "rate": 24000}, "voice": "marin"}


def test_semantic_vad_sends_eagerness_and_no_server_vad_fields(monkeypatch):
    async def go(**kwargs):
        ws, _, session = _opened(monkeypatch, **kwargs)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return ws.sent

    def turn(sent):
        update = next(item["session"] for item in sent if item["type"] == "session.update")
        return update["audio"]["input"]["turn_detection"]

    default = turn(asyncio.run(go(turn_detection="semantic_vad")))
    assert default == {"type": "semantic_vad", "eagerness": "auto",
                       "create_response": True, "interrupt_response": True}
    high = turn(asyncio.run(go(turn_detection="semantic_vad", eagerness="high")))
    assert high["eagerness"] == "high"
    assert "threshold" not in high and "silence_duration_ms" not in high
    assert "eagerness" not in turn(asyncio.run(go()))


def test_unsupported_vad_or_eagerness_is_rejected():
    with pytest.raises(ValueError):
        GptRealtimeLiveSession(CREDENTIALS, turn_detection="semantic_vad_ec")
    with pytest.raises(ValueError):
        GptRealtimeLiveSession(CREDENTIALS, eagerness="eager")


def test_manual_text_audio_image_commit_and_response(monkeypatch):
    async def go():
        ws, _, session = _opened(
            monkeypatch, modalities=("text",), turn_detection="manual")
        await session.__aenter__()
        await session.push_audio(b"\x01\x00" * 160)
        await session.push_frame(b"jpeg")
        await session.commit()
        await session.create_response(instructions="只回 JSON")
        await session.__aexit__(None, None, None)
        return ws.sent

    sent = asyncio.run(go())
    update = next(item["session"] for item in sent if item["type"] == "session.update")
    assert update["audio"]["input"]["turn_detection"] is None
    assert "output" not in update["audio"]
    audio = next(item for item in sent if item["type"] == "input_audio_buffer.append")
    assert len(base64.b64decode(audio["audio"])) == 160 * 3
    image = next(item for item in sent if item["type"] == "conversation.item.create")
    assert image["item"]["content"][0]["image_url"].startswith("data:image/jpeg;base64,")
    response = next(item for item in sent if item["type"] == "response.create")
    assert response["response"] == {
        "output_modalities": ["text"], "instructions": "只回 JSON"}


def test_server_error_redacts_known_key(monkeypatch):
    async def go():
        ws, _, session = _opened(monkeypatch)
        ws.inbox = asyncio.Queue()
        ws.push({"type": "session.created"})
        ws.push({
            "type": "error",
            "error": {
                "code": "bad",
                "message": "sentinel-secret rejected",
                "apiKey": "sentinel-secret",
            },
        })
        await session.__aenter__()

    with pytest.raises(GptRealtimeError) as caught:
        asyncio.run(go())
    serialized = str(caught.value) + json.dumps(caught.value.payload)
    assert "sentinel-secret" not in serialized
    assert "[REDACTED]" in serialized


def test_reasoning_effort_is_only_sent_when_asked_for(monkeypatch):
    """`session.reasoning` 只在显式给了档位时下发：不下发才用得上服务端那一档。"""

    async def go(**kwargs):
        ws, _, session = _opened(monkeypatch, **kwargs)
        await session.__aenter__()
        await session.__aexit__(None, None, None)
        return next(item["session"] for item in ws.sent if item["type"] == "session.update")

    assert "reasoning" not in asyncio.run(go())
    assert asyncio.run(go(reasoning_effort="minimal"))["reasoning"] == {"effort": "minimal"}
    assert asyncio.run(go(reasoning_effort="high"))["reasoning"] == {"effort": "high"}


def test_reasoning_effort_rejects_unknown_levels(monkeypatch):
    with pytest.raises(ValueError, match="reasoning_effort"):
        _opened(monkeypatch, reasoning_effort="fastest")
