"""取消只丢被取消那一轮：上一轮还没播完的尾巴必须留在 `output.wav` 里。

**这份代码原先的问题**：`response.done{status=cancelled}` 只 `playback.stop()`，不清缓冲。
服务端一次推完、客户端按墙钟重放，取消那一刻 `pending` 里积着已收未播的音频，会继续写进
产物——实测 omni 97/159、GPT 54/280 的取消如此。

**修法**：`pending` 按 `response_id` 分段（`agibot/providers/pending.py`），取消时只丢该轮。
不能一刀切 `clear()`：缓冲里还可能有上一轮**正常说完**、尾巴没播完的段（实测 omni 10 /
GPT 14 个 case，最长 23.4 s）。下面第 2 条用例就是守这件事。

零网络：假会话按墙钟放事件，`run_duplex` 跑完看 `result.pcm` 的能量分布。
"""

import asyncio
import base64
import time

import pytest

import agibot.providers.gpt_realtime.live_session as gpt_module
import agibot.providers.omni.live_session as omni_module

#: 24 kHz、30 ms 一拍 = 1440 字节。用它换算「第几拍有声」。
TICK_S = 0.03


class _ScriptedSession:
    """按墙钟吐事件；上行只记数。`on_event` 必须真的回调（到达戳那条路径要能测到）。"""

    script = []

    def __init__(self, *args, **opts):
        self._on_event = opts.get("on_event")

    async def __aenter__(self):
        for kind in ("session.created", "session.updated"):
            if self._on_event is not None:
                self._on_event(kind, {"type": kind})
        self._started = time.monotonic()
        self._pending = list(type(self).script)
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


def _audio(seconds, level=3000):
    return base64.b64encode(level.to_bytes(2, "little") * int(seconds * 24000)).decode()


def _voiced_ticks(pcm, rate):
    """每一拍是否非全零。产物按 30 ms 一拍写，直接按拍切。"""
    tick = int(rate * TICK_S) * 2
    out = []
    for index in range(len(pcm) // tick):
        block = pcm[index * tick:(index + 1) * tick]
        out.append(any(block))
    return out


def _run(monkeypatch, module, credentials, script, *, input_s=3.0, flush_s=0.4):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GptRealtimeLiveSession" if module is gpt_module
                        else "OmniLiveSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(
        credentials, pcm, flush_s=flush_s, silence_duration_ms=500))


GPT_CREDS = None
OMNI_CREDS = None


def _creds():
    from agibot.providers.gpt_realtime.credentials import GptRealtimeCredentials
    from agibot.providers.omni.credentials import OmniCredentials
    return (GptRealtimeCredentials(api_key="k", base_url="https://example.invalid/openai/v1"),
            OmniCredentials(api_key="k", api_host="example.invalid"))


#: 脚本：r1 正常说完但尾巴很长；r2 起来后被取消。
#:
#: 时间线（秒）：
#:   0.20  response.created r1
#:   0.25  r1 音频 2.5 s           → 墙钟上要播到 ~2.75 s
#:   0.60  response.done r1 completed   ← r1 说完，但尾巴还在播
#:   1.20  response.created r2
#:   1.25  r2 音频 1.5 s
#:   1.30  response.done r2 cancelled   ← 只该丢 r2，r1 的尾巴必须留着
TAIL_KEPT = [
    (0.20, "response.created", {"response": {"id": "r1"}}),
    (0.25, "AUDIO", {"response_id": "r1", "delta": _audio(2.5)}),
    (0.60, "response.done", {"response": {"id": "r1", "status": "completed"}}),
    (1.20, "response.created", {"response": {"id": "r2"}}),
    (1.25, "AUDIO", {"response_id": "r2", "delta": _audio(1.5)}),
    (1.30, "response.done", {"response": {"id": "r2", "status": "cancelled"}}),
]


@pytest.mark.parametrize("which", ["omni", "gpt"])
def test_cancel_drops_only_the_cancelled_turn(monkeypatch, which):
    """取消 r2 之后：r1 的尾巴继续播（1.3 s 前后必须还有声），r2 的音频不出现。"""
    gpt_creds, omni_creds = _creds()
    module = omni_module if which == "omni" else gpt_module
    credentials = omni_creds if which == "omni" else gpt_creds
    audio_name = "response.audio.delta" if which == "omni" else "response.output_audio.delta"

    script = [(at, audio_name if kind == "AUDIO" else kind, data)
              for at, kind, data in TAIL_KEPT]
    result = _run(monkeypatch, module, credentials, script)
    ticks = _voiced_ticks(result.pcm, result.sample_rate)

    # r1 的音频 2.5 s，从 ~0.25 s 起播 → 取消时刻 1.30 s 之后仍然应该有声
    after_cancel = sum(ticks[int(1.4 / TICK_S):int(2.4 / TICK_S)])
    assert after_cancel > 10, (
        f"{which}: 取消把上一轮还没播完的尾巴一起删了（1.4–2.4 s 只剩 {after_cancel} 拍有声）")

    # 取消事件被记下来了，且丢掉的是 r2 的音频（>0 说明确实清到了东西）
    assert result.cancels, f"{which}: 取消没进 cancels[]"
    assert result.cancels[0]["response_id"] == "r2"
    assert result.cancels[0]["discarded_audio_s"] > 0, (
        f"{which}: 取消时该丢掉的 r2 音频是 0，说明没清到")
    assert result.discarded_after_cancel_s > 0


@pytest.mark.parametrize("which", ["omni", "gpt"])
def test_completed_turn_is_never_dropped(monkeypatch, which):
    """对照组：`completed` 不是取消，一个字都不该丢。"""
    gpt_creds, omni_creds = _creds()
    module = omni_module if which == "omni" else gpt_module
    credentials = omni_creds if which == "omni" else gpt_creds
    audio_name = "response.audio.delta" if which == "omni" else "response.output_audio.delta"

    script = [(0.20, "response.created", {"response": {"id": "r1"}}),
              (0.25, audio_name, {"response_id": "r1", "delta": _audio(2.0)}),
              (0.60, "response.done", {"response": {"id": "r1", "status": "completed"}})]
    result = _run(monkeypatch, module, credentials, script)
    assert not result.cancels, f"{which}: completed 被当成取消了"
    assert result.discarded_after_cancel_s == 0
    ticks = _voiced_ticks(result.pcm, result.sample_rate)
    assert sum(ticks[int(0.4 / TICK_S):int(2.0 / TICK_S)]) > 30, (
        f"{which}: 正常说完的那一轮音频被删了")


#: 取消之后，该轮的音频 delta 还在路上继续到达。
#:
#: 时间线（秒）：
#:   0.20  response.created r1
#:   0.25  r1 音频 1.0 s
#:   0.40  response.done r1 cancelled   ← 丢掉此刻积压
#:   0.50  r1 又到 2.0 s                 ← **迟到的 delta，必须同样不播**
#:   0.60  r1 再 2.0 s
LATE_DELTAS = [
    (0.20, "response.created", {"response": {"id": "r1"}}),
    (0.25, "AUDIO", {"response_id": "r1", "delta": _audio(1.0)}),
    (0.40, "response.done", {"response": {"id": "r1", "status": "cancelled"}}),
    (0.50, "AUDIO", {"response_id": "r1", "delta": _audio(2.0)}),
    (0.60, "AUDIO", {"response_id": "r1", "delta": _audio(2.0)}),
]


@pytest.mark.parametrize("which", ["omni", "gpt"])
def test_late_deltas_after_cancel_are_not_played(monkeypatch, which):
    """取消只清「那一刻的积压」不够：服务端在取消前已经发出去的那一段仍在路上。

    实测（`fdb190_20261124` 修复后仍残留的 7 条）里有 `discarded_audio_s=0.0` 的取消后面
    还连续响了 5 s——正是这些迟到的 delta 被重新塞回 `pending` 播了出去。
    """
    gpt_creds, omni_creds = _creds()
    module = omni_module if which == "omni" else gpt_module
    credentials = omni_creds if which == "omni" else gpt_creds
    audio_name = "response.audio.delta" if which == "omni" else "response.output_audio.delta"

    script = [(at, audio_name if kind == "AUDIO" else kind, data)
              for at, kind, data in LATE_DELTAS]
    result = _run(monkeypatch, module, credentials, script)
    ticks = _voiced_ticks(result.pcm, result.sample_rate)

    # 取消在 0.40 s；0.8 s 之后必须彻底静音（迟到 4 s 音频若被播出，这里会有几百拍有声）
    after = sum(ticks[int(0.8 / TICK_S):])
    assert after == 0, (
        f"{which}: 取消后迟到的 delta 被播出来了（0.8 s 之后仍有 {after} 拍有声）")

    # 丢弃量要把「取消时积压 + 迟到的那 4 s」都算进去，不能只记积压
    assert result.discarded_after_cancel_s > 2.0, (
        f"{which}: 迟到 delta 没记进丢弃量（{result.discarded_after_cancel_s}s）")
