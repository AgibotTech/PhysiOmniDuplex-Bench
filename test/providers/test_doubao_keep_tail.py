"""豆包 `run_duplex(keep_tail=True)`：片尾才开口的回答要等到它说完（零网络：假会话）。"""

import asyncio
import base64
import time

import agibot.providers.doubao.live_session as module
from agibot.providers.doubao.credentials import DoubaoCredentials
from agibot.providers.turn_tail import TailTracker


class _ScriptedSession:
    """按墙钟吐出脚本里的事件；音频与帧只记数。"""

    script = []

    def __init__(self, *args, **kwargs):
        self.pushed = 0
        # `on_event` 必须留着并真的回调，否则「到达戳」这条路径测不到
        self._on_event = kwargs.get("on_event")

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


def _audio(seconds):
    # 幅度 3000：真实语音远高于「有声」门限 64；用 16 这种近静音会被当成静默段
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * 24000)).decode()


SCRIPT = [
    (0.6, "response.created", {"question_id": "q1"}),
    (0.65, "response.output_audio.started", {"response_id": "r1"}),
    (0.7, "response.output_audio.delta", {"delta": _audio(0.8)}),
    (1.8, "response.done", {}),
]


def _run(monkeypatch, *, keep_tail, script=SCRIPT, tail_max_s=3.0, quiet_s=0.3):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "DoubaoDuplexSession", _ScriptedSession)
    pcm = b"\x01\x00" * 16000          # 1 s 输入
    return asyncio.run(module.run_duplex(
        DoubaoCredentials(api_key="k", endpoint="wss://doubao.invalid/seedrealtime"), pcm, model="1.3.0.0", flush_s=0.2,
        commit_after_input=False, keep_tail=keep_tail,
        tail_tracker=TailTracker(max_s=tail_max_s, quiet_s=quiet_s)))


def test_keep_tail_waits_for_response_done_and_keeps_the_audio(monkeypatch):
    result = _run(monkeypatch, keep_tail=True)
    assert result.tail["ended_by"] == "turn_end"
    assert result.output_duration_s >= 1.8, "`response.done` 之前不能关"
    assert result.output_duration_s < 3.0
    assert result.dropped_s == 0.0


def test_keep_tail_closes_on_cancel_too(monkeypatch):
    script = [(0.6, "response.created", {"question_id": "q1"}),
              (1.5, "response.canceled", {"question_id": "q1"})]
    result = _run(monkeypatch, keep_tail=True, script=script)
    assert result.tail["ended_by"] == "turn_end"
    assert result.tail["open_turns_at_close"] == 0


def test_keep_tail_cap_is_recorded(monkeypatch):
    script = [(0.6, "response.created", {"question_id": "q1"})]
    result = _run(monkeypatch, keep_tail=True, script=script, tail_max_s=1.0)
    assert result.tail["ended_by"] == "cap"


def test_default_stays_cut_to_input_length(monkeypatch):
    result = _run(monkeypatch, keep_tail=False)
    assert result.tail is None
    assert abs(result.output_duration_s - 1.0) <= 0.03


def test_keep_tail_plays_out_a_burst_that_outruns_real_time(monkeypatch):
    """豆包下行成串到达（实测某秒内到 8.4 s 内容）：`response.done` 到了，写游标还没写完。"""
    script = [(0.3, "response.created", {"question_id": "q1"}),
              (0.35, "response.output_audio.delta", {"delta": _audio(2.0)}),
              (0.4, "response.done", {})]
    result = _run(monkeypatch, keep_tail=True, script=script, tail_max_s=5.0)
    assert result.tail["ended_by"] == "turn_end"
    assert result.output_duration_s >= 2.3
    assert result.dropped_s == 0.0
    assert result.tail["late_turn_at_s"] is None, "输入结束前起的一轮整段保留"


def test_a_turn_raised_after_the_input_ends_is_not_recorded(monkeypatch):
    """输入结束时那一次 commit 催出来的一轮：不是对素材的回应，不等它、它的音频不进模型轨。"""
    script = [(1.5, "response.created", {"question_id": "q2"}),
              (1.55, "response.output_audio.delta", {"delta": _audio(0.6)}),
              (2.4, "response.done", {})]
    # 静默窗口拉长到 0.6 s：会话在 1.8 s 才会自然收，1.5 s 起的那一轮落在收尾期间
    result = _run(monkeypatch, keep_tail=True, script=script, tail_max_s=5.0, quiet_s=0.6)
    assert result.tail["ended_by"] == "turn_end"
    assert result.tail["late_turn_at_s"] is not None
    assert result.tail["late_dropped_s"] > 0.5
    assert not any(result.pcm), "那一轮的音频一帧都不该落盘"
