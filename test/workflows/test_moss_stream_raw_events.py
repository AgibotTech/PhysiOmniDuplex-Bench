"""`MossStreamSession.raw_events`：验证已有的 `on_event` 回调钩子（原本为 `turn_created`
近似提供"到达时刻"而预留）被 `_record_raw_event` 复用，且 `binary` 类事件（`data=None`）
不会让落盘逻辑出错（零网络：整段替换掉底层 `MossLiveSession`）。
"""

import asyncio

from agibot.workflows._shared.realtime_session import moss_stream as module
from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession


class _FakeMossLiveSession:
    """站在 `MossLiveSession` 的位置：`__aenter__` 时按脚本回放事件给 `on_event`。"""

    def __init__(self, *args, on_event=None, **kwargs):
        self._on_event = on_event
        self.confirmed_tools = None

    async def __aenter__(self):
        if self._on_event is not None:
            self._on_event("input.speech.started", {})
            self._on_event("binary", None)
            self._on_event("output.transcript.updated", {"run_id": "r1", "text": "你好"})
        return self

    async def __aexit__(self, *exc):
        return False

    async def events(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover - 永不触达


def test_raw_events_populated_from_on_event_callback(monkeypatch):
    # 测试零凭据：会话是假的，但构造时仍会读凭据；给假值，别依赖本机 `.env`。
    monkeypatch.setenv("MOSS_API_KEY", "test-key")
    monkeypatch.setenv("MOSS_API_ORIGIN", "wss://moss.invalid")
    monkeypatch.setattr(module, "MossLiveSession", _FakeMossLiveSession)

    async def go():
        session = MossStreamSession(model="moss-live-1.0", instructions="x")
        await session.__aenter__()
        events = session.raw_events
        await session.__aexit__(None, None, None)
        return events

    events = asyncio.run(go())
    assert [event["type"] for event in events] == [
        "input.speech.started", "binary", "output.transcript.updated"]
    assert all(isinstance(event["t_s"], float) and event["t_s"] >= 0 for event in events)
    assert events[1]["payload"] is None, "二进制音频帧没有解析出字段，原样记 None"
    assert events[2]["payload"]["text"] == "你好"
