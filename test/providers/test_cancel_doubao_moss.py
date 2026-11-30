"""豆包 / MOSS 的取消语义：按轮丢弃 + 迟到块拦截（零网络：假会话按墙钟放事件）。

这两家原先都是**全清**（`pending.clear()`），而且清完之后同一轮的音频块还会继续到达，
被重新塞回缓冲照常播出——「取消之后还在说话」于是被记成模型的停口延迟。改成按轮分段之后
要守住四件事：

1. 取消只丢**被取消那一段**，别的段没播完的尾巴保留；
2. 取消之后该段的迟到块**一律不播**；
3. 丢弃量只算该段，不含别的段；
4. **无取消场景一个字节都不许少**——换缓冲不能改变正常播放的内容。

第 4 条是这次改动的等价性主断言：音频用的是全非零字节（3000），把产物里的零字节滤掉就是
源音频本身，与拍边界落在哪里无关，跑多少次都稳定。
"""

import asyncio
import base64
import time

import pytest

import agibot.providers.doubao.live_session as doubao_module
import agibot.providers.moss.live_session as moss_module
from agibot.providers.doubao.credentials import DoubaoCredentials
from agibot.providers.moss.credentials import MossCredentials

TICK_S = 0.03
LEVEL = 3000


def _doubao_audio(seconds):
    return base64.b64encode((LEVEL).to_bytes(2, "little") * int(seconds * 24000)).decode()


MOSS_AUDIO = (LEVEL).to_bytes(2, "little") * 48000


def _fake(script, handshake, **extra):
    """按墙钟吐事件的假会话。`on_event` 必须真的回调（到达戳那条路径要能测到）。"""

    class _ScriptedSession:
        confirmed_video = {"interval_ms": 500}

        def __init__(self, *args, **opts):
            self._on_event = opts.get("on_event")

        async def __aenter__(self):
            # 真会话在 `__aenter__` 里就跑握手，`on_event` 那时已被回调过
            for kind in handshake:
                if self._on_event is not None:
                    self._on_event(kind, {"action": kind})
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

        async def cancel(self):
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

    return _ScriptedSession


def _run_doubao(monkeypatch, script, *, input_s=4.0, flush_s=0.2):
    monkeypatch.setattr(doubao_module, "DoubaoDuplexSession",
                        _fake(script, ("session.created", "session.updated")))
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(doubao_module.run_duplex(
        DoubaoCredentials(api_key="k", endpoint="wss://doubao.invalid/seedrealtime"), pcm, flush_s=flush_s, commit_after_input=False))


def _run_moss(monkeypatch, script, *, input_s=4.0, flush_s=0.2):
    monkeypatch.setattr(moss_module, "MossLiveSession",
                        _fake(script, ("session_attached", "media.configured")))
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(moss_module.run_duplex(
        MossCredentials(api_key="k", api_origin="wss://moss.invalid"), pcm, flush_s=flush_s, video=False))


def _voiced_ticks(pcm, rate, start_s, end_s):
    tick = int(rate * TICK_S) * 2
    return sum(1 for index in range(len(pcm) // tick)
               if start_s <= index * TICK_S < end_s
               and any(pcm[index * tick:(index + 1) * tick]))


def _source_bytes(pcm):
    """产物去掉补的静音就是源音频：本用例的音频字节里没有 0，滤零是精确的。"""
    return bytes(byte for byte in pcm if byte)


#: 时间线（秒）：s1 正常说完、尾巴还在播；s2 起来后被取消；1.5 s 处 s2 又到一块（迟到）。
DOUBAO_CANCEL = [
    (0.20, "response.output_audio.started", {"response_id": "s1"}),
    (0.25, "response.output_audio.delta", {"delta": _doubao_audio(2.5)}),
    (0.60, "response.output_audio.done", {"response_id": "s1"}),
    (1.20, "response.output_audio.started", {"response_id": "s2"}),
    (1.25, "response.output_audio.delta", {"delta": _doubao_audio(1.5)}),
    (1.30, "response.canceled", {}),
    (1.50, "response.output_audio.delta", {"delta": _doubao_audio(0.5)}),
]

MOSS_CANCEL = [
    (0.20, "response.audio.started", {"run_id": "r1"}),
    (0.25, "binary", MOSS_AUDIO * 0 + (LEVEL).to_bytes(2, "little") * int(2.5 * 48000)),
    (0.60, "response.ended", {"run_id": "r1", "status": "completed"}),
    (1.20, "response.audio.started", {"run_id": "r2"}),
    (1.25, "binary", (LEVEL).to_bytes(2, "little") * int(1.5 * 48000)),
    (1.30, "response.audio.stop", {"run_id": "r2", "reason": "barge-in"}),
    (1.50, "binary", (LEVEL).to_bytes(2, "little") * int(0.5 * 48000)),
]


def test_doubao_cancel_drops_only_the_cancelled_segment(monkeypatch):
    result = _run_doubao(monkeypatch, DOUBAO_CANCEL)
    # s1 的 2.5 s 从 0.25 起播，取消在 1.30：1.4–2.4 s 必须仍有声
    assert _voiced_ticks(result.pcm, result.sample_rate, 1.4, 2.4) > 10, (
        "上一段还没播完的尾巴被一起删了")
    assert result.cancels, "取消没进 cancels[]"
    assert result.cancels[0]["response_id"] == "s2", (
        "取消事件本身不带 response_id，必须退到「正在播的那一段」")
    assert result.cancels[0]["discarded_audio_s"] > 0
    # 取消之后 s2 不该再有任何一拍
    assert _voiced_ticks(result.pcm, result.sample_rate, 2.8, 3.8) == 0, (
        "取消后迟到的音频块被播出来了")


def test_doubao_no_cancel_keeps_every_byte(monkeypatch):
    """等价性主断言：没有取消时，缓冲换成按轮分段不改变一个字节。"""
    script = [(0.20, "response.output_audio.started", {"response_id": "s1"}),
              (0.25, "response.output_audio.delta", {"delta": _doubao_audio(1.5)}),
              (0.60, "response.output_audio.done", {"response_id": "s1"})]
    result = _run_doubao(monkeypatch, script)
    assert _source_bytes(result.pcm) == (LEVEL).to_bytes(2, "little") * int(1.5 * 24000)
    assert result.discarded_after_cancel_s == 0
    assert not result.cancels
    assert result.out_turn and result.out_turn[0]["turn"] == "s1"


def test_moss_stop_drops_only_the_stopped_turn(monkeypatch):
    result = _run_moss(monkeypatch, MOSS_CANCEL)
    assert _voiced_ticks(result.pcm, result.sample_rate, 1.4, 2.4) > 10, (
        "上一轮还没播完的尾巴被一起删了")
    stops = [item for item in result.interrupts if item["kind"] == "stop"]
    assert stops and stops[0]["run_id"] == "r2"
    assert stops[0]["discarded_audio_s"] > 0
    assert _voiced_ticks(result.pcm, result.sample_rate, 2.8, 3.8) == 0, (
        "停话之后迟到的帧被播出来了")


def test_moss_no_cancel_keeps_every_byte(monkeypatch):
    script = [(0.20, "response.audio.started", {"run_id": "r1"}),
              (0.25, "binary", (LEVEL).to_bytes(2, "little") * int(1.5 * 48000)),
              (0.60, "response.ended", {"run_id": "r1", "status": "completed"})]
    result = _run_moss(monkeypatch, script)
    assert _source_bytes(result.pcm) == (LEVEL).to_bytes(2, "little") * int(1.5 * 48000)
    assert result.discarded_after_stop_s == 0
    assert result.out_turn and result.out_turn[0]["turn"] == "r1"


@pytest.mark.parametrize("which", ["doubao", "moss"])
def test_out_turn_never_claims_the_cancelled_turn_after_the_cancel(monkeypatch, which):
    """产物归属与取消记录必须自洽：取消之后该轮的时间段不该再出现。"""
    if which == "doubao":
        result = _run_doubao(monkeypatch, DOUBAO_CANCEL)
        cancel_at = result.cancels[0]["at_s"]
        turn = result.cancels[0]["response_id"]
    else:
        result = _run_moss(monkeypatch, MOSS_CANCEL)
        stop = [item for item in result.interrupts if item["kind"] == "stop"][0]
        cancel_at, turn = stop["at_s"], stop["run_id"]
    residue = [span for span in result.out_turn
               if span["turn"] == turn and span["end_s"] > cancel_at + TICK_S]
    assert not residue, f"{which}: 取消之后该轮仍有产出：{residue}"
