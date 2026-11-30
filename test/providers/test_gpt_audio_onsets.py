"""Azure `run_duplex` 要留下**每一轮首个音频 delta 的到达戳**（`audio_onsets`）。

**为什么要它**：`response.created → 模型轨起振` 是首响的主要成分，但它混着两件事——
服务端从起轮生成到首包发出的时间，与音频本身自带的起音静音。没有首包到达戳，这两件事
分不开：实测 8 次响应里这一段 0.21–0.30 s 恒定，却读不出其中多少是传输、多少是模型吐的
静音。协议**没有** `output_audio.started` 事件，音频 delta 又被 `_drain` 直接吃掉、从不进
`events`（几十 MB），所以必须单独记。

零网络：假会话按墙钟放脚本事件，`on_event` 在 `yield` 之前回调（与真会话的 `_read_loop` 同序）。
"""

import asyncio
import base64
import time

import agibot.providers.gpt_realtime.live_session as module
from agibot.providers.gpt_realtime.credentials import GptRealtimeCredentials

CREDENTIALS = GptRealtimeCredentials(api_key="sentinel",
                                     base_url="https://example.invalid/openai/v1")


class _ScriptedSession:
    script = []

    def __init__(self, *args, **opts):
        self._on_event = opts.get("on_event")

    async def __aenter__(self):
        self._started = time.monotonic()
        self._pending = list(type(self).script)
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        return None

    async def push_frame(self, image):
        return None

    async def events(self):
        while True:
            now = time.monotonic() - self._started
            while self._pending and self._pending[0][0] <= now:
                _, kind, data = self._pending.pop(0)
                if self._on_event is not None:
                    self._on_event(kind, data)
                yield kind, data
            await asyncio.sleep(0.01)


def _audio(seconds):
    """`seconds` 秒的 24 kHz s16le 噪声既定振幅（字节数即 `seconds × 24000 × 2`）。"""
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * 24000)).decode()


def _run(monkeypatch, script, *, input_s=1.0):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GptRealtimeLiveSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(CREDENTIALS, pcm, flush_s=0.3))


def test_only_the_first_audio_delta_of_a_turn_is_stamped(monkeypatch):
    """一轮里几十个 delta 只记头一个：后面那些说明不了「首帧什么时候到」。"""
    script = [
        (0.1, "response.created", {"response": {"id": "r1"}}),
        (0.3, "response.output_audio.delta", {"response_id": "r1", "delta": _audio(0.1)}),
        (0.5, "response.output_audio.delta", {"response_id": "r1", "delta": _audio(0.1)}),
        (0.8, "response.done", {"response": {"id": "r1", "status": "completed"}}),
    ]
    result = _run(monkeypatch, script)
    assert len(result.audio_onsets) == 1
    onset = result.audio_onsets[0]
    assert onset["response_id"] == "r1"
    assert 0.25 <= onset["at_s"] <= 0.55, onset
    assert onset["bytes"] == int(0.1 * 24000) * 2


def test_each_turn_gets_its_own_onset(monkeypatch):
    script = [
        (0.1, "response.created", {"response": {"id": "r1"}}),
        (0.2, "response.output_audio.delta", {"response_id": "r1", "delta": _audio(0.1)}),
        (0.4, "response.done", {"response": {"id": "r1", "status": "completed"}}),
        (0.5, "response.created", {"response": {"id": "r2"}}),
        (0.7, "response.output_audio.delta", {"response_id": "r2", "delta": _audio(0.1)}),
        (0.9, "response.done", {"response": {"id": "r2", "status": "completed"}}),
    ]
    result = _run(monkeypatch, script)
    assert [onset["response_id"] for onset in result.audio_onsets] == ["r1", "r2"]
    assert result.audio_onsets[0]["at_s"] < result.audio_onsets[1]["at_s"]


def test_an_empty_delta_is_not_an_onset_and_a_missing_id_falls_back(monkeypatch):
    """空 delta 不发声，不算「首帧」；缺 `response_id` 时归到最近一次 `response.created` 那轮。"""
    script = [
        (0.1, "response.created", {"response": {"id": "r1"}}),
        (0.2, "response.output_audio.delta", {"response_id": "r1", "delta": ""}),
        (0.3, "response.output_audio.delta", {"delta": _audio(0.1)}),
        (0.6, "response.done", {"response": {"id": "r1", "status": "completed"}}),
    ]
    result = _run(monkeypatch, script)
    assert len(result.audio_onsets) == 1
    assert result.audio_onsets[0]["response_id"] == "r1"


def test_the_onset_stamp_comes_from_the_arrival_clock(monkeypatch):
    """到达戳落在 `on_event` 那一刻（与 `events[].at_s` 同一把尺），且保留到毫秒。"""
    script = [
        (0.1, "response.created", {"response": {"id": "r1"}}),
        (0.4, "response.output_audio.delta", {"response_id": "r1", "delta": _audio(0.1)}),
        (0.7, "response.done", {"response": {"id": "r1", "status": "completed"}}),
    ]
    result = _run(monkeypatch, script)
    assert result.event_clock["arrival_source"] == "on_event"
    assert result.audio_onsets[0]["at_s"] == round(result.audio_onsets[0]["at_s"], 3)
