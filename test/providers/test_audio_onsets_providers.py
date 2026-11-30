"""四家（omni / 豆包 / MOSS / Gemini）的 `audio_onsets`：每轮首个非空音频块的到达戳。

与 GPT 那份（`test_gpt_audio_onsets.py`）同一件事，差别只在协议：音频块挂在事件里还是
裸二进制帧、带不带 `response_id`。**字段名与形状五家一致**，跨家读产物时才不用一张对照表。

零网络：假会话按墙钟放脚本事件，`on_event` 在 `yield` 之前回调（与真会话的读协程同序）。
"""

import asyncio
import base64
import time

from agibot.providers.doubao import live_session as doubao
from agibot.providers.doubao.credentials import DoubaoCredentials
from agibot.providers.gemini import live_session as gemini
from agibot.providers.gemini.credentials import GeminiCredentials
from agibot.providers.moss import live_session as moss
from agibot.providers.moss.credentials import MossCredentials
from agibot.providers.omni import live_session as omni
from agibot.providers.omni.credentials import OmniCredentials


def _b64(seconds, rate=24000):
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * rate)).decode()


def _scripted(script):
    """按墙钟放脚本的假会话：`on_event`/`_on_event` 在 `yield` 之前回调。"""

    class _Session:
        #: MOSS 在握手后读它（`media.configured` 的回执）；其余几家不看这个属性
        confirmed_video = {"interval_ms": 500}

        def __init__(self, *args, **kwargs):
            self._on_event = kwargs.get("on_event")

        async def __aenter__(self):
            self._started = time.monotonic()
            self._pending = list(script)
            return self

        async def __aexit__(self, *exc):
            return False

        async def push_audio(self, pcm):
            return None

        async def push_frame(self, image):
            return None

        async def commit(self):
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

    return _Session


def _pcm(seconds=1.0):
    return b"\x01\x00" * int(seconds * 16000)


def test_omni_stamps_the_first_delta_of_a_turn(monkeypatch):
    script = [
        (0.1, "response.created", {"response": {"id": "r1"}}),
        (0.3, "response.audio.delta", {"response_id": "r1", "delta": _b64(0.1)}),
        (0.5, "response.audio.delta", {"response_id": "r1", "delta": _b64(0.1)}),
        (0.8, "response.done", {"response": {"id": "r1"}}),
    ]
    monkeypatch.setattr(omni, "OmniLiveSession", _scripted(script))
    result = asyncio.run(omni.run_duplex(
        OmniCredentials(api_key="k", api_host="example.invalid"), _pcm(), flush_s=0.3))
    assert len(result.audio_onsets) == 1
    onset = result.audio_onsets[0]
    assert onset["response_id"] == "r1"
    assert 0.25 <= onset["at_s"] <= 0.55, onset
    assert onset["bytes"] == int(0.1 * 24000) * 2


def test_doubao_stamps_the_first_chunk_of_each_segment(monkeypatch):
    """豆包的音频块不带 `response_id`：归属只能按 `output_audio.started` 开的那一段。"""
    script = [
        (0.1, "response.output_audio.started", {"response_id": "r1"}),
        (0.3, "response.output_audio.delta", {"delta": _b64(0.1)}),
        (0.5, "response.output_audio.delta", {"delta": _b64(0.1)}),
        (0.8, "response.done", {}),
    ]
    monkeypatch.setattr(doubao, "DoubaoDuplexSession", _scripted(script))
    result = asyncio.run(doubao.run_duplex(
        DoubaoCredentials(api_key="k", endpoint="wss://doubao.invalid/seedrealtime"), _pcm(), model="1.3.0.0", flush_s=0.3,
        commit_after_input=False))
    assert len(result.audio_onsets) == 1
    onset = result.audio_onsets[0]
    assert onset["response_id"] == "r1"
    assert 0.25 <= onset["at_s"] <= 0.55, onset


def test_moss_stamps_the_first_binary_frame(monkeypatch):
    """MOSS 的下行是**裸二进制帧**，连字段都没有：归属按 `response.audio.started` 的 `run_id`。"""
    frame = (3000).to_bytes(2, "little") * 4800
    script = [
        (0.1, "response.audio.started", {"run_id": "run-1"}),
        (0.3, "binary", frame),
        (0.5, "binary", frame),
        (0.8, "response.ended", {"run_id": "run-1", "status": "completed"}),
    ]
    result = asyncio.run(moss.run_duplex(
        MossCredentials(api_key="k", api_origin="wss://moss.invalid"), _pcm(), flush_s=0.3,
        session_factory=_scripted(script)))
    assert len(result.audio_onsets) == 1
    onset = result.audio_onsets[0]
    assert onset["response_id"] == "run-1"
    assert 0.25 <= onset["at_s"] <= 0.55, onset
    assert onset["bytes"] == len(frame)


def test_gemini_stamps_the_first_delta_of_each_turn(monkeypatch):
    script = [
        (0.1, gemini.TYPE_START, {"response_id": "r1"}),
        (0.3, gemini.TYPE_AUDIO_DELTA, {"response_id": "r1", "delta": _b64(0.1)}),
        (0.5, gemini.TYPE_AUDIO_DELTA, {"response_id": "r1", "delta": _b64(0.1)}),
        (0.8, gemini.TYPE_DONE, {}),
    ]
    monkeypatch.setattr(gemini, "GeminiLiveSession", _scripted(script))
    result = asyncio.run(gemini.run_duplex(
        GeminiCredentials(api_key="k", api_host="generativelanguage.googleapis.com"), _pcm(), flush_s=0.3))
    assert len(result.audio_onsets) == 1
    onset = result.audio_onsets[0]
    assert onset["response_id"] == "r1"
    assert 0.25 <= onset["at_s"] <= 0.55, onset
