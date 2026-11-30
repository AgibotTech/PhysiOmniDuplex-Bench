"""Azure GPT-Realtime 的 `run_duplex` 产物必须与另三家同形（复核项 P2）。

缺的是三样：`event_clock`（事件到达戳来源与配对）、`playback`（播放欠载）、
`frames_deferred`（生成窗口内压住的帧数，原来硬编码 0）。

这三样不进主评分，但**四家并列读事件差值**时它们决定「这个差值是到达时刻还是消费时刻」、
以及「这一轮的停顿结论可不可信」。缺了就不是同一尺度。

零网络：假会话按墙钟放脚本事件，`on_event` 在 `yield` 之前回调（与真会话的 `_read_loop` 同序）。
"""

import asyncio
import base64
import time

import agibot.providers.gpt_realtime.live_session as module
from agibot.providers.gpt_realtime.credentials import GptRealtimeCredentials

CREDENTIALS = GptRealtimeCredentials(api_key="sentinel", base_url="https://example.invalid/openai/v1")


class _ScriptedSession:
    script = []
    sent = []
    options = {}

    def __init__(self, *args, **opts):
        self._on_event = opts.get("on_event")
        type(self).sent = []
        type(self).options = dict(opts)

    async def __aenter__(self):
        self._started = time.monotonic()
        self._pending = list(type(self).script)
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        type(self).sent.append(("audio", len(pcm)))

    async def push_frame(self, image):
        type(self).sent.append(("frame", image))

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
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * 24000)).decode()


def _run(monkeypatch, script, *, frames=(), fps=2.0, input_s=1.0, **kwargs):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GptRealtimeLiveSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(
        CREDENTIALS, pcm, frames=frames, fps=fps, flush_s=0.2, chunk_ms=100, **kwargs))


def test_the_result_carries_a_clock_and_a_playback_summary(monkeypatch):
    """三样都要有，且 `arrival_source` 必须是 `on_event`——否则事件差值是消费时刻。"""
    result = _run(monkeypatch, [(0.1, "response.created", {"response": {"id": "r1"}}),
                                (0.2, "response.done", {})])
    assert result.event_clock is not None, "GPT 缺统一时钟，与另三家不同尺度"
    assert result.event_clock["arrival_source"] == "on_event"
    assert result.event_clock["arrival_paired"] > 0
    assert result.event_clock["arrival_mismatch"] == 0
    assert result.playback is not None, "GPT 缺欠载统计，「停顿不可靠」标记不出来"


def test_turn_detection_and_eagerness_reach_the_session(monkeypatch):
    """run_duplex 把 VAD 类型与 eagerness 原样交给会话；不给时是 server_vad / auto。"""
    script = [(0.1, "response.created", {"response": {"id": "r1"}}),
              (0.2, "response.done", {})]
    _run(monkeypatch, script)
    assert _ScriptedSession.options["turn_detection"] == "server_vad"
    assert _ScriptedSession.options["eagerness"] == "auto"
    _run(monkeypatch, script, turn_detection="semantic_vad", eagerness="low")
    assert _ScriptedSession.options["turn_detection"] == "semantic_vad"
    assert _ScriptedSession.options["eagerness"] == "low"


def test_frames_inside_a_generation_window_still_go_out(monkeypatch):
    """F28：这一家生成窗口内推的帧**不丢**，所以不该压帧。

    早先照抄 omni 的 F9 压帧，结果 8 帧只推出 2 张、其余永久丢失，还记成「延后」。
    omni 的 `frames_deferred` 是 `frames_sent` 的**子集**（压过但发出），这里的 0 是
    「一张都没压」——两种语义都通向「帧全发出去了」，这才是四家可比的前提。
    """
    frames = [b"f0", b"f1", b"f2", b"f3", b"f4", b"f5"]
    script = [(0.2, "response.created", {"response": {"id": "r1"}}),
              (0.7, "response.done", {})]
    result = _run(monkeypatch, script, frames=frames, fps=4.0)
    assert result.frames_deferred == 0, "这一家不该压帧（F28）"
    pushed = [item[1] for item in _ScriptedSession.sent if item[0] == "frame"]
    # 输入只有 1 s（chunk 100 ms → 最后一个 offset 是 0.9 s），4 fps 下到期的是 f0..f3；
    # f4/f5 的素材时刻在输入之外，本来就不该推。
    due = [f for index, f in enumerate(frames) if index / 4.0 <= 0.9]
    assert pushed == due, f"到期帧必须全推出；实际 {len(pushed)}/{len(due)}"


def test_a_cancelled_response_closes_the_playback_window(monkeypatch):
    """`response.done` 带 `status=cancelled` 时也要关窗口：取消之后这一轮不播了。"""
    script = [(0.1, "response.created", {"response": {"id": "r1"}}),
              (0.15, "response.output_audio.delta", {"delta": _audio(0.05)}),
              (0.2, "response.done", {"response": {"id": "r1", "status": "cancelled"}})]
    result = _run(monkeypatch, script)
    assert result.playback["max_continuous_s"] < 0.3
