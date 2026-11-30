"""`moss-live-1.0` 的实时会话客户端：音频与画面持续上行，语音与文本增量下行。

与 `providers/omni`（有 commit 的逐轮双工）等各家会话并列而不共用基类——几家的**轮次语义**根本不同：

- DashScope omni-realtime：我方 `commit` 决定"这一轮到此为止"，再 `response.create` 要回答。
- DashScope 双工会话：服务端 VAD 判停，我方仍可控制是否被打断。
- **MOSS Live：没有 `commit`，也没有逐拍 `response.create`。模型自己决定何时开口。**
  `response.create` 只在工具调用之后用来"接着说完"，不接受任意指令；指令只能在
  `session.update` 里一次性给。

协议事实（2026-11-12 实测，见 `scripts/diagnostics/probe_moss_live.py`）：

- 握手头 `Authorization: Bearer <key>`，连上后第一条消息必须是 `attach_session`。
- 推帧前必须发 `media.mode: tagged-v1`，然后音频 `0x00 + PCM16@16k mono`、帧 `0x01 + JPEG`。
- 帧可以随时推，**响应生成期间推的帧不会丢**（下一轮看得到），与 DashScope 的 F9 相反。
- 下行音频是 48 kHz mono PCM16，**但以约 1.3 倍速到达**（8.9 s 内容 6.9 s 送达）。
  按到达顺序首尾相接会把时间轴压扁，落盘必须自带按墙钟推进的写游标（同 `OmniLiveSession` 的 `run_duplex`）。
- 用户插话时服务端发 `response.audio.stop{reason:"barge-in"}` + `response.interrupted`，
  随即以新 `turn_id` 开始新回复。
- **纯静音 + 有人画面时它不会主动开口**（3×30 s + 1×60 s 实测 0 次）。
"""

import asyncio
import inspect
import json

import websockets

from agibot.providers.moss.credentials import DEFAULT_MODEL, MossCredentials
from agibot.providers.event_clock import EventClock
from agibot.providers.output_turns import OutputTurns
from agibot.providers.pending import PendingAudio
from agibot.providers.playback import UnderrunTracker
from agibot.providers.turn_tail import TailTracker


class MossLiveError(RuntimeError):
    """协议或服务端错误。`code` 是服务端的 `data.error.code`（可能为空）。"""

    def __init__(self, message, *, code=None, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def connect(url, headers, **kwargs):
    """`websockets.connect` 的头参数名在两种构建里不同（`additional_headers` / `extra_headers`）。

    按签名选，不 try/except 包住调用——参数不匹配的 TypeError 在 `__aenter__` 里抛，包住调用接不到。
    """
    params = inspect.signature(websockets.connect).parameters
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, **{key: headers}, **kwargs)


class MossLiveSession:
    """一次长连接会话。`async with` 进出；`events()` 是唯一的下行入口。

    刻意**不**在 `push_*` 里返回任何东西：模型自己决定何时产出，把"我决定说话了"塞进
    `push_*` 的返回值就把 A2（自己决定何时产出）从被测系统里拿走了。
    """

    def __init__(self, credentials, *, model=DEFAULT_MODEL, instructions=None,
                 video=True, playback="server", max_long_side=None, timeout=60.0,
                 tools=None, video_interval_ms=None, on_event=None, on_binary=None):
        if not isinstance(credentials, MossCredentials):
            raise TypeError("credentials 必须是 MossCredentials")
        self._credentials = credentials
        self._model = model
        self._instructions = instructions
        self._video = video
        self._playback = playback
        self._max_long_side = max_long_side
        self._timeout = timeout
        self._tools = tuple(tools or ())
        self._video_interval_ms = video_interval_ms
        #: 每收到一条事件回调一次（`(kind, data)`）。`stream.py` 用它把"这条 FC 到达的时刻"
        #: 记成素材时刻——**归拍只能靠到达时刻**，MOSS 的事件里没有素材时间戳。
        self._on_event = on_event
        #: 下行二进制块（裸 PCM16 48 kHz）的钩子；`on_event("binary", None)` 里没有字节，
        #: 要落盘语音只能从这里拿。
        self._on_binary = on_binary
        self._ws = None
        self._queue = asyncio.Queue()
        self._reader = None
        self._closed = None
        self._confirmed_tools = None
        self._confirmed_video = None

    @property
    def model(self):
        return self._model

    @property
    def tools(self):
        return self._tools

    @property
    def confirmed_tools(self):
        """`session.updated.data.tools` 回给我们的工具名列表。服务端拒收时是空列表，
        那是"配置没生效"的证据，不该由调用方猜。"""
        return self._confirmed_tools

    @property
    def confirmed_video(self):
        """`media.configured.data.video` —— 服务端**实际生效**的图像参数。

        文档写明"预设中的格式服务端不支持时自动改用可用格式，以 media.configured 为准"，
        所以我们发出去的 `interval_ms` 不等于生效值。推帧率是跑批参数，指纹里记的必须是
        这一个，否则 `fps=2` 的两次跑批可能一个真是 2 FPS、另一个被降到 1 FPS 而看不出来。
        """
        return self._confirmed_video

    @property
    def closed(self):
        """连接关闭时的 `(code, reason)`；仍开着则为 `None`。"""
        return self._closed

    async def __aenter__(self):
        url = f"{self._credentials.api_origin.rstrip('/')}/v1/realtime?model={self._model}"
        self._ws = await connect(
            url, self._credentials.headers, ping_interval=None, open_timeout=30,
            close_timeout=0.5, max_size=None,
        ).__aenter__()
        self._reader = asyncio.ensure_future(self._read_loop())
        await self._send({"action": "attach_session", "session_id": None})
        await self._await("session_attached")
        await self._send({"action": "media.mode", "binary_protocol": "tagged-v1"})
        media = {"profile": "standard", "playback": self._playback}
        video_cfg = {}
        if self._max_long_side:
            video_cfg["max_long_side"] = self._max_long_side
        if self._video_interval_ms:
            # **服务端侧的推帧节奏是这里声明的**，不是按我们实际推了多少帧算。不声明时
            # 默认 1000 ms（1 FPS），推 2 FPS 的实际效果没有保证。
            video_cfg["interval_ms"] = int(self._video_interval_ms)
        if video_cfg:
            media["video"] = video_cfg
        await self._send({"action": "media.configure", **media})
        configured = await self._await("media.configured")
        if (configured.get("data") or {}).get("error"):
            raise MossLiveError(f"media.configure 失败: {configured['data']['error']}",
                                payload=configured)
        self._confirmed_video = (configured.get("data") or {}).get("video")
        if self._instructions or self._tools:
            session = {}
            if self._instructions:
                session["instructions"] = self._instructions
            if self._tools:
                # `session.tools` 是这一家唯一的工具入口，没有独立的 tools.update。
                # 实测（`probe_moss_live.py --probe tools`）：三个窄工具与一个合并工具都收，
                # `session.updated.data.tools` 会回填确认。
                session["tools"] = list(self._tools)
            await self._send({"action": "session.update", "session": session})
            updated = await self._await("session.updated")
            error = (updated.get("data") or {}).get("error")
            if error:
                raise MossLiveError(f"session.update 失败: {error}", payload=updated)
            self._confirmed_tools = (updated.get("data") or {}).get("tools")
        if self._video:
            await self._send({"action": "video.state", "source": "camera", "enabled": True})
        await self._send({"action": "mic_state", "enabled": True})
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._ws is None:
            return
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 —— 收尾异常不掩盖调用方
                pass
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001
            pass
        self._ws = None

    async def _send(self, payload):
        await self._ws.send(json.dumps(payload))

    async def _read_loop(self):
        """读协程：JSON 事件进队列，二进制音频也进队列（调用方按 `response.audio.context` 配对）。

        **`on_event` 在入队之前触发**（与 omni / 豆包一致）：消费端被拍切片推迟，回调发生在
        `_read_loop()` 解析完消息的那一刻才最贴近真实到达时刻。早先这里先 `put` 再回调，
        队列满或消费端慢时会把这批事件的到达戳整体往后推——三家不同构，跨系统比较就不成立。
        """
        try:
            while True:
                message = await self._ws.recv()
                if isinstance(message, bytes):
                    if self._on_event is not None:
                        self._on_event("binary", None)
                    if self._on_binary is not None:
                        self._on_binary(message)
                    await self._queue.put(("binary", message))
                    continue
                event = json.loads(message)
                action = event.get("action") or event.get("type")
                data = event.get("data") or {}
                if action == "error":
                    if self._on_event is not None:
                        self._on_event("error", data)
                    await self._queue.put(("error", data))
                    continue
                if self._on_event is not None:
                    self._on_event(action, data)
                await self._queue.put((action, data))
        except websockets.exceptions.ConnectionClosed as exc:
            self._closed = (exc.code, exc.reason)
            await self._queue.put(("closed", {"code": exc.code, "reason": exc.reason}))
        except asyncio.CancelledError:
            raise

    async def _await(self, action, timeout=None):
        """读到指定事件为止；中间事件**丢弃**（只在握手阶段用，那时还没有产出）。"""
        deadline = timeout or self._timeout
        try:
            while True:
                kind, data = await asyncio.wait_for(self._queue.get(), timeout=deadline)
                if kind == "error":
                    raise MossLiveError(f"会话错误: {data.get('error', {}).get('message') or data}",
                                        code=(data.get("error") or {}).get("code"), payload=data)
                if kind == "closed":
                    raise MossLiveError(f"连接已关闭: {data}", code=data.get("code"), payload=data)
                if kind == action:
                    return {"type": kind, "data": data}
        except asyncio.TimeoutError:
            raise MossLiveError(f"等待 {action} 超时（{deadline}s）") from None

    async def push_audio(self, pcm):
        """16 kHz mono PCM16 裸流。tagged-v1 下每块前缀 `0x00`。"""
        if pcm:
            await self._ws.send(b"\x00" + pcm)

    async def push_frame(self, jpeg):
        """单帧 JPEG。tagged-v1 下前缀 `0x01`（相机）或 `0x02`（屏幕）。"""
        if jpeg:
            await self._ws.send(b"\x01" + jpeg)

    async def push_tool_result(self, call_id, output):
        """回填一次工具调用的结果（`conversation.item.create` + `type=function_call_output`）。

        **回填之后必须发 `response.create`**，否则这一轮不会闭合——它是这一家唯一让模型
        "接着说下去"的手段。实测（`--probe tools` 的 E 变体）：回填 + `response.create` 之后
        模型会开一轮新的（`second_round_spoke`），但**没有客户端 cancel**，所以那一轮说不说、
        说多久都得等。感知评测只要工具参数，所以量产驱动**不回填**——代价是每场只有服务端
        自己判出来的那几轮有数据，而不是每拍都有。
        """
        await self._ws.send(json.dumps({
            "action": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": call_id,
                     "output": output if isinstance(output, str) else json.dumps(output)}}))

    async def create_response(self, call_ids):
        """工具结果已回填后，让模型接着说完。`call_ids` 必须是已收到
        `conversation.item.created` 确认的那些。"""
        ids = [cid for cid in (call_ids or ()) if cid]
        if not ids:
            raise ValueError("response.create 需要至少一个已回填并确认的 call_id")
        await self._ws.send(json.dumps({"action": "response.create",
                                        "response": {"call_ids": ids}}))

    async def append_instructions(self, content):
        """追加会话级指令（`session.instructions.append`，单次 ≤2000 字）。

        实测（`--probe tools` 的 D 变体）：它**不会**激起一次回答——发出去只回一条
        `session.instructions.appended`，模型该不该开口仍由它自己判。所以豆包那套
        「插一条 `[系统节拍]` 就催出一次工具调用」在这里不成立。
        """
        await self._ws.send(json.dumps({"action": "session.instructions.append",
                                        "content": content}))

    async def events(self):
        """异步迭代下行事件；`("binary", bytes)` 是音频块，其余是 `(action, data)`。

        连接关闭后仍会把队列里剩下的读完，再产出一条 `("closed", …)` 并结束——关闭时吐出的
        东西不能丢：收尾阶段到达的事件往往就是最后一句话（见 `docs/implementations/scene_window_impl.md`）。
        """
        while True:
            kind, data = await self._queue.get()
            yield kind, data
            if kind == "closed":
                return


async def run_duplex(credentials, pcm16, *, frames=(), fps=1.0, model=DEFAULT_MODEL,
                     instructions=None, tick_ms=30, chunk_ms=100, flush_s=1.0,
                     video=True, max_long_side=None, keep_flush=False,
                     video_interval_ms=None, keep_tail=False, tail_tracker=None,
                     feed_timeline=None, session_factory=None):
    """把一条 16 kHz 用户音轨按墙钟喂进去，返回**与输入同时间轴**的模型轨。

    返回 `MossDuplexResult`：`pcm` 是 48 kHz mono s16le、默认长度 = 输入长度；`events` 是原始
    事件流（含每个 `turn_id` 的开始/结束时刻），`interrupts` 单独摘出来给打断类指标用。

    为什么必须写游标：实测下行音频以约 1.29 倍速到达，按到达顺序拼接会把 8.9 s 的回复
    压成 6.9 s，"第几秒开口"这类指标全部作废。

    `keep_flush` 决定**要不要把尾部那段留下**，两种素材需要相反的答案：

    - `False`（默认，FDB 口径）：裁到输入长度。FDB 的任务是"用户说话时模型该不该出声"，
      超出的部分不属于这件事；留长会让"用户在最后一秒说完、模型两秒后才答"这类样本的
      延迟永远算不出来。
    - `True`（POV / 轮次式素材）：保留 `flush_s` 那段。这类素材是"用户说完 → 模型回答"，
      回复**必然**落在输入结束之后——实测 POV_06 的开口时刻 26.47 s 晚于输入 25.03 s，
      按 FDB 口径裁完一个字都不剩，整场被判成"模型没说话"。

    `keep_tail` 比 `keep_flush` 再进一步：flush 之后**接着推静音、接着写**，直到这一轮说完
    （`TailTracker`：`response.audio.started` → `response.ended` / `response.interrupted`），整段保留。
    实测片尾 2 s 前才 `audio.started` 的一轮，flush 1 s 后会话就关了，一帧音频都没落盘。
    """
    input_s = len(pcm16) / 2 / 16000
    chunk_bytes = int(16000 * chunk_ms / 1000) * 2
    tick_bytes = int(48000 * tick_ms / 1000) * 2
    total_ticks = int(round((input_s + flush_s) * 1000 / tick_ms))

    state = {
        # 待播音频按轮分段：`response.audio.stop` 只丢被停的那一轮，别的轮（还没播完的尾巴）保留
        "pending": PendingAudio(), "out": bytearray(), "events": [], "responses": 0,
        "dropped": 0, "frames_sent": 0, "texts": {}, "text_order": [], "interrupts": [],
        "user_transcripts": [],
        # barge-in 时清掉的缓冲音频总量。它不为 0 说明模型确实被判停时还在吐字，
        # 只是那段不该进产物（协议要求 stop 后清空队列）
        "discarded_after_stop": 0,
        # 服务端**回执**生效的图像参数（不是我们请求的）：推帧率进指纹必须用它
        "confirmed_video": None,
        # 每一轮首个非空音频帧的到达戳，与已记过的轮次（见 `_drain` 的二进制分支）
        "audio_onsets": [], "audio_onset_seen": set(),
        # 产物每一拍属于哪一轮：与 `pending` 互补，那个记「还没播的是谁」
        "out_turn": OutputTurns(),
        # 二进制音频帧不带任何 id：归属按 `response.audio.started` 的 `run_id`（缺了按轮序造）
        "current_run_id": "",
        # 已被停掉的那一轮：`audio.stop` 之后同一轮的迟到帧还会到，一律不播
        "cancelled_runs": set(),
        "tail": (tail_tracker or TailTracker()) if keep_tail else None, "done": False,
        # 播放欠载（复核项 E）：同一轮内第一块音频之后缓冲不够一拍的那些拍，只用于标记结果不可靠
        "playback": UnderrunTracker(tick_ms),
    }

    factory = session_factory or MossLiveSession
    # 统一时钟：`feed` / `capture` / `_drain` 共用同一个零点，事件到达戳在 `_read_loop` 里
    # 入队前打（见 `agibot/providers/event_clock.py`）。
    # **`arm()` 在握手之后**：握手事件（`session_attached` / `media.configured`）被 `_await()`
    # 直接取走、从不 `take()`，在那之前 arm 会让队列永久失配。
    clock = EventClock()
    async with factory(credentials, model=model, instructions=instructions,
                       video=video, max_long_side=max_long_side,
                       # 服务端侧的推帧节奏必须显式声明：不声明时默认 1000 ms，
                       # 而我们按 `fps` 推的实际效果没有保证。
                       video_interval_ms=(video_interval_ms
                                          or int(round(1000.0 / (fps or 1.0)))),
                       on_event=clock.on_event
                       ) as session:
        clock.arm()
        if feed_timeline is not None:
            feed_timeline.set_origin(clock.t0)
        state["confirmed_video"] = session.confirmed_video

        async def feed():
            loop = asyncio.get_running_loop()
            started = clock.t0
            sent = 0
            for offset in range(0, len(pcm16), chunk_bytes):
                due = started + (offset / 2 / 16000)
                delay = due - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                await session.push_audio(pcm16[offset:offset + chunk_bytes])
                media_ms = (offset + chunk_bytes) / 2 / 16000 * 1000
                if feed_timeline is not None:
                    feed_timeline.mark(min(media_ms, input_s * 1000))
                while sent < len(frames) and sent * 1000.0 / (fps or 1.0) <= media_ms:
                    await session.push_frame(frames[sent].read_bytes()
                                             if hasattr(frames[sent], "read_bytes") else frames[sent])
                    if feed_timeline is not None:
                        feed_timeline.mark(sent / (fps or 1.0) * 1000, "frame")
                    sent += 1
                    state["frames_sent"] += 1
            # 输入放完后补静音：服务端靠"没人说话了"判轮次结束，不补就永远不给回复
            trail_chunks = int(flush_s * 1000 / chunk_ms)
            for _ in range(trail_chunks):
                await session.push_audio(b"\x00" * chunk_bytes)
                await asyncio.sleep(chunk_ms / 1000)
            while state["tail"] is not None and not state["done"]:
                await session.push_audio(b"\x00" * chunk_bytes)
                await asyncio.sleep(chunk_ms / 1000)

        async def capture():
            loop = asyncio.get_running_loop()
            started = clock.t0
            tail = state["tail"]
            if tail is not None:
                tail.arm(started, input_s)
            queue = asyncio.ensure_future(_drain(session, state, clock))
            try:
                tick = 0
                while True:
                    if tick >= total_ticks:
                        if tail is None:
                            break
                        tail.start_tail(loop.time())
                        if tail.done(loop.time(), buffered=bool(state["pending"])):
                            break
                    due = started + tick * tick_ms / 1000.0
                    delay = due - loop.time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    piece, owners = state["pending"].take_ex(tick_bytes)
                    # 这一拍播的是哪一轮（补静音之前记：静音拍不属于任何一轮）
                    state["out_turn"].note(tick, owners)
                    # 这一拍取到多少字节**先记**，再补静音——补完的长度永远是满的。
                    if state.get("playback") is not None:
                        state["playback"].tick(len(piece), tick_bytes)
                    if len(piece) < tick_bytes:
                        piece += b"\x00" * (tick_bytes - len(piece))
                    state["out"].extend(piece)
                    tick += 1
            finally:
                state["done"] = True
                queue.cancel()
                try:
                    await queue
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            state["dropped"] += len(state["pending"])
            if tail is not None:
                state["tail_summary"] = tail.summary(loop.time(), bytes_per_s=48000 * 2)

        await asyncio.gather(feed(), capture())

    keep = len(state["out"]) if (keep_flush or keep_tail) else int(input_s * 48000) * 2
    if len(state["out"]) > keep:
        state["dropped"] += len(state["out"]) - keep
        state["out"] = state["out"][:keep]
    pcm = bytes(state["out"])
    tail_summary = state.get("tail_summary")
    return MossDuplexResult(
        pcm=pcm, sample_rate=48000, input_duration_s=input_s,
        events=state["events"], responses=state["responses"],
        texts=state["texts"], text_order=state["text_order"],
        interrupts=state["interrupts"],
        user_transcripts=state["user_transcripts"],
        frames_sent=state["frames_sent"],
        confirmed_video=state["confirmed_video"],
        dropped_s=round(state["dropped"] / 2 / 48000, 3),
        discarded_after_stop_s=round(state["discarded_after_stop"] / 2 / 48000, 3),
        tail=tail_summary,
        event_clock=clock.summary(),
        playback=state["playback"].summary(),
        audio_onsets=list(state["audio_onsets"]),
        out_turn=state["out_turn"].summary(tick_ms / 1000),
    )


class MossDuplexResult:
    """一次双工会话的产物。`pcm` 与输入等长，48 kHz mono s16le。"""

    def __init__(self, *, pcm, sample_rate, input_duration_s, events, responses, texts,
                 text_order, interrupts, user_transcripts, dropped_s,
                 discarded_after_stop_s=0.0, frames_sent=0, frames_deferred=0,
                 confirmed_video=None, tail=None,
                 event_clock=None, playback=None, audio_onsets=None, out_turn=None):
        self.pcm = pcm
        self.sample_rate = sample_rate
        self.input_duration_s = input_duration_s
        self.events = events
        self.responses = responses
        self.texts = texts
        self.text_order = list(text_order)
        self.interrupts = interrupts
        self.user_transcripts = user_transcripts
        self.frames_sent = frames_sent
        #: 恒 0：这一家推帧不看生成窗口（`feed()` 按素材时刻无条件推），没有「压住待发」这回事。
        #: 字段保留是为了四家产物同形。
        self.frames_deferred = frames_deferred
        #: 服务端回执的图像参数（`media.configured.data.video`）。**`frames_sent` 是我们推了
        #: 多少帧，这个数才是服务端打算怎么采样**——两者可能不一致，报告只能信后者。
        self.confirmed_video = confirmed_video
        self.dropped_s = dropped_s
        self.discarded_after_stop_s = discarded_after_stop_s
        #: `keep_tail=True` 时的收尾记录（`TailTracker.summary`）
        self.tail = tail
        #: 统一时钟的配对情况（`EventClock.summary`）：事件 `at_s` 是到达时刻还是消费时刻
        self.event_clock = event_clock
        #: 播放欠载记录（`UnderrunTracker.summary`）：同一轮第一块音频之后缓冲不够一拍的累计时长
        self.playback = playback
        #: 每一轮**首个非空音频帧**的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）。
        #: 本家下行是二进制帧、不带任何 id，归属按 `response.audio.started` 的 `run_id`。
        self.audio_onsets = list(audio_onsets or ())
        #: 产物每一拍属于哪一轮 `[{turn, start_s, end_s}]`（见 `agibot/providers/output_turns.py`）。
        self.out_turn = list(out_turn or ())

    @property
    def output_duration_s(self):
        return round(len(self.pcm) / 2 / self.sample_rate, 3)

    @property
    def text(self):
        """按**出现顺序**拼接的全部回复文本（被打断的只留已说的部分）。

        不能按 `run_id` 字典序排——那些是 uuid，字典序与时间序无关。实测 POV_14 两段回复
        `run-46ea…`（3.6 s）与 `run-a71b…`（9.2 s）字典序正好相反，拼出来是一段读不通的
        文本，看起来像"模型在重复"。顺序由 `text_order`（事件到达顺序）给出。
        """
        return "".join(self.texts.get(key, "") for key in self.text_order)

    @property
    def transcripts(self):
        return [{"run_id": key, "text": self.texts.get(key, "")} for key in self.text_order]


def _record_text(state, data):
    """记一段回复文本，并按**首次出现**的顺序登记 run_id。"""
    run_id = data.get("run_id") or ""
    if run_id and run_id not in state["texts"]:
        state["text_order"].append(run_id)
    state["texts"][run_id] = data.get("text") or ""


async def _drain(session, state, clock):
    """吸收事件到 `state`。音频块进 `pending`，时间点由写游标决定而不是这里。

    `at_s` 优先取 `_read_loop` 里入队前打的到达戳；取不到才退回消费时刻。
    """
    loop = asyncio.get_running_loop()
    tail = state.get("tail")
    async for kind, data in session.events():
        # `closed` 不经 `on_event`（`_read_loop` 直接入队），先 `take()` 会白记一条
        # `arrival_unpaired`——那个字段本该表示「配不上的业务事件」。
        if kind == "closed":
            return
        arrival = clock.take(kind)
        stamp = round(arrival if arrival is not None else clock.now(loop.time()), 3)
        if tail is not None:
            tail.activity(loop.time())
        if kind == "binary":
            # **每一轮首个非空音频帧**的到达戳：`response.audio.started → 模型轨起振` 混着
            # 「服务端生成到首包」与「音频自带的起音静音」，没有这个戳就分不开。
            turn_id = state["current_run_id"]
            if data and turn_id and turn_id not in state["audio_onset_seen"]:
                state["audio_onset_seen"].add(turn_id)
                state["audio_onsets"].append({"response_id": turn_id, "at_s": stamp,
                                              "bytes": len(data)})
            if tail is not None and not tail.recording:
                # 输入结束之后才起的那一轮：不进模型轨（见 `turn_tail` 模块注释）
                tail.drop(len(data))
                continue
            if turn_id and turn_id in state["cancelled_runs"]:
                # 这一轮已被停掉：stop 之前已经发出、还在路上的帧同样不能播
                state["discarded_after_stop"] += len(data)
                continue
            state["pending"].add(data, turn_id)
            continue
        state["events"].append({"at_s": stamp, "action": kind, "data": data})
        if tail is not None:
            run_id = (data or {}).get("run_id") if isinstance(data, dict) else None
            if kind == "response.audio.started":
                tail.turn_started(run_id or "moss", loop.time())
            elif kind in ("response.ended", "response.interrupted"):
                tail.turn_ended(run_id or "moss", loop.time())
            elif kind == "input.speech.stopped":
                tail.user_stopped(loop.time())
        if kind == "response.audio.started":
            state["responses"] += 1
            # 二进制帧不带任何 id：这一轮之后到达的音频都归到它。`run_id` 缺失时按轮序造键
            state["current_run_id"] = ((data or {}).get("run_id") if isinstance(data, dict) else None) \
                or f"turn{state['responses']}"
            if state.get("playback") is not None:
                state["playback"].start()
        elif kind == "output.transcript.updated":
            _record_text(state, data)
        elif kind == "output.transcript.done":
            _record_text(state, data)
        elif kind == "response.audio.stop":
            # 协议要求「立即停止播放并**清空已排队的音频**」。不清的话，写游标会把停话前
            # 已经缓冲的那一段继续写进产物——实测下行音频以 1.29 倍速到达，缓冲深的样本
            # 能在 stop 之后再多写出 3 秒，于是「被打断后多久停下」被算成 3.1 s（真实是即时）。
            # 这不是模型行为，是我们把"缓冲"当成了"还在说"。
            # **只丢被停的那一轮**：缓冲里还可能有别的轮没播完的尾巴，一并清掉会把模型
            # 正常说完的话抹去。`audio.stop` 带 `run_id`（实测 548 次全带），这是五家里
            # 唯一能精确命中轮次的一家。
            run_id = (data.get("run_id") if isinstance(data, dict) else None) \
                or state["current_run_id"] or ""
            if run_id:
                state["cancelled_runs"].add(run_id)
            discarded = state["pending"].drop_turn(run_id)
            # 清完缓冲这一轮的欠载窗口也结束：后面的静音是「被判定停话」，不是「音频没到」
            if state.get("playback") is not None:
                state["playback"].stop()
            state["discarded_after_stop"] += discarded
            state["interrupts"].append({"at_s": stamp, "kind": "stop",
                                        "reason": data.get("reason"),
                                        "run_id": run_id or None,
                                        "discarded_audio_s": round(discarded / 2 / 48000, 3)})
        elif kind in ("response.audio.done", "response.ended"):
            # 一轮正常说完：欠载窗口关闭。**`interrupted` 不能放这里**——
            # 它下面单独有分支要记 `interrupts[]`，放在这个 `elif` 里就永远走不到。
            if state.get("playback") is not None:
                state["playback"].stop()
        elif kind == "response.interrupted":
            if state.get("playback") is not None:
                state["playback"].stop()
            # 与 `audio.stop` 同刻到达（实测 324/582 场两条都有、0 场只有 `interrupted`），
            # 所以这一支的按轮丢弃是防御性的：`audio.stop` 一旦缺席，迟到的帧仍被拦住。
            run_id = (data.get("run_id") if isinstance(data, dict) else None) \
                or state["current_run_id"] or ""
            if run_id and run_id in state["cancelled_runs"]:
                pass  # 已经处理过，幂等
            elif run_id:
                state["cancelled_runs"].add(run_id)
                discarded = state["pending"].drop_turn(run_id)
                state["discarded_after_stop"] += discarded
            state["interrupts"].append({"at_s": stamp, "kind": "interrupted",
                                        "reason": data.get("reason"),
                                        "run_id": run_id or None,
                                        "spoken_text": data.get("text")})
        elif kind == "input.transcript.done":
            state["user_transcripts"].append({"at_s": stamp, "text": data.get("text")})
        elif kind == "closed":
            return
