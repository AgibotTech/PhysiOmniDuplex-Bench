"""Qwen-Omni-Realtime 的实时会话客户端：音频与图像持续上行，文本/语音增量下行。

与 `moss`、`doubao` 两家同形：`credentials.py`（凭证与常量）+ 本模块（裸协议会话
`OmniLiveSession` 与整条音轨驱动 `run_duplex`）。会话类不做任何"评测语义"——轮次由谁决定、
要不要收口、帧什么时候压住，都由上层按自己的口径选：

- **全双工评测（`run_duplex`）**：`server_vad` + 音频输出，写游标把下行摊回时间轴；
- **场景/感知逐拍评测（`workflows/_shared/realtime_session/omni_stream.py`）**：
  强制口径用 `turn_detection="manual"`（我方 `commit` + `response.create`），
  自主口径用 `server_vad`（我方什么都不催）。

协议事实（均为真实探测所得，在 `qwen3.8-omni-flash-realtime` 上复核过）：

- 握手头 `Authorization: Bearer <key>`，连上后服务端先发 `session.created`，我方发
  `session.update`，等到 `session.updated` 才算就绪。
- **没有 `session.finish`**：3.5 与 3.8 都回 `invalid_value`（2026-11-25 实测），关闭就是直接
  `close()`。原先在 `__aexit__` 里发那一条，换来的只有一条 `error`。
- **音色表按模型分**：3.5 的 `Ethan` / `Cherry` 在 3.8 上 `response.create` 回
  `Voice 'xxx' is not supported.`，而 `session.update` 不校验音色——不换默认值就要等到第一次
  生成才发现。见 `credentials.DEFAULT_VOICE`。
- **`response.create` 的 `response.instructions` 仍生效**（3.8 实测：回复内容按它走，
  `usage.input_tokens` 也把它算进输入）——场景 / 感知两条线的 `per_response` 通道靠它。
  `response: {}` 也收（一次性 TTS 用的就是这个形状）。
- **图像先于音频到达会被拒绝**：`Error append image before append audio`（F2）。服务端 VAD
  自己提交时不会等我们：`input_audio_buffer.committed` 到达之前，已经发出的一帧可能落进
  新提交的空缓冲。所以 `speech_stopped` 之后先把帧挂起，等提交过、下一块音频发出再推；
  仍然撞上的残余错误按「丢一帧」处理，不让整场失败（见 `_drain`）。
- **图片按文档进图像缓冲区，随 `input_audio_buffer.commit` 一起提交**（VAD 下服务端自动提交）。
  官方文档没有"生成窗口内推帧会被丢弃"的说明，所以驱动层**正常推帧**，只保留 F2 的音先于图
  这一条硬约束；`frames_deferred` 恒 0。
- `turn_detection: None` 下不会自动提交，必须显式 `commit` + `create_response`。
- `modalities: ["text"]` 可抑制音频输出，响应只回 `response.text.delta`。
- 下行音频生成速度不等于播放速度（实测 35 s 输入里生成了 99 s 音频），所以按到达顺序首尾相接
  会把时间轴压扁；落盘必须自带按墙钟推进的写游标（同 `MossLiveSession` / `DoubaoDuplexSession`）。
- 图像不进跨轮历史（下一轮看不到上一轮的帧），所以"趋势判断"必须靠同一拍内的多帧。

**3.8 的会话字段树**：输入格式在 `audio.input.format`、音色在 `audio.output.voice`。3.5 的
旧写法（顶层 `voice` + `input_audio_format: pcm`）3.8 也收，但回显里只剩 `audio.output`、
输入格式退回服务端默认——所以本模块统一发新树（实测 3.5 同样接受）。

**3.8 的采样默认值变了**：`temperature` 0.7→0.6、`top_p` 0.8→0.95、`repetition_penalty`
1.0→0、`presence_penalty` 1.5→1。我们从不显式传，而服务端**不回显**没传过的采样字段
（实测 2026-11-25），所以这一组只能按文档记进产物——`session.sampling` 就是这么来的
（见 `workflows/_shared/sampling.py`）。换模型批次与旧批次在**输出风格**上的差异有一部分
来自这里，不是模型能力本身。

连接参数名在两种 websockets 构建里不同（`additional_headers` / `extra_headers`），按签名选，不
try/except 包住调用——参数不匹配的 TypeError 在 `__aenter__` 里抛，包住调用接不到。

**`interrupt_response` 默认打开**（2026-11-23 改）：全双工评测要测的正是「用户开口时系统会不会
让出话轮」。把它关掉，这个系统就**完全没有打断能力**——拿一个被阉割的能力去和别家比，对它不公平。

代价写在前面：服务端 VAD 的 `interrupt_response: true` 会在**每一次**它判到人声时立刻取消正在
生成的回复，而它对停顿很敏感——一段 27 s、中间有 6 处停顿的素材，5 次回复全在
`response.audio.done` 之前被取消，整条轨只剩 5 个 0.3 s 量级的碎块。那种批次的「模型说得少」
既是模型行为、也混着服务端 VAD 的判停策略，**不能与 `interrupt_response=false` 的批次并列读**。
`run.json.session.interrupt_response` 记着用的是哪一档，跨批比较前先看它。
"""

import asyncio
import base64
import inspect
import json
import time
import uuid

import websockets
from websockets.exceptions import ConnectionClosed

from agibot.providers.omni.credentials import (
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    OmniCredentials,
)
from agibot.providers.event_clock import EventClock
from agibot.providers.pending import PendingAudio
from agibot.providers.output_turns import OutputTurns
from agibot.providers.playback import UnderrunTracker
from agibot.providers.turn_tail import TailTracker

#: 阈值与静音判停时长是 `server_vad` 的默认值；全双工与自主口径共用，没有理由另起一套。
DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_SILENCE_DURATION_MS = 500

#: 服务端 VAD 的类型。`semantic_vad` 靠语义判停（可过滤附和声、背景音）；`semantic_vad_ec` 是 3.8 专属的
#: 客服口径，更容易检测到用户说话并打断。`manual` 不是 VAD 类型，由我方 `commit` 起轮次。
VAD_TYPES = ("server_vad", "semantic_vad", "semantic_vad_ec")
TURN_DETECTIONS = VAD_TYPES + ("manual",)

#: `response.audio.delta` 是下行音频，数量大且不进事件证据（音频本身落在 `output.wav`）。
_AUDIO_DELTA = "response.audio.delta"
_TEXT_DELTAS = ("response.audio_transcript.delta", "response.text.delta")


class OmniLiveError(RuntimeError):
    """协议或服务端错误。`code` 是服务端 `error.type`（可能为空），`payload` 是原样的事件。"""

    def __init__(self, message, *, code=None, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = payload


#: 网关单帧上限。超过就 `1009 Max frame length of 262144 has been exceeded`（整条请求被拒，
#: 整场失败）。报文是 JSON 文本帧，里面的 `image` 是 base64——体积放大 4/3，所以**原始 JPEG
#: 的上限要按编码后的长度倒推**，不能拿 256 KB 直接当帧的大小上限。
#:
#: 2026-11-27 的批里 omni 有 16 条 `active_social` 因此整场失败：抽帧宽度 2026-11-26 从 640
#: 提到 1280（`239230a`）之后，这些 1080p 真实素材的最大帧落到了 195–211 KB，刚好压线。
#: 见 `output/scene_full_20261127/KNOWN_GAPS.md`。
_MAX_GATEWAY_FRAME_BYTES = 256 * 1024


def _fit_jpeg(jpeg, max_bytes):
    """把超限的 JPEG 压到 `max_bytes` 以内。**先原分辨率降质量，再逐级缩小尺寸**。

    顺序是有意的：分辨率是模型「看得清不清」的主要因素，质量只影响细节锐度。所以先在
    1.0 倍下从 90 降到 50，降不动了才缩到 0.75 / 0.5 / 0.25 / 0.125 / 0.0625——每一档都
    再把四个质量试一遍，取第一个能塞进预算的组合。

    `cv2` / `numpy` 按仓库惯例在函数内导入（可选依赖，只在真遇到超限帧时才需要）。
    返回值仍是 JPEG 字节；**解码失败直接抛错而不是退化成发原帧**——发原帧只会换来一次
    1009，把失败点推远、更难查。
    """
    import cv2
    import numpy as np

    frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise OmniLiveError("无法解码超过网关大小上限的 JPEG 帧")
    height, width = frame.shape[:2]
    for scale in (1.0, 0.75, 0.5, 0.25, 0.125, 0.0625):
        image = frame
        if scale < 1.0:
            image = cv2.resize(
                frame, (max(1, int(width * scale)), max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
        for quality in (90, 80, 65, 50):
            ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if ok and encoded.nbytes <= max_bytes:
                return encoded.tobytes()
    raise OmniLiveError(f"无法将 JPEG 帧压缩至 {max_bytes} 字节以内")


def connect(url, headers, **kwargs):
    """`websockets.connect` 的头参数名在两种构建里不同（`additional_headers` / `extra_headers`）。

    按签名选，不 try/except 包住调用——参数不匹配的 TypeError 在 `__aenter__` 里抛，包住调用接不到。
    """
    params = inspect.signature(websockets.connect).parameters
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, **{key: headers}, **kwargs)


class OmniLiveSession:
    """一次长连接会话。`async with` 进出；`events()` 是唯一的下行入口。

    `turn_detection`：`"server_vad"` / `"semantic_vad"` / `"semantic_vad_ec"`（服务端判停，我方可不催；
    后两档按语义判停）或 `"manual"`（服务端永远不自己
    起轮次，必须 `commit()` + `create_response()`）。`modalities` 含 `"audio"` 时才发 `voice`
    与输出音频格式。
    """

    def __init__(self, credentials, *, model=DEFAULT_MODEL, voice=DEFAULT_VOICE,
                 instructions=None, modalities=("text", "audio"),
                 turn_detection="server_vad", vad_threshold=DEFAULT_VAD_THRESHOLD,
                 silence_duration_ms=DEFAULT_SILENCE_DURATION_MS, interrupt_response=True,
                 temperature=None, transcription_model=None, timeout=60.0, on_event=None,
                 tools=None):
        if not isinstance(credentials, OmniCredentials):
            raise TypeError("credentials 必须是 OmniCredentials")
        if turn_detection not in TURN_DETECTIONS:
            raise ValueError(f"turn_detection 只能是 {TURN_DETECTIONS} 之一，收到 {turn_detection!r}")
        self._credentials = credentials
        self._model = model
        self._voice = voice
        self._instructions = instructions
        self._modalities = tuple(modalities)
        self._turn_detection = turn_detection
        self._vad_threshold = vad_threshold
        self._silence_duration_ms = silence_duration_ms
        self._interrupt_response = interrupt_response
        self._temperature = temperature
        self._transcription_model = transcription_model
        self._timeout = timeout
        #: Function Calling 的工具定义（OpenAI 形，**本家报文要再包一层 `function`**，见
        #: `_session_payload`）。只做原样透传，provider 层不改写调用方的 schema。
        self._tools = tuple(tools or ())
        #: 每收到一条事件回调一次（`(kind, data)`），在送进内部队列之前。`omni_stream` 用它把
        #: "这条事件到达的时刻"记成 `raw_events`——消费端（`events()`）被拍切片推迟，回调在
        #: `_read_loop()` 里触发才是最贴近真实到达时刻的点，见 `docs/shared/raw_events.md`。
        self._on_event = on_event
        self._ws = None
        self._queue = asyncio.Queue()
        self._reader = None
        self._closed = None
        self._event_seq = 0
        self._audio_since_commit = 0
        #: `speech_stopped` 已到、`committed` 还没到：服务端这一刻随时可能提交，
        #: 任何在途的图都可能落进新提交的空缓冲（F2）。挂起到提交完成。
        self._commit_pending = False
        self._commit_pending_at = 0.0
        self._frames_sent = 0
        #: 其中有多少帧因为超过网关上限被重编码过。**必须逐场记下来**：压缩只在超限时发生，
        #: 同一场里可能一半帧被压、一半没压，画质因此不均匀；事后没有这个数就分不出
        #: 「这场 omni 是在原始画质上答的」还是「在被压过的画质上答的」。
        self._frames_recompressed = 0
        #: 重编码省下的字节总和（压缩前 − 压缩后），用于判断压缩有多重。
        self._recompressed_bytes_saved = 0

    @property
    def model(self):
        return self._model

    @property
    def audio_since_commit(self):
        """上一次服务端提交之后是否已经发过音频；`feed()` 用它决定能不能推帧。

        `speech_stopped` 之后、`committed` 之前一律按 0 处理：服务端已经在准备提交，
        这时推图有概率被判成「先图后音」。提交事件迟迟不来（超过 2 s）就放行，避免
        一帧异常把整场的画面全停掉。
        """
        if self._commit_pending:
            if time.monotonic() - self._commit_pending_at > 2.0:
                self._commit_pending = False
            else:
                return 0
        return self._audio_since_commit

    @property
    def voice(self):
        return self._voice

    @property
    def instructions(self):
        return self._instructions

    @property
    def turn_detection(self):
        return self._turn_detection

    @property
    def frames_sent(self):
        return self._frames_sent

    @property
    def frames_recompressed(self):
        """`frames_sent` 里有多少帧因为超过网关上限被重编码过。`0` 表示这一场看到的都是原始画质。"""
        return self._frames_recompressed

    @property
    def recompressed_bytes_saved(self):
        """重编码省下的字节总和（压缩前 − 压缩后）。只在 `frames_recompressed > 0` 时有意义。"""
        return self._recompressed_bytes_saved

    @property
    def closed(self):
        """连接关闭时的 `(code, reason)`；仍开着则为 `None`。"""
        return self._closed

    @property
    def audio_output(self):
        return "audio" in self._modalities

    @property
    def tools(self):
        return self._tools

    def _session_payload(self):
        """`session.update` 的 `session` 字段。抽出来是为了能离线断言结构。

        **用 3.8 的字段树**（2026-11-25 切到 `qwen3.8-omni-flash-realtime`）：

        - 输入格式写在 `audio.input.format`，音色写在 `audio.output.voice`；
          旧写法（顶层 `voice` + `input_audio_format: pcm`）3.8 也收，但**回显里只剩
          `audio.output`**，输入格式退回服务端默认——同一条报文在两个模型上生效的东西不一样，
          那是以后最容易被误读的一类差异。实测 3.5 也接受这棵树（`session.updated` 回显
          `audio.input` + `audio.output`），所以不必按模型名分叉。
        - `interrupt_response` 3.8 仍然收（实测显式 `false` 会原样回显），自主口径靠它。
        """
        if self._turn_detection in VAD_TYPES:
            # 语义档只变 `type`：threshold / 静音时长 / interrupt_response 照发，保证单变量对照
            turn_detection = {"type": self._turn_detection, "threshold": self._vad_threshold,
                              "silence_duration_ms": self._silence_duration_ms,
                              "interrupt_response": self._interrupt_response}
        else:
            turn_detection = None
        session = {"modalities": list(self._modalities), "turn_detection": turn_detection,
                   "audio": {"input": {"format": {"type": "pcm",
                                                  "sample_rate": INPUT_SAMPLE_RATE}}}}
        if self.audio_output:
            session["audio"]["output"] = {
                "voice": self._voice,
                "format": {"type": "pcm", "sample_rate": OUTPUT_SAMPLE_RATE}}
        if self._instructions:
            session["instructions"] = self._instructions
        if self._temperature is not None:
            session["temperature"] = self._temperature
        if self._transcription_model:
            session["input_audio_transcription"] = {"model": self._transcription_model}
        if self._tools:
            # **本家的 tools 比 OpenAI 多一层 `function`**：`tools[].function.{name,description,
            # parameters}`。直接把 OpenAI 形塞进去不会报错，只会永远不调用。
            # 这一家**没有 `tool_choice`**，要不要调只能写在 instructions 里。
            session["tools"] = [{"type": "function",
                                 "function": dict(tool.get("function") or {
                                     key: value for key, value in tool.items()
                                     if key in ("name", "description", "parameters")})}
                                for tool in self._tools]
        return session

    async def __aenter__(self):
        self._ws = await connect(
            self._credentials.endpoint(self._model), self._credentials.headers,
            ping_interval=None, open_timeout=30, close_timeout=0.2, max_size=None,
        ).__aenter__()
        self._reader = asyncio.ensure_future(self._read_loop())
        await self._await("session.created")
        await self._send({"type": "session.update", "session": self._session_payload()})
        await self._await("session.updated")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._ws is None:
            return
        # **不发 `session.finish`**：实测（2026-11-25，3.5 plus 与 3.8 flash 都一样）服务端回
        # `invalid_request_error / invalid_value: "Invalid value: 'session.finish'."`——
        # 客户端事件表里根本没有这一条。原先那一次发送换来的只有一条 `error`，然后把连接关掉；
        # 官方 SDK 的 `close()` 也写明「不发送 `session.finish`」。直接关就行。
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
        self._event_seq += 1
        payload.setdefault("event_id", f"ev_{self._event_seq:06d}{uuid.uuid4().hex[:4]}")
        await self._ws.send(json.dumps(payload))

    async def _read_loop(self):
        """读协程：全部是 JSON 文本帧，进队列；`error` 事件换成 `("error", 原事件)`。"""
        try:
            while True:
                message = await self._ws.recv()
                if isinstance(message, bytes):
                    message = message.decode("utf-8", "replace")
                try:
                    event = json.loads(message)
                except ValueError:
                    data = {"raw": message[:400]}
                    if self._on_event is not None:
                        self._on_event("bad_frame", data)
                    await self._queue.put(("bad_frame", data))
                    continue
                kind = event.get("type") or ""
                if kind == "input_audio_buffer.speech_stopped":
                    # VAD 判定用户说完了，服务端马上会自己提交：从现在起挂起推帧，
                    # 等 `committed` 到达（F2 只在这条边界上撞）。
                    self._commit_pending = True
                    self._commit_pending_at = time.monotonic()
                if kind == "input_audio_buffer.committed":
                    # 服务端 VAD 自己提交了这一轮：它那一侧的音频/图像缓冲已经清空。
                    # 本地计数必须同步，否则下一帧会被判成「先图后音」（F2）。
                    self._audio_since_commit = 0
                    self._commit_pending = False
                if kind == "error":
                    if self._on_event is not None:
                        self._on_event("error", event)
                    await self._queue.put(("error", event))
                    continue
                if self._on_event is not None:
                    self._on_event(kind, event)
                await self._queue.put((kind, event))
        except ConnectionClosed as exc:
            self._closed = (exc.code, exc.reason)
            await self._queue.put(("closed", {"code": exc.code, "reason": exc.reason}))
        except asyncio.CancelledError:
            raise

    async def _await(self, kind, timeout=None):
        """读到指定事件为止；中间事件**丢弃**（只在握手阶段用，那时还没有产出）。"""
        deadline = timeout or self._timeout
        try:
            while True:
                got, data = await asyncio.wait_for(self._queue.get(), timeout=deadline)
                if got == "error":
                    error = data.get("error") or {}
                    raise OmniLiveError(f"realtime 会话错误: {error.get('message') or data}",
                                        code=error.get("type"), payload=data)
                if got == "bad_frame":
                    raise OmniLiveError(f"收到无法解析的帧: {data}", payload=data)
                if got == "closed":
                    raise OmniLiveError(f"连接已关闭: {data}", code=data.get("code"), payload=data)
                if got == kind:
                    return data
        except asyncio.TimeoutError:
            raise OmniLiveError(f"等待 {kind} 超时（{deadline}s）") from None

    async def push_audio(self, pcm):
        """16 kHz mono PCM16 裸流。**必须先于同一次 commit 内的任何 `push_frame`**。"""
        if not pcm:
            return
        self._audio_since_commit += len(pcm)
        await self._send({"type": "input_audio_buffer.append",
                          "audio": base64.b64encode(pcm).decode("ascii")})

    async def push_frame(self, jpeg):
        """单帧 JPEG。上游要求本次 commit 内已有音频，否则整条请求被拒（F2）。

        图片进图像缓冲区，随 `input_audio_buffer.commit` 一起提交（文档《06》§2）。调用方按
        名义素材时刻正常推即可；**只有超过网关帧上限的帧才重编码**（见 `_MAX_GATEWAY_FRAME_BYTES`），
        没超的帧原样发出，不做任何处理——所以「原本就能过」的帧行为一个字没变。

        压缩了几帧记在 `frames_recompressed` 上：那 16 条超限素材补跑出来之后，靠它才能
        把「原始画质下的分」和「压缩画质下的分」分开。
        """
        if not jpeg:
            return
        if self._audio_since_commit == 0:
            raise RuntimeError("push_frame 之前必须先 push_audio（上游拒绝先图后音）")
        payload = {"type": "input_image_buffer.append", "image": ""}
        # 网关按**整条 JSON 文本帧**计长（含 base64 填充与 event_id）。这里按实际序列化长度
        # 算开销，再倒推原始 JPEG 的上限：base64 每 3 字节变 4 字符，所以 `// 4 * 3`。
        # event_id 预留在 `_send` 里补，取比真实值（13 字符）更长的占位，留安全余量。
        overhead = len(json.dumps({**payload, "event_id": "ev_" + "0" * 24}))
        max_jpeg_bytes = (_MAX_GATEWAY_FRAME_BYTES - overhead) // 4 * 3
        if len(jpeg) > max_jpeg_bytes:
            before = len(jpeg)
            # 解码 + 重编码是 CPU 活，放线程里做，别卡住同一条事件循环上的推音频
            jpeg = await asyncio.to_thread(_fit_jpeg, jpeg, max_jpeg_bytes)
            self._frames_recompressed += 1
            self._recompressed_bytes_saved += before - len(jpeg)
        payload["image"] = base64.b64encode(jpeg).decode("ascii")
        await self._send(payload)
        self._frames_sent += 1

    async def commit(self):
        """收口："这一轮到此为止"。`manual` 下服务端不会自己起轮次，必须配 `create_response`。"""
        await self._send({"type": "input_audio_buffer.commit"})
        self._audio_since_commit = 0
        self._commit_pending = False

    async def create_response(self, instructions=None, modalities=("text",)):
        response = {"modalities": list(modalities)}
        if instructions is not None:
            response["instructions"] = instructions
        await self._send({"type": "response.create", "response": response})

    async def push_tool_result(self, call_id, output, *, continue_response=False):
        """回填一次 Function Calling 的结果（`conversation.item.create` + `function_call_output`）。

        `output` 是**字符串**（本家要求外层为 string）。`continue_response=True` 时才接着发
        `response.create`——本家用它「让模型拿着结果继续说」；自由会话评测只要它把这一轮说完，
        不想多起一轮，所以默认不发。
        """
        await self._send({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": call_id,
            "output": output if isinstance(output, str) else json.dumps(output)}})
        if continue_response:
            await self.create_response()

    async def cancel_response(self):
        """让服务端停掉**正在生成**的那一轮（用户插话时用）。

        没有正在进行的响应时发它会收到 `error` 事件，所以调用方必须先自己判断
        `response.created` 之后、`response.done` 之前。
        """
        await self._send({"type": "response.cancel"})

    async def events(self):
        """异步迭代下行事件，产出 `(type, event)`；`error` 是 `("error", 原事件)`。

        连接关闭后仍会把队列里剩下的读完，再产出一条 `("closed", …)` 并结束——关闭时吐出的
        东西不能丢：收尾阶段到达的事件往往就是最后一句话（见 `docs/implementations/scene_window_impl.md`）。
        """
        while True:
            kind, data = await self._queue.get()
            yield kind, data
            if kind == "closed":
                return


class OmniDuplexResult:
    """一次双工会话的产物。`pcm` 是**时间对齐**的模型轨（s16le 单声道 24 kHz）。"""

    def __init__(self, *, pcm, sample_rate, input_duration_s, events, responses, texts,
                 text_order, user_transcripts, dropped_s, frames_sent=0, frames_deferred=0,
                 frames_rejected=0, frames_recompressed=0, recompressed_bytes_saved=0,
                 tail=None, event_clock=None, playback=None, cancels=None,
                 discarded_after_cancel_s=0.0, audio_onsets=None, out_turn=None):
        self.pcm = pcm
        self.sample_rate = sample_rate
        self.input_duration_s = input_duration_s
        self.events = events
        self.responses = responses
        self.texts = texts
        self.text_order = list(text_order)
        self.user_transcripts = user_transcripts
        self.dropped_s = dropped_s
        #: 被取消的轮次：`{at_s, response_id, discarded_audio_s}`。与豆包同名同义——
        #: 那个数回答的是「服务端说取消时，还有多少音频已收到、没播出去」。
        self.cancels = list(cancels or ())
        #: 取消时丢弃的音频累计秒数（按输出采样率换算）。**与 `dropped_s` 分开**：这个是被
        #: 协议要求停掉的，那个是收尾裁掉的，两者混在一起读不出「取消生效了没有」。
        self.discarded_after_cancel_s = discarded_after_cancel_s
        #: 真正发出去的帧数。`0` 只可能是"没给帧"或"这条素材没有画面"。
        self.frames_sent = frames_sent
        #: 恒 0：按文档正常推帧，不做生成窗口压制。字段保留是为了五家产物同形，
        #: 读的人能分辨「测了是 0」与「没这个键」。
        self.frames_deferred = frames_deferred
        #: 撞上服务端 VAD 提交边界、被上游拒绝的帧数。它们**没有进模型**，已从
        #: `frames_sent` 里扣掉；非 0 说明这场在每次停口边界少看了 0～1 帧。
        self.frames_rejected = frames_rejected
        #: `frames_sent` 里有多少帧超过网关上限、被重编码过。**只在 omni 有这一项**——
        #: 另外四家的网关没有这条约束。非 0 表示这一场的画面画质与原始素材不同，
        #: 跨家比较时要标明（见 `KNOWN_GAPS.md`）。
        self.frames_recompressed = frames_recompressed
        #: 重编码省下的字节总和，用来衡量压缩有多重。
        self.recompressed_bytes_saved = recompressed_bytes_saved
        #: `keep_tail=True` 时的收尾记录（`TailTracker.summary`）；FDB 口径下是 None。
        self.tail = tail
        #: 统一时钟的配对情况（`EventClock.summary`）。`arrival_source` 说明这批事件时间戳
        #: 是真实到达时刻还是消费时刻——两者的诊断用途不同，不能混读。
        self.event_clock = event_clock
        #: 播放欠载记录（`UnderrunTracker.summary`）：同一轮第一块音频之后缓冲不够一拍的累计时长。
        #: **不是模型行为**，是「这次测量可不可信」的标记。
        self.playback = playback
        #: 每一轮**首个非空音频 delta** 的到达戳：`[{response_id, at_s, bytes}, …]`。
        #: 把「`response.created` → 模型轨起振」拆成「服务端生成到首包」与「音频自带的起音
        #: 静音」。协议没有 `output_audio.started`，音频 delta 又不进 `events`（会撑爆日志）。
        self.audio_onsets = list(audio_onsets or ())
        #: 产物每一拍属于哪一轮：`[{turn, start_s, end_s}]`（见 `agibot/providers/output_turns.py`）。
        #: 取消语义的验收要用它——只看得懂总字节数时，「该轮取消后再没播出」与「别的轮尾巴
        #: 被一起删了」是同一个数字。
        self.out_turn = list(out_turn or ())

    @property
    def output_duration_s(self):
        return round(len(self.pcm) / 2 / self.sample_rate, 3)

    @property
    def text(self):
        """按**出现顺序**拼接的全部回复文本（`text_order` 是回复首次出现的到达顺序）。"""
        return "".join(self.texts.get(key, "") for key in self.text_order)

    @property
    def transcripts(self):
        return [{"response_id": key, "text": self.texts.get(key, "")} for key in self.text_order]


async def run_duplex(credentials, pcm16, *, frames=(), fps=2.0, model=DEFAULT_MODEL,
                     voice=DEFAULT_VOICE, instructions=None, transcription_model=None,
                     tick_ms=30, chunk_ms=100, flush_s=1.0,
                     silence_duration_ms=DEFAULT_SILENCE_DURATION_MS,
                     interrupt_response=True, keep_tail=False, tail_tracker=None,
                     turn_detection="server_vad", feed_timeline=None, session_factory=None):
    """把一条 16 kHz 用户音轨按墙钟喂进去，返回**与输入同时间轴**的模型轨。

    与全双工评测的每一项指标都要求模型轨**落在真实时间点上**。**为什么要按 `tick_ms` 一帧往
    输出里写，而不是"收到多少音频就接多少"**：模型回复的生成速度不等于播放速度，按到达顺序首尾
    相接，会把「模型在第 8 秒说了一句」写成「模型在第 30 秒说了一句」——延迟、重叠、打断全部作废。
    所以这里学习 FDB 参考客户端（`model_inference/freeze-omni/inference.py`）的做法：维护一个
    按墙钟推进的写游标，每个 tick 取一帧待播音频写进去，不足补静音。产物因此与 `input.wav` 一样长、
    且逐帧对应。

    **输出长度 = 输入长度**（`keep_tail=False`，FDB 口径）：输入放完后只再收 `flush_s` 秒，多余的
    音频丢弃并记进 `dropped_s`（FDB 的客户端 flush 1 s 后补零到 `total_frames`）。

    **`keep_tail=True`（「事件在片尾」的素材，如已下线的 duplex_capture 前缀截断批）**：flush 之后继续推静音、继续
    按墙钟写游标，直到这一轮说完（`TailTracker`，`response.created` → `response.done`），模型轨
    **不裁**到输入长度。片尾才开口的回答整段落盘，`tail` 记下等了多久、是不是撞了上限。

    `frames` 非空时带画面跑（元素是 JPEG 字节或带 `read_bytes` 的路径）。推帧按名义素材时刻
    正常推，只遵守文档明确的顺序约束：音必须先于图（F2，同一 chunk 内先音后帧即满足）。
    图片进图像缓冲区，随 `input_audio_buffer.commit` 一起提交；`frames_deferred` 恒 0。

    **取消（barge-in）不是这一层的事**：真全双工的被测系统可以自己决定停不停，那是评测对象；
    这一层只负责如实录下"它实际什么时候出声"。
    """
    input_s = len(pcm16) / 2 / INPUT_SAMPLE_RATE
    chunk_bytes = int(INPUT_SAMPLE_RATE * chunk_ms / 1000) * 2
    tick_bytes = int(OUTPUT_SAMPLE_RATE * tick_ms / 1000) * 2
    total_ticks = int(round((input_s + flush_s) * 1000 / tick_ms))
    fps = float(fps or 0.0)
    frames = tuple(frames or ())

    state = {
        # 待播音频按轮次分段：取消时只丢被取消那一轮，上一轮还没播完的尾巴保留
        # （见 `agibot/providers/pending.py` 的模块注释）。
        "pending": PendingAudio(), "out": bytearray(), "events": [], "responses": 0,
        "dropped": 0, "texts": {}, "text_order": [], "user_transcripts": [],
        # 被取消的轮次（`response.done{status=cancelled}`）与丢弃的音频秒数。与豆包同名同义，
        # 四家产物形状一致才读得出「这次取消丢了多少」。
        "cancels": [], "discarded_after_cancel": 0,
        #: 已被服务端取消的轮次。**取消之后该轮的音频 delta 还会继续到达**（服务端在取消前
        #: 已经发出去的那一段仍在路上），不清的话它们会被重新塞回 `pending` 照常播出——
        #: 实测 `discarded_audio_s=0` 的取消后面仍连续响了 5 s。见 `pending.py` 模块注释。
        "cancelled_turns": set(),
        # 每一轮首个非空音频 delta 的到达戳，与已记过的轮次（见 `_drain` 的音频分支）
        "audio_onsets": [], "audio_onset_seen": set(),
        # 产物每一拍属于哪一轮（见 `agibot/providers/output_turns.py`）。与 `pending` 互补：
        # 那个记「还没播的是谁」，这个记「已经播出去的是谁」。
        "out_turn": OutputTurns(),
        "current_response": "",
        "frames_sent": 0, "frames_deferred": 0,
        # 撞上服务端提交边界、被上游拒绝的帧（F2 残余）。这些帧没进模型，不能算进 sent。
        "frames_rejected": 0,
        # 超限帧的重编码计数（见 `OmniLiveSession.frames_recompressed`）。只在 `feed` 结束后
        # 从会话上取一次——它归会话所有，这里不重复累加，免得分叉。
        "frames_recompressed": 0, "recompressed_bytes_saved": 0,
        "tail": (tail_tracker or TailTracker()) if keep_tail else None, "done": False,
        # 播放欠载（复核项 E）：同一轮内第一块音频之后缓冲不够一拍的那些拍，只用于标记结果不可靠
        "playback": UnderrunTracker(tick_ms),
    }

    factory = session_factory or OmniLiveSession
    # 统一时钟：零点必须在 `feed` / `capture` / `_drain` 启动之前建好，三者共用同一个；
    # `on_event` 在 `_read_loop` 里入队前打到达戳（见 `agibot/providers/event_clock.py`）。
    #
    # **`arm()` 在握手之后**：`_read_loop` 在 `__aenter__` 内部就开始回调，握手事件被
    # `_await()` 直接取走、从不 `take()`。在那之前 arm 会让 `_arrivals` 队首永久停在
    # `session.created` 上，之后每条业务事件都失配（`take()` 按设计不动队列）。
    clock = EventClock()
    async with factory(credentials, model=model, voice=voice, instructions=instructions,
                       modalities=("text", "audio"), turn_detection=turn_detection,
                       silence_duration_ms=silence_duration_ms,
                       interrupt_response=interrupt_response,
                       transcription_model=transcription_model,
                       on_event=clock.on_event) as session:
        clock.arm()
        if feed_timeline is not None:
            # 零点必须与会话 events 的 `at_s` 相同，否则两张表合不上
            feed_timeline.set_origin(clock.t0)

        async def feed():
            loop = asyncio.get_running_loop()
            started = clock.t0
            sent = 0            # 下一张待发帧的下标（帧 i 的素材时刻 = i / fps）
            for offset in range(0, len(pcm16), chunk_bytes):
                due = started + (offset / 2 / INPUT_SAMPLE_RATE)
                delay = due - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                await session.push_audio(pcm16[offset:offset + chunk_bytes])
                if feed_timeline is not None:
                    # 记这一块的**末尾**素材位置（与写游标的口径一致）
                    feed_timeline.mark(min((offset + chunk_bytes) / 2 / INPUT_SAMPLE_RATE * 1000,
                                           input_s * 1000))
                if not frames:
                    continue
                media_s = offset / 2 / INPUT_SAMPLE_RATE
                while sent < len(frames) and sent / (fps or 1.0) <= media_s:
                    # **按文档正常推**：图片进图像缓冲区，随 `input_audio_buffer.commit`
                    # 一起提交；没有「生成窗口内推帧会被丢弃」的文档依据，所以不压帧。
                    # 但服务端 VAD 会自己提交：刚提交过的那一轮图像缓冲是空的，
                    # 这时先把帧挂起，等下一块 `push_audio` 之后再推（F2）。
                    if session.audio_since_commit == 0:
                        break
                    frame = frames[sent]
                    await session.push_frame(
                        frame.read_bytes() if hasattr(frame, "read_bytes") else frame)
                    state["frames_sent"] += 1
                    if feed_timeline is not None:
                        # `sent` 0-based，帧的名义素材时刻 = sent / fps
                        feed_timeline.mark(sent / (fps or 1.0) * 1000, "frame")
                    sent += 1
            if frames:
                # 最后一块音频之后服务端可能刚好提交过；补一小块静音让新提交里有音频，
                # 再把仍到期、被提交边界卡住的帧推完。最多补 3 块，避免死循环。
                guard = 0
                while sent < len(frames) and sent / (fps or 1.0) <= input_s and guard < 3:
                    if session.audio_since_commit == 0:
                        await session.push_audio(b"\x00" * chunk_bytes)
                        await asyncio.sleep(chunk_ms / 1000)
                        guard += 1
                        continue
                    frame = frames[sent]
                    await session.push_frame(
                        frame.read_bytes() if hasattr(frame, "read_bytes") else frame)
                    state["frames_sent"] += 1
                    if feed_timeline is not None:
                        feed_timeline.mark(sent / (fps or 1.0) * 1000, "frame")
                    sent += 1
            if state["tail"] is not None:
                # 收尾阶段接着按真实节奏推静音：server_vad 要靠「没人说话了」判停，
                # 推流一停，服务端可能永远等不到这一句的结尾
                silence = b"\x00" * chunk_bytes
                while not state["done"]:
                    await session.push_audio(silence)
                    await asyncio.sleep(chunk_ms / 1000)

        async def capture():
            """墙钟驱动的写游标：第 k 帧在 `start + k*tick` 落盘，不足补静音。

            `keep_tail` 时 `total_ticks` 之后不停，继续写到 `TailTracker.done()`。
            """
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
                    # 这一拍播的是哪一轮：取消语义的验收要看它（该轮取消后再没播出、别的
                    # 轮尾巴还在）。补静音之前记——静音拍不属于任何一轮。
                    state["out_turn"].note(tick, owners)
                    # 这一拍取到多少字节**先记**，再补静音——补完的长度永远是满的，
                    # 拿它判欠载会永远判成「不欠」。收尾阶段 `active` 已关，不计。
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
        # 重编码计数归会话所有：这里只抄一份，不参与累加（见 `state` 里那两行的说明）。
        state["frames_recompressed"] = getattr(session, "frames_recompressed", 0)
        state["recompressed_bytes_saved"] = getattr(session, "recompressed_bytes_saved", 0)

    if state.get("error") is not None:
        # 服务端中途报错（配额、参数、鉴权）不能记成"模型没说话"：那会把故障写进评测数据
        raise state["error"]

    # FDB 口径只保留输入长度对应的那一段（flush 段是收尾余量）；`keep_tail` 时整段保留
    keep = (len(state["out"]) if state["tail"] is not None
            else int(input_s * OUTPUT_SAMPLE_RATE) * 2)
    if len(state["out"]) > keep:
        state["dropped"] += len(state["out"]) - keep
        state["out"] = state["out"][:keep]
    return OmniDuplexResult(
        pcm=bytes(state["out"]), sample_rate=OUTPUT_SAMPLE_RATE, input_duration_s=input_s,
        events=state["events"], responses=state["responses"], texts=state["texts"],
        text_order=state["text_order"], user_transcripts=state["user_transcripts"],
        dropped_s=round(state["dropped"] / 2 / OUTPUT_SAMPLE_RATE, 3),
        frames_sent=state["frames_sent"], frames_deferred=state["frames_deferred"],
        frames_rejected=state["frames_rejected"],
        frames_recompressed=state["frames_recompressed"],
        recompressed_bytes_saved=state["recompressed_bytes_saved"],
        tail=state.get("tail_summary"), event_clock=clock.summary(),
        playback=state["playback"].summary(),
        cancels=list(state["cancels"]),
        audio_onsets=list(state["audio_onsets"]),
        out_turn=state["out_turn"].summary(tick_ms / 1000),
        discarded_after_cancel_s=round(state["discarded_after_cancel"]
                                       / 2 / OUTPUT_SAMPLE_RATE, 3),
    )


async def _drain(session, state, clock):
    """吸收事件到 `state`。音频块进 `pending`，时间点由写游标决定而不是这里。

    `at_s` 用 `EventClock.take()`：优先取 `_read_loop` 里入队前打的到达戳（与消费延迟无关），
    取不到才退回消费时刻。配对情况写进 `run.json.session.event_clock`。
    """
    loop = asyncio.get_running_loop()
    tail = state.get("tail")
    async for kind, data in session.events():
        now = loop.time()
        # `closed` 不经 `on_event`（`_read_loop` 直接入队），先 `take()` 会白记一条
        # `arrival_unpaired`——那个字段本该表示「配不上的业务事件」，恒非零就读不出真丢失。
        if kind == "closed":
            return
        arrival = clock.take(kind)
        stamp = round(arrival if arrival is not None else clock.now(now), 3)
        if tail is not None and kind != _AUDIO_DELTA:
            tail.activity(now)
        if kind == _AUDIO_DELTA:
            delta = (data or {}).get("delta")
            if not delta:
                continue
            piece = _b64(delta)
            # 归属到具体一轮：delta 没带 `response_id` 时退到最近一次 `response.created`
            # 的那一轮——与 `_record_text` 同一条规则，音频不能因为缺 id 就丢。
            turn_id = ((data or {}).get("response_id")
                       or state["current_response"] or "")
            # **每一轮首个非空 delta 的到达戳**：`response.created → 模型轨起振` 混着
            # 「服务端生成到首包发出」与「音频自带的起音静音」，没有这个戳就分不开。
            # 被取消的轮次照样记——它是一次到达测量，能不能播由 `cancels` 那边说。
            if turn_id and turn_id not in state["audio_onset_seen"]:
                state["audio_onset_seen"].add(turn_id)
                state["audio_onsets"].append({"response_id": turn_id, "at_s": stamp,
                                              "bytes": len(piece)})
            if tail is not None and not tail.recording:
                # 输入结束之后才起的那一轮：不进模型轨（见 `turn_tail` 模块注释）
                tail.drop(len(piece))
                continue
            if turn_id and turn_id in state["cancelled_turns"]:
                # 这一轮已经被取消：取消前已经发出去、还在路上的音频同样不能播。
                # 只丢取消那一刻积压是不够的——实测 `discarded_audio_s=0` 的取消后面
                # 仍连续响了 5 s，就是这些迟到的 delta 被重新塞回 pending 播出去的。
                state["discarded_after_cancel"] += len(piece)
                continue
            state["pending"].add(piece, turn_id)
            if tail is not None:
                tail.activity(now)
            continue
        state["events"].append({"at_s": stamp, "type": kind, "data": data})
        if kind == "error":
            error = (data or {}).get("error") or {}
            message = str(error.get("message") or data)
            if "append image before append audio" in message:
                # 提交竞态：这一帧落到服务端刚提交过的空缓冲里，被拒。它不是能力信号，
                # 也不该让整场失败——记成丢帧，继续收后面的音频与事件。
                state["frames_rejected"] += 1
                state["frames_sent"] = max(0, state["frames_sent"] - 1)
                continue
            state["error"] = OmniLiveError(
                f"realtime 会话错误: {message}",
                code=error.get("type"), payload=data)
            return
        if kind in _TEXT_DELTAS:
            _record_text(state, data)
        elif kind == "response.created":
            state["responses"] += 1
            # 回复窗口打开：从现在起缓冲不够才算欠载（见 `agibot/providers/playback.py`）。
            # `_drain` 也接受只带最小字段的 state（测试直接调它），缺 tracker 就跳过。
            if state.get("playback") is not None:
                state["playback"].start()
            response_id = ((data or {}).get("response") or {}).get("id") or ""
            state["current_response"] = response_id
            if tail is not None:
                tail.turn_started(response_id or "omni", now)
        elif kind == "response.done":
            status = ((data or {}).get("response") or {}).get("status")
            if status == "cancelled":
                # 服务端说「这一轮取消」= 协议要求立即停止播放并清空已排队音频。**只清这一轮**：
                # 缓冲里还可能有上一轮正常说完、尾巴没播完的段，取消新一轮不该动它（实测 omni
                # 10 个 case、中位 4.2 s 属于这种）。`response_id` 从 `response.done` 的
                # `response` 取，取不到用 `current_response`——与音频分段时同一条规则。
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
            if state.get("playback") is not None:
                state["playback"].stop()
            if tail is not None:
                tail.turn_ended_all(now)
        elif kind == "input_audio_buffer.speech_stopped":
            if tail is not None:
                tail.user_stopped(now)
        elif kind == "conversation.item.input_audio_transcription.completed":
            state["user_transcripts"].append({"at_s": stamp, "text": (data or {}).get("transcript")})


def _record_text(state, data):
    """累加一段回复文本（增量 delta 直接拼接），并按**首次出现**的顺序登记 `response_id`。

    delta 没带 `response_id` 时归到最近一次 `response.created` 的那一轮——文本不能因为缺 id 而丢。
    """
    response_id = (data or {}).get("response_id") or state["current_response"]
    if response_id not in state["texts"]:
        state["text_order"].append(response_id)
        state["texts"][response_id] = ""
    state["texts"][response_id] += (data or {}).get("delta") or ""


def _b64(text):
    try:
        return base64.b64decode(text)
    except Exception:  # noqa: BLE001 —— 解不开就丢这一块，不让一条坏包带走整轮
        return b""
