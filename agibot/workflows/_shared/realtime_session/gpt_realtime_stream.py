"""Azure OpenAI GPT Realtime 的逐拍评测适配：把它的协议包成与 `stream.py` 需要的同一套接口。

四家并列（`omni_stream.py` / `doubao_stream.py` / `moss_stream.py` / 本模块），底层都是 `agibot.providers.*` 里的
裸协议会话，这里只做"评测驱动口径"的事。GPT Realtime 有两种口径，由 `autonomous` 选：

| | 强制口径（默认，`window=per_beat/end_only`） | 自主口径（`window=autonomous`） |
| --- | --- | --- |
| `turn_detection` | `manual`：服务端永远不自己起轮次 | `server_vad`，`interrupt_response=False` |
| `commit` / `create_response` | 真实协议调用——每次都在**邀请**模型说话 | **空操作**：不催，模型自己决定开不开口 |
| `read_response` | 同步读到 `response.done` 才返回，无截断 | 被动排空队列，短宽限（0.1 s）后返回 |
| `settle` | 无事可做，返回 `("", False)` | 片尾收口：等到这一轮 `response.done` 再静默 `quiet_ms` |
| 推帧 | 直接发送 conversation item | 直接发送 conversation item |

自主口径的协议就是全双工评测（`providers/gpt_realtime/live_session.run_duplex`）用的同一个
`server_vad` 机制，只是这里只要文本（`output_modalities: ["text"]`）。帧按名义素材时刻正常推，
与其余四家同一口径。

## 与 MOSS / 豆包的一处不同

这里的 `response.output_text.delta` 是**增量**，直接拼接即可；MOSS 的 `output.transcript.*` 是整段快照，
需要按 `run_id` 覆盖再做差集——这里不需要那套去重逻辑。

## 原始事件日志（`raw_events`，见 `docs/shared/raw_events.md`）

`beats.jsonl` 按拍聚合，事件在拍中段到达时要等到下一个拍边界才被 `read_response()`/`_collect()`
取走、贴上那一拍的时间戳——这会让记录的时刻比真实到达时刻晚最多一个 `beat_ms`。所以时间戳打在
底层 `GptRealtimeLiveSession._read_loop()` 的 `on_event` 回调里（消息刚解析完、还没进队列），那是整条链路
里最贴近真实到达时刻的点。
"""

import asyncio

from agibot.core.raw_events import AudioTap, redact_payload
from agibot.providers.gpt_realtime import (
    DEFAULT_MODEL,
    GptRealtimeError,
    GptRealtimeLiveSession,
    as_credentials,
)

__all__ = ["DEFAULT_MODEL", "GptRealtimeStreamSession"]

TYPE_TEXT_DELTA = "response.output_text.delta"
TYPE_TRANSCRIPT_DELTA = "response.output_audio_transcript.delta"
TYPE_TEXT_DONE = "response.output_text.done"
TYPE_ASR_DONE = "conversation.item.input_audio_transcription.completed"
TYPE_RESPONSE_CREATED = "response.created"
TYPE_RESPONSE_DONE = "response.done"
TYPE_SPEECH_STARTED = "input_audio_buffer.speech_started"
TYPE_SPEECH_STOPPED = "input_audio_buffer.speech_stopped"
TYPE_FC_DONE = "response.function_call_arguments.done"

#: 自主口径的 `read_response` 宽限。与 `MossStreamSession` 同一个"按到达时刻归拍"口径：不额外
#: 等待一整个 `beat_ms`，否则会把下一拍的内容错位地算进这一拍。
PASSIVE_GRACE_S = 0.1


def _single_call(data):
    """`response.function_call_arguments.done`（单个调用）→ 与豆包 `items[]` 同形的 dict。"""
    data = data or {}
    return {"name": data.get("name"), "call_id": data.get("call_id"),
            "arguments": data.get("arguments"), "response_id": data.get("response_id")}


class GptRealtimeStreamSession:
    """`async with` 进出；对上暴露 `push_audio` / `push_frame` / `commit` /
    `create_response` / `read_response` / `settle`，可直接接进 `stream.run_stream`。
    """

    def __init__(self, *, model=DEFAULT_MODEL, instructions=None, autonomous=False,
                 config=None, transcription_model=None, timeout=60.0,
                 vad_threshold=None, silence_duration_ms=None, tools=None,
                 interrupt_response=False, truncation=None, capture_audio=False):
        self._autonomous = bool(autonomous)
        #: 上下文超限时的裁法；`None` = 不下发（服务端默认 auto）。
        #: 多片段 session 不设会成片失败（超 ~36k tokens 后回 too many tokens）。
        self._truncation = truncation
        #: Function Calling 的工具定义（顶层原样下发）。
        self._tools = tuple(tools or ())
        #: 用户插话时服务端要不要取消正在生成的回复。
        self._interrupt_response = bool(interrupt_response)
        #: 自主口径的服务端 VAD 参数。默认值与另几家同为 0.5 / 500 ms，但**同名不同义**：
        #: 同一段素材在本家 0.5 下不一定被判成人声（见 `docs/implementations/scene_window_impl.md`）。
        self._vad_threshold = vad_threshold
        self._silence_duration_ms = silence_duration_ms
        # `model=None` 会拼出 `?model=None`，握手后立刻断链（看起来像网络问题）
        self._model = model or DEFAULT_MODEL
        self._instructions = instructions
        self._config = config
        self._transcription_model = transcription_model
        self._timeout = timeout
        self._session = None
        self._queue = None
        self._pump = None
        #: 服务端是否正在生成一轮回复（由 `response.created`/`response.done` 同步）。
        #: 自主口径的 settle 用它判断是否仍有未收完的回复。
        self._generating = False
        #: 最近一次 `speech_stopped` 之后还没 `response.created` 的起始时刻（loop.time）。
        self._awaiting_since = None
        self._lock = asyncio.Lock()
        self._last_diagnostics = {}
        #: 最近一次收集窗口里的 `response.function_call_arguments.done` 的 `items`。
        self._last_tool_calls = []
        #: 已收到、还没确定这一轮成没成的工具调用：`[(response_id, call_id)]`。
        #: 回填要等 `response.done`——Azure 与 omni 同一个坑：被取消的轮次里调用已作废。
        self._pending_acks = []
        self._active_response_id = None
        self._dropped_acks = 0
        #: 被用户插话打断的轮次（只记录）。
        self._interrupts = []
        self.last_settle = None
        #: 会话起始的墙钟基准，`raw_events` 的 `t_s` 相对它计算。
        self._started = None
        self._raw_events = []
        #: 落盘系统返回的语音（只有翻译线开）；`None` = 不留。
        self._audio_tap = AudioTap() if capture_audio else None
        self._capture_audio = bool(capture_audio)

    def _vad_kwargs(self):
        """只把调用方显式给过的 VAD 参数传下去，没给就用 provider 的默认值。"""
        from agibot.providers.gpt_realtime import (
            DEFAULT_SILENCE_DURATION_MS, DEFAULT_VAD_THRESHOLD,
        )

        return {
            "vad_threshold": (DEFAULT_VAD_THRESHOLD if self._vad_threshold is None
                              else float(self._vad_threshold)),
            "silence_duration_ms": (DEFAULT_SILENCE_DURATION_MS
                                    if self._silence_duration_ms is None
                                    else int(self._silence_duration_ms)),
        }

    @property
    def model(self):
        return self._model

    @property
    def generating(self):
        """是不是正在生成一段回复。**五家同名同义**——收口的第一段回应宽限靠它判断
        「已经开口了，不用再等」（`stream.settle_with_silence(first_response_s=...)`）。

        与其他四家用 `_generating` 不同，MOSS 没有 `response.created`，它的起轮信号是
        `response.audio.started`，结束是 `response.ended` / `response.interrupted`；
        `_active_runs` 就是「已起轮、还没结束」的集合，语义与 `_generating` 一致。
        """
        return bool(self._generating)

    @property
    def instructions(self):
        return self._instructions

    @property
    def autonomous(self):
        return self._autonomous

    @property
    def tools(self):
        return self._tools

    @property
    def last_tool_calls(self):
        return list(self._last_tool_calls)

    @property
    def interrupts(self):
        return list(self._interrupts)

    @property
    def vad_threshold(self):
        return self._vad_kwargs()["vad_threshold"]

    @property
    def silence_duration_ms(self):
        return self._vad_kwargs()["silence_duration_ms"]

    @property
    def audio_tap(self):
        """下行语音留痕（`capture_audio=True` 才有，否则 `None`）。"""
        return self._audio_tap

    @property
    def raw_events(self):
        """不经拍切片聚合的原始事件留痕（见 `agibot.core.raw_events`），只读拷贝。"""
        return list(self._raw_events)

    @property
    def last_diagnostics(self):
        """这一拍的证据：`{event_types, speech_started, turn_created, spoke}`。

        只有自主口径有——强制口径每拍必答，没有"起没起轮次"的问题。`turn_created` 用
        `input_audio_buffer.speech_stopped` 近似：服务端判定"用户说完了"是它起一轮的触发条件之一，
        这与 `moss_stream.py` 同一套近似口径。
        """
        return dict(self._last_diagnostics)

    async def __aenter__(self):
        self._session = GptRealtimeLiveSession(
            as_credentials(self._config), model=self._model, instructions=self._instructions,
            # GPT realtime 只接受 ["text"] 或 ["audio"]，不能同时给；开音频就只要音频，
            # 文字取自 `response.output_audio_transcript.delta`（本文件已处理）
            modalities=("audio",) if self._capture_audio else ("text",),
            turn_detection="server_vad" if self._autonomous else "manual",
            # 自由会话口径要测「用户插话时它停不停」，由调用方决定；默认仍关（历史口径不变）。
            interrupt_response=self._interrupt_response,
            **self._vad_kwargs(),
            transcription_model=self._transcription_model,
            timeout=self._timeout, on_event=self._record_raw_event,
            tools=self._tools, truncation=self._truncation)
        self._started = asyncio.get_running_loop().time()
        await self._session.__aenter__()
        # 自己抽一层队列：直接 `wait_for(gen.__anext__())` 超时会取消生成器内部的 await，
        # 生成器就此终止，后面每一拍都立刻 StopAsyncIteration。抽成队列后取消的是
        # `queue.get()`，不影响泵。
        self._queue = asyncio.Queue()
        self._pump = asyncio.ensure_future(self._drain())
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._pump is not None:
            self._pump.cancel()
            try:
                await self._pump
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._pump = None
        if self._session is not None:
            await self._session.__aexit__(exc_type, exc, tb)
        self._session = None

    def _record_raw_event(self, kind, data):
        """`GptRealtimeLiveSession._read_loop()` 的 `on_event` 回调：消息刚解析完、还没进队列就调用，
        是最贴近真实到达时刻的点，见 `docs/shared/raw_events.md`。"""
        loop = asyncio.get_running_loop()
        if self._audio_tap is not None:
            self._audio_tap.feed(kind, data, round(loop.time() - self._started, 3))
        self._raw_events.append({
            "t_s": round(loop.time() - self._started, 3),
            "type": kind,
            "payload": redact_payload(kind, data),
        })

    async def _drain(self):
        """后台泵：持续读事件进队列，并同步自主口径的生成状态。

        泵里**不抛**：断线/协议错误作为 `("error"|"closed", …)` 进队列，交给读队列的人，
        否则泵静默死掉、之后每一拍都是"服务端没说话"。
        """
        try:
            async for kind, data in self._session.events():
                if self._autonomous:
                    loop = asyncio.get_running_loop()
                    if kind == TYPE_SPEECH_STOPPED:
                        self._awaiting_since = loop.time()
                    elif kind == TYPE_RESPONSE_CREATED:
                        self._awaiting_since = None
                        self._active_response_id = ((data or {}).get("response") or {}).get("id")
                        self._generating = True
                    elif kind == TYPE_RESPONSE_DONE:
                        self._generating = False
                if kind == TYPE_FC_DONE:
                    # 与豆包不同：这一家的 `done` 事件**一次只带一个调用**（`name` / `call_id` /
                    # `arguments` 直接挂在事件上），不是 `items[]`。这里折成统一形状。
                    self._last_tool_calls = [_single_call(data)]
                    for item in self._last_tool_calls:
                        call_id = item.get("call_id") if isinstance(item, dict) else None
                        if call_id:
                            self._pending_acks.append((self._active_response_id, call_id))
                elif kind == TYPE_SPEECH_STARTED and self._autonomous and self._generating:
                    self._interrupts.append({
                        "at_s": round(asyncio.get_running_loop().time() - self._started, 3),
                        "cause": "user_speech_started"})
                    # 服务端自己会取消（`interrupt_response=True`）；只有它不管时才自己发，
                    # 否则会拿到 `response_cancel_not_active`（实测 20 场 24 次）。
                    if not self._interrupt_response:
                        await self._session.cancel_response()
                if kind == TYPE_RESPONSE_DONE:
                    await self._flush_acks(data)
                await self._queue.put((kind, data))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 补发帧时断线等，要交给读队列的人
            await self._queue.put(("error", {"error": {"message": f"{type(exc).__name__}: {exc}",
                                                       "type": type(exc).__name__}}))

    async def _flush_acks(self, done_event):
        """一轮结束时决定这些工具调用要不要回填（`completed` 才回填）。见 omni 同名方法。"""
        response = ((done_event or {}).get("payload") or {}).get("response") or \
            (done_event or {}).get("response") or {}
        status = (response or {}).get("status")
        response_id = (response or {}).get("id")
        pending, self._pending_acks = self._pending_acks, []
        self._active_response_id = None
        if status in ("cancelled", "failed"):
            self._interrupts.append({
                "at_s": round(asyncio.get_running_loop().time() - self._started, 3),
                "cause": f"response.{status}"})
        for pending_id, call_id in pending:
            if pending_id is not None and response_id is not None and pending_id != response_id:
                self._pending_acks.append((pending_id, call_id))
                continue
            if status == "completed":
                await self._session.push_tool_result(call_id, '{"ok": true}')
            else:
                self._dropped_acks += 1

    @property
    def dropped_acks(self):
        return self._dropped_acks

    async def push_audio(self, pcm):
        """裸 PCM16 mono 16k。强制口径下**必须先于同一拍的 `push_frame`**；自主口径下无条件立即
        发送——VAD 靠持续的上行音频流判定轮次。"""
        await self._session.push_audio(pcm)

    async def push_frame(self, jpeg):
        """单帧 JPEG，以 Azure Realtime conversation item 直接发送。"""
        await self._session.push_frame(jpeg)

    async def commit(self):
        """强制口径：真实的收口（"这一拍到此为止"）。自主口径：**空操作**——轮次全由服务端
        `server_vad` 判定，没有"收口"这个动作。"""
        if self._autonomous:
            return None
        await self._session.commit()

    async def create_response(self, instructions=None, modalities=None):
        """强制口径：真实的 `response.create`。自主口径：**空操作**——不催，模型自己决定开不开口，
        这正是自主口径存在的理由。"""
        if self._autonomous:
            return None
        # 默认跟会话一致：开了 capture_audio 就要 text+audio，否则手动轮次会悄悄只出文本
        modalities = modalities or (("audio",) if self._capture_audio else ("text",))
        await self._session.create_response(instructions=instructions, modalities=modalities)

    async def read_response(self, timeout=None):
        """强制口径：读到 `response.done` 为止，返回 `(text, transcript_for_this_turn)`；`timeout`
        **不生效**（读不到就是故障，上限是会话的 `timeout`）。自主口径：被动抽干队列，给一个很短的
        宽限，返回这段时间内到齐的增量文本。

        `transcript` 是本拍音频的 ASR 定稿（由 `input_audio_transcription` 提供），与模型的文本回复
        分开返回：前者是"听到了什么"，后者是"说了什么"。
        """
        if self._autonomous:
            return await self._collect(
                PASSIVE_GRACE_S if timeout is None else min(PASSIVE_GRACE_S, float(timeout)))
        return await self._read_until_done()

    async def _next(self, timeout):
        kind, data = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        if kind == "error":
            error = (data or {}).get("error") or {}
            raise GptRealtimeError(f"realtime 会话错误: {error.get('message') or data}",
                                code=error.get("type"), payload=data)
        if kind == "closed":
            raise GptRealtimeError(f"连接已关闭: {data}", code=(data or {}).get("code"), payload=data)
        return kind, data

    async def _read_until_done(self):
        text = []
        transcript = None
        while True:
            kind, data = await self._next(self._timeout)
            if kind in (TYPE_TEXT_DELTA, TYPE_TRANSCRIPT_DELTA):
                text.append(data.get("delta") or "")
            elif kind == TYPE_TEXT_DONE:
                done = data.get("text")
                if done and not "".join(text):
                    text.append(done)
            elif kind == TYPE_ASR_DONE:
                transcript = data.get("transcript")
            elif kind == TYPE_RESPONSE_DONE:
                return "".join(text), transcript

    async def settle(self, wait_s=30.0, quiet_ms=700, pending_s=3.0, until_turn_end=True):
        """片尾收口：只在自主口径下有意义，返回 `(text, continuation)`。

        强制口径下 `read_response` 已经读到「这次回答结束了」，没有收尾可做，返回空——**不改变强制
        口径的任何行为**。自主口径下读到这一轮 `response.done`、再连续 `quiet_ms` 没有新事件才收；
        生成中（`_generating`）或用户刚说完、服务端还没 `response.created`（`pending_s` 内）时，
        静默不算收尾——否则会漏掉「说完话 0.5 s 后才起轮」的最后一句。`wait_s` 只是防卡死的硬上限。
        `last_settle` 记下等了多久、是不是撞了上限。`until_turn_end=False` 是段间用的旧口径
        （固定 `wait_s` + 静默即收），不推迟下一段、不改变打断行为。

        **`continuation` 的判定比 `MossStreamSession` 简单**：这里的文本是增量 delta，不是整段快照，
        不需要做差集去重——只要记录"收口开始时服务端是否已经在生成"：为真就是在继续同一句话
        （接着拼，不加分隔），为假就是全新的一句话（拼接时要加分隔）。
        """
        if not self._autonomous:
            return "", False
        loop = asyncio.get_running_loop()
        begin = loop.time()
        async with self._lock:
            continuation = self._generating

        def busy():
            since = self._awaiting_since
            return self._generating or (since is not None and loop.time() - since < pending_s)

        text, _ = await self._collect(wait_s, quiet_ms=quiet_ms,
                                      busy=busy if until_turn_end else None)
        self.last_settle = {"waited_s": round(loop.time() - begin, 3),
                            "ended_by": ("fixed_window" if not until_turn_end
                                         else "cap" if busy() else "turn_end"),
                            "max_s": wait_s, "pending_s": pending_s, "quiet_ms": quiet_ms}
        return text, continuation

    async def _collect(self, grace_s, quiet_ms=None, busy=None):
        """排空队列，累加这段时间内的增量文本，更新 `last_diagnostics`（只在自主口径用）。

        `quiet_ms` 给了就按"连续这么久没事件"提前收（`settle` 用），不给就只看 `grace_s`
        一个总时限（`read_response` 用）。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        texts = []
        transcript = None
        types = {}
        self._last_tool_calls = []
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            per_wait = remaining if quiet_ms is None else min(quiet_ms / 1000.0, remaining)
            try:
                kind, data = await self._next(per_wait)
            except asyncio.TimeoutError:
                if busy is not None and busy():
                    continue
                break
            types[kind] = types.get(kind, 0) + 1
            if kind in (TYPE_TEXT_DELTA, TYPE_TRANSCRIPT_DELTA):
                texts.append(data.get("delta") or "")
            elif kind == TYPE_ASR_DONE:
                transcript = data.get("transcript")
        self._last_diagnostics = {
            "event_types": types,
            "speech_started": TYPE_SPEECH_STARTED in types,
            "turn_created": TYPE_SPEECH_STOPPED in types,
            "spoke": TYPE_RESPONSE_CREATED in types or bool("".join(texts).strip()),
        }
        return "".join(texts), transcript
