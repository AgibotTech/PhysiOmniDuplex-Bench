"""`feed_timeline`：fdb 线的墙钟 ↔ 上行素材位置映射。

**为什么 fdb 也要这张表**：它的输出音轨是墙钟写游标（`capture()` 第 k 帧落在
`clock.t0 + k*tick`），所以「音轨时刻 ↔ 事件时刻」本来是恒等式。但那建立在**投喂严格按计划
走**这个前提上——实测投喂会落后再成串补推，落差值到过 1.5 s。于是「某个事件到达时素材推到了
第几秒」只能反查，不能靠算术假设。

**守四件事**：

1. 零点与会话 `clock.t0` 相同（否则与 `events[].at_s` 合不上）；
2. 没设零点时**静默跳过**——宁可少记，也不要记出一张对不上事件的表；
3. 每推一块记一行，`media_ms` 单调不减、末值是输入长度；
4. 落盘是带表头的合法 CSV。
"""

import asyncio
import csv
import io
import time

from agibot.providers.feed_timeline import FeedTimeline, write_feed_timeline
from agibot.providers.omni import OmniCredentials, run_duplex

CREDENTIALS = OmniCredentials(api_key="k", api_host="example.invalid")


class _FakeSession:
    """够 `run_duplex` 跑完的最小声表面。下行永远静默（本测试只看上行记录）。"""

    def __init__(self, sent, on_event=None):
        self._sent = sent
        self._on_event = on_event
        #: 与真会话同义的「本提交内已有音频」标记（`push_audio` 置 1）。`run_duplex` 的
        #: 推帧循环读它决定帧能不能推；下行永远静默，所以不会被 committed 清零。
        self.audio_since_commit = 0

    async def __aenter__(self):
        for kind in ("session.created", "session.updated"):
            if self._on_event is not None:
                self._on_event(kind, {"type": kind})
        return self

    async def __aexit__(self, *exc):
        return False

    async def push_audio(self, pcm):
        self.audio_since_commit = 1
        self._sent.append(len(pcm))

    async def push_frame(self, jpeg):
        pass

    async def events(self):
        await asyncio.sleep(3600)
        yield "closed", {}


def _run(**kwargs):
    sent = []

    def factory(*args, **options):
        return _FakeSession(sent, on_event=options.get("on_event"))

    async def go():
        return await run_duplex(CREDENTIALS, b"\x01\x00" * 16000, fps=2.0,
                                chunk_ms=100, flush_s=0.0, session_factory=factory, **kwargs)

    return asyncio.run(go()), sent


def test_mark_is_ignored_until_the_origin_is_set():
    """没设零点就不记。记出来的 `t_s` 会是个巨大常数，看起来完整、数字全错。"""
    timeline = FeedTimeline()
    timeline.mark(100)
    assert timeline.rows == []

    timeline.set_origin(time.monotonic())
    timeline.mark(200)
    assert len(timeline.rows) == 1


def test_rows_are_relative_to_the_origin():
    timeline = FeedTimeline()
    origin = time.monotonic() - 5.0
    timeline.set_origin(origin)
    timeline.mark(100)

    t_s, media_ms, kind = timeline.rows[0]
    assert 5.0 <= t_s < 6.0          # 相对 5 秒前那个零点，不是机器运行时长
    assert media_ms == 100


def test_run_duplex_records_one_row_per_chunk():
    timeline = FeedTimeline()
    _result, sent = _run(feed_timeline=timeline)

    assert timeline.origin is not None
    assert len(timeline.rows) == len(sent)          # 一块一行
    medias = [media for _, media, _ in timeline.rows]
    assert medias == sorted(medias)                 # 单调不减
    assert medias[-1] == 1000                       # 1 s 素材，末值 = 输入长度
    assert timeline.rows[0][0] < 5.0                # 相对 clock.t0，不是机器运行时长


def test_frame_pushes_are_recorded(tmp_path):
    """画面也进同一张表，`kind=frame`，`media_ms` = 该帧的名义素材时刻。

    fdb 线同样需要它：omni 会把生成窗口内到期的帧压住、窗口关掉才补推，那时名义时刻与
    实际推送时刻分开。记下来后「事件到达时屏幕上是哪一帧」可以直接查，不依赖推导。
    """
    timeline = FeedTimeline()
    _result, sent = _run(feed_timeline=timeline,
                         frames=(b"\xff\xd8a", b"\xff\xd8b", b"\xff\xd8c"))

    frame_rows = [(t, media) for t, media, kind in timeline.rows if kind == "frame"]
    assert frame_rows, "推了帧却没记进时间轴"
    medias = [media for _, media in frame_rows]
    # 帧按 `index / fps` 到期；1 s 素材在 fps=2 下只有前两张确定到期，
    # 第三张卡在块边界上（不同家按块起点/块末尾判，差一块就不过线）。只钉前两张。
    assert medias[:2] == [0, 500]
    assert medias == sorted(medias)
    assert [t for t, _ in frame_rows] == sorted(t for t, _ in frame_rows)


def test_without_a_recorder_nothing_breaks():
    """不传记录器时照常跑——它是可选产物，不该改变任何既有行为。"""
    result, sent = _run()
    assert result.input_duration_s == 1.0
    assert sent


def test_csv_round_trips(tmp_path):
    rows = [(0.0, 100), (0.101, 200), (0.201, 300)]
    path = write_feed_timeline(rows, tmp_path / "feed_timeline.csv")

    reader = csv.DictReader(io.StringIO(path.read_text(encoding="utf-8")))
    parsed = [(float(r["t_s"]), int(r["media_ms"])) for r in reader]
    assert parsed == rows


def test_write_creates_parent_dirs(tmp_path):
    dest = tmp_path / "a" / "b" / "feed_timeline.csv"
    FeedTimeline().write(dest)
    assert dest.read_text(encoding="utf-8") == "t_s,media_ms,kind\n"
