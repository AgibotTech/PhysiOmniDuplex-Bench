"""Gemini 3.8 Live 的逐拍评测适配：把它的协议包成 `stream.py` 需要的同一套接口。

**这一家的驱动与另四家都不同，不能照抄**（协议事实见 `docs/principles/PROTOCOL_FACTS.md`，F31 起）：

| 维度 | omni / 豆包 / MOSS / GPT | 本家 |
| --- | --- | --- |
| `commit` | 多数有 | **没有**：轮次由服务端 VAD 或我方的 `activityEnd` 决定 |
| 逐拍邀请 | `commit` + `response.create(instructions=)` | **`clientContent(turnComplete=true)`** |
| 取消正在生成的回复 | `response.cancel` | **没有这个动作**（被新输入或 `clientContent` 打断） |
| 单位事件 | 扁平事件名 | 容器消息，由 provider 的 `synthesize` 拆成同义事件 |

## 为什么 `commit()` 是空操作而 `create_response()` 才真正邀请

`stream._exchange` 在非 `autonomous` 口径下依次调 `commit()` 与 `create_response(instructions=)`。
本家没有「收口」这个动作，所以 `commit()` 必须是空操作；真正让模型开口的是
`clientContent(turnComplete=true)`，它落在 `create_response()` 里。

**两个方法都必须定义**：少一个就是 `AttributeError`，或者「静默不邀请」——
后者更坏，因为每一拍都会正常返回空文本，看起来和「模型没说话」一模一样。

## `clientContent` 的两个副作用（口径上要认）

1. **它会打断当前生成**（文档 §2 原话）；2. **它进对话历史**，所以 `per_beat` 下每拍多一条
   用户消息。这两点让本家的 `per_beat` 与另四家**不可直接并列读**，
   报告里按家分节（`docs/implementations/scene_window_policy.md` 的方向）。`autonomous` 下两个副作用都不发生——
   本家不发任何邀请，起轮全交给服务端 VAD。

## 错误的可见性

协议错误是一条 `{"error": ...}` 或断链，`_drain` 把它们塞进队列的 `("error"|"closed", …)`，
泵里不抛：泵静默死掉会让之后每一拍都读成「服务端没说话」。
"""

import asyncio
import collections

from agibot.core.raw_events import AudioTap, redact_payload
from agibot.providers.gemini import (
    DEFAULT_MODEL,
    GeminiLiveError,
    GeminiLiveSession,
    as_credentials,
)
from agibot.providers.gemini.live_session import (
    DEFAULT_SILENCE_DURATION_MS,
    TYPE_AUDIO_DELTA,
    TYPE_DONE,
    TYPE_GENERATION_COMPLETE,
    TYPE_INPUT_TRANSCRIPT,
    TYPE_INTERRUPTED,
    TYPE_SPEECH_STARTED,
    TYPE_SPEECH_STOPPED,
    TYPE_START,
    TYPE_TEXT_DELTA,
    TYPE_TOOL_CALL,
)

__all__ = ["DEFAULT_MODEL", "GeminiStreamSession"]

#: 自主口径的 `read_response` 宽限。与 MOSS / GPT 同一个「按到达时刻归拍」口径：不额外
#: 等待一整个 `beat_ms`，否则会把下一拍的内容错位地算进这一拍。
PASSIVE_GRACE_S = 0.1
#: `per_beat` 下那条邀请消息的文本。**它不是任务指令**——任务与人设都在 `setup` 里给过一次。
#: 与豆包的 `[系统节拍]` 同源：只是「轮到你了」的信号，所以刻意写成不像问题的一句话。
INVITE_TEXT = "继续"

#: 模型说的文本从哪来：本家**只出音频**（`response_modalities=["AUDIO"]`，实测 `["AUDIO","TEXT"]`
#: 被服务端拒绝，F38），所以文本全靠 `outputTranscription`——provider 合成时会把它发成
#: `response.text.delta`（payload 用 `delta`）。**只有一个名字**，别再列第二个：两个同义
#: 常量会让 `_TEXT_EVENTS` 里出现重复项，`_collect` 的计数随之翻倍。
_TEXT_EVENTS = (TYPE_TEXT_DELTA,)

#: `response.done` 之后还要再等多久的**转写尾巴**。
#:
#: **实测（2026-11-25）**：`outputTranscription` 比 `turnComplete` 晚 0.5–1.5 s 到，而且是
#: **增量**。`read_response` 一读到 done 就返回的话，这一整段文本一个字都拿不到——
#: 场景线上等于「它没说话」，感知线上等于「没调工具之外什么都没说」。所以 done 之后还要
#: 继续收一会儿文本：连续 `TEXT_TAIL_QUIET_S` 没有新的转写就收，硬上限 `TEXT_TAIL_MAX_S`。
TEXT_TAIL_QUIET_S = 0.8
TEXT_TAIL_MAX_S = 2.5


class GeminiStreamSession:
    """`async with` 进出；对上暴露 `push_audio` / `push_frame` / `commit` /
    `create_response` / `read_response` / `settle`，可直接接进 `stream.run_stream`。
    """

    def __init__(self, *, model=DEFAULT_MODEL, instructions=None, autonomous=False,
                 config=None, tools=None, silence_duration_ms=None, timeout=60.0,
                 compression_tokens=None, language_code="cmn", capture_audio=False):
        self._autonomous = bool(autonomous)
        self._model = model or DEFAULT_MODEL
        self._instructions = instructions
        self._config = config
        self._tools = tuple(tools or ())
        self._silence_duration_ms = silence_duration_ms
        self._timeout = timeout
        self._compression_tokens = compression_tokens
        self._language_code = language_code
        self._session = None
        self._queue = None
        self._pump = None
        #: 服务端是否在生成（`response.created` → `response.done`/`interrupted`）。只有自主口径
        #: 的 `settle` 读它；强制口径的 `read_response` 阻塞到 done，不需要这个标志。
        self._generating = False
        #: 最近一次「用户说完」之后还没 `response.created` 的起始时刻（loop.time）。
        self._awaiting_since = None
        self._last_had_turn = False
        self._last_tool_calls = []
        self._last_diagnostics = {}
        #: 已收到、还没定论的调用：`[(response_id, call_id, name)]`。**回填要等这一轮结束**：
        #: 被打断的那一轮里调用已作废，回填会拿到 `INVALID_ARGUMENT`。
        self._pending_acks = []
        self._dropped_acks = 0
        self._interrupts = []
        self.last_settle = None
        self._started = None
        self._raw_events = []
        #: 落盘系统返回的语音（只有翻译线开）；`None` = 不留。
        self._audio_tap = AudioTap() if capture_audio else None
        self._capture_audio = bool(capture_audio)
        #: 被转写尾巴取走、但属于下一拍的事件（见 `_drain_text_tail`）。
        self._pushback = collections.deque()
        #: 手动 VAD 下我方的 `activityStart` 是否还开着（成对关系见 `push_audio`）。
        self._activity_open = False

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
    def vad_threshold(self):
        """**恒 `None`**：本家没有阈值旋钮（只有 `silence_duration_ms` 与灵敏度档位）。
        写出来是为了让 `driver.vad_of` 的指纹里出现 `null` 而不是「键缺失」——
        前者是「该家不可配」，后者会被读成「没记」。"""
        return None

    @property
    def silence_duration_ms(self):
        return (self._silence_duration_ms if self._silence_duration_ms is not None
                else DEFAULT_SILENCE_DURATION_MS)

    @property
    def last_tool_calls(self):
        return list(self._last_tool_calls)

    @property
    def interrupts(self):
        return list(self._interrupts)

    @property
    def dropped_acks(self):
        """因这一轮被取消而没有回填的工具调用数。"""
        return self._dropped_acks

    @property
    def audio_tap(self):
        """下行语音留痕（`capture_audio=True` 才有，否则 `None`）。"""
        return self._audio_tap

    @property
    def raw_events(self):
        """不经拍切片聚合的原始事件留痕（见 `agibot/core/raw_events.py`），只读拷贝。"""
        return list(self._raw_events)

    @property
    def last_diagnostics(self):
        """这一拍的证据：`{event_types, speech_started, turn_created, spoke}`，与另四家同义。"""
        return dict(self._last_diagnostics)

    async def __aenter__(self):
        self._session = GeminiLiveSession(
            as_credentials(self._config), model=self._model, instructions=self._instructions,
            modalities=("AUDIO",), language_code=self._language_code,
            # provider 在 `on_event` 之前就把音频折成了字节数，要落盘语音只能从未脱敏的钩子拿
            **({"on_raw": self._tap_raw} if self._audio_tap is not None else {}),
            # 两种口径的差别只有这一项：强制口径关掉自动 VAD（服务端不再自己起轮次），
            # 由我方 `create_response()` 邀请；自主口径交给 `server_vad`。
            turn_detection="server_vad" if self._autonomous else "manual",
            **({"silence_duration_ms": int(self._silence_duration_ms)}
               if self._silence_duration_ms is not None else {}),
            timeout=self._timeout, on_event=self._record_raw_event,
            tools=self._tools, compression_tokens=self._compression_tokens)
        self._started = asyncio.get_running_loop().time()
        await self._session.__aenter__()
        # 自己抽一层队列：直接 `wait_for(gen.__anext__())` 超时会取消生成器内部的 await，
        # 生成器就此终止，后面每一拍都立刻 StopAsyncIteration。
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

    def _tap_raw(self, kind, data):
        """未脱敏载荷 → 语音截取（与 `_record_raw_event` 同一时刻、同一零点）。"""
        self._audio_tap.feed(kind, data, round(asyncio.get_running_loop().time() - self._started, 3))

    def _record_raw_event(self, kind, data):
        """`GeminiLiveSession._read_loop()` 的 `on_event` 回调：消息刚解析完、还没入队就调用，
        是最贴近真实到达时刻的点，见 `docs/shared/raw_events.md`。"""
        loop = asyncio.get_running_loop()
        self._raw_events.append({
            "t_s": round(loop.time() - self._started, 3),
            "type": kind,
            "payload": redact_payload(kind, data),
        })

    async def _drain(self):
        """后台泵：持续读事件进队列，并同步生成状态与工具回填。

        泵里**不抛**：断线/协议错误作为 `("error"|"closed", …)` 进队列，交给读队列的人，
        否则泵静默死掉、之后每一拍都是「服务端没说话」。
        """
        try:
            async for kind, data in self._session.events():
                loop = asyncio.get_running_loop()
                if kind == TYPE_START:
                    self._awaiting_since = None
                    self._generating = True
                elif kind == TYPE_GENERATION_COMPLETE:
                    # **本家的「生成结束」是回填工具结果与关生成窗口的时机**（实测）：
                    # 模型调完工具后只发 `generationComplete`，`turnComplete` 要 3~4 s 后
                    # 才来（等音频发完）。把回填挂在 done 上会死锁——20 s 内一条
                    # `turnComplete` 都不来，整场只剩一次工具调用（2026-11-25 端到端实测）。
                    self._generating = False
                    await self._flush_acks(completed=True, data=data)
                elif kind in (TYPE_DONE, TYPE_INTERRUPTED):
                    self._generating = False
                    if kind == TYPE_INTERRUPTED:
                        self._interrupts.append({
                            "at_s": round(loop.time() - self._started, 3),
                            "cause": "response.interrupted"})
                    # 没有 `generationComplete` 就结束的轮次（被打断）在这里兜底：
                    # 已生成完的那几条调用仍然要回填，否则下一轮开始前服务端一直在等。
                    await self._flush_acks(completed=kind == TYPE_DONE, data=data)
                elif kind == TYPE_SPEECH_STOPPED:
                    self._awaiting_since = loop.time()
                elif kind in (TYPE_INPUT_TRANSCRIPT, TYPE_TEXT_DELTA):
                    # 转写还在来 = 这一轮没说完（`outputTranscription` 比 `generationComplete`
                    # 晚到几秒）。不推 `_awaiting_since` 的话 `settle` 会在半句话时收口。
                    self._awaiting_since = loop.time()
                elif kind == TYPE_TOOL_CALL:
                    for item in (data or {}).get("items") or ():
                        self._last_tool_calls.append(item)
                        if item.get("call_id"):
                            self._pending_acks.append(
                                (item.get("response_id"), item["call_id"], item.get("name")))
                await self._queue.put((kind, data))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 断线等要交给读队列的人
            await self._queue.put(("error", {"error": {"message": f"{type(exc).__name__}: {exc}",
                                                       "type": type(exc).__name__}}))

    async def _flush_acks(self, *, completed, data):
        """一轮结束时决定这些工具调用要不要回填。

        **正常结束才回填**：被打断的那一轮服务端已经把调用作废，回填会拿到
        `INVALID_ARGUMENT`（与 omni / GPT 同一个坑）。丢弃次数记进 `dropped_acks`，
        读报告时与「模型没调工具」分得开。
        """
        turn_id = (data or {}).get("response_id")
        pending, self._pending_acks = self._pending_acks, []
        for pending_id, call_id, name in pending:
            if pending_id is not None and turn_id is not None and pending_id != turn_id:
                # 不属于这一轮的调用留在队里，等它自己那轮结束
                self._pending_acks.append((pending_id, call_id, name))
                continue
            if completed and self._session is not None:
                await self._session.push_tool_result(call_id, '{"ok": true}', name=name)
            else:
                self._dropped_acks += 1

    async def push_audio(self, pcm):
        """裸 PCM16 mono 16k。本家无需重采样；两种口径下都立即发送。

        **手动 VAD 下每段语音要包一对 `activityStart` / `activityEnd`**：实测只发
        `activityEnd` 会回 `1007 Unpaired realtime_input.activity_end`（F37）。
        这条成对关系由驱动层维护而不是调用方——`stream.py` 只知道「推一块音频」，
        它不该知道这一家的音频边界语义。静音块（全零）不开边界：那是保活，不是说话。
        """
        speaking = bool(pcm) and any(pcm)
        if not self._autonomous and self._session is not None:
            if speaking and not self._activity_open:
                await self._session.activity_start()
                self._activity_open = True
            elif not speaking and self._activity_open:
                await self._session.activity_end()
                self._activity_open = False
        await self._session.push_audio(pcm)

    async def push_frame(self, jpeg):
        """单帧 JPEG。本家不压生成窗口（那一条是 omni 的实测结论，未在本家观察到）。"""
        await self._session.push_frame(jpeg)

    async def commit(self):
        """**空操作**。本家没有「这一拍到此为止」这个动作。

        写成空操作而不是抛异常，是因为「不需要收口」就是这一家的正常语义，不是缺功能。
        真正的邀请在 `create_response()`（见模块头）。
        """
        return None

    async def create_response(self, instructions=None, modalities=("AUDIO",)):
        """强制口径：发一次 `clientContent(turnComplete=true)` = 「轮到你了」。

        自主口径：**空操作**——不催，模型自己决定开不开口，这正是自主口径存在的理由。

        `instructions` 非 `None` 时被当作那条用户消息的文本。本仓库的两个调用方
        （`perception_bench` / `scene_response_bench`）都不传它——任务与人设都在 `setup` 里
        给过一次——所以这里退到 `INVITE_TEXT`，而不是把任务指令重复灌进对话历史。
        """
        if self._autonomous or self._session is None:
            return None
        await self._session.send_client_turn(instructions or INVITE_TEXT)

    async def read_response(self, timeout=None):
        """强制口径：读到 `response.done` 为止，返回 `(text, transcript)`；`timeout` **不生效**
        （读不到就是故障，上限是会话的 `timeout`）。自主口径：被动抽干队列，给一个很短的宽限。
        """
        if self._autonomous:
            return await self._collect(
                PASSIVE_GRACE_S if timeout is None else min(PASSIVE_GRACE_S, float(timeout)))
        return await self._read_until_done()

    async def _next(self, timeout):
        # 转写尾巴里遇到非文本事件时会放回这里：`_next` 必须先看它，
        # 否则那条事件要等到下一次服务端来消息才轮到，下一拍就白等一拍。
        if self._pushback:
            return self._pushback.popleft()
        kind, data = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        if kind == "error":
            error = (data or {}).get("error") or {}
            raise GeminiLiveError(f"Gemini Live 会话错误: {error.get('message') or data}",
                                  code=error.get("type"), payload=data)
        if kind == "closed":
            raise GeminiLiveError(f"连接已关闭: {data}", code=(data or {}).get("code"),
                                  payload=data)
        return kind, data

    async def _read_until_done(self):
        """读到这一轮结束，**再收一段转写尾巴**（理由见 `TEXT_TAIL_QUIET_S`）。

        **`generationComplete` 也算一轮结束**（2026-11-25 小批实测）：`end_only` 口径下
        我方发完 `clientContent` 之后如果还在推音频（`pause_feed` 只对 `per_beat` 开），
        服务端 VAD 会认为用户仍在说话，于是**只发 `generationComplete`、不发 `turnComplete`**。
        只等 `turnComplete` 的话这一拍会卡满会话超时（实测 60 s）后报 `TimeoutError`，
        整场的回复记成空——`complex_conversation_01` 就是这样被记成 `no_reply` 的。

        先 `generationComplete` 收口不会丢内容：文本走转写，而转写比它更晚，尾巴窗口接着收。
        """
        text, transcript = [], None
        while True:
            kind, data = await self._next(self._timeout)
            if kind in _TEXT_EVENTS:
                text.append(_text_of(kind, data))
            elif kind == TYPE_INPUT_TRANSCRIPT:
                transcript = (data or {}).get("text")
            elif kind in (TYPE_DONE, TYPE_INTERRUPTED, TYPE_GENERATION_COMPLETE):
                break
        tail = await self._drain_text_tail()
        text.extend(tail["text"])
        transcript = tail["transcript"] or transcript
        return "".join(text), transcript

    async def _drain_text_tail(self):
        """done 之后继续收转写，直到连续 `TEXT_TAIL_QUIET_S` 没有新文本或撞上硬上限。

        只取**文本**；遇到别的（工具调用、下一轮的 `response.created`）就停手并
        **放回队首**——不放回去，下一拍就永远读不到它，那一拍的 `last_tool_calls` 会是空的。
        """
        loop = asyncio.get_running_loop()
        text = []
        transcript = None
        deadline = loop.time() + TEXT_TAIL_MAX_S
        last = loop.time()
        while loop.time() < deadline and loop.time() - last < TEXT_TAIL_QUIET_S:
            try:
                kind, data = await self._next(min(TEXT_TAIL_QUIET_S,
                                                  deadline - loop.time()))
            except asyncio.TimeoutError:
                break
            if kind in _TEXT_EVENTS:
                text.append(_text_of(kind, data))
            elif kind == TYPE_INPUT_TRANSCRIPT:
                transcript = (data or {}).get("text")
            else:
                self._pushback.appendleft((kind, data))
                break
            last = loop.time()
        return {"text": text, "transcript": transcript}

    async def settle(self, wait_s=30.0, quiet_ms=700, pending_s=3.0, until_turn_end=True):
        """片尾收口：只在自主口径下有意义，返回 `(text, continuation)`。

        强制口径下 `read_response` 已经读到「这一轮结束了」，没有收尾可做，返回空——
        **不改变强制口径的任何行为**。自主口径下等到 `response.done`、再连续 `quiet_ms`
        没有新事件才收；生成中或用户刚说完、服务端还没起轮（`pending_s` 内）时静默不算收尾，
        否则会漏掉「说完 0.5 s 后才起轮」的最后一句。`wait_s` 只是防卡死的硬上限。

        `continuation` 只要记「收口开始时是否已在生成」：为真就是同一句话的续段（拼接不加分隔）。
        """
        if not self._autonomous:
            return "", False
        loop = asyncio.get_running_loop()
        begin = loop.time()
        continuation = self._generating

        def busy():
            # **转写比 `generationComplete` 晚到几秒**（实测 0.5–4 s）。只看「生成中」
            # 会在半句话时收口；`_awaiting_since` 被每条转写推后，所以它也覆盖这一段。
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
        """排空队列，累加这段时间内的增量文本，刷新 `last_diagnostics`。

        `quiet_ms` 给了就按「连续这么久没事件」提前收（`settle` 用），不给就只看 `grace_s`。

        **`response.done` 不等于文本收完**：实测 `outputTranscription` 比它晚 0.5–1.5 s 到
        （F39）。所以见到 done 之后不算完，还要等转写的静默窗口——否则自主口径下
        一整段回复会被记成空字符串。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        texts = []
        transcript = None
        types = {}
        finished_at = None
        # 上一个窗口的工具调用不带到这个窗口（与另四家同一套「按收集窗口归属」语义）。
        self._last_tool_calls = []
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if finished_at is not None and loop.time() - finished_at >= TEXT_TAIL_QUIET_S:
                break
            per_wait = remaining if quiet_ms is None else min(quiet_ms / 1000.0, remaining)
            if finished_at is not None:
                per_wait = min(per_wait, TEXT_TAIL_QUIET_S)
            try:
                kind, data = await self._next(per_wait)
            except asyncio.TimeoutError:
                if busy is not None and busy():
                    continue
                break
            types[kind] = types.get(kind, 0) + 1
            if kind in _TEXT_EVENTS:
                texts.append(_text_of(kind, data))
                if finished_at is not None:
                    # 转写还在来：把「静默起点」往后推，判据因此是「**最后一条**文本之后静默」
                    finished_at = loop.time()
            elif kind == TYPE_INPUT_TRANSCRIPT:
                transcript = (data or {}).get("text")
                if finished_at is not None:
                    finished_at = loop.time()
            elif kind in (TYPE_DONE, TYPE_INTERRUPTED):
                finished_at = loop.time()
        spoken = "".join(texts)
        self._last_diagnostics = {
            "event_types": types,
            "speech_started": TYPE_SPEECH_STARTED in types,
            # 与 MOSS / omni / GPT 同一套近似：服务端判到「用户说完了」是它起一轮的触发条件之一
            "turn_created": TYPE_SPEECH_STOPPED in types,
            "spoke": TYPE_START in types or bool(spoken.strip()),
        }
        return spoken, transcript


def _text_of(kind, data):
    """文本事件 → 那一段字符串。`response.text.delta` 用 `delta`，转写用 `text`。

    缺字段一律 `""`：拼进列表之前就兜住，比在 `"".join` 上炸一个 `TypeError` 好——
    那会让整场被记成 `beat.error`，看起来像「系统崩了」。
    """
    data = data or {}
    value = data.get("delta") if kind == TYPE_TEXT_DELTA else data.get("text")
    return value or ""
