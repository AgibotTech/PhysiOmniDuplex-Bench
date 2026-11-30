"""`run_duplex`（全双工评测的整条音轨驱动）的时序与产物（零网络：`session_factory` 换成按墙钟
放事件的假会话）。

推帧要验的三条，都以官方文档为准（Qwen Omni Realtime 官方文档）：

1. **音必须先于图**：同一批里出现的第一条上行不能是图像（F2）；
2. **到点就发**：帧按 `i / fps` 的名义素材时刻正常推，生成窗口内也照发——文档只说图片
   进缓冲、随 commit 提交，没有「窗口内丢帧」的说明；
3. **`frames_deferred` 恒 0**：不压帧；每张到期的帧只发一次。

另外验：收尾（`keep_tail`）、文本/用户转写的归档、服务端中途报错不能被吞成"模型没说话"。
"""

import asyncio
import base64
import time

import pytest

from agibot.providers.omni import OmniCredentials, OmniLiveError, run_duplex
from agibot.providers.omni import live_session as module
from agibot.providers.turn_tail import TailTracker

CREDENTIALS = OmniCredentials(api_key="k", api_host="example.invalid")


class _FakeSession:
    """站在 `OmniLiveSession` 的位置：上行记账成与协议同名的条目，下行按墙钟放脚本事件。

    **下行必须真的按时间等**：整条 `capture()` 靠墙钟写游标，假会话若在同一毫秒里放完全部事件，
    事件时刻与音频/帧的到达顺序就测不出来。
    """

    def __init__(self, sent, script, started, on_event=None):
        self._sent = sent
        self._script = sorted(script, key=lambda item: item[0])
        self._started = started
        #: 真会话在 `_read_loop` 里入队前回调它（`EventClock.on_event`）。假会话必须同样在
        #: `yield` 之前回调，否则「到达戳」这条路径永远测不到——测出来的是假的 `consumer`。
        self._on_event = on_event
        #: 与服务端一致的「本提交内已有音频」标记：`push_audio` 置 1，
        #: 收到 `input_audio_buffer.committed` 清零。`feed()` 用它决定帧能不能推。
        self.audio_since_commit = 0

    async def __aenter__(self):
        # 真会话在 `__aenter__` 里就跑 `_await("session.created"/"session.updated")`，
        # `on_event` 在那时已经被回调过。假会话必须复现这一点——否则「arm 在握手之后」
        # 这条没人能测到（把它挪回握手之前，测试照样全绿）。
        for kind in ("session.created", "session.updated"):
            if self._on_event is not None:
                self._on_event(kind, {"type": kind})
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        self.audio_since_commit = 1
        self._sent.append({"type": "input_audio_buffer.append"})

    async def push_frame(self, jpeg):
        self._sent.append({"type": "input_image_buffer.append",
                           "image": base64.b64encode(jpeg).decode()})

    async def events(self):
        while self._script:
            at, event = self._script[0]
            delay = at - (time.monotonic() - self._started["at"])
            if delay > 0:
                await asyncio.sleep(delay)
            self._script.pop(0)
            if event["type"] == "input_audio_buffer.committed":
                self.audio_since_commit = 0
            if self._on_event is not None:
                self._on_event(event["type"], event)
            yield event["type"], event
        await asyncio.sleep(3600)  # 脚本放完：像真连接一样静默，直到被取消
        yield "closed", {}


def _speech_pcm(seconds=1.0, rate=16000):
    return b"\x01\x00" * int(seconds * rate)


def _run(script, pcm=None, frames=(), fps=2.0, **kwargs):
    sent = []
    started = {"at": None}
    kwargs.setdefault("chunk_ms", 100)
    kwargs.setdefault("flush_s", 0.0)

    def factory(*args, **options):
        started["at"] = time.monotonic()
        return _FakeSession(sent, script, started, on_event=options.get("on_event"))

    async def go():
        return await run_duplex(CREDENTIALS, pcm if pcm is not None else _speech_pcm(),
                                frames=frames, fps=fps, session_factory=factory, **kwargs)

    return asyncio.run(go()), sent


def _images(sent):
    return [item for item in sent if item["type"] == "input_image_buffer.append"]


def _audio(seconds, rate=24000):
    return {"type": "response.audio.delta",
            "delta": base64.b64encode((3000).to_bytes(2, "little") * int(seconds * rate)).decode()}


def _created(response_id="r1"):
    return {"type": "response.created", "response": {"id": response_id}}


def test_turn_detection_reaches_the_session_factory():
    """run_duplex 把 turn_detection 原样交给会话；不给时仍是 server_vad。"""
    seen = {}
    started = {"at": None}

    def factory(*args, **options):
        seen.update(options)
        started["at"] = time.monotonic()
        return _FakeSession([], [], started, on_event=options.get("on_event"))

    async def go(**kwargs):
        return await run_duplex(CREDENTIALS, _speech_pcm(), chunk_ms=100, flush_s=0.0,
                                session_factory=factory, **kwargs)

    asyncio.run(go())
    assert seen["turn_detection"] == "server_vad"
    asyncio.run(go(turn_detection="semantic_vad_ec"))
    assert seen["turn_detection"] == "semantic_vad_ec"


def test_frames_are_never_sent_before_audio():
    """F2：图像先于音频会被上游拒绝。第一条上行必须是音频。"""
    _, sent = _run([], frames=[b"jpeg-a", b"jpeg-b", b"jpeg-c"])
    assert sent, "应当有上行消息"
    assert sent[0]["type"] == "input_audio_buffer.append", f"第一条是 {sent[0]['type']}"


def test_frames_inside_a_generation_window_are_sent_normally():
    """按文档正常推：生成窗口内到期的帧也照发，不压、不丢。

    文档只说图片进图像缓冲区、随 `input_audio_buffer.commit` 提交；没有「窗口内推帧被丢弃」
    的说明。所以 0.2–0.7 s 窗口内到期的 f2 必须在发出列表里。
    """
    frames = [b"f0", b"f1", b"f2", b"f3", b"f4", b"f5"]
    # 0.2 s 起轮次、0.7 s 收尾
    script = [(0.2, _created()), (0.7, {"type": "response.done"})]
    result, sent = _run(script, frames=frames, fps=4.0)

    images = {base64.b64decode(item["image"]) for item in _images(sent)}
    assert b"f2" in images, "生成窗口内到期的帧也要正常发出"
    assert result.frames_deferred == 0, "不压帧，deferred 必须恒 0"
    assert result.frames_sent >= 2


def test_no_frames_means_zero_counters_and_no_image_messages():
    """纯音频（FDB 的旧口径）时不该凭空多出图像消息，计数也要是 0。"""
    result, sent = _run([])
    assert result.frames_sent == 0
    assert result.frames_deferred == 0
    assert not _images(sent)


def test_frame_payload_is_the_jpeg_bytes_verbatim():
    frame = b"\xff\xd8jpeg-body\xff\xd9"
    _, sent = _run([], frames=[frame], fps=8.0)
    assert _images(sent), "1 s 素材 + 8 fps 至少该发出第一张"
    assert base64.b64decode(_images(sent)[0]["image"]) == frame


def test_frames_may_be_paths(tmp_path):
    path = tmp_path / "f.jpg"
    path.write_bytes(b"\xff\xd8path")
    _, sent = _run([], frames=[path], fps=8.0)
    assert base64.b64decode(_images(sent)[0]["image"]) == b"\xff\xd8path"


def test_frames_not_yet_due_are_not_sent():
    """帧按 `i / fps` 排时刻：一张 2 fps 的第 5 帧在 2.5 s 才到期，1 s 素材里不该发它。"""
    _, sent = _run([], frames=[b"f0", b"f1", b"f2", b"f3", b"f4", b"f5"], fps=2.0)
    assert 1 <= len(_images(sent)) <= 3, f"1 s @ 2 fps 只该发前 2~3 帧，实际 {len(_images(sent))}"


def test_each_due_frame_is_sent_exactly_once():
    """窗口跨满整段素材时，每张到期的帧仍然只发一次（不压、不重复）。"""
    frames = [b"f%d" % index for index in range(8)]
    # 0.1 s 开窗、0.9 s 关窗：8 fps 下 1 s 素材里到期的 8 张都要正常发出
    script = [(0.1, _created("r")), (0.9, {"type": "response.done"})]
    result, sent = _run(script, frames=frames, fps=8.0)
    images = [base64.b64decode(item["image"]) for item in _images(sent)]
    assert len(images) == len(set(images)) == 8, (
        f"每张到期帧只该发一次，实际 {len(images)} 条、去重后 {len(set(images))} 张")
    assert result.frames_sent == 8
    assert result.frames_deferred == 0


def _tail(max_s=3.0):
    return {"keep_tail": True, "tail_tracker": TailTracker(max_s=max_s, quiet_s=0.3)}


def test_keep_tail_waits_for_a_turn_that_ends_after_the_input():
    """片尾开口的回答：输入 1 s，0.8 s 起轮、1.6 s 才 `response.done`——要等到它说完，
    并且模型轨不裁到输入长度（原先这一段整段落在 `dropped_s` 里）。"""
    script = [(0.8, _created()), (0.85, _audio(0.6)), (1.6, {"type": "response.done"})]
    result, sent = _run(script, **_tail())
    assert result.tail["ended_by"] == "turn_end"
    assert result.tail["open_turns_at_close"] == 0
    assert result.output_duration_s >= 1.6, "说完之前不能关；产物要盖住整段回答"
    assert result.output_duration_s < 3.0, "说完之后不该一直等到上限"
    assert result.dropped_s == 0.0
    assert len([item for item in sent if item["type"] == "input_audio_buffer.append"]) > 10, \
        "收尾期间要接着推静音，server_vad 才判得出用户停了"


def test_keep_tail_hits_the_cap_when_the_turn_never_ends():
    result, _ = _run([(0.5, _created())], **_tail(max_s=1.0))
    assert result.tail["ended_by"] == "cap"
    assert result.tail["open_turns_at_close"] == 1


def test_keep_tail_plays_out_audio_that_arrived_faster_than_real_time():
    """omni 生成快于播放：0.3 s 内收到 2 s 音频、`response.done` 早到。结束事件到了不等于
    说完——要等写游标把压着的音频写完（实测 33 s 输入结束时压着 29.5 s 没播）。"""
    script = [(0.2, _created()), (0.25, _audio(2.0)), (0.3, {"type": "response.done"})]
    result, _ = _run(script, **_tail(max_s=5.0))
    assert result.tail["ended_by"] == "turn_end"
    assert result.output_duration_s >= 2.2, "2 s 音频从 0.25 s 起播，至少要写到 2.25 s"
    assert result.dropped_s == 0.0


def test_without_keep_tail_the_track_is_cut_to_the_input_length():
    """FDB 口径不变：默认仍裁到输入长度，`tail` 为 None。"""
    script = [(0.8, _created()), (0.85, _audio(0.6)), (1.6, {"type": "response.done"})]
    result, _ = _run(script)
    assert result.tail is None
    # 写游标按 30 ms 一拍落盘，1 s 输入是 33 拍 = 0.99 s：误差在一拍之内
    assert abs(result.output_duration_s - 1.0) <= 0.03
    assert result.dropped_s > 0, "FDB 口径下片尾那段回答就是被裁掉的部分"


def test_the_output_is_24k_mono_and_time_aligned_to_the_input():
    """音频落在**到达时刻**对应的位置，不是首尾相接：0.5 s 才到的音频，前 0.5 s 必须是静音。"""
    result, _ = _run([(0.5, _audio(0.3))])
    assert result.sample_rate == 24000
    lead = result.pcm[: int(0.45 * 24000) * 2]
    assert lead == b"\x00" * len(lead), "音频到达之前的轨必须是静音"
    assert any(result.pcm[int(0.5 * 24000) * 2:]), "到达之后应当有声音"


def test_text_deltas_are_joined_per_response_in_arrival_order():
    script = [
        (0.1, _created("r1")),
        (0.15, {"type": "response.audio_transcript.delta", "delta": "你好，", "response_id": "r1"}),
        (0.2, {"type": "response.audio_transcript.delta", "delta": "请问", "response_id": "r1"}),
        (0.3, {"type": "response.done"}),
        (0.4, _created("r2")),
        # 没带 response_id 的 delta 归到最近一次 response.created 的那一轮，文本不能丢
        (0.45, {"type": "response.audio_transcript.delta", "delta": "还有吗"}),
    ]
    result, _ = _run(script)
    assert result.responses == 2
    assert result.text == "你好，请问还有吗"
    assert result.transcripts == [{"response_id": "r1", "text": "你好，请问"},
                                  {"response_id": "r2", "text": "还有吗"}]


def test_user_transcripts_keep_their_arrival_time():
    script = [(0.3, {"type": "conversation.item.input_audio_transcription.completed",
                     "transcript": "帮我点一杯咖啡"})]
    result, _ = _run(script)
    assert [item["text"] for item in result.user_transcripts] == ["帮我点一杯咖啡"]
    assert 0.2 <= result.user_transcripts[0]["at_s"] <= 0.6


def test_events_keep_timing_but_not_the_audio_bytes():
    script = [(0.1, _created()), (0.15, _audio(0.1)), (0.2, {"type": "response.done"})]
    result, _ = _run(script)
    kinds = [item["type"] for item in result.events]
    assert kinds == ["response.created", "response.done"], "音频块不进事件证据（它在 output.wav 里）"
    assert all("at_s" in item for item in result.events)


def test_a_server_error_mid_run_is_raised_not_swallowed_into_silence():
    """服务端中途报错（配额、参数、鉴权）若被记成"模型没说话"，故障就写进了评测数据。"""
    script = [(0.2, {"type": "error", "error": {"type": "rate_limit", "message": "too fast"}})]
    with pytest.raises(OmniLiveError) as caught:
        _run(script)
    assert caught.value.code == "rate_limit"


def test_a_frame_rejected_at_a_commit_boundary_is_dropped_not_fatal():
    """F2 残余：帧落到服务端刚提交过的空缓冲里，只丢这一帧，整场继续。

    服务端 VAD 自己提交时不会等客户端；`speech_stopped` 挂起能挡掉大部分，仍有在途帧
    会撞上。把它当故障会让整场失败、丢掉全部音频证据，所以按丢帧记账。
    """
    script = [
        (0.1, _created("r1")),
        (0.2, {"type": "error",
               "error": {"type": "invalid_request",
                         "message": "Error append image before append audio."}}),
        (0.6, {"type": "response.done"}),
    ]
    result, sent = _run(script, frames=[b"f0", b"f1", b"f2", b"f3"], fps=4.0)
    assert result.frames_rejected == 1
    assert result.frames_sent == len(_images(sent)) - 1, "被拒的帧不能算进 frames_sent"
    assert result.responses == 1, "丢一帧不影响后面的回复"


def test_playback_lead_is_measured_but_is_not_underrun():
    """回复窗口内一直没有音频 → 记首包等待与空轮，不记欠载。

    首包等待属于首响延迟；下游判「停顿/停口」看的是第一块音频**之后**的中途空洞。
    """
    script = [(0.1, _created("r1")), (0.4, {"type": "response.done"})]
    result, _ = _run(script)
    playback = result.playback
    assert playback is not None, "结构必须有，「测了是 0」与「没测」是两件事"
    assert playback["underrun_s"] == 0.0
    assert playback["episodes"] == 0
    assert playback["lead_s"] == pytest.approx(0.3, abs=0.05), \
        "窗口开了 0.3 s 而一个音频块都没到，这是首包等待"
    assert playback["lead_max_s"] == pytest.approx(0.3, abs=0.05)
    assert playback["empty_turns"] == 1
    assert playback["basis"] == "mid_turn_gap"
    assert playback["tick_ms"] == 30.0


def test_playback_underrun_counts_a_hole_after_the_first_audio():
    """第一块音频之后缓冲空了一段，才叫欠载。"""
    script = [(0.1, _created("r1")), (0.12, _audio(0.03)),
              (0.45, {"type": "response.done"})]
    result, _ = _run(script)
    playback = result.playback
    assert playback["underrun_s"] > 0.2
    assert playback["lead_s"] < 0.1
    assert playback["empty_turns"] == 0


def test_playback_is_zero_when_audio_keeps_up():
    """音频按播放速度到达时不该记欠载——否则每个正常样本都会被标成「不可靠」。"""
    script = [(0.1, _created("r1")), (0.15, _audio(0.6)), (0.8, {"type": "response.done"})]
    result, _ = _run(script)
    assert result.playback["max_continuous_s"] < 0.3


def test_the_clock_is_armed_after_the_handshake_so_arrivals_pair():
    """P1 回归：`arm()` 必须在握手之后。

    在握手之前 arm 的话，`session.created` / `session.updated` 会留在 `_arrivals` 队首，
    `take()` 按设计不动队列，于是**后面每条业务事件都配不上**——实测 572 份产物
    `arrival_source` 全是 `consumer`、mismatch 累计 10.6 万。
    """
    script = [(0.1, _created("r1")), (0.2, {"type": "response.done"})]
    result, _ = _run(script)
    clock = result.event_clock
    assert clock["arrival_source"] == "on_event", (
        f"到达戳没生效，事件差值仍是消费时刻：{clock}")
    assert clock["arrival_paired"] > 0
    assert clock["arrival_mismatch"] == 0
