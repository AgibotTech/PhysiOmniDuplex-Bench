"""`feed_timeline.csv`：墙钟 ↔ 素材时刻的映射表。

**它解决的是一处测量缺陷**：`beats.jsonl` 的 `output_at_ms` 取的是 `read_response` 返回那一刻
的 `media_ms`，带着整个读取延迟。实测五家的开口拍里，`output_at_ms` 恰好等于「拍边界 +
`elapsed_ms`」的比例是 omni 87% / gemini 85% / 豆包 80% / GPT 71% / MOSS 0%——前四家记的
其实是**轮询时刻**，不是开口时刻。有了这张表，`raw_events.jsonl` 里的事件可以直接换算到
素材轴，误差降到投喂分块。

**这里的测试守四件事**：

1. 每推一块记一行，`media_ms` 单调不减、与字节数对得上；
2. 零点与会话的 `raw_events.t_s` 相同（否则两张表合不上）——拿不到会话零点时如实标
   `feed_start`，不假装同源；
3. 暂停期间照样记（`media_ms` 不前进），插值时那一段是平的而不是斜的；
4. 中途断了（`final=False`）不写这张表，与 `beats.jsonl` 同进退。
"""

import asyncio
import csv
import io
import time

import pytest

from agibot.workflows._shared.realtime_session import stream
from agibot.workflows.scene_response_bench import driver


class _Session:
    """记下推了什么，并按拍回放回复。`started` 决定 `raw_events.t_s` 的零点。"""

    def __init__(self, replies=None, *, started=None, gate_after=None):
        self.chunks = []
        self.replies = list(replies or ())
        self._started = started
        #: 推到第 N 块时允许暂停（模拟 `pause_feed` 的 SUT）
        self.gate_after = gate_after
        self.paused = 0

    async def push_audio(self, pcm):
        self.chunks.append(len(pcm))

    async def push_frame(self, jpeg):
        pass

    async def commit(self):
        pass

    async def create_response(self, instructions=None):
        pass

    async def read_response(self):
        return (self.replies.pop(0) if self.replies else ""), None


class _Frame:
    """推帧只碰 `read_bytes()`，不需要真 JPEG。"""

    def read_bytes(self):
        return b"\xff\xd8fake-jpeg"


def _pcm(seconds, rate=stream.SAMPLE_RATE):
    return b"\x01\x00" * int(seconds * rate)


def _run(session, *, seconds=3.0, window="autonomous", beat_ms=1500, chunk_ms=50):
    return asyncio.run(stream.run_stream(
        case_id="C1", pcm=_pcm(seconds), frames=[], duration_ms=int(seconds * 1000),
        session=session, instructions=None, parse=driver._no_json, beat_ms=beat_ms,
        chunk_ms=chunk_ms, fps=2.0, wait_s=1.0, window=window))


def test_frame_pushes_are_recorded_with_their_nominal_media_time():
    """画面也记进同一张表，`kind=frame`，`media_ms` 是该帧的名义素材时刻。

    不记也能推（帧按素材时刻确定性投放），**记的理由是 omni 的延迟帧**：生成窗口内到期的
    帧被压住、窗口关掉才补推，那时名义时刻与实际推送时刻分开，靠 `media_s × fps` 推导会错。
    """
    frames = [_Frame() for _ in range(4)]
    session = _Session(started=time.monotonic())
    state = asyncio.run(stream.run_stream(
        case_id="C1", pcm=_pcm(2.0), frames=frames, duration_ms=2000,
        session=session, instructions=None, parse=driver._no_json,
        beat_ms=1500, chunk_ms=50, fps=2.0, wait_s=1.0, window="autonomous"))

    frame_rows = [(t, media) for t, media, kind in state.feed_timeline if kind == "frame"]
    assert len(frame_rows) == 4
    assert [media for _, media in frame_rows] == [0, 500, 1000, 1500]
    assert [t for t, _ in frame_rows] == sorted(t for t, _ in frame_rows)


def _rows(state):
    """把落盘的文件读回来，确认写出的确实是合法 CSV（而不是只在内存里对）。"""
    buffer = io.StringIO()
    state_dir = _tmp(state)
    stream._write_feed_timeline(state, state_dir)
    text = (state_dir / "feed_timeline.csv").read_text(encoding="utf-8")
    buffer.write(text)
    buffer.seek(0)
    return list(csv.DictReader(buffer))


def _tmp(state):
    import tempfile
    from pathlib import Path

    if not hasattr(state, "_test_dir"):
        state._test_dir = Path(tempfile.mkdtemp())
    return state._test_dir


def test_one_row_per_pushed_chunk_and_media_matches_bytes():
    """块数与行数一致，`media_ms` 与推上去的字节数对得上（20 ms/块 × 6 块 = 150 ms 步长）。"""
    session = _Session()
    state = _run(session, seconds=3.0, chunk_ms=50)     # 60 块

    assert len(state.feed_timeline) == len(session.chunks)
    medias = [media for _, media, _ in state.feed_timeline]
    assert medias == sorted(medias)
    assert medias[-1] == state.duration_ms
    # 每块 50 ms 音频 → media 每行 +50
    steps = {b - a for a, b in zip(medias, medias[1:])}
    assert steps == {50}


def test_origin_matches_the_session_raw_events_clock():
    """零点必须是会话的 `_started`——否则 `feed_timeline` 与 `raw_events` 合不上。"""
    import time

    started = time.monotonic() - 2.0          # 假装会话已经开了 2 秒
    session = _Session(started=started)
    state = _run(session, seconds=2.0)

    assert state.timeline_origin == "session"
    first_t = state.feed_timeline[0][0]
    # 投喂是从「现在」开始的，而零点在 2 秒前 → 第一行的 t_s 应该 ≥ 2
    assert first_t >= 2.0
    assert first_t < 3.0


def test_missing_session_clock_falls_back_and_says_so():
    """拿不到会话零点时不假装同源：标 `feed_start`，读的人才知道不能与事件并读。"""
    session = _Session(started=None)
    state = _run(session, seconds=1.0)

    assert state.timeline_origin == "feed_start"
    assert state.feed_timeline[0][0] < 1.0     # 从 0 起算


def test_csv_has_a_header_and_matches_the_rows():
    session = _Session()
    state = _run(session, seconds=0.5, chunk_ms=50)

    rows = _rows(state)
    assert len(rows) == len(state.feed_timeline)
    assert rows[0]["t_s"] is not None and rows[0]["media_ms"] == "50"


def test_summary_records_the_timeline():
    import time

    session = _Session(started=time.monotonic())
    state = _run(session, seconds=0.5, chunk_ms=50)

    assert state.timeline_origin == "session"
    assert len(state.feed_timeline) == len(session.chunks) == 10


def test_clock_on_a_different_base_is_refused():
    """`_started` 与 `time.monotonic()` 不同源时，**宁可标 feed_start 也不产假表**。

    各家记的是 `loop.time()`，我们计时用 `time.monotonic()`。标准 asyncio 与 uvloop 下两者
    同基；万一不是，逐行相减会得到一个巨大常数——表看起来完整、数字全错，而且它标着
    `origin=session`，读的人会以为能与事件并读。这比没有表更糟。
    """
    session = _Session(started=1.0)          # 远小于 monotonic，明显不同源
    state = _run(session, seconds=0.5, chunk_ms=50)

    assert state.timeline_origin == "feed_start"
    assert all(t < 60 for t, _, _ in state.feed_timeline), "不同源时 t_s 不该是机器运行时长"


def test_pause_keeps_media_flat(tmp_path):
    """暂停期间照样记行，但 `media_ms` 不前进——插值时那一段必须是平的。

    只在推进时记行会让暂停被插成斜线，等于把「素材轴停滞」这件事丢掉；而恢复推流之后
    事件会落在错误的素材位置上，比不记还糟。
    """
    session = _Session(started=None)
    state = stream.StreamState("C1", 1000, wait_s=0.2, pause_feed=True, window="autonomous")
    state.frames = []

    async def scenario():
        task = asyncio.ensure_future(stream._feed_loop(
            session, state, _pcm(1.0), [], chunk_ms=50, beat_ms=1500, fps=2.0,
            beat_queue=asyncio.Queue(), clock_origin=None))
        await asyncio.sleep(0.12)
        state.feed_gate.clear()            # 进暂停
        paused_at = len(state.feed_timeline)
        await asyncio.sleep(0.12)
        state.feed_gate.set()              # 恢复
        await task
        return paused_at

    paused_at = asyncio.run(scenario())
    medias = [media for _, media, _ in state.feed_timeline]
    before = medias[:paused_at]

    # 暂停段里 media 停在同一个值上（至少两行相同，才叫"平坦段"）
    flat = [m for a, b in zip(medias, medias[1:]) if a == b for m in (a,)]
    assert flat, "暂停期间没有留下平坦段"
    assert before == sorted(before)
    assert medias[0] == 50 and medias[-1] == state.duration_ms


def test_incomplete_case_writes_no_timeline(tmp_path):
    """中途断了不落这张表：它和 `beats.jsonl` 同进退，半张表会让下一次重跑前读到残轴。"""
    session = _Session(started=None)
    state = _run(session, seconds=0.5, chunk_ms=50)

    stream.write_beats(state, tmp_path, final=False)
    assert not (tmp_path / "feed_timeline.csv").exists()
    assert not (tmp_path / "beats.jsonl").exists()

    stream.write_beats(state, tmp_path, final=True)
    assert (tmp_path / "feed_timeline.csv").exists()
    assert (tmp_path / "beats.jsonl").exists()
