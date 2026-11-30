"""Azure OpenAI v1 GPT Realtime 裸会话与时间对齐双工驱动。

协议经 2026-11-21 对目标 Azure deployment 实测：v1 WebSocket 使用 ``api-key``，会话 schema
是 GA 的嵌套 ``audio.input/output``；PCM 输入和输出均为 24 kHz。仓库统一给 provider 16 kHz
PCM，因此本模块在上行边界重采样为 24 kHz。
"""

import asyncio
import base64
import inspect
import json
import uuid
from array import array

import websockets
from websockets.exceptions import ConnectionClosed

from agibot.core.raw_events import redact_payload
from agibot.providers.gpt_realtime.credentials import (
    DEFAULT_MODEL, DEFAULT_VOICE, INPUT_SAMPLE_RATE, OUTPUT_SAMPLE_RATE, WIRE_SAMPLE_RATE,
    GptRealtimeCredentials,
)
from agibot.providers.event_clock import EventClock
from agibot.providers.pending import PendingAudio
from agibot.providers.output_turns import OutputTurns
from agibot.providers.playback import UnderrunTracker
from agibot.providers.turn_tail import TailTracker

DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_SILENCE_DURATION_MS = 500
#: `semantic_vad` 用语义分类器判停，没有 threshold / silence_duration_ms，只有 `eagerness`
#: （`auto` 等价 `medium`，官方默认）。`semantic_vad_ec` 是百炼 3.8 的专属档，本家没有。
VAD_TYPES = ("server_vad", "semantic_vad")
TURN_DETECTIONS = VAD_TYPES + ("manual",)
EAGERNESS_LEVELS = ("low", "medium", "high", "auto")
DEFAULT_EAGERNESS = "auto"
#: `session.reasoning.effort` 的五档（官方 API 参考 `RealtimeReasoningEffort`）。
#: 本家默认是 `low`；`None` = 不下发，让服务端用它自己的默认值。
REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
_AUDIO_DELTA = "response.output_audio.delta"
_TEXT_DELTAS = ("response.output_text.delta", "response.output_audio_transcript.delta")


class GptRealtimeError(RuntimeError):
    def __init__(self, message, *, code=None, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = redact_payload("error", payload)


def _redact_known_secret(value, secret):
    """把当前凭证值从服务端错误/断线说明里剔除；不修改服务端原对象。"""
    if not secret:
        return value
    if isinstance(value, dict):
        return {key: _redact_known_secret(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_known_secret(item, secret) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_known_secret(item, secret) for item in value)
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    return value


def connect(url, headers, **kwargs):
    params = inspect.signature(websockets.connect).parameters
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, **{key: headers}, **kwargs)


def _resample_16_to_24(pcm):
    """PCM16 mono 16 kHz → 24 kHz；分块独立插值，保持每块时长精确。"""
    if not pcm:
        return b""
    samples = array("h")
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    if len(samples) < 2:
        return pcm
    out_len = int(round(len(samples) * WIRE_SAMPLE_RATE / INPUT_SAMPLE_RATE))
    out = array("h")
    for j in range(out_len):
        pos = j * INPUT_SAMPLE_RATE / WIRE_SAMPLE_RATE
        left = min(int(pos), len(samples) - 1)
        right = min(left + 1, len(samples) - 1)
        frac = pos - left
        out.append(int(round(samples[left] * (1.0 - frac) + samples[right] * frac)))
    return out.tobytes()


class GptRealtimeLiveSession:
    def __init__(self, credentials, *, model=DEFAULT_MODEL, voice=DEFAULT_VOICE,
                 instructions=None, modalities=("text", "audio"), turn_detection="server_vad",
                 vad_threshold=DEFAULT_VAD_THRESHOLD,
                 silence_duration_ms=DEFAULT_SILENCE_DURATION_MS,
                 interrupt_response=True, transcription_model=None, timeout=60.0, on_event=None,
                 tools=None, tool_choice="auto", truncation=None, reasoning_effort=None,
                 eagerness=DEFAULT_EAGERNESS):
        if not isinstance(credentials, GptRealtimeCredentials):
            raise TypeError("credentials 必须是 GptRealtimeCredentials")
        if turn_detection not in TURN_DETECTIONS:
            raise ValueError(f"turn_detection 只能是 {TURN_DETECTIONS} 之一")
        if eagerness not in EAGERNESS_LEVELS:
            raise ValueError(f"eagerness 只能是 {EAGERNESS_LEVELS} 之一")
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning_effort 只能是 {REASONING_EFFORTS} 之一或 None")
        self._credentials = credentials
        self._model = model or DEFAULT_MODEL
        self._voice = voice or DEFAULT_VOICE
        self._instructions = instructions
        self._modalities = tuple(modalities)
        self._turn_detection = turn_detection
        self._vad_threshold = vad_threshold
        self._silence_duration_ms = silence_duration_ms
        self._interrupt_response = interrupt_response
        #: 只在 `semantic_vad` 下下发；`server_vad` 没有这个字段。
        self._eagerness = eagerness
        self._transcription_model = transcription_model
        self._timeout = timeout
        #: Function Calling 的工具定义（OpenAI 形，顶层原样下发；本家有 `tool_choice`）。
        self._tools = tuple(tools or ())
        self._tool_choice = tool_choice
        #: 上下文超限时怎么裁历史。`None` = 不下发（用服务端默认 `auto`）。
        #:
        #: **多片段 session 必须设**：65 s 素材 + 14 段往返能把输入推到 42k tokens，
        #: 而 Azure 在约 36k 之后开始回 `inference_rate_limit_exceeded: too many tokens`
        #: （2026-11-25 回归批：117 次响应 14 次失败，其中 6 场是总结轮）。
        #: `{"type": "retention_ratio", "retention_ratio": 0.8, "token_limits":
        #: {"post_instructions": N}}` 让服务端在接近上限前主动多丢一些旧消息。
        self._truncation = truncation
        #: `session.reasoning.effort`。`None` = 不下发（用服务端默认 `low`）。
        #:
        #: **不显式下发时这一档是模型属性、不是本次配置**，所以指纹里记 `None` 而不是猜成
        #: `"low"`——猜了就会让「同一份配置」在服务端换了默认值之后仍然显示为没变。
        self._reasoning_effort = reasoning_effort
        self._on_event = on_event
        self._ws = None
        self._queue = asyncio.Queue()
        self._reader = None
        self._closed = None
        self._event_seq = 0
        self._frames_sent = 0

    @property
    def model(self): return self._model
    @property
    def deployment(self): return self._model
    @property
    def voice(self): return self._voice
    @property
    def instructions(self): return self._instructions
    @property
    def frames_sent(self): return self._frames_sent
    @property
    def closed(self): return self._closed
    @property
    def audio_output(self): return "audio" in self._modalities

    @property
    def tools(self): return self._tools

    def _session_payload(self):
        if self._turn_detection == "server_vad":
            turn = {"type": "server_vad", "threshold": self._vad_threshold,
                    "silence_duration_ms": self._silence_duration_ms,
                    "create_response": True,
                    "interrupt_response": self._interrupt_response}
        elif self._turn_detection == "semantic_vad":
            # 官方 semantic_vad 没有 threshold / silence_duration_ms，只有 eagerness
            turn = {"type": "semantic_vad", "eagerness": self._eagerness,
                    "create_response": True,
                    "interrupt_response": self._interrupt_response}
        else:
            turn = None
        audio_input = {"format": {"type": "audio/pcm", "rate": WIRE_SAMPLE_RATE},
                       "turn_detection": turn}
        if self._transcription_model:
            audio_input["transcription"] = {"model": self._transcription_model}
        session = {"type": "realtime", "output_modalities": list(self._modalities),
                   "audio": {"input": audio_input}}
        if self.audio_output:
            session["audio"]["output"] = {
                "format": {"type": "audio/pcm", "rate": OUTPUT_SAMPLE_RATE},
                "voice": self._voice,
            }
        if self._instructions:
            session["instructions"] = self._instructions
        if self._truncation is not None:
            session["truncation"] = self._truncation
        if self._reasoning_effort is not None:
            session["reasoning"] = {"effort": self._reasoning_effort}
        if self._tools:
            # 顶层原样（GA 形），与 `audio` / `output_modalities` 平级；beta 的扁平字段会被
            # 静默忽略（F20），所以不能塞进 `audio` 里。
            session["tools"] = list(self._tools)
            session["tool_choice"] = self._tool_choice
        return session

    async def __aenter__(self):
        self._ws = await connect(self._credentials.endpoint(self._model), self._credentials.headers,
                                 ping_interval=None, open_timeout=30, close_timeout=0.2,
                                 max_size=None).__aenter__()
        self._reader = asyncio.ensure_future(self._read_loop())
        await self._await("session.created")
        await self._send({"type": "session.update", "session": self._session_payload()})
        await self._await("session.updated")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._reader is not None:
            self._reader.cancel()
            try: await self._reader
            except (asyncio.CancelledError, Exception): pass
            self._reader = None
        if self._ws is not None:
            try: await self._ws.close()
            except Exception: pass
            self._ws = None

    async def _send(self, payload):
        self._event_seq += 1
        payload.setdefault("event_id", f"ev_{self._event_seq:06d}{uuid.uuid4().hex[:4]}")
        await self._ws.send(json.dumps(payload))

    async def _read_loop(self):
        try:
            while True:
                raw = await self._ws.recv()
                if isinstance(raw, bytes): raw = raw.decode("utf-8", "replace")
                try: event = json.loads(raw)
                except ValueError:
                    event = {"raw": raw[:400]}; kind = "bad_frame"
                else: kind = event.get("type") or ""
                event = _redact_known_secret(event, self._credentials.api_key)
                if self._on_event is not None:
                    self._on_event(kind, event)
                await self._queue.put((kind, event))
        except ConnectionClosed as exc:
            self._closed = (exc.code, exc.reason)
            await self._queue.put(("closed", {"code": exc.code, "reason": exc.reason}))
        except asyncio.CancelledError:
            raise

    async def _await(self, kind, timeout=None):
        deadline = timeout or self._timeout
        try:
            while True:
                got, data = await asyncio.wait_for(self._queue.get(), deadline)
                if got == "error": raise self._error(data)
                if got == "bad_frame": raise GptRealtimeError("收到无法解析的帧", payload=data)
                if got == "closed": raise GptRealtimeError("连接已关闭", code=data.get("code"), payload=data)
                if got == kind: return data
        except asyncio.TimeoutError:
            raise GptRealtimeError(f"等待 {kind} 超时（{deadline}s）") from None

    def _error(self, data):
        error = (data or {}).get("error") or {}
        message = str(error.get("message") or "Azure Realtime 会话错误")
        key = self._credentials.api_key
        if key: message = message.replace(key, "[REDACTED]")
        return GptRealtimeError(f"realtime 会话错误: {message}",
                                code=error.get("code") or error.get("type"), payload=data)

    async def push_audio(self, pcm):
        if pcm:
            await self._send({"type": "input_audio_buffer.append",
                              "audio": base64.b64encode(_resample_16_to_24(pcm)).decode("ascii")})

    async def push_frame(self, jpeg):
        if not jpeg: return
        data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        await self._send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user",
            "content": [{"type": "input_image", "image_url": data_url}],
        }})
        self._frames_sent += 1

    async def commit(self):
        await self._send({"type": "input_audio_buffer.commit"})

    async def create_response(self, instructions=None, modalities=("text",)):
        response = {"output_modalities": list(modalities)}
        if instructions is not None: response["instructions"] = instructions
        await self._send({"type": "response.create", "response": response})

    async def push_tool_result(self, call_id, output, *, continue_response=False):
        """回填 Function Calling 结果（`conversation.item.create` + `function_call_output`）。

        官方文档 §5 的 4 步里第 4 步是「再发一次 `response.create`」——不发用户听到的是沉默。
        自由会话评测里工具回填只为了让这一轮闭合，模型本来就在回复，所以默认不发。
        """
        await self._send({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": call_id,
            "output": output if isinstance(output, str) else json.dumps(output)}})
        if continue_response:
            await self.create_response()

    async def cancel_response(self):
        """停掉正在生成的那一轮。没有进行中的响应时调用方不该发（服务端会报错）。"""
        await self._send({"type": "response.cancel"})

    async def events(self):
        while True:
            kind, data = await self._queue.get()
            yield kind, data
            if kind == "closed": return


class GptRealtimeDuplexResult:
    def __init__(self, *, pcm, input_duration_s, events, responses, texts, text_order,
                 user_transcripts, dropped_s, frames_sent=0, frames_deferred=0, tail=None,
                 event_clock=None, playback=None, cancels=None, discarded_after_cancel_s=0.0,
                 audio_onsets=None, out_turn=None):
        self.pcm = pcm; self.sample_rate = OUTPUT_SAMPLE_RATE
        self.input_duration_s = input_duration_s; self.events = events
        self.responses = responses; self.texts = texts; self.text_order = list(text_order)
        self.user_transcripts = user_transcripts; self.dropped_s = dropped_s
        self.frames_sent = frames_sent; self.frames_deferred = frames_deferred; self.tail = tail
        #: 被取消的轮次：`{at_s, response_id, discarded_audio_s}`。与豆包同名同义。
        self.cancels = list(cancels or ())
        #: 取消时丢弃的音频累计秒数。**与 `dropped_s` 分开**：那个是收尾裁掉的。
        self.discarded_after_cancel_s = discarded_after_cancel_s
        #: 统一时钟的配对情况（`EventClock.summary`）：`arrival_source` 说明这批事件时间戳
        #: 是到达时刻还是消费时刻。**必须与另三家同名同义**，否则四家并列读事件差值不可比。
        self.event_clock = event_clock
        #: 播放欠载（复核项 E）：同一轮内第一块音频之后缓冲不够一拍的那些拍，只用于标记结果不可靠。
        self.playback = playback
        #: 每一轮**首个非空音频 delta** 的到达戳：`[{response_id, at_s, bytes}, …]`。
        #:
        #: 用来把「`response.created` → 模型轨起振」拆成「服务端生成到首包」与「音频自带的
        #: 起音静音」。协议没有 `output_audio.started`，音频 delta 又不进 `events`（会撑爆
        #: 日志），所以单独记**时间戳与首个分片的字节数**，不记音频本体。
        self.audio_onsets = list(audio_onsets or ())
        #: 产物每一拍属于哪一轮：`[{turn, start_s, end_s}]`（见 `agibot/providers/output_turns.py`）。
        self.out_turn = list(out_turn or ())
    @property
    def output_duration_s(self): return round(len(self.pcm) / 2 / self.sample_rate, 3)
    @property
    def text(self): return "".join(self.texts.get(k, "") for k in self.text_order)
    @property
    def transcripts(self): return [{"response_id": k, "text": self.texts.get(k, "")}
                                   for k in self.text_order]


async def run_duplex(credentials, pcm16, *, frames=(), fps=2.0, model=DEFAULT_MODEL,
                     voice=DEFAULT_VOICE, instructions=None, transcription_model=None,
                     tick_ms=30, chunk_ms=100, flush_s=8.0,
                     silence_duration_ms=DEFAULT_SILENCE_DURATION_MS,
                     interrupt_response=True, keep_tail=False, tail_tracker=None,
                     reasoning_effort=None, turn_detection="server_vad",
                     eagerness=DEFAULT_EAGERNESS, feed_timeline=None, session_factory=None):
    input_s = len(pcm16) / 2 / INPUT_SAMPLE_RATE
    chunk_bytes = int(INPUT_SAMPLE_RATE * chunk_ms / 1000) * 2
    tick_bytes = int(OUTPUT_SAMPLE_RATE * tick_ms / 1000) * 2
    total_ticks = int(round((input_s + flush_s) * 1000 / tick_ms))
    frames = tuple(frames or ()); fps = float(fps or 0)
    state = {"pending": PendingAudio(), "out": bytearray(), "events": [], "responses": 0,
             "dropped": 0, "texts": {}, "text_order": [], "user_transcripts": [],
             "current_response": "", "frames_sent": 0,
             # 被取消的轮次与丢弃的音频秒数：与豆包同名同义，四家产物同形
             "cancels": [], "discarded_after_cancel": 0,
             # 已被服务端取消的轮次：取消之后该轮的音频 delta 还会继续到达，一律不播
             "cancelled_turns": set(),
             # 每一轮首个非空音频 delta 的到达戳，与已记过的轮次（见 `_drain` 的音频分支）
             "audio_onsets": [], "audio_onset_seen": set(),
             # 产物每一拍属于哪一轮（见 `agibot/providers/output_turns.py`）：与 `pending` 互补，
             # 那个记「还没播的是谁」，这个记「已经播出去的是谁」
             "out_turn": OutputTurns(),
             # `frames_deferred` 恒 0：按名义素材时刻正常推帧。字段保留是为了四家产物同形，
             # 读的人不会因为「少一个键」而以为没测。
             "frames_deferred": 0,
             "tail": (tail_tracker or TailTracker()) if keep_tail else None,
             # `speech_stopped.audio_end_ms` 是「判停那一刻」的缓冲位置，比真正说完晚
             # `silence_duration_ms`；收尾判据要的是说完的时刻（见 `TailTracker.user_stopped`）
             "silence_s": float(silence_duration_ms) / 1000.0,
             # 播放欠载（复核项 E）：同一轮内第一块音频之后缓冲不够一拍的那些拍，只用于标记结果不可靠。
             # 与另三家同一个 tracker，口径逐字相同（`agibot/providers/playback.py`）。
             "playback": UnderrunTracker(tick_ms),
             "done": False, "error": None}
    factory = session_factory or GptRealtimeLiveSession
    # 统一时钟：`feed` / `capture` / `_drain` 共用同一个零点，事件到达戳在 `_read_loop` 里
    # 入队前打（见 `agibot/providers/event_clock.py`）。
    # **`arm()` 在握手之后**：握手事件被 `_await()` 直接取走、从不 `take()`，在那之前 arm
    # 会让 `_arrivals` 队首永久停在 `session.created` 上，之后每条业务事件都失配。
    clock = EventClock()
    async with factory(credentials, model=model, voice=voice, instructions=instructions,
                       modalities=("audio",), turn_detection=turn_detection,
                       silence_duration_ms=silence_duration_ms,
                       interrupt_response=interrupt_response,
                       transcription_model=transcription_model,
                       reasoning_effort=reasoning_effort, eagerness=eagerness,
                       on_event=clock.on_event) as session:
        clock.arm()
        if feed_timeline is not None:
            feed_timeline.set_origin(clock.t0)

        async def feed():
            loop = asyncio.get_running_loop(); started = clock.t0; sent = 0
            for offset in range(0, len(pcm16), chunk_bytes):
                delay = started + offset / 2 / INPUT_SAMPLE_RATE - loop.time()
                if delay > 0: await asyncio.sleep(delay)
                await session.push_audio(pcm16[offset:offset + chunk_bytes])
                if feed_timeline is not None:
                    feed_timeline.mark(min((offset + chunk_bytes) / 2 / INPUT_SAMPLE_RATE * 1000,
                                           input_s * 1000))
                media_s = offset / 2 / INPUT_SAMPLE_RATE
                while sent < len(frames) and sent / (fps or 1) <= media_s:
                    # **正常推**：与五家统一口径一致。旧 F9 的「生成窗口内推帧被丢弃」是行为
                    # 观察、文档无此说明；刻意的压帧会把画面真延后，记成「延后」也不对。
                    await session.push_frame(
                        frames[sent].read_bytes() if hasattr(frames[sent], "read_bytes")
                        else frames[sent])
                    if feed_timeline is not None:
                        feed_timeline.mark(sent / (fps or 1) * 1000, "frame")
                    sent += 1
                    state["frames_sent"] += 1
            silence = b"\x00" * chunk_bytes
            for _ in range(int(round(flush_s * 1000 / chunk_ms))):
                await session.push_audio(silence)
                await asyncio.sleep(chunk_ms / 1000)
            while state["tail"] is not None and not state["done"]:
                await session.push_audio(silence)
                await asyncio.sleep(chunk_ms / 1000)
        async def capture():
            loop = asyncio.get_running_loop(); started = clock.t0; tail = state["tail"]
            if tail is not None: tail.arm(started, input_s)
            drain = asyncio.ensure_future(_drain(session, state, clock))
            try:
                tick = 0
                while True:
                    if tick >= total_ticks:
                        if tail is None: break
                        tail.start_tail(loop.time())
                        if tail.done(loop.time(), buffered=bool(state["pending"])): break
                    delay = started + tick * tick_ms / 1000 - loop.time()
                    if delay > 0: await asyncio.sleep(delay)
                    piece, owners = state["pending"].take_ex(tick_bytes)
                    # 这一拍播的是哪一轮（补静音之前记：静音拍不属于任何一轮）
                    state["out_turn"].note(tick, owners)
                    # 欠载判定要的是**补静音之前**取到的字节数：补完长度永远是满的
                    state["playback"].tick(len(piece), tick_bytes)
                    state["out"].extend(piece + b"\x00" * (tick_bytes - len(piece))); tick += 1
            finally:
                state["done"] = True
                drain.cancel()
                try:
                    await drain
                except asyncio.CancelledError:
                    pass
            state["dropped"] += len(state["pending"])
            if tail is not None:
                state["tail_summary"] = tail.summary(loop.time(), bytes_per_s=OUTPUT_SAMPLE_RATE * 2)
        await asyncio.gather(feed(), capture())
    if state["error"] is not None: raise state["error"]
    keep = len(state["out"]) if state["tail"] is not None else int(input_s * OUTPUT_SAMPLE_RATE) * 2
    if len(state["out"]) > keep:
        state["dropped"] += len(state["out"]) - keep; del state["out"][keep:]
    return GptRealtimeDuplexResult(
        pcm=bytes(state["out"]), input_duration_s=input_s, events=state["events"],
        responses=state["responses"], texts=state["texts"], text_order=state["text_order"],
        user_transcripts=state["user_transcripts"],
        dropped_s=round(state["dropped"] / 2 / OUTPUT_SAMPLE_RATE, 3),
        frames_sent=state["frames_sent"], frames_deferred=state["frames_deferred"],
        tail=state.get("tail_summary"), event_clock=clock.summary(),
        playback=state["playback"].summary(),
        cancels=list(state["cancels"]),
        audio_onsets=list(state["audio_onsets"]),
        out_turn=state["out_turn"].summary(tick_ms / 1000),
        discarded_after_cancel_s=round(state["discarded_after_cancel"]
                                       / 2 / OUTPUT_SAMPLE_RATE, 3))


async def _drain(session, state, clock):
    loop = asyncio.get_running_loop(); tail = state.get("tail")
    async for kind, data in session.events():
        now = loop.time()
        if kind == "closed": return
        arrival = clock.take(kind)
        stamp = round(arrival if arrival is not None else clock.now(now), 3)
        if kind == _AUDIO_DELTA:
            try: piece = base64.b64decode((data or {}).get("delta") or "")
            except Exception: piece = b""
            # 归属到具体一轮：按轮次分段存，取消时才能只丢被取消那一轮（见 pending.py）。
            # `response.output_audio.delta` 带 `response_id`（2026-11-23 探针确认）；缺 id 时
            # 退到最近一次 `response.created` 的那一轮，与文本 delta 同一条规则。
            turn_id = (data or {}).get("response_id") or state["current_response"] or ""
            # **每一轮首个非空 delta 的到达戳**：`response.created → 模型轨起振` 混着
            # 「服务端生成到首包发出」与「音频自带的起音静音」，没有这个戳就分不开。
            # 空 delta 不发声，不算首帧。被取消的轮次照样记——它是一次到达测量，能不能播
            # 由 `cancels` 那边说。
            if piece and turn_id and turn_id not in state["audio_onset_seen"]:
                state["audio_onset_seen"].add(turn_id)
                state["audio_onsets"].append({"response_id": turn_id, "at_s": stamp,
                                              "bytes": len(piece)})
            if tail is not None and not tail.recording: tail.drop(len(piece))
            else:
                if turn_id and turn_id in state["cancelled_turns"]:
                    # 这一轮已被取消：取消前已发出、还在路上的音频同样不能播
                    state["discarded_after_cancel"] += len(piece)
                    continue
                state["pending"].add(piece, turn_id)
            if tail is not None: tail.activity(now)
            continue
        state["events"].append({"at_s": stamp, "type": kind,
                                "data": redact_payload(kind, data)})
        if kind == "error":
            error = (data or {}).get("error") or {}
            state["error"] = GptRealtimeError(
                f"realtime 会话错误: {error.get('message') or 'unknown'}",
                code=error.get("code") or error.get("type"), payload=data)
            return
        if kind in _TEXT_DELTAS:
            rid = (data or {}).get("response_id") or state["current_response"]
            if rid not in state["texts"]: state["text_order"].append(rid); state["texts"][rid] = ""
            state["texts"][rid] += (data or {}).get("delta") or ""
        elif kind == "response.created":
            state["responses"] += 1
            # 回复窗口打开：从现在起缓冲不够才算欠载（见 `agibot/providers/playback.py`）。
            # 帧不参与窗口判断（按名义素材时刻正常推）。
            state["playback"].start()
            rid = ((data or {}).get("response") or {}).get("id") or "gpt"
            state["current_response"] = rid
            if tail is not None: tail.turn_started(rid, now)
        elif kind == "response.done":
            status = ((data or {}).get("response") or {}).get("status")
            if status == "cancelled":
                # 服务端说「这一轮取消」= 协议要求立即停止播放并清空已排队音频。**只清这一轮**：
                # 缓冲里还可能有上一轮正常说完、尾巴没播完的段，取消新一轮不该动它（实测 GPT
                # 14 个 case、中位 7.8 s 属于这种）。
                turn_id = (((data or {}).get("response") or {}).get("id")
                           or state["current_response"] or "")
                if turn_id:
                    # 记成「已取消」：之后仍在路上的该轮 delta 一律不播（见音频分支）
                    state["cancelled_turns"].add(turn_id)
                discarded = state["pending"].drop_turn(turn_id)
                state["discarded_after_cancel"] += discarded
                state["cancels"].append({
                    "at_s": stamp, "response_id": turn_id,
                    "discarded_audio_s": round(discarded / 2 / OUTPUT_SAMPLE_RATE, 3)})
            state["playback"].stop()
            if tail is not None: tail.turn_ended_all(now)
        elif kind == "input_audio_buffer.speech_stopped":
            if tail is not None:
                end_ms = (data or {}).get("audio_end_ms")
                media_s = (None if end_ms is None
                           else end_ms / 1000.0 - state["silence_s"])
                tail.user_stopped(now, media_s=media_s)
        elif kind == "conversation.item.input_audio_transcription.completed":
            state["user_transcripts"].append({"at_s": stamp,
                                               "text": (data or {}).get("transcript")})
