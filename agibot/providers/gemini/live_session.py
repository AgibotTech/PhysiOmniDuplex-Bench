"""Gemini 3.8 Live 的裸协议会话与时间对齐双工驱动。

协议经 2026-11-25 对 **Developer API**（`generativelanguage.googleapis.com`，API key）实测。
本模块的每条事实都在 `docs/principles/PROTOCOL_FACTS.md` 有编号（F31 起），改这里先看那份文档。

## 与另四家的三条硬差别（不是配置偏好，是协议边界）

| 维度 | omni / 豆包 / MOSS / GPT | Gemini 3.8 Live |
| --- | --- | --- |
| 上行消息 | 一家一个形状（`session.update` / `input_audio_buffer.append` …） | **一条消息一个顶层键**：`setup` / `realtimeInput` / `clientContent` / `toolResponse` / `contextUpdate` |
| 收口 / 邀请 | 多数有 `commit` + `response.create` | **两样都没有**。唯一的邀请是 `clientContent(turnComplete=true)`，而它会**打断当前生成**、并且**进对话历史** |
| 事件名 | 每家一套扁平事件名 | 下行是**容器消息**：`serverContent` 一条里混着音频、转写、轮次结束 |

第三条决定了本模块必须做「kind 合成」（`synthesize`）：`serverContent` 原样入队的话，
`cue_window` / `stop_cause` / `perception_bench/turns.py` 三处都读不出任何东西（它们按事件名分发）。
合成后的事件名与另四家同义，**原始字段原样保留**。

## 音频裁剪

下行音频在 `serverContent.modelTurn.parts[].inlineData.data`，落不进
`agibot/core/raw_events.py` 的 `AUDIO_B64_FIELDS`（那张表是「事件类型 → 顶层字段」）。
合成时把音频**提到顶层 `delta`**，公共的 `redact_payload("response.audio.delta", …)` 因此直接生效。
**不改那张表**：它的纯函数契约（未命中就返回原对象）有测试断言，且它的键是另四家的协议事件名。

## 轮次编号

协议**不给 `responseId`**，而 `PendingAudio`（取消时只丢被取消那一轮）与 `cue_window`
（按响应切文本）都要求分段。所以由本模块自己起号：每一轮的第一帧发 `response.created`
并分配 `g{seq}`，之后该轮所有增量都带同一个 `response_id`。

## 不重采样

入 16 kHz、出 24 kHz，与仓库统一采样率一致。GPT 那家要把 16k 插值到 24k，本家不需要。

## 连接生命周期

握手：连上 → 发 `setup` → 等 `setupComplete`。**握手之后 `sessionResumptionUpdate`
会立刻自己冒出来一条**（实测），之后也零星到达——它是正常业务事件，不是错误，
`_drain` 只留痕、不算轮次。`goAway` 表示连接将在约 60 s 后关闭；本模块只记录不重连
（`session_resumption.transparent` 被 API 拒绝，重连要自己做句柄管理，见文档 §6）。
"""

import asyncio
import base64
import inspect
import json

import websockets
from websockets.exceptions import ConnectionClosed

from agibot.core.raw_events import redact_payload
from agibot.providers.event_clock import EventClock
from agibot.providers.gemini.credentials import (
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    GeminiCredentials,
)
from agibot.providers.pending import PendingAudio
from agibot.providers.output_turns import OutputTurns
from agibot.providers.playback import UnderrunTracker
from agibot.providers.turn_tail import TailTracker

DEFAULT_SILENCE_DURATION_MS = 500

# ---------------------------------------------------------------- 合成事件名

TYPE_READY = "session.ready"
#: **起轮 / 工具 / 文本三个名字直接用另四家的**（`response.created` /
#: `response.function_call_arguments.done` / `response.text.delta`），不是图省事：
#: `perception_bench/turns.py` 与 `cue_window` 是**按事件名分发**的通用代码，本家若另起
#: `response.start` / `tool.call` 这类新名，那两处就要各加一个 gemini 分支——分支只解决「认得」，
#: 不解决「下一个通用消费者又漏了」。合成到同一套名字，五家在下游看起来完全同形。
TYPE_START = "response.created"
TYPE_AUDIO_DELTA = "response.audio.delta"
TYPE_TEXT_DELTA = "response.text.delta"
TYPE_DONE = "response.done"
TYPE_INTERRUPTED = "response.interrupted"
#: 用户语音转写。另四家用 `conversation.item.input_audio_transcription.completed`；本家这一条
#: **没有下游读者**（`user_transcripts` 由 `run_duplex` 自己攒），所以保留自描述的名字。
TYPE_INPUT_TRANSCRIPT = "input.transcript"
#: 模型语音转写**没有独立事件名**：它统一发成 `response.text.delta`（payload 也用 `delta`）。
#: 本家只出音频，转写就是「模型说的话」，与另四家的文本 delta 同义；名字一并统一，
#: 下游（`cue_window` / `cue-1` 口径 / `_TEXT_EVENTS`）因此一行不用改、也不会重复计数。
TYPE_SPEECH_STARTED = "input.speech.started"
TYPE_SPEECH_STOPPED = "input.speech.stopped"
TYPE_GENERATION_COMPLETE = "response.generation_complete"
TYPE_TOOL_CALL = "response.function_call_arguments.done"
TYPE_TOOL_CANCEL = "tool.call.cancel"
TYPE_GO_AWAY = "goAway"
TYPE_RESUMPTION = "session.resumption"
TYPE_USAGE = "usage"
TYPE_VOICE_ACTIVITY = "voice.activity"
TYPE_SPEECH_STATE = "speech.state"
TYPE_UNPARSED = "unparsed"

#: `serverContent.speechState` → 合成事件。**只认列出来的值**；认不出的按 `speech.state`
#: 原样留痕，绝不猜成语音边界——猜错的代价是把噪声记成「用户开口了」。
_SPEECH_STATES = {
    "SPEECH_ACTIVITY_START": TYPE_SPEECH_STARTED,
    "SPEECH_ACTIVITY_END": TYPE_SPEECH_STOPPED,
    "SPEECH_STATE_START": TYPE_SPEECH_STARTED,
    "SPEECH_STATE_END": TYPE_SPEECH_STOPPED,
    "START_OF_SPEECH": TYPE_SPEECH_STARTED,
    "END_OF_SPEECH": TYPE_SPEECH_STOPPED,
}

#: 顶层键 → 原样透传的合成名（这些消息本来就是一个键一条，不需要拆）。
#: `voiceActivity` **不在**这里：它要拆成 `input.speech.started/stopped`（见 `_speech_event`）。
_PASSTHROUGH = {
    "goAway": TYPE_GO_AWAY,
    "sessionResumptionUpdate": TYPE_RESUMPTION,
    "usageMetadata": TYPE_USAGE,
    "toolCallCancellation": TYPE_TOOL_CANCEL,
}

#: `voiceActivity.type` → 合成事件名（+ 用哪个字段当素材位置）。
#:
#: **实测（2026-11-25，真实语音 8 s）**：自动 VAD 下服务端自己发 `voiceActivity`，
#: 且带 `audioOffset`（`"2.080s"` 这种**素材位置**）。这与零音频握手时看到的
#: 「回显我方 activityStart」不是一回事——那一次是我们自己发的。带 `audioOffset` 的那条
#: 是服务端判出来的，可以当语音边界用，而且是**素材时间**（比到达时刻可靠）。
_VOICE_ACTIVITY = {
    "ACTIVITY_START": TYPE_SPEECH_STARTED,
    "ACTIVITY_END": TYPE_SPEECH_STOPPED,
}


class GeminiLiveError(RuntimeError):
    def __init__(self, message, *, code=None, payload=None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def connect(url, headers, **kwargs):
    """`websockets.connect` 的头参数名在两种构建里不同，按签名选（同另四家）。"""
    params = inspect.signature(websockets.connect).parameters
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return websockets.connect(url, **{key: headers}, **kwargs)


def _b64(text):
    try:
        return base64.b64decode(text, validate=False)
    except Exception:  # noqa: BLE001 —— 坏包只丢这一块，不带走整轮
        return b""


def _redact_gemini_payload(kind, payload):
    """下行音频的 base64 → `{"bytes": N}`，再交给公共的密钥清洗。

    **为什么需要这一层**：`agibot/core/raw_events.py` 的 `AUDIO_B64_FIELDS` 是
    「事件类型 → 顶层字段」，本家原始载荷里音频埋在 `serverContent.modelTurn.parts[].inlineData.data`，
    落不进那张表。`synthesize` 已把音频提成顶层 `delta`，所以这里只需按字节数折算它。

    **只对 `response.audio.delta` 折算**：文本 delta 与音频共用 `delta` 这个字段名，
    不加 kind 判断会把模型说的话折成 `{"bytes": N}`——`cue_window` 拿到 dict 再 `.strip()`
    直接崩，而崩在判分前，看起来像「它没说话」。

    **不改公共表**：`redact_payload` 的契约是「未命中就原样返回同一个对象」（测试按 `is` 断言），
    往里加嵌套路径会同时破坏那条契约与五家共用的语义。
    """
    if not isinstance(payload, dict):
        return payload
    if kind == TYPE_AUDIO_DELTA and isinstance(payload.get("delta"), str):
        payload = dict(payload)
        try:
            payload["delta"] = {"bytes": len(base64.b64decode(payload["delta"], validate=False))}
        except (ValueError, TypeError):
            payload["delta"] = {"bytes": len(str(payload["delta"]))}
    return redact_payload(kind, payload)


def _tool_declarations(tools):
    """OpenAI 形工具 → Gemini `tools[].function_declarations[]`。

    `parameters` 原样透传：实测 `type` 写小写 `"object"` 与大写 `"OBJECT"` 都被接受，
    所以**不做枚举大小写转换**——少一层转换就少一处「转错了但看起来能连上」。
    已经包了 `function` 一层的（omni 的写法）也能读，取内层。
    """
    declarations = []
    for tool in tools or ():
        item = tool.get("function") if isinstance(tool, dict) and "function" in tool else tool
        if not isinstance(item, dict) or not item.get("name"):
            continue
        declaration = {"name": item["name"]}
        if item.get("description"):
            declaration["description"] = item["description"]
        if item.get("parameters"):
            declaration["parameters"] = item["parameters"]
        declarations.append(declaration)
    return declarations


# ---------------------------------------------------------------- kind 合成


def new_turn_state():
    """`synthesize` 的轮次状态。**纯数据**，测试可以直接喂。"""
    return {"seq": 0, "open": False, "current": ""}


def synthesize(message, state):
    """一条下行消息 → `[(合成事件名, payload)]`。`state` 由 `new_turn_state()` 造。

    轮次由这里维护：`response.created` 只在「当前没开轮」时发一次并分配 `g{seq}`；
    `response.done` / `response.interrupted` 关轮。**没有这个编号**，`PendingAudio`
    与 `cue_window` 都分不出哪一段属于哪一轮。
    """
    if not isinstance(message, dict):
        return [(TYPE_UNPARSED, {"raw": str(message)[:400]})]
    if not message:
        # **裸 `{}` 是保活帧**（实测一场会话 20~30 条，夹在 `serverContent` 中间）。
        # 它不是业务事件：记成 `unparsed` 会污染证据文件，记进 `events` 更会让
        # `stop_cause` 的「事件组」判定多出一堆同时刻的空事件。
        return []
    if "setupComplete" in message:
        return [(TYPE_READY, message.get("setupComplete") or {})]
    if "voiceActivity" in message:
        return [_speech_event(message["voiceActivity"] or {})]
    for key, kind in _PASSTHROUGH.items():
        if key in message:
            return [(kind, message[key] or {})]
    if "toolCall" in message:
        return [(TYPE_TOOL_CALL, _tool_call_payload(message["toolCall"] or {}, state))]
    if "serverContent" in message:
        return _from_server_content(message["serverContent"] or {}, state)
    # 认不出的消息**不丢**：留痕比静默吞掉安全，读产物的人能看出「还有个没认的事件」
    return [(TYPE_UNPARSED, message)]


def _speech_event(block):
    """`voiceActivity` → `input.speech.started` / `input.speech.stopped`。

    `audioOffset`（如 `"2.080s"`）是**素材时间**，写进 `media_s`——`stop_cause` 与
    `vad_compare` 都用它对齐离线段；到达时刻在极端情况下会滞后一个静默窗口。

    认不出的 `type` 落 `voice.activity` 原样留痕：**不猜**成语音边界。
    `audioOffset` 解析不出来时 `media_s=None`，调用方退回到达时刻。
    """
    kind = _VOICE_ACTIVITY.get(str(block.get("type") or "").upper())
    payload = {"state": block.get("type"), "media_s": _offset_s(block.get("audioOffset"))}
    return (kind, payload) if kind else (TYPE_VOICE_ACTIVITY, payload)


def _offset_s(value):
    """`"2.080s"` → `2.08`；解析不出来返回 `None`（**不补零**：零是个合法位置）。"""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return round(float(text), 3)
    except ValueError:
        return None


def _tool_call_payload(block, state):
    """`toolCall.functionCalls[]` → **豆包形 `items[]`**。

    归一成豆包那个形状，是为了让 `perception_bench/turns.py` 的 `_calls_of`（只读
    `payload["items"]`）与 `test` 都不用改一行。`args` 是对象，另四家的 `arguments`
    是 JSON 字符串，这里也序列化——否则 `_decode` 会把它当「不是 JSON」判成参数截断。
    """
    items = []
    for call in block.get("functionCalls") or ():
        if not isinstance(call, dict) or not call.get("name"):
            continue
        items.append({
            "name": call.get("name"),
            "call_id": call.get("id") or call.get("callId"),
            "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
            "response_id": state.get("current") or None,
        })
    payload = {"items": items}
    if state.get("current"):
        payload["response_id"] = state["current"]
    return payload


def _from_server_content(block, state):
    out = []
    content = block.get("modelTurn") or {}
    parts = [part for part in (content.get("parts") or ()) if isinstance(part, dict)]
    audio, texts = [], []
    for part in parts:
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
            if mime.startswith("audio/"):
                audio.append(inline["data"])
            # 视频（虚拟形象）与图片在本条评测线上不要，落进事件留痕即可
            else:
                out.append((TYPE_UNPARSED, {"inlineData": {"mimeType": mime}}))
        elif part.get("text"):
            texts.append(part["text"])

    if audio or texts:
        # **只有 `modelTurn` 开轮**。纯转写消息不该被当成「模型开口了」——见下一条。
        if not state["open"]:
            state["seq"] += 1
            state["current"] = f"g{state['seq']}"
            state["open"] = True
            out.append((TYPE_START, {"response_id": state["current"],
                                     "turn_index": state["seq"] - 1}))
        out.extend((TYPE_AUDIO_DELTA, {"delta": data, "response_id": state["current"]})
                   for data in audio)
        out.extend((TYPE_TEXT_DELTA, {"delta": text, "response_id": state["current"]})
                   for text in texts)

    input_tx = block.get("inputTranscription")
    if isinstance(input_tx, dict) and input_tx.get("text"):
        out.append((TYPE_INPUT_TRANSCRIPT,
                    dict(input_tx, response_id=state["current"] or None)))
    output_tx = block.get("outputTranscription")
    if isinstance(output_tx, dict) and output_tx.get("text"):
        # **模型说的话就靠这一条**（本家 `["AUDIO","TEXT"]` 被拒，F38），而且它是**增量**。
        # 发成 `response.text.delta` + `delta` 字段：与另四家的文本通道同义同形，
        # `cue_window` 的 `cue-1` 抽取值逻辑因此不需要为本家加分支。
        #
        # **归到「最近一轮」且不开新轮**：实测它比 `turnComplete` 晚 0.5–4 s。
        # 在这里开轮，那半句会被记成凭空多出来的一轮；读到 `turnComplete` 就当收完，
        # 整段文本会丢——两条靠「归到 current」+ 读端尾巴窗口（`gemini_stream`）一起解决。
        out.append((TYPE_TEXT_DELTA, {"delta": output_tx["text"],
                                      "response_id": state["current"] or None}))

    speech = block.get("speechState")
    if speech:
        kind = _SPEECH_STATES.get(str(speech))
        out.append((kind, {"state": speech}) if kind else (TYPE_SPEECH_STATE, {"state": speech}))

    # 三个「结束」的次序实测（真实语音）：`generationComplete` 先到，约 0.4 s 后
    # `interrupted` 与 `turnComplete` **前后脚**到（同一次打断里 `interrupted` 在先）。
    # 所以这里**不能写成 elif 链**：一条消息同时带 `generationComplete` 与 `turnComplete`
    # 在协议上完全可能，写成互斥就会永远关不掉轮次。
    if block.get("interrupted"):
        # **两条都发**：`response.interrupted` 自证「被打断」（停口归因用它），
        # `response.done{status=cancelled}` 则是**这一轮确实结束了**的事实记录——
        # GPT / 豆包本来就是用 `response.done` 的 status 表达这一件事，
        # 而 `perception_bench/turns.py` 的 `_cancelled_responses` 只扫 `response.done`。
        # 少发后者，被插话截断的参数会被记成「模型给错了参数」而不是「打断导致截断」。
        cancelled = {"id": state["current"], "status": "cancelled"}
        out.append((TYPE_INTERRUPTED, {"response_id": state["current"], "response": dict(cancelled)}))
        out.append((TYPE_DONE, {"response_id": state["current"], "response": dict(cancelled)}))
        state["open"] = False
        return out
    if block.get("generationComplete"):
        out.append((TYPE_GENERATION_COMPLETE, {"response_id": state["current"]}))
    if block.get("turnComplete"):
        # **轮次没开就来的 `turnComplete` 不发**：打断之后服务端还会补一条 `turnComplete`
        # （实测 `interrupted` 与它前后脚到达）。再发一次 `response.done` 会让停口归因
        # 在同一窗里看到两组事件，按「不猜」原则整条落 `ambiguous`——把一次清楚的打断
        # 变成不可判。
        if state["open"]:
            out.append((TYPE_DONE, {
                "response_id": state["current"],
                "response": {"id": state["current"], "status": "completed"}}))
        state["open"] = False
    return out


# ---------------------------------------------------------------- 会话


class GeminiLiveSession:
    """一次 BidiGenerateContent 会话。`async with` 进出；`events()` 是唯一的下行入口。"""

    def __init__(self, credentials, *, model=DEFAULT_MODEL, voice=DEFAULT_VOICE,
                 instructions=None, modalities=("AUDIO",), language_code="cmn",
                 turn_detection="server_vad", silence_duration_ms=DEFAULT_SILENCE_DURATION_MS,
                 transcription=True, timeout=60.0, on_event=None, tools=None,
                 compression_tokens=None, resumption=True, on_raw=None):
        if not isinstance(credentials, GeminiCredentials):
            raise TypeError("credentials 必须是 GeminiCredentials")
        if turn_detection not in ("server_vad", "manual"):
            raise ValueError("turn_detection 只能是 'server_vad' 或 'manual'")
        self._credentials = credentials
        self._model = model or DEFAULT_MODEL
        self._voice = voice or DEFAULT_VOICE
        self._instructions = instructions
        self._modalities = tuple(modalities)
        self._language_code = language_code
        self._turn_detection = turn_detection
        # `None` = 用默认值。手动 VAD 下这个数不参与载荷，但仍要有个值兜底。
        self._silence_duration_ms = (DEFAULT_SILENCE_DURATION_MS if silence_duration_ms is None
                                     else silence_duration_ms)
        self._transcription = bool(transcription)
        self._timeout = timeout
        self._tools = tuple(tools or ())
        #: `None` = 不下发压缩配置。多片段 session 必须设：128K 触顶会**静默**终止会话。
        self._compression_tokens = compression_tokens
        self._resumption = bool(resumption)
        self._on_event = on_event
        #: 拿**未脱敏**载荷的钩子（`on_event` 拿到的音频已折成字节数）。只给要落盘语音的调用方用。
        self._on_raw = on_raw
        self._ws = None
        self._queue = asyncio.Queue()
        self._reader = None
        self._closed = None
        self._turn = new_turn_state()
        self._frames_sent = 0
        self.resumption_handle = None
        self.go_away = None

    @property
    def model(self):
        return self._model

    @property
    def deployment(self):
        return self._model

    @property
    def voice(self):
        return self._voice

    @property
    def instructions(self):
        return self._instructions

    @property
    def tools(self):
        return self._tools

    @property
    def frames_sent(self):
        return self._frames_sent

    @property
    def closed(self):
        return self._closed

    @property
    def audio_output(self):
        return any("AUDIO" in str(item).upper() for item in self._modalities)

    # ---------------------------------------------------------------- setup

    def _setup_payload(self):
        generation = {"response_modalities": list(self._modalities)}
        if self.audio_output:
            generation["speech_config"] = {
                "voice_config": {"prebuilt_voice_config": {"voice_name": self._voice}},
            }
            if self._language_code:
                generation["speech_config"]["language_code"] = self._language_code
        setup = {"model": self.model_name(self._model), "generation_config": generation}
        if self._instructions:
            setup["system_instruction"] = {"parts": [{"text": self._instructions}]}
        if self._tools:
            setup["tools"] = [{"function_declarations": _tool_declarations(self._tools)}]
        # VAD：两种口径的差别就是这一项。`manual` 下服务端不再自己起轮次，由我方
        # `activityStart` / `activityEnd` 标边界（实测两条控制消息都被接受）。
        setup["realtime_input_config"] = {
            "automatic_activity_detection": (
                {"disabled": False, "silence_duration_ms": int(self._silence_duration_ms),
                 "prefix_padding_ms": 20}
                if self._turn_detection == "server_vad" else {"disabled": True}
            )
        }
        if self._transcription:
            setup["input_audio_transcription"] = (
                {"language_codes": [self._language_code]} if self._language_code else {})
            setup["output_audio_transcription"] = {}
        if self._compression_tokens:
            setup["context_window_compression"] = {
                "trigger_tokens": int(self._compression_tokens),
                "sliding_window": {"target_tokens": max(1000, int(self._compression_tokens) // 8)},
            }
        if self._resumption:
            # **只能传空对象**：`transparent` 已被 API 拒绝（F33）。传 `handle` 会回
            # `1008 session not found`——句柄只能用服务端给的那个。
            setup["session_resumption"] = {}
        return {"setup": setup}

    @staticmethod
    def model_name(model):
        """`gemini-3.8-live` → `models/gemini-3.8-live`；全限定名原样返回。"""
        name = str(model)
        if name.startswith("models/") or name.startswith("projects/"):
            return name
        return f"models/{name}"

    # ---------------------------------------------------------------- 生命周期

    async def __aenter__(self):
        self._ws = await connect(self._credentials.endpoint(), self._credentials.headers,
                                 ping_interval=None, open_timeout=30, close_timeout=0.2,
                                 max_size=None).__aenter__()
        self._reader = asyncio.ensure_future(self._read_loop())
        await self._send(self._setup_payload())
        await self._await(TYPE_READY)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._reader = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None

    async def _send(self, payload):
        await self._ws.send(json.dumps(payload, ensure_ascii=False))

    async def _await(self, kind, timeout=None):
        deadline = timeout or self._timeout
        try:
            while True:
                got, data = await asyncio.wait_for(self._queue.get(), deadline)
                if got == "error":
                    raise self._error(data)
                if got == TYPE_UNPARSED:
                    raise GeminiLiveError("收到无法识别的下行消息", payload=data)
                if got == "closed":
                    raise GeminiLiveError("连接已关闭", code=(data or {}).get("code"),
                                          payload=data)
                if got == kind:
                    return data
        except asyncio.TimeoutError:
            raise GeminiLiveError(f"等待 {kind} 超时（{deadline}s）") from None

    def _error(self, data):
        error = (data or {}).get("error") or {}
        message = str(error.get("message") or "Gemini Live 会话错误")
        key = self._credentials.api_key
        if key:
            message = message.replace(key, "[REDACTED]")
        return GeminiLiveError(f"Gemini Live 会话错误: {message}",
                               code=error.get("code") or error.get("status"), payload=data)

    # ---------------------------------------------------------------- 上行

    async def push_audio(self, pcm):
        """裸 PCM16 mono 16 kHz。**不重采样**（本家输入就是 16 kHz）。"""
        if not pcm:
            return
        await self._send({"realtimeInput": {"audio": {
            "data": base64.b64encode(pcm).decode("ascii"),
            "mimeType": f"audio/pcm;rate={INPUT_SAMPLE_RATE}"}}})

    async def push_frame(self, jpeg):
        """单帧 JPEG。服务端固定按 1 FPS 处理，推快了也只是被丢掉。"""
        if not jpeg:
            return
        await self._send({"realtimeInput": {"video": {
            "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"}}})
        self._frames_sent += 1

    async def activity_start(self):
        await self._send({"realtimeInput": {"activityStart": {}}})

    async def activity_end(self):
        await self._send({"realtimeInput": {"activityEnd": {}}})

    async def audio_stream_end(self):
        """自动 VAD 下「麦克风关了」。手动 VAD 下无效（文档 §2）。"""
        await self._send({"realtimeInput": {"audioStreamEnd": True}})

    async def send_client_turn(self, text, *, turn_complete=True):
        """**本家唯一的「轮到你了」**：`clientContent` + `turnComplete=true`。

        两个后果都要写进调用方那边：它会打断当前生成，而且这条用户消息会进对话历史。
        """
        await self._send({"clientContent": {
            "turns": [{"role": "user", "parts": [{"text": text}]}],
            "turnComplete": bool(turn_complete)}})

    async def push_tool_result(self, call_id, output, *, name=None):
        """回填 Function Calling。`response` 必须是**非空对象**（返回 `{}` 会让模型反复换参数重试）。"""
        entry = {"id": call_id, "response": _as_object(output)}
        if name:
            entry["name"] = name
        await self._send({"toolResponse": {"functionResponses": [entry]}})

    async def context_update(self, *, system_instruction=None, tools=None):
        """会话中替换系统指令 / 工具（**整体替换**，空列表才清空）。会让前缀缓存失效。"""
        payload = {}
        if system_instruction is not None:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if tools is not None:
            payload["tools"] = [{"function_declarations": _tool_declarations(tools)}]
        if payload:
            await self._send({"contextUpdate": payload})

    # ---------------------------------------------------------------- 下行

    async def _read_loop(self):
        try:
            while True:
                raw = await self._ws.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                try:
                    message = json.loads(raw)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    self._emit(TYPE_UNPARSED, {"raw": raw[:400]})
                    continue
                for kind, payload in synthesize(message, self._turn):
                    self._emit(kind, payload)
        except ConnectionClosed as exc:
            self._closed = (exc.code, exc.reason)
            await self._queue.put(("closed", {"code": exc.code, "reason": exc.reason}))
        except asyncio.CancelledError:
            raise

    def _emit(self, kind, payload):
        """打点 + 入队。**两件事在同一个协程里按同一顺序做**——`EventClock` 的配对靠这条。"""
        if kind == TYPE_RESUMPTION:
            self.resumption_handle = (payload or {}).get("newHandle") or self.resumption_handle
        elif kind == TYPE_GO_AWAY:
            self.go_away = payload
        if self._on_raw is not None:
            self._on_raw(kind, payload)
        if self._on_event is not None:
            self._on_event(kind, _redact_gemini_payload(kind, payload))
        self._queue.put_nowait((kind, payload))

    async def events(self):
        while True:
            kind, data = await self._queue.get()
            yield kind, data
            if kind == "closed":
                return


def _as_object(output):
    """工具结果 → 非空对象。字符串包一层 `{"status": "ok", "message": …}`。"""
    if isinstance(output, dict) and output:
        return output
    if isinstance(output, str) and output.strip():
        try:
            decoded = json.loads(output)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict) and decoded:
            return decoded
        return {"status": "ok", "message": output}
    return {"status": "ok"}


# ---------------------------------------------------------------- 整条音轨驱动


class GeminiDuplexResult:
    """与 `GptRealtimeDuplexResult` **同名同义**：跨家并列读产物时才不需要一张对照表。"""

    def __init__(self, *, pcm, input_duration_s, events, responses, texts, text_order,
                 user_transcripts, dropped_s, frames_sent=0, frames_deferred=0, tail=None,
                 event_clock=None, playback=None, cancels=None, discarded_after_cancel_s=0.0,
                 audio_onsets=None, out_turn=None):
        self.pcm = pcm
        self.sample_rate = OUTPUT_SAMPLE_RATE
        self.input_duration_s = input_duration_s
        self.events = events
        self.responses = responses
        self.texts = texts
        self.text_order = list(text_order)
        self.user_transcripts = user_transcripts
        self.dropped_s = dropped_s
        self.frames_sent = frames_sent
        #: 恒 0：按名义素材时刻正常推帧（文档没有「生成窗口内推帧被丢弃」的说明）。
        #: 字段保留是为了五家产物同形——读的人不会因为少一个键以为没测。
        self.frames_deferred = frames_deferred
        self.tail = tail
        self.event_clock = event_clock
        self.playback = playback
        #: 被打断的轮次 `{at_s, response_id, discarded_audio_s}`。与豆包/omni/GPT 同名同义。
        self.cancels = list(cancels or ())
        self.discarded_after_cancel_s = discarded_after_cancel_s
        #: 每一轮首个非空音频 delta 的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）。
        self.audio_onsets = list(audio_onsets or ())
        #: 产物每一拍属于哪一轮 `[{turn, start_s, end_s}]`（见 `agibot/providers/output_turns.py`）。
        self.out_turn = list(out_turn or ())

    @property
    def output_duration_s(self):
        return round(len(self.pcm) / 2 / self.sample_rate, 3)

    @property
    def text(self):
        return "".join(self.texts.get(key, "") for key in self.text_order)

    @property
    def transcripts(self):
        return [{"response_id": key, "text": self.texts.get(key, "")} for key in self.text_order]


async def run_duplex(credentials, pcm16, *, frames=(), fps=2.0, model=DEFAULT_MODEL,
                     voice=DEFAULT_VOICE, instructions=None, tick_ms=30, chunk_ms=100,
                     flush_s=8.0, silence_duration_ms=DEFAULT_SILENCE_DURATION_MS,
                     compression_tokens=None, keep_tail=False, tail_tracker=None,
                     feed_timeline=None, session_factory=None):
    """把一条 16 kHz 用户音轨按墙钟喂进去，返回**与输入同时间轴**的模型轨。

    骨架与 `providers/gpt_realtime/live_session.py` 的 `run_duplex` 逐段对应：
    `feed()` 按墙钟分块推音频（帧到点插入）、`capture()` 按 `tick_ms` 写游标不足补静音、
    `_drain()` 把事件折进 `state`。三家共享 `EventClock` / `PendingAudio` / `UnderrunTracker` /
    `TailTracker`，口径逐字相同——这正是五家产物能并排读的前提。

    **`flush_s` 默认 8 s**（与 GPT / 豆包同档）：本家一轮生成可以远超输入长度，
    `flush_s=1` 会在 `response.done` 之前就把会话关掉，那一轮一个字节都落不了盘。

    **不压帧**：文档没有「生成窗口内推帧会被丢弃」的说明；旧 F9 探针是行为观察，不足以据此
    延迟画面。`frames_deferred` 因此恒 0（字段存在，读的人能分辨「0」与「没测」）。
    """
    input_s = len(pcm16) / 2 / INPUT_SAMPLE_RATE
    chunk_bytes = int(INPUT_SAMPLE_RATE * chunk_ms / 1000) * 2
    tick_bytes = int(OUTPUT_SAMPLE_RATE * tick_ms / 1000) * 2
    total_ticks = int(round((input_s + flush_s) * 1000 / tick_ms))
    frames = tuple(frames or ())
    fps = float(fps or 0.0)

    state = {
        "pending": PendingAudio(), "out": bytearray(), "events": [], "responses": 0,
        "dropped": 0, "texts": {}, "text_order": [], "user_transcripts": [],
        "cancels": [], "discarded_after_cancel": 0,
        # 已被打断的轮次：之后仍在路上的该轮 delta 一律不播（同 omni/gpt）
        "cancelled_turns": set(),
        "current_response": "",
        # 每一轮首个非空音频 delta 的到达戳，与已记过的轮次（见 `_drain` 的音频分支）
        "audio_onsets": [], "audio_onset_seen": set(),
        # 产物每一拍属于哪一轮：与 `pending` 互补，那个记「还没播的是谁」
        "out_turn": OutputTurns(),
        "frames_sent": 0, "frames_deferred": 0,
        "tail": (tail_tracker or TailTracker()) if keep_tail else None,
        "playback": UnderrunTracker(tick_ms),
        "silence_s": float(silence_duration_ms) / 1000.0,
        "done": False, "error": None,
    }

    factory = session_factory or GeminiLiveSession
    # 统一时钟：`feed` / `capture` / `_drain` 共用同一个零点；到达戳打在 `_read_loop` 入队前。
    # **`arm()` 在握手之后**：握手事件（`setupComplete`，以及紧随其后的第一条
    # `sessionResumptionUpdate`）被 `_await()` 直接取走、从不 `take()`；在那之前 arm 会让
    # `_arrivals` 队首永久停在那条消息上，之后每条业务事件都失配（`event_clock.py` 记的坑）。
    clock = EventClock()
    async with factory(credentials, model=model, voice=voice, instructions=instructions,
                       modalities=("AUDIO",), turn_detection="server_vad",
                       silence_duration_ms=silence_duration_ms,
                       compression_tokens=compression_tokens,
                       on_event=clock.on_event) as session:
        clock.arm()
        if feed_timeline is not None:
            feed_timeline.set_origin(clock.t0)

        async def feed():
            loop = asyncio.get_running_loop()
            started = clock.t0
            sent = 0
            for offset in range(0, len(pcm16), chunk_bytes):
                delay = started + offset / 2 / INPUT_SAMPLE_RATE - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                await session.push_audio(pcm16[offset:offset + chunk_bytes])
                if feed_timeline is not None:
                    feed_timeline.mark(min((offset + chunk_bytes) / 2 / INPUT_SAMPLE_RATE * 1000,
                                           input_s * 1000))
                media_s = offset / 2 / INPUT_SAMPLE_RATE
                while sent < len(frames) and sent / (fps or 1.0) <= media_s:
                    frame = frames[sent]
                    await session.push_frame(
                        frame.read_bytes() if hasattr(frame, "read_bytes") else frame)
                    if feed_timeline is not None:
                        feed_timeline.mark(sent / (fps or 1.0) * 1000, "frame")
                    sent += 1
                    state["frames_sent"] += 1
            silence = b"\x00" * chunk_bytes
            for _ in range(int(round(flush_s * 1000 / chunk_ms))):
                await session.push_audio(silence)
                await asyncio.sleep(chunk_ms / 1000)
            # 收尾阶段继续按真实节奏推静音：服务端 VAD 要靠「没人说话了」判停最后一句，
            # 推流一停它可能永远等不到那一句的结尾。真实客户端此时麦克风是开着的。
            while state["tail"] is not None and not state["done"]:
                await session.push_audio(silence)
                await asyncio.sleep(chunk_ms / 1000)

        async def capture():
            loop = asyncio.get_running_loop()
            started = clock.t0
            tail = state["tail"]
            if tail is not None:
                tail.arm(started, input_s)
            drain = asyncio.ensure_future(_drain(session, state, clock))
            try:
                tick = 0
                while True:
                    if tick >= total_ticks:
                        if tail is None:
                            break
                        tail.start_tail(loop.time())
                        if tail.done(loop.time(), buffered=bool(state["pending"])):
                            break
                    delay = started + tick * tick_ms / 1000.0 - loop.time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    piece, owners = state["pending"].take_ex(tick_bytes)
                    # 这一拍播的是哪一轮（补静音之前记：静音拍不属于任何一轮）
                    state["out_turn"].note(tick, owners)
                    # 欠载判定要的是**补静音之前**取到的字节数：补完长度永远是满的
                    state["playback"].tick(len(piece), tick_bytes)
                    state["out"].extend(piece + b"\x00" * (tick_bytes - len(piece)))
                    tick += 1
            finally:
                state["done"] = True
                drain.cancel()
                try:
                    await drain
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            state["dropped"] += len(state["pending"])
            if tail is not None:
                state["tail_summary"] = tail.summary(loop.time(),
                                                     bytes_per_s=OUTPUT_SAMPLE_RATE * 2)
        await asyncio.gather(feed(), capture())

    if state["error"] is not None:
        # 服务端中途报错（配额、参数、鉴权）不能记成「模型没说话」
        raise state["error"]
    keep = (len(state["out"]) if state["tail"] is not None
            else int(input_s * OUTPUT_SAMPLE_RATE) * 2)
    if len(state["out"]) > keep:
        state["dropped"] += len(state["out"]) - keep
        del state["out"][keep:]
    return GeminiDuplexResult(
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
    """把合成事件折进 `state`。音频块进 `pending`，时间点由写游标决定而不是这里。"""
    loop = asyncio.get_running_loop()
    tail = state.get("tail")
    async for kind, data in session.events():
        now = loop.time()
        if kind == "closed":
            return
        if kind == TYPE_RESUMPTION:
            # 握手之后立刻到一条、之后零星到达。**不进 events**：它不是这一轮的任何环节，
            # 进了会让 stop_cause / vad_compare 的「事件组」判定多出一堆无关时刻。
            continue
        arrival = clock.take(kind)
        stamp = round(arrival if arrival is not None else clock.now(now), 3)
        if kind == TYPE_AUDIO_DELTA:
            piece = _b64((data or {}).get("delta") or "")
            if not piece:
                continue
            turn_id = (data or {}).get("response_id") or state["current_response"] or ""
            # **每一轮首个非空 delta 的到达戳**：`response.created → 模型轨起振` 混着
            # 「服务端生成到首包发出」与「音频自带的起音静音」，没有这个戳就分不开。
            # 被取消的轮次照样记——它是一次到达测量，能不能播由 `cancels` 那边说。
            if turn_id and turn_id not in state["audio_onset_seen"]:
                state["audio_onset_seen"].add(turn_id)
                state["audio_onsets"].append({"response_id": turn_id, "at_s": stamp,
                                              "bytes": len(piece)})
            if tail is not None and not tail.recording:
                # 输入结束之后才起、背后没有用户话语的轮次：不进模型轨（见 turn_tail）
                tail.drop(len(piece))
                continue
            if turn_id and turn_id in state["cancelled_turns"]:
                # 被打断那一轮里、取消前已经发出、还在路上的音频同样不能播
                state["discarded_after_cancel"] += len(piece)
                continue
            state["pending"].add(piece, turn_id)
            if tail is not None:
                tail.activity(now)
            continue

        state["events"].append({"at_s": stamp, "type": kind, "data": data})
        if kind == TYPE_START:
            state["responses"] += 1
            state["current_response"] = (data or {}).get("response_id") or ""
            state["playback"].start()
            if tail is not None:
                tail.turn_started(state["current_response"] or "gemini", now)
        elif kind == TYPE_TEXT_DELTA:
            # **文本只从这里来**：本家 `["AUDIO","TEXT"]` 被服务端拒绝（F38），模型说的
            # 话只能读转写；合成时已把它发成 `response.text.delta` + `delta` 字段。
            # 转写比 `generationComplete` 晚到几秒，靠写游标那条通道收：`capture()` 一直跑到
            # `total_ticks`（含 `flush_s`），晚到的能落进来。
            _record_text(state, data)
        elif kind == TYPE_INTERRUPTED:
            # 服务端判到用户插话，这一轮当场作废：清掉它已排队但还没播的音频。
            # **只清这一轮**——缓冲里可能还有上一轮正常说完、尾巴没播完的段。
            turn_id = (data or {}).get("response_id") or state["current_response"] or ""
            if turn_id:
                state["cancelled_turns"].add(turn_id)
            discarded = state["pending"].drop_turn(turn_id)
            state["discarded_after_cancel"] += discarded
            state["cancels"].append({
                "at_s": stamp, "response_id": turn_id,
                "discarded_audio_s": round(discarded / 2 / OUTPUT_SAMPLE_RATE, 3)})
            state["playback"].stop()
            if tail is not None:
                tail.turn_ended_all(now)
        elif kind == TYPE_GENERATION_COMPLETE:
            # **这一轮不再有新音频了**（实测：`generationComplete` 之后只有转写在陆续到，
            # 音频 delta 到此为止）。欠载窗口必须在这里关——关在 `turnComplete` 上会让
            # 收尾那 3~4 s 全被算成「欠载」，`playback.unreliable()` 于是把每一场都标成不可信。
            state["playback"].stop()
            if tail is not None:
                # 同理：`turnComplete` 可能要再等 3~4 s（服务端等音频发完），按它等收尾
                # 会白等一截，片尾那几秒反而来不及。
                tail.turn_ended_all(now)
        elif kind == TYPE_DONE:
            state["playback"].stop()
            if tail is not None:
                tail.turn_ended_all(now)
        elif kind == TYPE_SPEECH_STOPPED:
            if tail is not None:
                # `voiceActivity.audioOffset` 是**素材位置**（实测 `"3.320s"`），有它就按素材时间判：
                # 按到达时刻判，片尾才有人声的片段会把「回答了素材里那句话」误判成
                # 「对收尾静音的反应」整段丢掉（GPT 那家踩过的同一个坑，F22 同源）。
                tail.user_stopped(now, media_s=(data or {}).get("media_s"))
        elif kind == TYPE_INPUT_TRANSCRIPT:
            state["user_transcripts"].append({
                "at_s": stamp, "text": (data or {}).get("text")})


def _record_text(state, data):
    """累加一段回复文本（增量直接拼接），按**首次出现**的顺序登记 `response_id`。

    本家的文本**全部来自转写**，但合成后它就是 `response.text.delta` + `delta` 字段；
    与另四家同一条路径，不需要为「快照 vs 增量」再分一套（MOSS 那套差集在这里用不上）。
    """
    response_id = (data or {}).get("response_id") or state["current_response"]
    if not response_id:
        return
    if response_id not in state["texts"]:
        state["text_order"].append(response_id)
        state["texts"][response_id] = ""
    state["texts"][response_id] += (data or {}).get("delta") or ""
