"""Gemini Live 的 `run_duplex` 产物必须与另四家同形（复核项 P2 的第五家）。

缺的是三样：`event_clock`（事件到达戳来源与配对）、`playback`（播放欠载）、
`frames_deferred`（生成窗口内压住的帧数）。这三样不进主评分，但**五家并列读事件差值**时
它们决定「这个差值是到达时刻还是消费时刻」、以及「这一轮的停顿结论可不可信」。

零网络：假会话按墙钟放脚本事件，`on_event` 在 `yield` 之前回调（与真会话的 `_read_loop` 同序）。
"""

import asyncio
import base64
import time

import agibot.providers.gemini.live_session as module
from agibot.providers.gemini.credentials import GeminiCredentials
from agibot.providers.gemini.live_session import new_turn_state, synthesize

CREDENTIALS = GeminiCredentials(api_key="sentinel", api_host="generativelanguage.googleapis.com")

#: 第五节要用的合成脚本：与 `synthesize` 同一条路径，所以测的是真实形状而不是手写的 kind。
def _content(*parts):
    return {"serverContent": {"modelTurn": {"parts": list(parts)}}}


def _audio(seconds):
    return base64.b64encode((3000).to_bytes(2, "little") * int(seconds * 24000)).decode()


class _ScriptedSession:
    script = []
    sent = []

    def __init__(self, *args, **opts):
        self._on_event = opts.get("on_event")
        type(self).sent = []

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
        state = new_turn_state()
        while True:
            now = time.monotonic() - self._started
            while self._pending and self._pending[0][0] <= now:
                _, message = self._pending.pop(0)
                for kind, data in synthesize(message, state):
                    if self._on_event is not None:
                        self._on_event(kind, data)
                    yield kind, data
            await asyncio.sleep(0.01)


def _run(monkeypatch, script, *, frames=(), fps=2.0, input_s=1.0, keep_tail=False):
    _ScriptedSession.script = script
    monkeypatch.setattr(module, "GeminiLiveSession", _ScriptedSession)
    pcm = b"\x01\x00" * int(16000 * input_s)
    return asyncio.run(module.run_duplex(
        CREDENTIALS, pcm, frames=frames, fps=fps, flush_s=0.2, chunk_ms=100,
        keep_tail=keep_tail))


def test_the_result_carries_a_clock_and_a_playback_summary(monkeypatch):
    """`arrival_source` 必须是 `on_event`：只有它表示事件差值是**到达时刻**算出来的。"""
    result = _run(monkeypatch, [(0.1, _content({"text": "你好"})),
                                (0.2, {"serverContent": {"turnComplete": True}})])
    assert result.event_clock is not None
    assert result.event_clock["arrival_source"] == "on_event"
    assert result.event_clock["arrival_paired"] > 0
    assert result.event_clock["arrival_mismatch"] == 0
    assert result.playback is not None


def test_frames_are_not_deferred(monkeypatch):
    """本家**不压帧**：F9 那条「生成窗口内推的帧被静默丢弃」是 omni 的实测结论。
    `frames_deferred=0` 表示「一张都没压」，读的人据此才知道帧全推出去了。"""
    frames = [b"f0", b"f1", b"f2", b"f3"]
    result = _run(monkeypatch, [], frames=frames, fps=4.0)
    assert result.frames_deferred == 0
    pushed = [item[1] for item in _ScriptedSession.sent if item[0] == "frame"]
    due = [f for index, f in enumerate(frames) if index / 4.0 <= 0.9]
    assert pushed == due


def test_text_comes_from_the_transcript_and_lands_in_the_same_turn(monkeypatch):
    """**本家只出音频**（`["AUDIO","TEXT"]` 被服务端拒绝，F38），模型说的话只能读转写；
    而转写比 `turnComplete` 晚到几秒。音频与文本必须归到同一个 `response_id`，
    否则取消时只丢半边。"""
    result = _run(monkeypatch, [
        (0.1, _content({"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                       "data": _audio(0.2)}})),
        (0.15, {"serverContent": {"turnComplete": True}}),
        (0.25, {"serverContent": {"outputTranscription": {"text": "迟到", "response_id": "g1"}}}),
        (0.30, {"serverContent": {"outputTranscription": {"text": "的文本", "response_id": "g1"}}})])
    assert result.text == "迟到的文本"
    assert result.transcripts == [{"response_id": "g1", "text": "迟到的文本"}]
    assert len(result.pcm) > 0


def test_interrupt_drops_only_the_cancelled_turn(monkeypatch):
    """打断只清被取消那一轮：上一轮正常说完、尾巴还没播完的段要保留。"""
    result = _run(monkeypatch, [
        # 第一轮：正常说完，音频只发一半（另一半仍在缓冲里，没来得及播）
        (0.05, _content({"inlineData": {
            "mimeType": "audio/pcm;rate=24000", "data": _audio(0.4)}})),
        (0.10, {"serverContent": {"turnComplete": True}}),
        # 第二轮：刚开口就被打断
        (0.15, _content({"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                        "data": _audio(0.4)}})),
        (0.20, {"serverContent": {"interrupted": True}})])
    assert len(result.cancels) == 1
    assert result.cancels[0]["response_id"] == "g2"
    assert result.cancels[0]["discarded_audio_s"] > 0


def test_user_transcript_does_not_open_a_turn(monkeypatch):
    """用户转写不是「模型开口了」：它不进 `texts`，也不该多算一轮。"""
    result = _run(monkeypatch, [
        (0.05, {"serverContent": {"inputTranscription": {"text": "帮我查订单"}}}),
        (0.10, {"serverContent": {"turnComplete": True}})])
    assert result.responses == 0
    assert result.user_transcripts == [{"at_s": result.user_transcripts[0]["at_s"],
                                        "text": "帮我查订单"}]


def test_output_length_is_input_length_without_keep_tail(monkeypatch):
    """FDB 口径：输出裁到输入长度（`flush` 段只是收尾余量）。"""
    result = _run(monkeypatch, [], input_s=1.0)
    assert abs(result.output_duration_s - 1.0) < 0.05


def test_keep_tail_waits_for_the_turn_to_finish(monkeypatch):
    """`keep_tail` 下片尾才起的回答整段落盘，且 `tail.ended_by` 记下是怎么收的。"""
    result = _run(monkeypatch, [
        (0.05, _content({"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                        "data": _audio(0.2)}})),
        (0.15, {"serverContent": {"turnComplete": True}})],
        input_s=0.5, keep_tail=True)
    assert result.tail is not None
    assert result.tail["ended_by"] in ("turn_end", "cap")
    assert result.output_duration_s >= 0.5


def test_resumption_updates_do_not_pollute_the_event_stream(monkeypatch):
    """`sessionResumptionUpdate` 握手后立刻到一条、之后零星到达（F36）。它不进 `events`：
    进去了会让 `stop_cause` / `vad_compare` 的「事件组」判定多出一堆无关时刻。"""
    result = _run(monkeypatch, [
        (0.02, {"sessionResumptionUpdate": {"newHandle": "h1"}}),
        (0.05, _content({"text": "在"})),
        (0.10, {"sessionResumptionUpdate": {"newHandle": "h2"}}),
        (0.15, {"serverContent": {"turnComplete": True}})])
    assert [event["type"] for event in result.events] == [
        "response.created", "response.text.delta", "response.done"]
