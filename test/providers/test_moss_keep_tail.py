"""MOSS `run_duplex(keep_tail=True)`：片尾才起的一轮要等到 `response.ended`（零网络：假会话）。

复现的是 2026-11-18 冒烟里的实测：`user_interruption_01a_e2` 最后一轮在输入结束前约 2 s 才
`response.audio.started`，flush 1 s 后会话关闭，那一轮一帧音频都没落盘。
"""

import asyncio
import time

import agibot.providers.moss.live_session as module
from agibot.providers.moss.credentials import MossCredentials
from agibot.providers.moss.live_session import run_duplex
from agibot.providers.turn_tail import TailTracker

CREDENTIALS = MossCredentials(api_key="k", api_origin="wss://moss.invalid")


def _session_factory(script):
    class _ScriptedSession:
        confirmed_video = {"interval_ms": 500}

        def __init__(self, *args, **kwargs):
            # `on_event` 必须留着并真的回调，否则「到达戳」这条路径测不到
            self._on_event = kwargs.get("on_event")

        async def __aenter__(self):
            # 真会话在 `__aenter__` 里就跑 `_await("session_attached")` / `media.configured`，
            # `on_event` 那时已被回调过。假会话必须复现，否则「arm 在握手之后」测不到。
            for kind in ("session_attached", "media.configured"):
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


AUDIO = (3000).to_bytes(2, "little") * int(0.4 * 48000)
LATE_TURN = [
    (0.8, "response.audio.started", {"run_id": "run-late"}),
    (1.3, "binary", AUDIO),
    (1.9, "binary", AUDIO),
    (2.4, "response.ended", {"run_id": "run-late", "status": "completed"}),
]


def _run(script, *, keep_tail, tail_max_s=4.0):
    pcm = b"\x01\x00" * 16000          # 1 s 输入
    return asyncio.run(run_duplex(
        MossCredentials(api_key="k", api_origin="wss://moss.invalid"), pcm, flush_s=0.2, keep_tail=keep_tail,
        tail_tracker=TailTracker(max_s=tail_max_s, quiet_s=0.3),
        session_factory=_session_factory(script)))


def test_a_turn_started_before_the_end_is_recorded_in_full():
    result = _run(LATE_TURN, keep_tail=True)
    assert result.tail["ended_by"] == "turn_end"
    assert result.output_duration_s >= 2.4, "`response.ended` 之前不能关会话"
    assert any(result.pcm), "那一轮的音频必须落盘（原先一帧都没有）"
    assert result.dropped_s == 0.0
    assert result.tail["late_turn_at_s"] is None, "输入结束前就起轮的不算迟到，哪怕音频晚到"


def test_interrupted_also_ends_the_turn():
    script = [(0.8, "response.audio.started", {"run_id": "r"}),
              (1.5, "response.interrupted", {"run_id": "r", "text": "半句"})]
    result = _run(script, keep_tail=True)
    assert result.tail["ended_by"] == "turn_end"
    assert result.tail["open_turns_at_close"] == 0


def test_a_turn_started_after_the_input_ends_is_dropped():
    """输入结束之后才起的一轮：对收尾静音的反应，不是对素材的回应——不等、不录。"""
    script = [(1.3, "response.audio.started", {"run_id": "after"}),
              (1.4, "binary", AUDIO),
              (2.0, "response.ended", {"run_id": "after", "status": "completed"})]
    result = _run(script, keep_tail=True)
    assert result.tail["late_turn_at_s"] is not None
    assert result.tail["late_dropped_s"] > 0.3
    assert not any(result.pcm)


def test_a_late_answer_to_a_question_asked_in_the_input_is_kept():
    """用户在输入里问完（0.6 s），回答在输入（1 s）放完之后才起轮：回应的是素材里那句话，照录。"""
    script = [(0.6, "input.speech.stopped", {}),
              (1.3, "response.audio.started", {"run_id": "answer"}),
              (1.4, "binary", AUDIO),
              (2.0, "response.ended", {"run_id": "answer", "status": "completed"})]
    result = _run(script, keep_tail=True)
    assert result.tail["late_turn_at_s"] is None
    assert len(result.tail["owed_turns_kept_at_s"]) == 1
    assert any(result.pcm), "回答必须落盘"


def test_without_keep_tail_the_late_turn_is_lost():
    """FDB 口径的旧行为：会话在 1.2 s 关、产物裁到 1 s，那一轮的音频全在片外。"""
    result = _run(LATE_TURN, keep_tail=False)
    assert result.tail is None
    assert not any(result.pcm)


def test_the_clock_is_armed_after_the_handshake(monkeypatch):
    """P1 回归（MOSS 这一路）：arm 在握手之后，业务事件才配得上到达戳。

    变异检验过：把 `clock.arm()` 挪回 `async with` 之前，或删掉 `on_event=clock.on_event`，
    这条用例会失败。
    """
    script = [(0.05, "response.audio.started", {"run_id": "r1"}),
              (0.10, "response.ended", {"run_id": "r1", "status": "completed"})]
    monkeypatch.setattr(module, "MossLiveSession", _session_factory(script))
    result = asyncio.run(module.run_duplex(
        CREDENTIALS, b"\x01\x00" * 3200, flush_s=0.0, chunk_ms=100))
    clock = result.event_clock
    assert clock is not None and clock.get("t0_shared") is True
    assert clock["arrival_source"] == "on_event", f"到达戳没生效：{clock}"
    assert clock["arrival_paired"] > 0
    assert clock["arrival_mismatch"] == 0
