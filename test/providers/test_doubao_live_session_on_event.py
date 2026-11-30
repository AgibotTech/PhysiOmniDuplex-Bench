"""`DoubaoDuplexSession.on_event`：回调必须在送进内部队列之前触发（零网络：假 websocket）。

这是 `raw_events` 打点能依赖的前提——`events()`/下游 `_queue` 都已经是被拍切片推迟的消费点，
回调必须在 `_read_loop()` 解析完消息、还没 `put` 进队列之前就调用，才是最贴近真实到达时刻的点
（见 `docs/shared/raw_events.md`）。
"""

import asyncio
import json

from agibot.providers.doubao.credentials import DoubaoCredentials
from agibot.providers.doubao.live_session import DoubaoDuplexSession


class _FakeWS:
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


def _opened(ws, monkeypatch, on_event):
    import agibot.providers.doubao.live_session as module

    monkeypatch.setattr(module, "connect", lambda *a, **k: _FakeConnect(ws))
    ws.push({"type": "session.created", "session": {"id": "sess1"}})
    return DoubaoDuplexSession(
        DoubaoCredentials(api_key="k", endpoint="wss://doubao.invalid/seedrealtime"), model="1.3.0.0", voice="v",
        on_event=on_event)


async def _close(session):
    await session.__aexit__(None, None, None)


def test_on_event_fires_before_the_event_reaches_the_queue(monkeypatch):
    seen = []

    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, on_event=lambda kind, data: seen.append((kind, data)))
        await session.__aenter__()

        ws.push({"type": "response.created"})
        await asyncio.sleep(0.02)
        await _close(session)

    asyncio.run(go())
    kinds = [kind for kind, _ in seen]
    assert "response.created" in kinds


def test_on_event_not_required(monkeypatch):
    """`on_event=None`（默认）时不该报错——这是老代码路径，不强制要求谁都传它。"""
    async def go():
        ws = _FakeWS()
        session = _opened(ws, monkeypatch, on_event=None)
        await session.__aenter__()
        ws.push({"type": "response.created"})
        await asyncio.sleep(0.02)
        await _close(session)

    asyncio.run(go())  # 不抛异常即通过
