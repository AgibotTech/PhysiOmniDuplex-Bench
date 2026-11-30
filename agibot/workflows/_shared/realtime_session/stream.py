"""逐拍驱动：按真实时间推音频与帧，每拍到点收口一次，取回模型的 JSON。

**时序模型**（不放缩，素材就是真实时间）：

```
素材时间轴 ──► 每 chunk_ms 推一块音频；帧到点插入（同一 tick 内先音后帧）
              每 beat_ms 收口一次：commit → response.create(instructions=…) → 读到 response.done
```

与 `workflows/multimodal_benchmark/harness/driver.py` 的 `stream` 模式同源（那边已经解掉两个
协议坑，这里照同一条纪律，不 import 那条 workflow——C14），但**只保留本任务要的那部分**：
没有 `recap` 收尾拍、没有 `single` 整段模式、没有 `duplex` 自定轮次，因此少了一半分支。

三条约束：

1. **音必须先于图**。上游对"本次 commit 内的第一张图之前没有音频"直接报
   `Error append image before append audio`，所以 `push_audio` 与 `push_frame` 共用一个锁。
2. **帧按名义素材时刻正常推**。官方文档（`qwen3.8-omni-flash-realtime-docs/06-输入输出与音色.md`
   §2、`raw/api/client-events.md`）只说图片进图像缓冲区、随 `input_audio_buffer.commit`
   一起提交，**没有**"生成窗口内推帧会被丢弃"的说明；旧 F9 探针是行为观察，不足以据此压帧。
   所以不再排队补推，`frames_deferred` 恒 0。
3. **一拍的产物是原子的**。被测系统是概率性的，从第 N 拍接着跑与从头跑到第 N 拍状态不同，
   所以中途失败整场重跑，不逐拍续跑。

`chunk_ms` 默认 **20**：这是豆包网关写明的分片节奏，也是本任务与全双工任务对齐的那一项。
"""

import asyncio
import functools
import json
import time
from pathlib import Path

SAMPLE_RATE = 16000
DEFAULT_BEAT_MS = 3000
DEFAULT_CHUNK_MS = 20


class Beat:
    """一拍。`parsed` 是模型输出解析出的对象；解析不了一律 None，**不猜**。

    `tool_calls` 是原始 `response.function_call_arguments.done` 的 `items`（走工具通道时
    才非空）。两份都留：`parsed` 是摊平后的结果供判据读，`tool_calls` 是证据供复核。
    """

    __slots__ = ("index", "media_start_ms", "media_end_ms", "frames", "text", "parsed",
                 "transcript", "error", "audio_bytes", "skipped_reason", "elapsed_ms",
                 "tool_calls", "diagnostics", "output_at_ms")

    def __init__(self, index, media_start_ms):
        self.index = index
        self.media_start_ms = media_start_ms
        self.media_end_ms = media_start_ms
        self.frames = []
        self.text = ""
        self.parsed = None
        self.transcript = None
        self.error = None
        self.audio_bytes = 0
        self.skipped_reason = None
        self.elapsed_ms = None
        self.tool_calls = []
        # SUT 自报的时序诊断（豆包：`{fc_latency_s, quiet_s, event_types, tts_started}`）。
        # 空拍归因只能靠它——"服务端什么都没发"与"发了别的东西而我没认"是两种故障。
        self.diagnostics = {}
        # 本拍收到回复那一刻的**素材时刻**（毫秒）。`media_start_ms` 是邀请发出的时刻，
        # 两者之差就是"邀请 → 开口"的延迟。`read_response` 阻塞到有输出才返回，而投喂协程
        # 每 20 ms 推进一次 `media_ms`，所以这个值的粒度是一个 chunk。
        # 回答"响应的时机"（`scene_response_bench`）只靠它，不靠拍序号。
        self.output_at_ms = None

    def to_dict(self):
        return {
            "beat_index": self.index,
            "media_start_ms": self.media_start_ms,
            "media_end_ms": self.media_end_ms,
            "frame_indices": self.frames,
            "audio_ms": self.audio_bytes // 2 * 1000 // SAMPLE_RATE,
            "elapsed_ms": None if self.elapsed_ms is None else round(self.elapsed_ms, 1),
            "transcript": self.transcript,
            "text": self.text,
            "parsed": self.parsed,
            "tool_calls": self.tool_calls,
            "diagnostics": self.diagnostics,
            "output_at_ms": self.output_at_ms,
            "skipped_reason": self.skipped_reason,
            "error": self.error,
        }


#: 单拍等回复的上限。omni 实测每拍 0.4~1.9 s，60 s 足够宽松；豆包的轮次由服务端 VAD 决定，
#: 它可能整拍都不说话——超时返回空串是如实记录，不是失败。
DEFAULT_WAIT_S = 60.0


class StreamState:
    def __init__(self, case_id, duration_ms, wait_s=DEFAULT_WAIT_S, pause_feed=False,
                 force_turn=False, window="per_beat"):
        self.case_id = case_id
        self.wait_s = wait_s
        #: 邀请口径。`per_beat` = 每拍到点给一次机会（原行为，全双工/感知两条线都用这个）；
        #: `end_only` = 整段输入放完才给一次（回答"不邀请它会不会自己开口"，见 `run_stream`）。
        self.window = window
        # 每拍是否**强制催一次轮次**（插 `[系统节拍]`）。只对"轮次由服务端 VAD 决定"的
        # SUT 有意义（豆包）：它判不出停就整拍不响应。omni 本来就逐拍 `response.create`，
        # 再催一次是重复驱动。
        self.force_turn = force_turn
        # 收口期间是否暂停投喂（推静音顶替真实音频）。见 `run_stream` 的说明：服务端会把
        # "等待期间继续推来的音频"当成用户又开口，把自己刚起的轮次 `response.canceled` 掉。
        self.pause_feed = pause_feed
        # 置位 = 允许投喂；清掉 = 投喂协程在这里等。用 Event 而不是布尔量，投喂协程要 await。
        self.feed_gate = asyncio.Event()
        self.feed_gate.set()
        self.paused_ms_total = 0.0
        self.duration_ms = duration_ms
        self.media_ms = 0
        self.beats = []
        self.frame_sent = []
        self.beat_frames = []
        self.beat_audio_bytes = 0
        #: 整场推上去的音频字节数。`end_only` 的收口拍要拿它过 `min_audio_bytes` 那道闸——
        #: 那个拍是整段素材，不是最后那一块。
        self.total_audio_bytes = 0
        self.feed_lag_max_ms = 0.0
        self.feed_error = None
        self.frames_deferred = 0
        self.stream_done = asyncio.Event()
        #: **墙钟 ↔ 素材时刻的映射**：`[(t_s, media_ms), …]`，每次上行推块记一行。
        #:
        #: 为什么需要：`raw_events.jsonl` 的 `t_s` 是墙钟（socket 读到那一刻），`beats.jsonl`
        #: 的 `media_*_ms` 是素材时刻，而**两者之间没有任何东西记录映射**。结果是
        #: 「模型在素材第几秒开口」只能取 `read_response` 返回那一刻的 `media_ms`，
        #: 带着整个读取延迟。实测五家的开口拍里，`output_at_ms` 恰好等于「拍边界 +
        #: `elapsed_ms`」的比例是 omni 87% / gemini 85% / 豆包 80% / GPT 71% / MOSS 0%
        #: ——前四家记的其实是**轮询时刻**，不是开口时刻。有了这张表，事件可以离线换算到
        #: 素材轴，误差降到投喂分块（`chunk_ms`）。
        #:
        #: 零点与会话的 `raw_events.t_s` **相同**（各家的 `_started`），所以两列能直接并读；
        #: 拿不到时退回投喂起点，并在 `session_summary.feed_timeline_origin` 里标明。
        #:
        #: 暂停期间照记（`media_ms` 不前进）：插值需要「平坦段」，只记推进的时刻会让暂停被
        #: 摊成斜线，正好丢掉「素材轴停滞」这个信息。
        self.feed_timeline = []
        #: `feed_timeline` 的零点是什么。`session` = 与 `raw_events.jsonl` 的 `t_s` 同源，
        #: 两表可并读；`feed_start` = 拿不到会话零点，只能自己算，**不能与事件并读**。
        self.timeline_origin = "feed_start"
        #: 零点的绝对单调时刻与本次的推帧率。`_send_frames` 要拿它们记帧的推送时刻，
        #: 而它不经过 `_feed_loop`，只能从 state 上取。
        self.timeline_origin_ts = None
        self.fps = None
        # 音与图必须整体落在同一次 commit 内且音频在前：提交与投喂抢跑过一次就报错
        # （实测 CASE_0005）。整段喂帧 + 收口共用这把锁。
        self.io_lock = asyncio.Lock()


def _frames_due(state, frames, fps, cursor):
    """取出 `pts <= media_ms` 的帧号（1-based）。游标由调用方持有，避免跨拍重复发。"""
    due = []
    while cursor[0] < len(frames):
        index = cursor[0] + 1
        if (index - 1) * 1000.0 / fps > state.media_ms:
            break
        due.append(index)
        cursor[0] += 1
    return due


def _mark_frame(state, index):
    """记一张帧的推送时刻（`index` 是 1-based 帧号）。

    帧是按素材时刻确定性投放的（第 `index` 张在 `(index-1)/fps` 秒到期）。仍然逐张记实际
    推送时刻：循环调度与网络发送会让它与名义时刻差几毫秒，`feed_timeline` 记的是后者。
    """
    fps = state.fps
    origin = state.timeline_origin_ts
    if not fps or origin is None:
        return
    media_ms = (index - 1) / fps * 1000.0
    state.feed_timeline.append(
        (round(time.monotonic() - origin, 3), int(media_ms), "frame"))


async def _send_frames(session, state, indices, frames):
    """推一批帧：到点就发，不因生成窗口排队。`frame_indices` 按素材时刻单调。"""
    for index in indices:
        await session.push_frame(frames[index - 1].read_bytes())
        state.frame_sent.append(index)
        state.beat_frames.append(index)
        _mark_frame(state, index)


def _clock_origin(session):
    """会话 `raw_events.t_s` 的零点。五家的 stream 会话都在 `__aenter__` 里记 `_started`。

    `feed_timeline.csv` 必须和 `raw_events.jsonl` **共用这个零点**，否则两张表合不上——
    这是整个映射的前提。拿不到（老会话 / 测试替身）就返回 `None`，调用方退回投喂起点，
    并在 `session_summary.feed_timeline_origin` 里写明，读的人才知道这张表能不能与事件并读。

    **还要求同源**：各家记的是 `loop.time()`，而我们计时用 `time.monotonic()`。标准 asyncio
    与 uvloop 下两者是同一个基，但万一不是，逐行相减会得到一个巨大的常数——表看起来完整、
    数字却全是错的。那种情况按「拿不到」处理：宁可标 `feed_start`，也不要产出一张
    看起来能对读的假表。判定阈值取一小时，远大于任何单场时长（Gemini 的上限才 10 分钟）。
    """
    started = getattr(session, "_started", None)
    if started is None:
        return None
    if abs(time.monotonic() - started) > 3600:
        return None
    return started


async def _feed_loop(session, state, pcm, frames, *, chunk_ms, beat_ms, fps, beat_queue,
                     clock_origin=None):
    chunk_bytes = int(SAMPLE_RATE * chunk_ms / 1000) * 2
    silence = b"\x00" * chunk_bytes
    cursor = [0]
    next_beat_ms = beat_ms
    start = time.monotonic()
    # 映射表的零点。与会话的 `raw_events.t_s` 一致时两张表可以直接并读。
    origin = start if clock_origin is None else clock_origin
    timeline = state.feed_timeline

    def _mark(kind="audio"):
        """记一行「此刻推了什么」。**在 push 之后调**：记的是服务端收下这一块的时刻。"""
        timeline.append((round(time.monotonic() - origin, 3), int(state.media_ms), kind))

    offset = 0

    while offset < len(pcm):
        # 收口期间**推静音顶替真实音频**（只有 `pause_feed=True` 的 SUT 会清这个 gate）。
        #
        # 为什么不能干脆停推：文档写死「模型依赖上行音频流保活」，停了它就不做 VAD、
        # 永远不起轮次——实测停推之后 21 s 素材被暂停了 27.5 s，解析从 6/7 掉到 1/7。
        #
        # 为什么推静音而不是继续推真实音频：服务端把后来推来的语音当成"用户又开口"，
        # 会把自己刚起的轮次 `response.canceled` 掉（实测 157 拍里 47 拍是这么丢的）。
        #
        # 静音 **不推进素材偏移、也不算进 beat_audio_bytes**：这一拍的内容就是它自己那 3 s，
        # 补的静音只是保活。素材时刻随暂停整体后移，恢复后从断点继续推。
        while not state.feed_gate.is_set():
            paused_at = time.monotonic()
            try:
                async with state.io_lock:
                    await session.push_audio(silence)
                # 暂停期间照记：`media_ms` 不前进，插值时这一段才是平的（不是斜线）
                _mark()
            except Exception as exc:  # noqa: BLE001 —— 断线要记下来并停喂
                state.feed_error = f"{type(exc).__name__}: {exc}"
                break
            try:
                await asyncio.wait_for(state.feed_gate.wait(), timeout=chunk_ms / 1000.0)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(max(0.0, paused_at + chunk_ms / 1000.0 - time.monotonic()))
            # **整轮耗时都要记**，包括上面那段按拍节奏的 sleep。只记 push 的耗时会让
            # `feed_lag_max_ms` 把暂停时长当成投喂落后（实测豆包 P01_fire：实际暂停约 10 s，
            # 却记成 152 ms 并把 4475 ms 算进 lag，`feed_health` 假报 degraded）。
            elapsed_ms = (time.monotonic() - paused_at) * 1000.0
            state.paused_ms_total += elapsed_ms
            start += elapsed_ms / 1000.0
        if state.feed_error:
            break

        chunk = pcm[offset:offset + chunk_bytes]
        offset += chunk_bytes
        state.media_ms = min(int(offset / 2 * 1000 / SAMPLE_RATE), state.duration_ms)
        try:
            async with state.io_lock:
                await session.push_audio(chunk)
                state.beat_audio_bytes += len(chunk)
                state.total_audio_bytes += len(chunk)
                await _send_frames(session, state, _frames_due(state, frames, fps, cursor), frames)
            _mark()
        except Exception as exc:  # noqa: BLE001 —— 断线要记下来并停喂，不能让整批崩
            state.feed_error = f"{type(exc).__name__}: {exc}"
            break

        lag = (time.monotonic() - start) * 1000.0 - state.media_ms
        state.feed_lag_max_ms = max(state.feed_lag_max_ms, lag)

        while state.media_ms >= next_beat_ms:
            await beat_queue.put(next_beat_ms)
            next_beat_ms += beat_ms

        await asyncio.sleep(max(0.0, start + state.media_ms / 1000.0 - time.monotonic()))

    state.stream_done.set()


def _pop_beat(state, media_start_ms, media_end_ms=None):
    beat = Beat(len(state.beats), media_start_ms)
    beat.media_end_ms = (min(media_end_ms, state.duration_ms)
                         if media_end_ms is not None
                         else min(state.media_ms, state.duration_ms))
    beat.frames = list(state.beat_frames)
    beat.audio_bytes = state.beat_audio_bytes
    state.beat_frames = []
    state.beat_audio_bytes = 0
    state.beats.append(beat)
    return beat


async def _keepalive_silence(session, state, chunk_ms):
    """收口读回复期间**继续按拍推静音**。

    真实的全双工客户端麦克风一直开着：素材放完之后上行是静音，不是断流。豆包尤其依赖
    这一条——服务端要收到上行音频才会把 commit 判停、起轮次（实测 `end_only` 下不推静音
    时 9 场全部 `turn_created=False`；补上之后 P01/P02/P06/P07 四场都在 1.6~2.4 s 内说话了）。

    `per_beat` 下这条由 `pause_feed` 分支承担；`end_only` 的收口拍在投喂协程退出**之后**
    才跑，那时没有任何人在推音频，所以要单独补。
    """
    silence = b"\x00" * int(SAMPLE_RATE * chunk_ms / 1000) * 2
    try:
        while True:
            async with state.io_lock:
                await session.push_audio(silence)
            await asyncio.sleep(chunk_ms / 1000.0)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 —— 保活失败不能把一场带走
        state.feed_error = state.feed_error or f"{type(exc).__name__}: {exc}"


async def _exchange(session, state, beat, instructions, parse, *, min_audio_bytes=0,
                    keepalive_ms=0):
    started = time.monotonic()
    # 拍边界与投喂协程竞争时会出现「这一拍还没收到任何音频」，上游对空 buffer 直接报
    # "buffer too small, or have no audio"。那不是错误，只是这一拍没有内容可判。
    # **末尾的残拍也一样**：21.014 s 的素材在 21.0 s 处切出最后一拍，只剩 14 ms 音频，
    # 上游同样报 buffer too small——那是素材尾部不是整拍，不是会话出了问题。
    if beat.audio_bytes == 0 or beat.audio_bytes < min_audio_bytes:
        beat.skipped_reason = ("no_audio_in_beat" if beat.audio_bytes == 0
                               else "audio_shorter_than_one_chunk")
        return
    try:
        if state.window == "autonomous":
            # **自主口径：这一拍什么信号都不发**。不 `commit`、不 `commit_and_wait`、不催轮次、
            # 不 `create_response`——是否起轮次完全由服务端 VAD 判定，这里只被动读下行。
            # 在 stream 层判断而不是依赖各会话「碰巧是空操作」：豆包的 `commit` 是真强制判停，
            # 不能指望它自己变成空操作（见 `docs/implementations/scene_window_impl.md`）。
            pass
        else:
            # 只把 commit 关进锁里：它必须整体落在「投喂协程的一次音频+帧」之外。
            # `read_response` 要 0.4~1.0 s，把它也关进锁会让投喂停顿整整一拍。
            async with state.io_lock:
                # **暂停投喂，让这一拍的 commit 是 buffer 里最后的东西**。不暂停的话服务端会
                # 把等待期间推来的下一拍音频当成"用户又开口"，把自己刚起的轮次取消掉。
                if state.pause_feed:
                    state.feed_gate.clear()
                # 有 `commit_and_wait` 的 SUT（豆包）走两条路之一：
                # - `request_turn`：**强制周期返回**，插一条 `[系统节拍]` 用户消息催这一拍回答。
                #   豆包按 VAD 判停，我们硬切音频时它判不出停（POV_01 七拍 0 解析）；
                #   显式催一次之后 4/4 成功，这是实测出来的唯一稳定驱动方式。
                # - `commit_and_wait`：只在等回执，不催。留作对照。
                request_turn = getattr(session, "request_turn", None)
                commit = getattr(session, "commit_and_wait", None)
                if state.force_turn and request_turn is not None:
                    await request_turn()
                elif commit is not None:
                    await _commit_and_wait(commit, state)
                else:
                    await session.commit()
            await session.create_response(instructions=instructions)
        keepalive = None
        if keepalive_ms:
            keepalive = asyncio.ensure_future(
                _keepalive_silence(session, state, keepalive_ms))
        try:
            beat.text, beat.transcript = await _read_response(session, state.wait_s)
        finally:
            if keepalive is not None:
                keepalive.cancel()
                try:
                    await keepalive
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        if (beat.text or "").strip():
            beat.output_at_ms = min(state.media_ms, state.duration_ms)
        # 走工具通道的 SUT 没有"文本回复"，结果在 `last_tool_calls` 里
        beat.tool_calls = list(getattr(session, "last_tool_calls", ()) or ())
        beat.diagnostics = dict(getattr(session, "last_diagnostics", {}) or ())
        beat.parsed = parse(beat.text) if not beat.tool_calls else parse(
            beat.text, tool_calls=beat.tool_calls)
        # 服务端连轮次都没起：那是它的轮次策略（豆包按 VAD 判停，不像 omni 每拍必答），
        # 与"起了轮次却没调工具"是两种空拍，指标侧要能分开数
        if beat.parsed is None and not beat.diagnostics.get("turn_created", True):
            beat.skipped_reason = "no_turn_triggered"
    except Exception as exc:  # noqa: BLE001 —— 单拍失败不该拖垮整场
        beat.error = f"{type(exc).__name__}: {exc}"
    finally:
        # 无论成功失败都要放开，否则整场卡死在这一拍
        if state.pause_feed:
            state.feed_gate.set()
    beat.elapsed_ms = (time.monotonic() - started) * 1000.0


async def _commit_and_wait(commit, state):
    """调 SUT 的 `commit_and_wait`，按邀请口径决定要不要清残留队列。

    `end_only` 下**不清**：整段素材只邀请一次，中间没有任何一拍在读队列，而豆包的服务端
    VAD 在投喂期间就会自己判停起轮次——那几条事件是**它自发说的话**，正是这个口径要测的
    东西。默认的清空会把它们倒掉（实测 9 场里 3 场被倒掉 40~52 条，全部记成 `no_reply`，
    让「豆包自发干预率 = 0」这个结论完全站不住）。

    `per_beat` 下**照旧清**：每一拍都在读队列，残留只可能是上一拍的尾巴。
    """
    import inspect

    if "clear_stale" in inspect.signature(commit).parameters:
        return await commit(clear_stale=state.window != "end_only")
    return await commit()


async def _beat_loop(session, state, beat_queue, *, instructions, parse, min_audio_bytes=0,
                     chunk_ms=DEFAULT_CHUNK_MS):
    previous = 0
    end_only = state.window == "end_only"
    while True:
        try:
            boundary = await asyncio.wait_for(beat_queue.get(), timeout=0.3)
        except asyncio.TimeoutError:
            if state.stream_done.is_set() and beat_queue.empty():
                break
            continue
        if end_only:
            # **不邀请**：只推进边界。整段输入放完才在尾段给那一次机会（见 `run_stream`）。
            previous = boundary
            continue
        beat = _pop_beat(state, previous, boundary)
        previous = boundary
        await _exchange(session, state, beat, instructions, parse,
                        min_audio_bytes=min_audio_bytes)
        if state.feed_error:
            break

    # 尾段：最后一个拍边界之后剩下的音频与帧也要收口，否则最后 1~2 秒永远不会进任何一拍
    if not state.feed_error:
        if end_only:
            # 整段素材算一拍。音频字节换成整场的：`min_audio_bytes` 那道闸问的是
            # 「这一拍有没有可分块的内容」，这里的答案显然是「有」。
            # `media_start_ms` 记成素材末尾 = **邀请发出的时刻**，与 `per_beat` 同义。
            beat = _pop_beat(state, state.duration_ms, state.duration_ms)
            beat.audio_bytes = state.total_audio_bytes
            # **收口读回复期间必须继续推静音**：投喂协程这时已经退了，没有任何人在推音频，
            # 而豆包要收到上行音频才会把 commit 判停、起轮次。真实客户端麦克风这时是
            # 开着的（静音），不是断流——所以补静音才是对场景的还原，不是作弊。
            # 只给有 `commit_and_wait` 的 SUT（豆包）：omni 自己 `response.create` 就必答、
            # MOSS 没有 commit，多推静音只会改变它们的判停节奏。
            keepalive = chunk_ms if hasattr(session, "commit_and_wait") else 0
            await _exchange(session, state, beat, instructions, parse,
                            min_audio_bytes=min_audio_bytes, keepalive_ms=keepalive)
        elif state.beat_frames or state.beat_audio_bytes:
            beat = _pop_beat(state, previous, state.duration_ms)
            await _exchange(session, state, beat, instructions, parse,
                            min_audio_bytes=min_audio_bytes)


def _is_generating(session):
    """会话当前是不是正在生成一段回复。

    五家的 stream 都把这件事记在 `_generating` 上（`response.created` 置真、`response.done`
    置假），同名同义。这里按名取值、**取不到就当成「没在生成」**：宽限只是多等一会儿，
    读不到状态时退回旧行为，不会改变任何已有语义。
    """
    value = getattr(session, "generating", None)
    if value is None:
        value = getattr(session, "_generating", False)
    return bool(value)


async def settle_with_silence(session, *, settle=None, chunk_ms=DEFAULT_CHUNK_MS,
                              push_silence=True, first_response_s=None, **settle_kwargs):
    """素材放完之后调 `session.settle()` 收尾；`push_silence` 时**同时按真实节奏推静音**。

    服务端 VAD 判停要听到静音：不推的话最后一句判不了停、整句落在窗外。MOSS 文档明写
    「说话结束后继续发送静音帧，使模型能够判断停顿」，豆包「依赖上行音频流保活」，
    omni `server_vad` 靠 `silence_duration_ms` 判停。真实麦克风这时是开着的（静音），
    不是断流——补静音是对场景的还原（`_keepalive_silence` 同理）。
    返回 `settle()` 的 `(text, continuation)`；收尾窗口的时长与结束方式在 `session.last_settle`。
    """
    settle = functools.partial(settle or session.settle, **settle_kwargs)
    if not push_silence:
        return await settle()
    silence = b"\x00" * int(SAMPLE_RATE * chunk_ms / 1000) * 2

    async def pump():
        while True:
            await session.push_audio(silence)
            await asyncio.sleep(chunk_ms / 1000.0)

    task = asyncio.ensure_future(pump())
    try:
        # **模式 2 的第一段回应宽限**（`first_response_s`）：cue 放完时它可能还在组织语言。
        # 原来的收口只看 `quiet_ms` / `pending_s`——实测 omni / gpt 在 cue 结束 0.7 s 就关会话
        # （`quiet_ms` 到点），gemini / moss 约 3.2–3.7 s（`pending_s` 到点）。比这更晚的回应
        # **不会留下任何痕迹**，事后只能读成「它没回答」。
        # 一见到 `_generating` 立刻退出等待，正常流程一秒都不多等；整段静音期间照常推静音。
        if first_response_s:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + first_response_s
            while loop.time() < deadline and not _is_generating(session):
                await asyncio.sleep(0.05)
        return await settle()
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 —— 保活失败不能带走一场
            pass


def merge_tail_into_last_beat(state, text, tool_calls, parse, settle_info=None):
    """收尾窗口收到的文本与工具调用**按到达时刻归拍**：它们落在最后一个拍边界之后，归最后一拍。

    不另起一拍：判据按拍的素材窗口对齐真值，多一拍同窗口的结果会把尾段算两遍。
    """
    if not state.beats or not (text or tool_calls or settle_info):
        return None
    beat = state.beats[-1]
    if text:
        beat.text = (beat.text or "") + text
        if beat.output_at_ms is None:
            beat.output_at_ms = state.duration_ms
    if tool_calls:
        beat.tool_calls = list(beat.tool_calls or ()) + list(tool_calls)
    if text or tool_calls:
        beat.parsed = parse(beat.text) if not beat.tool_calls else parse(
            beat.text, tool_calls=beat.tool_calls)
        if beat.parsed is not None and beat.skipped_reason == "no_turn_triggered":
            beat.skipped_reason = None
    beat.diagnostics = dict(beat.diagnostics or {})
    beat.diagnostics["tail_settle"] = {"text": text or "", "tool_calls": len(tool_calls or ()),
                                       "window": settle_info}
    return beat


async def _read_response(session, wait_s):
    """读本拍结果。支持带超时的 SUT（豆包），也支持不带的（omni 自己读到 `response.done`）。

    用签名判断而不是 try/except 兜：超时被吞掉会让"这一拍它没说话"与"读的时候出错"
    变成同一个结果。
    """
    import inspect

    if "timeout" in inspect.signature(session.read_response).parameters:
        return await session.read_response(timeout=wait_s)
    return await session.read_response()


async def run_stream(*, case_id, pcm, frames, duration_ms, session, instructions, parse,
                     beat_ms=DEFAULT_BEAT_MS, chunk_ms=DEFAULT_CHUNK_MS, fps=2.0,
                     wait_s=DEFAULT_WAIT_S, pause_feed=False, force_turn=False,
                     window="per_beat"):
    """跑完一个 case。`session` 必须已 open（连接生命周期归调用方）。

    `pcm` 是裸 PCM16 单声道 16 kHz；`frames` 是 JPEG 路径列表（按素材时刻升序）。
    `parse` 把模型文本转成 dict，解析不了返回 None。

    `pause_feed=True` 时，每拍收口期间暂停投喂（见 `StreamState.pause_feed`）。**默认关**：
    omni 是逐拍 `response.create` 强制问答，投喂暂停会打乱它的拍节奏、把延迟指标算高；
    全双工那两条线更依赖"音频连续流"，也不该暂停。只有豆包的工具通道需要它。

    `force_turn=True` 时每拍插一条 `[系统节拍]` 催轮次（见 `StreamState.force_turn`）。

    `window="end_only"` 时**整段只邀请一次**：中间不 commit、不 `response.create`，
    输入放完之后才给那一次机会。用来回答「不主动邀请它，它自己会不会开口」——`per_beat`
    每一拍都是一次邀请，而邀请本身会抬高开口率（见 `scene_response_bench` 的对照批）。
    **MOSS 上两种窗口没有区别**：它本来就没有 commit、也没有逐拍 `response.create`。
    """
    state = StreamState(case_id, duration_ms, wait_s=wait_s, pause_feed=pause_feed,
                        force_turn=force_turn, window=window)
    state.frames = list(frames)
    beat_queue = asyncio.Queue()
    origin = _clock_origin(session)
    state.timeline_origin = "session" if origin is not None else "feed_start"
    state.timeline_origin_ts = origin if origin is not None else time.monotonic()
    state.fps = float(fps or 0.0)
    feed = asyncio.ensure_future(
        _feed_loop(session, state, pcm, state.frames, chunk_ms=chunk_ms,
                   beat_ms=beat_ms, fps=fps, beat_queue=beat_queue, clock_origin=origin))
    # 不足一个投喂分块的残拍不发 commit：上游会以 buffer too small 拒整条会话，
    # 而我们本来也判不了那 14 ms。阈值就是分块本身，不另设常数。
    min_audio_bytes = int(SAMPLE_RATE * chunk_ms / 1000) * 2
    beats = asyncio.ensure_future(
        _beat_loop(session, state, beat_queue, instructions=instructions, parse=parse,
                   min_audio_bytes=min_audio_bytes, chunk_ms=chunk_ms))
    try:
        await asyncio.gather(feed, beats)
    finally:
        for task in (feed, beats):
            if not task.done():
                task.cancel()
    return state


def write_beats(state, out_dir, *, final=True):
    """落 `beats.jsonl`（主产物）+ `session_summary.json`。

    `final=False` 表示这一场中途断了：只写 summary 且标 `complete: false`，主产物不落盘——
    续跑判定看的是主产物，这样下次会重新拾起这一场而不是当它已完成。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {
        "case_id": state.case_id,
        "complete": final,
        # 邀请口径随产物落盘：跨批（per_beat / end_only）的数字不可混算
        "invitation_mode": state.window,
        "beat_count": len(state.beats),
        "frames_sent": len(state.frame_sent),
        "frames_deferred": state.frames_deferred,
        "beat_errors": sum(1 for beat in state.beats if beat.error),
        "beat_skipped": sum(1 for beat in state.beats if beat.skipped_reason),
        "parsed_beats": sum(1 for beat in state.beats if beat.parsed is not None),
        "feed_lag_max_ms": round(state.feed_lag_max_ms, 1),
        "feed_health": "ok" if state.feed_lag_max_ms < 300 else "degraded",
        "feed_error": state.feed_error,
        # 收口期间累计暂停投喂多久。**已从 `feed_lag_max_ms` 里扣掉**（恢复时墙钟基准
        # 整体后移），这一项只是留证据：读延迟指标的人要能看见"每拍出让给模型多少时间"。
        "feed_paused_ms": round(state.paused_ms_total, 1),
        # 模式 2 投进去的 cue 字节数。**判分要按它切出「cue 之后」那一段**：
        # `end_only` 下整段（素材 + cue）合成一拍，拍里记的是第一个响应——豆包 / MOSS
        # 可能在 cue 前被自触发说一句，那段不是本场要评的内容。见 `cue_window.py`。
        "cue_bytes": getattr(state, "cue_bytes", 0),
        # 墙钟 ↔ 素材时刻的映射表（`feed_timeline.csv`）。`origin` 说明它与 `raw_events.t_s`
        # 同源不同源——`feed_start` 的批不能拿事件去换算素材时刻。
        "feed_timeline_origin": getattr(state, "timeline_origin", "feed_start"),
        "feed_timeline_rows": len(state.feed_timeline),
    }
    (out_dir / "session_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not final:
        return None
    (out_dir / "beats.jsonl").write_text(
        "".join(json.dumps(beat.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
                for beat in state.beats),
        encoding="utf-8")
    _write_feed_timeline(state, out_dir)
    return out_dir / "beats.jsonl"


def _write_feed_timeline(state, out_dir):
    """落 `feed_timeline.csv`（`t_s,media_ms,kind`）。**与 `beats.jsonl` 同批落**：

    `final=False`（中途断了）时不写——续跑判据看的是 `beats.jsonl`，留着半张表只会让下一次
    重跑前有人读到不完整的时间轴。

    三列两种行：`audio` 是上行推块（`media_ms` = 这一块末尾的素材位置），`frame` 是推送画面
    （`media_ms` = 该帧的名义素材时刻 `(index-1)/fps`）。帧按名义素材时刻正常推，所以两列
    本来就能由 `media_s × fps` 推出来；记下来是为了把**实际推送时刻**也留证（循环调度与网络
    发送会差几毫秒）。

    读取端做分段插值：给定事件的 `t_s`，找到夹住它的两行，线性插出 `media_ms`。
    误差等于投喂分块（`chunk_ms`=20 ms），不再是读取延迟（100 ms – 1 s）。
    实现在 `agibot.providers.feed_timeline`，与全双工线共用同一套格式。
    """
    from agibot.providers.feed_timeline import write_feed_timeline

    return write_feed_timeline(state.feed_timeline, Path(out_dir) / "feed_timeline.csv")
