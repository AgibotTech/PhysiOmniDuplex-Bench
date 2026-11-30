"""`DoubaoStreamSession.raw_events`：验证 `on_event` 回调记到的事件被存进会话状态，
且时间戳相对会话起始单调不减（零网络：整段替换掉底层 `DoubaoDuplexSession`）。
"""

import asyncio

from agibot.workflows._shared.realtime_session import doubao_stream as module
from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession


class _FakeDoubaoDuplexSession:
    """站在 `DoubaoDuplexSession` 的位置：接受同样的构造参数，`__aenter__` 时立刻按脚本
    回放事件给 `on_event`，`events()` 产出一个永不结束的空生成器（`_drain` 不需要真跑）。
    """

    def __init__(self, *args, on_event=None, **kwargs):
        self._on_event = on_event

    async def __aenter__(self):
        if self._on_event is not None:
            self._on_event("response.created", {})
            self._on_event("response.output_text.delta", {"delta": "你好"})
        return self

    async def __aexit__(self, *exc):
        return False

    async def events(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover - 永不触达，只是让它是一个异步生成器


def test_raw_events_populated_from_on_event_callback(monkeypatch):
    # 测试零凭据：会话是假的，但构造时仍会读凭据；给假值，别依赖本机 `.env`。
    monkeypatch.setenv("DOUBAO_API_KEY", "test-key")
    monkeypatch.setenv("DOUBAO_ENDPOINT", "wss://doubao.invalid/realtime")
    monkeypatch.setattr(module, "DoubaoDuplexSession", _FakeDoubaoDuplexSession)

    async def go():
        session = DoubaoStreamSession(model="1.3.0.0", instructions="x")
        await session.__aenter__()
        events = session.raw_events
        await session.__aexit__(None, None, None)
        return events

    events = asyncio.run(go())
    assert [event["type"] for event in events] == [
        "response.created", "response.output_text.delta"]
    assert all(isinstance(event["t_s"], float) and event["t_s"] >= 0 for event in events)
    assert events[1]["t_s"] >= events[0]["t_s"]
    assert events[1]["payload"]["delta"] == "你好"
