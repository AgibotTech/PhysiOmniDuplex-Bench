"""豆包取消（`response.canceled`）必须同时关掉欠载窗口（复核项 P3）。

`response.canceled` 之前只清 `pending`、记 `cancels`，**没调 `playback.stop()`**：取消之后这一轮
已经不播了，但欠载窗口还开着，后面每一拍「缓冲不够」都会被记成欠载，一直到下一个
`response.done`（可能根本不来）。MOSS 在四个结束事件上都 `stop()`，豆包这里漏了一个。

零网络：假会话按墙钟放事件，`run_duplex` 跑完看 `result.playback`。
"""

import asyncio

import agibot.providers.doubao.live_session as module
from agibot.providers.doubao.credentials import DoubaoCredentials


class _ScriptedSession:
    script = []

    def __init__(self, *args, **kwargs):
        self.pushed = 0
        # `on_event` 必须留着并真的回调，否则「到达戳」这条路径测不到
        self._on_event = kwargs.get("on_event")

    async def __aenter__(self):
        import time
        # 真会话在 `__aenter__` 里跑 `_await("session.created")`，`on_event` 那时已被回调。
        # 复现这一步，`clock.arm()` 放在握手之前就会被测出来。
        if self._on_event is not None:
            self._on_event("session.created", {"type": "session.created"})
        self._started = time.monotonic()
        self._pending = list(type(self).script)
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        self.pushed += 1

    async def push_frame(self, image):
        return None

    async def commit(self):
        return None

    async def events(self):
        import time
        while True:
            now = time.monotonic() - self._started
            while self._pending and self._pending[0][0] <= now:
                _, kind, data = self._pending.pop(0)
                if self._on_event is not None:
                    self._on_event(kind, data)
                yield kind, data
            await asyncio.sleep(0.01)


def _run(monkeypatch, script, *, input_s=1.0):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "DoubaoDuplexSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(
        DoubaoCredentials(api_key="k", endpoint="wss://doubao.invalid/seedrealtime"), pcm, model="1.3.0.0",
        flush_s=0.2, commit_after_input=False))


def test_cancel_closes_the_underrun_window(monkeypatch):
    """取消之后到收尾之间没有 `response.done`：欠载秒数不能继续涨。

    这一轮只喂了 1 拍音频就取消，之后 2 s 里一拍都没有。若窗口没关，那段会被记成
    接近 2 s 的连续欠载；关掉之后只剩下取消之前那几拍。
    """
    script = [
        (0.3, "response.created", {}),
        (0.35, "response.output_audio.started", {"response_id": "r1"}),
        (0.4, "response.output_audio.delta",
         {"response_id": "r1", "delta": "AAAA"}),
        (0.5, "response.canceled", {"response_id": "r1"}),
    ]
    result = _run(monkeypatch, script)
    playback = result.playback
    assert playback is not None
    assert playback["max_continuous_s"] < 0.3, (
        f"取消之后不该再有欠载：{playback}")


def test_a_finished_response_also_closes_the_window(monkeypatch):
    """对照组：正常的 `response.done` 会关窗口——两条路径行为一致才叫「补上了」。"""
    script = [
        (0.3, "response.created", {}),
        (0.35, "response.output_audio.started", {"response_id": "r1"}),
        (0.4, "response.output_audio.delta",
         {"response_id": "r1", "delta": "AAAA"}),
        (0.5, "response.done", {}),
    ]
    result = _run(monkeypatch, script)
    assert result.playback["max_continuous_s"] < 0.3


def test_the_clock_is_armed_after_the_handshake(monkeypatch):
    """P1 回归（豆包这一路）：arm 在握手之后，业务事件才配得上到达戳。

    变异检验过：把 `clock.arm()` 挪回 `async with` 之前、或删掉 `on_event=clock.on_event`，
    这条用例会失败。
    """
    script = [(0.05, "response.created", {}),
              (0.10, "response.done", {})]
    result = _run(monkeypatch, script)
    clock = result.event_clock
    assert clock is not None and clock.get("t0_shared") is True
    assert clock["arrival_source"] == "on_event", f"到达戳没生效：{clock}"
    assert clock["arrival_paired"] > 0
    assert clock["arrival_mismatch"] == 0
