"""Azure `run_duplex(keep_tail=True)`：片尾那句话被回答时不能当成「对收尾静音的反应」丢掉。

实测 `background_speech_04a_e1`：人声 6.99 s 说完、输入 7.31 s 放完，Azure 的判停事件
7.654 s 才到（`silence_duration_ms=500`），`response.created` 7.659 s 紧跟其后。按到达时刻判
「用户是不是在输入结束前说完的」，整条模型轨被判成迟到轮次、一帧不落盘（实测输出全零）。
"""

import asyncio
import base64
import time

import agibot.providers.gpt_realtime.live_session as module
from agibot.providers.gpt_realtime.credentials import GptRealtimeCredentials
from agibot.providers.turn_tail import TailTracker

CREDENTIALS = GptRealtimeCredentials(api_key="sentinel-secret",
                                    base_url="https://example.invalid/openai/v1")


class _ScriptedSession:
    """按墙钟吐出脚本里的事件；音频只记数。"""

    script = []
    kwargs = {}

    def __init__(self, *args, **opts):
        type(self).kwargs = opts
        self.pushed = 0

    async def __aenter__(self):
        self._started = time.monotonic()
        self._pending = list(type(self).script)
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        self.pushed += 1

    async def push_frame(self, image):
        return None

    async def events(self):
        while True:
            now = time.monotonic() - self._started
            while self._pending and self._pending[0][0] <= now:
                _, kind, data = self._pending.pop(0)
                yield kind, data
            await asyncio.sleep(0.01)


def _audio(seconds):
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * 24000)).decode()


def _run(monkeypatch, *, script, input_s=1.0, keep_tail=True, quiet_s=0.3, tail_max_s=4.0):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GptRealtimeLiveSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(
        CREDENTIALS, pcm, flush_s=0.2, keep_tail=keep_tail, silence_duration_ms=500,
        tail_tracker=TailTracker(max_s=tail_max_s, quiet_s=quiet_s)))


#: 输入 1.0 s 放完、收尾从 1.2 s 起。判停事件 1.35 s 到，但它报的素材位置是 0.85 s
#: （`audio_end_ms=1350` 减掉 500 ms 的判停滞后）——那句话是在输入之内说完的。
OWED = [
    (1.35, "input_audio_buffer.speech_stopped", {"audio_end_ms": 1350}),
    (1.36, "response.created", {"response": {"id": "r1"}}),
    (1.4, "response.output_audio.delta", {"delta": _audio(0.5)}),
    (2.0, "response.done", {}),
]

#: 同一时刻的判停，但素材位置在输入之后（`audio_end_ms=2000` → 1.5 s）：不欠回应。
NOT_OWED = [
    (1.35, "input_audio_buffer.speech_stopped", {"audio_end_ms": 2000}),
    (1.36, "response.created", {"response": {"id": "late"}}),
    (1.4, "response.output_audio.delta", {"delta": _audio(0.5)}),
    (2.0, "response.done", {}),
]


def test_a_speech_end_inside_the_input_keeps_the_answer_that_starts_after_it(monkeypatch):
    result = _run(monkeypatch, script=OWED)
    assert result.tail["late_turn_at_s"] is None, "回答的是素材里那句话，不是迟到轮次"
    # 起轮时刻按墙钟记（会晚于脚本里的 1.36 s 几毫秒），只要求它确实登记在案
    assert len(result.tail["owed_turns_kept_at_s"]) == 1
    assert 1.3 <= result.tail["owed_turns_kept_at_s"][0] <= 1.6
    assert any(result.pcm), "那一轮的音频必须落进模型轨"
    assert result.dropped_s == 0.0


def test_a_speech_end_past_the_input_does_not_license_the_turn(monkeypatch):
    result = _run(monkeypatch, script=NOT_OWED)
    assert result.tail["late_turn_at_s"] is not None
    assert not any(result.pcm), "对这一轮不录"


def test_the_vad_lag_comes_from_the_session_config(monkeypatch):
    _run(monkeypatch, script=OWED)
    assert _ScriptedSession.kwargs["silence_duration_ms"] == 500
