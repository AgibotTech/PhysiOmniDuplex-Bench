"""豆包 Doubao-Seed-Realtime-1.0（模型号 `1.3.0.0`，全双工）的实时会话客户端。

与 DashScope omni-realtime、DashScope 双工会话、MOSS Live 三家并列而不共用基类——四家的
**轮次语义**与**传输形态**各不相同：

- DashScope omni-realtime：我方 `commit` 决定"这一轮到此为止"，再 `response.create` 要回答。
- DashScope 双工会话：服务端 VAD 判停，`turn_detection.interrupt_response` 决定是否被打断。
- MOSS Live：没有 `commit`，模型自己决定轮次，二进制带 tag 前缀，**支持视频帧**。
- **豆包：纯 JSON 文本帧，音频 base64 塞在字段里；图像走 `input_image_buffer.append`**
  （须在 `session.create` 里声明 `extension.video`，否则推帧不报错但模型当没看见）。

协议事实（2026-11-13 实测，见 `scripts/diagnostics/probe_doubao_duplex.py`）：

- 握手头 `X-Api-Key: <key>`（不是 Bearer），连上后第一条必须发 `session.create`，
  带 `model`（`1.3.0.0`，见 `credentials.DEFAULT_MODEL`）与**必填** `audio.output.voice`。
  网关 `/api/v3/seedrealtime`，配在 `.env` 的 `DOUBAO_ENDPOINT`。
- 上行只有 JSON：`input_audio_buffer.append{audio: base64}`。音频必须按 20 ms / 640 字节
  的节奏按墙钟推，快慢都会触发服务端错误；不推音频连接会被判超时（文档：10 分钟）。
- **服务端自己判停**（`conversation.item.input_audio_transcription.completed` 就是"用户说完了"），
  也可以发 `input_audio_buffer.commit` 强制判停。所以它**既有 VAD 也能被我方收口**。
- 下行音频是 `response.output_audio.delta{delta: base64}`，**24 kHz s16le**，
  且**那段 JSON 里没有 `response_id`**——"这段音频属于哪条回复"只能按到达顺序、
  在 `response.output_audio.started` 与 `.done` 之间归属。
- **下行音频以最高约 8 倍速成串到达**（实测某秒内到达 8.4 s 内容）。按到达顺序首尾相接会把
  时间轴压扁，落盘必须自带按墙钟推进的写游标（同 `OmniLiveSession` / `MossLiveSession`）。
- **服务端会因用户插话主动打断**：实测用户开口后旧回复 0.7 s 内停住，并先发显式
  `response.canceled` 再 `response.done`，所以停止时刻能按事件算。这一条与 MOSS 的
  `response.audio.stop{reason:"barge-in"}` 机制不同，但"会不会停"的答案相同。
- **纯静音时不会主动开口**（2×20 s 实测 0 次）。要它先说话只能走客户端驱动：
  `speech_text_buffer.commit{text}`。

**Function Calling**（1.3.0.0 文档 p.6/p.20，2026-11-15 核对）：

- `tools` 是 `session` 下的字段，**与 `audio` 平级**，标准 JSON Schema
  （`{"type":"function","name":…,"description":…,"parameters":{…}}`）。
- 下行 `response.function_call_arguments.done` 的 `items` 是**数组**（文档示例一轮并行调了
  两个），每项 `{id, type:"function_call", call_id, name, arguments}`，
  且 **`arguments` 是 JSON 字符串**，要再 `json.loads` 一次。
- 回填走 `conversation.item.create` + `role="tool"` + 同一个 `call_id`；文档说回填后
  「模型再继续生成回复」——即**会触发第二轮**，不用时必须自己决定要不要回填。
- **没有 `tool_choice`**：文档全文只有 `tools`，无法强制调用。
"""

import asyncio
import base64
import inspect
import json

import websockets

from agibot.providers.doubao.credentials import (
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    DoubaoCredentials,
    check_model,
)
from agibot.providers.event_clock import EventClock
from agibot.providers.output_turns import OutputTurns
from agibot.providers.pending import PendingAudio
from agibot.providers.playback import UnderrunTracker
from agibot.providers.turn_tail import TailTracker


class DoubaoDuplexError(RuntimeError):
    """协议或服务端错误。`payload` 是服务端 `error` 事件的原样内容。"""

    def __init__(self, message, *, payload=None):
        super().__init__(message)
        self.payload = payload


def connect(url, headers, **kwargs):
    """`websockets.connect` 的头参数名在两种构建里不同（`additional_headers` / `extra_headers`）。

    按签名选，不 try/except 包住调用——参数不匹配的 TypeError 在 `__aenter__` 里抛，包住调用接不到。
    """
    params = inspect.signature(websockets.connect).parameters
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, **{key: headers}, **kwargs)


class DoubaoDuplexSession:
    """一次长连接会话。`async with` 进出；`events()` 是唯一的下行入口。

    与 `MossLiveSession` 一样，**不在 `push_*` 里返回任何东西**：模型自己决定何时产出，
    把"我决定说话了"塞进 `push_*` 的返回值就把"自己决定何时产出"从被测系统里拿走了。
    """

    def __init__(self, credentials, *, model=DEFAULT_MODEL, voice=DEFAULT_VOICE,
                 instructions=None, output_format="pcm_s16le", endpoint=None,
                 video=False, frame_format="JPEG", frame_rate=2, timeout=30.0,
                 tools=None, on_event=None):
        if not isinstance(credentials, DoubaoCredentials):
            raise TypeError("credentials 必须是 DoubaoCredentials")
        check_model(model)
        self._credentials = credentials
        self._model = model
        self._voice = voice
        self._instructions = instructions
        self._output_format = output_format
        # 网关来自凭证（`.env`）；调用方显式指定时以它为准
        self._endpoint = endpoint or credentials.endpoint
        self._video = video
        self._frame_format = frame_format
        self._frame_rate = frame_rate
        self._timeout = timeout
        # 只做原样透传：schema 是对外契约，provider 层不该替调用方改写它
        self._tools = tuple(tools or ())
        #: 每收到一条事件回调一次（`(kind, data)`），在送进 `self._queue` 之前——与
        #: `MossLiveSession.on_event` 同一个理由：`events()` 的消费端被拍切片推迟，
        #: 回调在 `_read_loop()` 里触发才是最贴近真实到达时刻的点，见
        #: `docs/shared/raw_events.md`。
        self._on_event = on_event
        self._ws = None
        self._queue = asyncio.Queue()
        self._reader = None
        self._closed = None
        self._session_id = None
        self._event_seq = 0
        self._frames_sent = 0

    @property
    def model(self):
        return self._model

    @property
    def voice(self):
        return self._voice

    @property
    def instructions(self):
        return self._instructions

    @property
    def video(self):
        return self._video

    @property
    def frames_sent(self):
        return self._frames_sent

    @property
    def tools(self):
        return self._tools

    @property
    def session_id(self):
        return self._session_id

    @property
    def closed(self):
        """连接关闭时的 `(code, reason)`；仍开着则为 `None`。"""
        return self._closed

    def _next_event_id(self):
        self._event_seq += 1
        return f"event_{self._event_seq}"

    def _create_payload(self):
        """`session.create` 的完整报文。抽出来是为了能离线断言结构（`tools` 放没放对层）。"""
        session = {
            "model": self._model,
            "audio": {
                "input": {"format": {"type": "pcm", "rate": INPUT_SAMPLE_RATE}},
                "output": {"format": {"type": self._output_format,
                                      "rate": OUTPUT_SAMPLE_RATE},
                           "voice": self._voice},
            },
        }
        if self._instructions:
            session["instructions"] = self._instructions
        if self._tools:
            # 空数组与"不传"在服务端是不是一回事没有文档，所以空就不传
            session["tools"] = list(self._tools)
        payload = {"type": "session.create", "event_id": self._next_event_id(),
                   "session": session}
        if self._video:
            # 不声明 video 块时推帧不会报错，但模型当没看见——所以声明是必须的
            payload["extension"] = {"video": {"frame_format": self._frame_format,
                                              "frame_rate": self._frame_rate}}
        return payload

    async def __aenter__(self):
        self._ws = await connect(
            self._endpoint, self._credentials.headers, ping_interval=None,
            open_timeout=30, close_timeout=0.5, max_size=None,
        ).__aenter__()
        self._reader = asyncio.ensure_future(self._read_loop())
        await self._send(self._create_payload())
        created = await self._await("session.created")
        self._session_id = (created.get("session") or {}).get("id")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._ws is None:
            return
        try:
            await self._send({"type": "session.close", "event_id": self._next_event_id()})
            await self._await("session.closed", timeout=3.0)
        except Exception:  # noqa: BLE001 —— 收尾失败不掩盖调用方的异常
            pass
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001
            pass
        self._ws = None

    async def _send(self, payload):
        await self._ws.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    async def _read_loop(self):
        """读协程：全部是 JSON 文本帧（服务端不发二进制）。"""
        try:
            while True:
                message = await self._ws.recv()
                if isinstance(message, bytes):
                    message = message.decode("utf-8", "replace")
                try:
                    event = json.loads(message)
                except ValueError:
                    if self._on_event is not None:
                        self._on_event("bad_frame", {"raw": message[:400]})
                    await self._queue.put(("bad_frame", {"raw": message[:400]}))
                    continue
                etype = event.get("type") or ""
                if etype == "error":
                    if self._on_event is not None:
                        self._on_event("error", event)
                    await self._queue.put(("error", event))
                    continue
                if self._on_event is not None:
                    self._on_event(etype, event)
                await self._queue.put((etype, event))
        except websockets.exceptions.ConnectionClosed as exc:
            self._closed = (exc.code, exc.reason)
            await self._queue.put(("closed", {"code": exc.code, "reason": exc.reason}))
        except asyncio.CancelledError:
            raise

    async def _await(self, etype, timeout=None):
        """读到指定事件为止；中间事件**丢弃**（只在握手/收尾阶段用，那时还没有产出）。"""
        deadline = timeout or self._timeout
        try:
            while True:
                kind, data = await asyncio.wait_for(self._queue.get(), timeout=deadline)
                if kind in ("error", "bad_frame"):
                    raise DoubaoDuplexError(f"会话错误: {data}", payload=data)
                if kind == "closed":
                    raise DoubaoDuplexError(f"连接已关闭: {data}", payload=data)
                if kind == etype:
                    return data
        except asyncio.TimeoutError:
            raise DoubaoDuplexError(f"等待 {etype} 超时（{deadline}s）") from None

    async def push_audio(self, pcm):
        """16 kHz mono PCM16 裸流，base64 塞进 `input_audio_buffer.append`。

        文档要求 20 ms 一片（640 字节）并按实时节奏发。调用方负责节奏。
        """
        if pcm:
            await self._send({"type": "input_audio_buffer.append",
                              "audio": base64.b64encode(pcm).decode("ascii")})

    async def push_frame(self, image):
        """单帧图片（JPEG/PNG，须与 `frame_format` 一致）。仅 1.3.0.0 认。

        网关硬上限 2 FPS，**超出的帧被静默丢弃**——所以推多了不会报错，只会让
        "模型看到了哪一帧"变得不可知。调用方必须自己控速。
        """
        if not self._video:
            raise RuntimeError("会话未开启 video，push_frame 无效（帧会被静默忽略）")
        if image:
            await self._send({"type": "input_image_buffer.append",
                              "image": base64.b64encode(image).decode("ascii")})
            self._frames_sent += 1

    async def commit(self):
        """强制判停："确认音频 query 发送完毕"。服务端自己也会判停，这是额外收口手段。"""
        await self._send({"type": "input_audio_buffer.commit",
                          "event_id": self._next_event_id()})

    async def cancel(self):
        """客户端主动打断。用户插话时服务端自己会停（见 `credentials.py`）；这个方法用于
        **不等服务端判停**的场合——比如工具通道拿完参数后立刻掐掉第二轮。"""
        await self._send({"type": "response.cancel", "event_id": self._next_event_id()})

    async def speak(self, text):
        """客户端驱动的开口（打招呼）。模型不会在静音里主动说话，只能这样让它先出声。"""
        await self._send({"type": "speech_text_buffer.commit",
                          "event_id": self._next_event_id(),
                          "speech_id": self._next_event_id(),
                          "text": text})

    async def push_tool_result(self, call_id, text):
        """回填 Function Calling 结果（`conversation.item.create` + `role=tool`）。

        **回填会触发第二轮生成**（文档 p.17「模型再继续生成回复」）——感知评测只要这一拍的
        工具参数，不要它接着说话，所以默认**不回填**。这个方法留着给"服务端不回填就不收尾"
        那种情形兜底，以及给探针量两种行为。
        """
        await self._send({"type": "conversation.item.create",
                          "event_id": self._next_event_id(),
                          "items": [{"call_id": call_id, "role": "tool",
                                     "content": [{"type": "input_text", "text": text}]}]})

    async def push_user_text(self, text):
        """插一条**用户文本消息**（`conversation.item.create` + `role=user`，文档 p.13）。

        用途：当驱动方需要一个"该你回答了"的显式信号时，用它代替等服务端 VAD 判停。
        豆包的轮次完全由服务端 VAD 决定，而我们按固定拍长硬切音频时，连续说话的素材
        永远等不到判停（实测 POV_01 七拍只有 1 次 ASR 定稿、0 拍调工具）。
        """
        await self._send({"type": "conversation.item.create",
                          "event_id": self._next_event_id(),
                          "items": [{"type": "message", "role": "user",
                                     "content": [{"type": "input_text", "text": text}]}]})

    async def events(self):
        """异步迭代下行事件，产出 `(type, event)`。

        连接关闭后仍会把队列里剩下的读完，再产出一条 `("closed", …)` 并结束。
        """
        while True:
            kind, data = await self._queue.get()
            yield kind, data
            if kind == "closed":
                return


class DoubaoDuplexResult:
    """一次双工会话的产物。`pcm` 与输入同时间轴，24 kHz mono s16le。"""

    def __init__(self, *, pcm, sample_rate, input_duration_s, events, responses, texts,
                 text_order, segments, user_transcripts, cancels, frames_sent=0,
                 frames_deferred=0,
                 commit_after_input=False, dropped_s=0.0, discarded_after_cancel_s=0.0,
                 tool_calls=None, tail=None, event_clock=None,
                 playback=None, audio_onsets=None, out_turn=None):
        self.pcm = pcm
        self.sample_rate = sample_rate
        self.input_duration_s = input_duration_s
        self.events = events
        self.responses = responses
        self.texts = texts
        self.text_order = list(text_order)
        self.segments = segments
        self.user_transcripts = user_transcripts
        self.cancels = cancels
        self.frames_sent = frames_sent
        #: 恒 0：这一家推帧不看生成窗口（`feed()` 按素材时刻无条件推），没有「压住待发」这回事。
        #: 字段保留是为了四家产物同形——读的人不会因为「少一个键」以为没测。
        self.frames_deferred = frames_deferred
        # 实际发没发 commit——报告指纹要记这个而不是"默认值"，否则续跑读盘时说不清
        self.commit_after_input = commit_after_input
        self.dropped_s = dropped_s
        self.discarded_after_cancel_s = discarded_after_cancel_s
        # 每次 `response.function_call_arguments.done` 一项：`{at_s, items:[…]}`
        self.tool_calls = list(tool_calls or ())
        #: `keep_tail=True` 时的收尾记录（`TailTracker.summary`）
        self.tail = tail
        #: 统一时钟的配对情况（`EventClock.summary`）：事件 `at_s` 是到达时刻还是消费时刻
        self.event_clock = event_clock
        #: 播放欠载记录（`UnderrunTracker.summary`）
        self.playback = playback
        #: 每一段**首个非空音频块**的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）。
        #: 下行音频块不带 `response_id`，归属按 `output_audio.started` 开的那一段。
        self.audio_onsets = list(audio_onsets or ())
        #: 产物每一拍属于哪一段 `[{turn, start_s, end_s}]`（见 `agibot/providers/output_turns.py`）。
        self.out_turn = list(out_turn or ())

    @property
    def output_duration_s(self):
        return round(len(self.pcm) / 2 / self.sample_rate, 3)

    @property
    def text(self):
        """按**出现顺序**拼接的全部回复文本。

        不能按 `response_id` 字典序排——那些是雪花号，字典序与时间序无关。
        顺序由 `text_order`（事件到达顺序）给出。
        """
        return "".join(self.texts.get(key, "") for key in self.text_order)

    @property
    def transcripts(self):
        return [{"response_id": key, "text": self.texts.get(key, "")} for key in self.text_order]


async def run_duplex(credentials, pcm16, *, model=DEFAULT_MODEL, voice=DEFAULT_VOICE,
                     instructions=None, tick_ms=30, chunk_ms=20, flush_s=8.0,
                     commit_after_input=None, cancel_on_user_speech=False,
                     keep_flush=False, endpoint=None, frames=None, fps=1.0,
                     frame_format="JPEG", tools=None, keep_tail=False, tail_tracker=None,
                     feed_timeline=None, session_factory=None):
    """把一条 16 kHz 用户音轨按墙钟喂进去，返回**与输入同时间轴**的模型轨。

    返回 `DoubaoDuplexResult`：`pcm` 是 24 kHz mono s16le、默认长度 = 输入长度；`events` 是原始
    事件流；`segments` 是按 `output_audio.started → .done` 切出来的回复段（音频块不带
    `response_id`，只能按到达顺序归属，这个字段就是那次归属的结果）。

    为什么必须写游标：实测下行音频成串到达、某秒内能到 8.4 s 内容，按到达顺序拼接会把
    时间轴压扁，"第几秒开口"这类指标全部作废。

    `commit_after_input` 在输入放完后额外发一次 `input_audio_buffer.commit`。**会话层默认发**：
    探针设置（推完素材即断流 + 带噪短片段）下不发它一句话都不回（实测 0/3 → 3/3）。
    这不是协议要求，驱动方按口径决定——fdb 的 `run_doubao_duplex` 默认不发。

    `cancel_on_user_speech` 在用户开口时**替模型抢先**发 `response.cancel`。**默认关闭**：
    服务端本来就 0.7 s 内自己停，抢在前面发等于把我方的动作记成它的反应，
    "停止时刻"这项指标会被自己的取消事件污染。要量它自己的让话轮行为就必须保持关闭。

    `keep_flush` 决定**要不要把尾部那段留下**，两种素材需要相反的答案：

    - `False`（默认，FDB 口径）：裁到输入长度。FDB 的任务是"用户说话时模型该不该出声"，
      超出的部分不属于这件事；留长会让"用户在最后一秒说完、模型两秒后才答"这类样本的
      延迟永远算不出来。
    - `True`（轮次式素材）：保留 `flush_s` 那段。这类素材是"用户说完 → 模型回答"，
      回复**必然**落在输入结束之后，按 FDB 口径裁完一个字都不剩。

    `keep_tail` 比 `keep_flush` 再进一步：flush 之后**接着推静音、接着写**，直到这一轮说完
    （`TailTracker`：`response.created` → `response.done` / `response.canceled`），整段保留。
    固定 flush 解决不了「片尾才开口、一句话比 flush 还长」的回答。
    """
    check_model(model)
    if commit_after_input is None:
        commit_after_input = True
    input_s = len(pcm16) / 2 / INPUT_SAMPLE_RATE
    chunk_bytes = int(INPUT_SAMPLE_RATE * chunk_ms / 1000) * 2
    tick_bytes = int(OUTPUT_SAMPLE_RATE * tick_ms / 1000) * 2
    total_ticks = int(round((input_s + flush_s) * 1000 / tick_ms))

    state = {
        # 待播音频按段分段：取消时只丢被取消那一段，别的段（比如上一轮没播完的尾巴）保留。
        # 本家音频块不带 `response_id`，段的键取 `output_audio.started` 那一段（见 `_drain`）。
        "pending": PendingAudio(), "out": bytearray(), "events": [], "responses": 0,
        "dropped": 0, "texts": {}, "text_order": [], "user_transcripts": [],
        "cancels": [], "discarded_after_cancel": 0, "segments": [], "open_segment": None,
        # 已被取消的段：取消之后那一段的音频块还会继续到达（取消前已发出的仍在路上），
        # 一律不播。实测 462 次 `response.canceled` **都不带 `response_id`**，所以键只能取
        # 「当前正在播的那一段」（`current_response` / `open_segment`）。
        "cancelled_turns": set(),
        # 每一段首个非空音频块的到达戳，与已记过的轮次（见 `_drain` 的音频分支）
        "audio_onsets": [], "audio_onset_seen": set(),
        # 产物每一拍属于哪一段：与 `pending` 互补，那个记「还没播的是谁」
        "out_turn": OutputTurns(),
        # 当前这一段归属的轮次：音频块本身不带 `response_id`，只能按
        # `output_audio.started` / `.done` 的顺序配（见 `_drain` 模块注释）
        "current_response": "",
        "user_speaking": False, "cancel_sent_for": None, "frames_sent": 0,
        "tool_calls": [],
        "tail": (tail_tracker or TailTracker()) if keep_tail else None, "done": False,
        # 播放欠载（复核项 E）：同一轮内第一块音频之后缓冲不够一拍的那些拍，只用于标记结果不可靠
        "playback": UnderrunTracker(tick_ms),
    }
    frames = tuple(frames or ())

    # 统一时钟：零点在 `feed` / `capture` / `_drain` 启动之前建好，三者共用；事件到达戳在
    # `_read_loop` 里入队前打（见 `agibot/providers/event_clock.py`）。
    clock = EventClock()
    factory = session_factory or DoubaoDuplexSession
    async with factory(credentials, model=model, voice=voice,
                       instructions=instructions,
                       endpoint=endpoint, video=bool(frames),
                       frame_format=frame_format, tools=tools,
                       on_event=clock.on_event) as session:
        clock.arm()
        if feed_timeline is not None:
            feed_timeline.set_origin(clock.t0)

        async def feed():
            loop = asyncio.get_running_loop()
            started = clock.t0
            sent = 0
            for offset in range(0, len(pcm16), chunk_bytes):
                due = started + (offset / 2 / INPUT_SAMPLE_RATE)
                delay = due - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                await session.push_audio(pcm16[offset:offset + chunk_bytes])
                media_ms = (offset + chunk_bytes) / 2 / INPUT_SAMPLE_RATE * 1000
                if feed_timeline is not None:
                    feed_timeline.mark(min(media_ms, input_s * 1000))
                # 帧跟着素材时刻走，与输入同一条时间轴；网关 2 FPS 上限靠 fps 自己守
                while sent < len(frames) and sent * 1000.0 / (fps or 1.0) <= media_ms:
                    frame = frames[sent]
                    await session.push_frame(
                        frame.read_bytes() if hasattr(frame, "read_bytes") else frame)
                    if feed_timeline is not None:
                        feed_timeline.mark(sent / (fps or 1.0) * 1000, "frame")
                    sent += 1
                    state["frames_sent"] += 1
            if commit_after_input:
                await session.commit()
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
            queue = asyncio.ensure_future(_drain(session, state, clock, cancel_on_user_speech))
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
                    # 这一拍播的是哪一段（补静音之前记：静音拍不属于任何一段）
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
                state["tail_summary"] = tail.summary(loop.time(),
                                                     bytes_per_s=OUTPUT_SAMPLE_RATE * 2)

        await asyncio.gather(feed(), capture())

    keep = (len(state["out"]) if (keep_flush or keep_tail)
            else int(input_s * OUTPUT_SAMPLE_RATE) * 2)
    if len(state["out"]) > keep:
        state["dropped"] += len(state["out"]) - keep
        state["out"] = state["out"][:keep]
    pcm = bytes(state["out"])
    tail_summary = state.get("tail_summary")
    return DoubaoDuplexResult(
        pcm=pcm, sample_rate=OUTPUT_SAMPLE_RATE,
        input_duration_s=input_s, events=state["events"],
        responses=state["responses"], texts=state["texts"],
        text_order=state["text_order"], segments=state["segments"],
        user_transcripts=state["user_transcripts"], cancels=state["cancels"],
        frames_sent=state["frames_sent"], commit_after_input=commit_after_input,
        dropped_s=round(state["dropped"] / 2 / OUTPUT_SAMPLE_RATE, 3),
        discarded_after_cancel_s=round(state["discarded_after_cancel"] / 2 / OUTPUT_SAMPLE_RATE, 3),
        tool_calls=state["tool_calls"],
        tail=tail_summary,
        event_clock=clock.summary(),
        playback=state["playback"].summary(),
        audio_onsets=list(state["audio_onsets"]),
        out_turn=state["out_turn"].summary(tick_ms / 1000),
    )


async def _drain(session, state, clock, cancel_on_user_speech):
    """吸收事件到 `state`。音频块进 `pending`，时间点由写游标决定而不是这里。

    **下行音频块不带 `response_id`**，所以归属靠顺序：`output_audio.started` 开段，
    之后的音频都算这一段，直到 `output_audio.done`。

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
        if kind == "response.output_audio.delta":
            piece = _b64(data.get("delta") or "")
            # 音频块本身不带 `response_id`：归属只看 `output_audio.started` 开的那一段。
            # **每一段首个非空块**的到达戳记下来——`response.created → 模型轨起振` 混着
            # 「服务端生成到首包」与「音频自带的起音静音」，没有这个戳就分不开。
            turn_id = state["current_response"]
            if piece and turn_id and turn_id not in state["audio_onset_seen"]:
                state["audio_onset_seen"].add(turn_id)
                state["audio_onsets"].append({"response_id": turn_id, "at_s": stamp,
                                              "bytes": len(piece)})
            if tail is not None and not tail.recording:
                # 输入结束之后才起的那一轮（常常就是我方 commit 催出来的）：不进模型轨
                tail.drop(len(piece))
                continue
            if turn_id and turn_id in state["cancelled_turns"]:
                # 这一段已经被取消：取消前已经发出、还在路上的音频同样不能播。
                # 只清取消那一刻积压是不够的——那些迟到块会被重新塞回缓冲播出去。
                state["discarded_after_cancel"] += len(piece)
                continue
            state["pending"].add(piece, turn_id)
            if state["open_segment"] is not None:
                state["open_segment"]["audio_bytes"] += len(piece)
                state["open_segment"]["audio_last_s"] = stamp
            continue
        state["events"].append({"at_s": stamp, "type": kind, "data": data})
        if tail is not None:
            # 一轮从 `response.created` 开到 `response.done` / `response.canceled`。`done` 不带
            # question_id（实测只有 usage），所以收尾时把所有在说的轮次一起关掉
            if kind == "response.created":
                tail.turn_started(data.get("question_id") or "doubao", loop.time())
            elif kind in ("response.done", "response.canceled"):
                tail.turn_ended_all(loop.time())
            elif kind == "conversation.item.input_audio_transcription.completed":
                tail.user_stopped(loop.time())
        if kind == "response.created":
            # 一轮对话开始。**它比 output_audio.started 早**；段边界仍以
            # output_audio.started 为准，这里只记下来
            state["responses_created"] = state.get("responses_created", 0) + 1
        elif kind == "response.output_audio.started":
            state["responses"] += 1
            # 这一段音频归属的轮次键：`response_id` 可能为空（段边界才是协议事实），
            # 空的时候按段序造一个稳定键，`audio_onsets` 用它分组
            state["current_response"] = (data.get("response_id")
                                         or f"turn{state['responses']}")
            if state.get("playback") is not None:
                state["playback"].start()
            segment = {"response_id": data.get("response_id"),
                       "tts_type": data.get("tts_type"),
                       "started_s": stamp, "done_s": None,
                       "audio_bytes": 0, "audio_last_s": None, "text": None}
            state["segments"].append(segment)
            state["open_segment"] = segment
        elif kind == "response.output_audio.done":
            if state["open_segment"] is not None:
                state["open_segment"]["done_s"] = stamp
                state["open_segment"] = None
        elif kind == "response.done":
            # **`output_audio.done` 不一定来**：实测第一段回复只有 `response.done` 收尾。
            # 只认 `output_audio.done` 会让那段永远闭不上，`audio_bytes` 一直累加到下一段头上去。
            if state["open_segment"] is not None:
                state["open_segment"]["done_s"] = stamp
                state["open_segment"]["closed_by"] = "response.done"
                state["open_segment"] = None
            if state.get("playback") is not None:
                state["playback"].stop()
        elif kind == "response.output_text.done":
            _record_text(state, data)
        elif kind == "response.function_call_arguments.done":
            # 一轮可以带多个 FC 项（文档示例一轮两个），所以整批记下来而不是只取第一个
            items = data.get("items")
            if isinstance(items, list):
                state["tool_calls"].append({"at_s": stamp, "items": items})
            else:
                state["tool_calls"].append({"at_s": stamp, "items": [], "raw": data})
        elif kind == "conversation.item.input_audio_transcription.completed":
            state["user_transcripts"].append({"at_s": stamp, "text": data.get("text")})
            state["user_speaking"] = False
        elif kind == "conversation.item.input_audio_transcription.started":
            state["user_speaking"] = True
            if cancel_on_user_speech and state["open_segment"] is not None:
                # 服务端约 0.7 s 后才自己停；我方抢先发 cancel，让停止时刻归我方所有
                # （只有显式测「我方主动打断」的场景才开这个开关）
                target = state["open_segment"]["response_id"]
                if state["cancel_sent_for"] != target:
                    state["cancel_sent_for"] = target
                    await session.cancel()
        elif kind == "response.canceled":
            # 欠载窗口必须在这里关掉：取消之后这一轮已经不播了，再按 `pending` 补静音会把
            # 「回复提前结束」记成一串欠载，`response.done` 也可能根本不来。
            # MOSS 在四个结束事件上都 `stop()`，这里原来漏了——与另三家不同口径。
            if state.get("playback") is not None:
                state["playback"].stop()
            # **只丢被取消那一段**：缓冲里还可能有上一段正常说完、尾巴没播完的音频，
            # 取消新的这一段不该动它（omni / GPT 上实测过 10 / 14 个 case、最长 23.4 s）。
            # `response.canceled` **不带 `response_id`**（462 次全无），键只能从
            # 「正在播的那一段」取：先看 `open_segment`，再退到 `current_response`。
            turn_id = (data.get("response_id")
                       or (state["open_segment"] or {}).get("response_id")
                       or state["current_response"] or "")
            if turn_id:
                state["cancelled_turns"].add(turn_id)
            discarded = state["pending"].drop_turn(turn_id)
            state["discarded_after_cancel"] += discarded
            state["cancels"].append({"at_s": stamp, "response_id": turn_id or None,
                                     "discarded_audio_s": round(discarded / 2 / OUTPUT_SAMPLE_RATE, 3)})
            if state["open_segment"] is not None:
                state["open_segment"]["done_s"] = stamp
                state["open_segment"]["canceled"] = True
                state["open_segment"] = None
        elif kind == "error":
            state["events"].append({"at_s": stamp, "type": "error", "data": data})
        elif kind == "closed":
            return


def _record_text(state, data):
    """记一段回复文本，并按**首次出现**的顺序登记 `response_id`。"""
    response_id = data.get("response_id") or ""
    if response_id and response_id not in state["texts"]:
        state["text_order"].append(response_id)
    state["texts"][response_id] = data.get("text") or ""
    for segment in state["segments"]:
        if segment["response_id"] == response_id:
            segment["text"] = data.get("text")
            break


def _b64(text):
    try:
        return base64.b64decode(text)
    except Exception:  # noqa: BLE001 —— 解不开就丢这一块，不让一条坏包带走整轮
        return b""
