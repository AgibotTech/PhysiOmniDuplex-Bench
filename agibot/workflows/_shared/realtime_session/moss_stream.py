"""MOSS `moss-live-1.0` 的感知评测适配：把它的协议包成与 `stream.py` 需要的同一套接口。

**这一家的驱动与另两家根本不同，不能照抄**。协议实测（`probe_moss_live.py --probe tools`，
2026-11-15，真实素材 POV_01）：

| 维度 | 豆包 1.3.0.0 | MOSS moss-live-1.0 |
| --- | --- | --- |
| `commit` | 有 | **没有** |
| 逐拍 `response.create(instructions=)` | 没有（`tool_choice` 也没有） | **没有**（`response.create` 只能"工具续答"） |
| 用户文本注入 | `conversation.item.create(role=user)` | **没有**（只收 `function_call_output`） |
| 催出一次工具调用 | 插 `[系统节拍]` → 4/4 | **催不动**：`instructions.append` 只回 appended 事件 |
| 一次回答能调几个工具 | **硬上限 1** | 实测也是 1（`response.done.output` 长度恒为 1） |
| 一轮能否给全三个字段 | 不能（所以跑三会话） | **能**（合并工具一次回 speakers+utterances+scene） |

最后两行是本模块存在的前提：豆包必须拆三个会话，MOSS 一个会话就够。

## 驱动方式：轮次驱动 + 按到达时刻归拍

MOSS 的轮次由服务端判定（`input.speech.started` / `stopped` 是它自己的 VAD），我们既不能
催也不能插话。所以**没有「每拍强制返回」这件事**——豆包那套在这里不成立，写出来只会是假的。

能做的只有：照常按真实时间喂音视频，然后**把每次工具调用按到达时刻归到它落在的那一拍**。
一拍里服务端没开口，就是没有数据。这不是缺陷，是它真实的轮次行为，报告里单独一节陈述。

`read_response` 因此不"等结论"：每个拍边界上把这一拍窗口内到齐的 FC 交出去。
`last_diagnostics` 里的 `turn_created` 用「这一拍有没有 `input.speech.stopped`」近似——
那正是服务端判定"用户说完了"的时刻，也是它唯一会起一轮的条件。

## 不回填

拿到 FC 之后**不回填** `conversation.item.create`。两条理由，都是实测：

1. 回填之后必须发 `response.create` 才能让轮次闭合，而**MOSS 没有客户端 cancel**（只有
   `session.delegation.cancel` / `session.tool_task.cancel`，都只对委派与异步任务），
   那一轮说多久都得等；实测 E 变体回填后确实开了新的一轮。
2. 感知评测只要工具参数，不要它接着说。

代价是不回填时服务端在等工具结果——但它并没有把后续轮次锁死：D/D2 两个变体在收到 FC 之后
服务端仍照常因用户说话起新轮（`audio.started` 继续增加）。
"""

import asyncio

from agibot.core.raw_events import MOSS_REPLY_AUDIO_RATE, AudioTap, redact_payload
from agibot.providers.moss import load_moss_credentials
from agibot.providers.moss.live_session import MossLiveSession

TYPE_FC_DONE = "response.function_call_arguments.done"
TYPE_SPEECH_STOPPED = "input.speech.stopped"
TYPE_SPEECH_STARTED = "input.speech.started"
TYPE_SESSION_UPDATED = "session.updated"
TYPE_OUTPUT_DONE = "output.transcript.done"
TYPE_OUTPUT_UPDATED = "output.transcript.updated"
TYPE_AUDIO_STARTED = "response.audio.started"
TYPE_RESPONSE_ENDED = "response.ended"
TYPE_RESPONSE_INTERRUPTED = "response.interrupted"

#: 收尾窗口的硬上限。只在「一轮还没结束」时才会等到它；长回复按播放节奏下行，十几秒很常见。
SETTLE_MAX_S = 30.0
#: 用户刚说完、服务端还没起轮时，最多再等这么久看它开不开口。
SETTLE_PENDING_S = 3.0


class MossStreamSession:
    """`async with` 进出；对上暴露 `push_audio` / `push_frame` / `commit` /
    `create_response` / `read_response`，与 `OmniStreamSession` 同形。

    `read_response` 的语义与那两家不同：它**等到这一拍的时间窗口用完**，把期间到齐的
    `response.function_call_arguments.done` 收进 `last_tool_calls`。它不判断"模型答完了没有"
    ——这一家没有这个信号。
    """

    def __init__(self, *, model, instructions, tools=None, beat_ms=3000,
                 video_interval_ms=None, config=None, ack_tools=True, capture_audio=False):
        self._model = model
        self._instructions = instructions
        self._tools = tuple(tools or ())
        #: 收到工具调用后回填 `{"ok": true}`，**但不发 `response.create(call_ids)`**——
        #: 那会让它再起一轮；自由会话里一次发言只该有一个回合。
        self._ack_tools = bool(ack_tools)
        self._beat_ms = beat_ms
        self._video_interval_ms = video_interval_ms
        self._config = config
        self._session = None
        self._queue = None
        self._pump = None
        self._last_tool_calls = []
        self._last_diagnostics = {}
        self._pending_events = []
        #: 这一拍里 `run_id -> 已说出的文本`。`output.transcript.*` 的 `text` 是完整快照
        #: （文档原文），所以按 run_id 覆盖，不拼接。
        self._spoken = {}
        #: 会话起始的墙钟基准，`raw_events` 的 `t_s` 相对它计算。
        self._started = None
        self._raw_events = []
        #: 落盘系统返回的语音（只有翻译线开）；MOSS 下行 48 kHz。
        self._audio_tap = AudioTap(MOSS_REPLY_AUDIO_RATE) if capture_audio else None
        #: 已 `response.audio.started`、还没 `response.ended` / `response.interrupted` 的轮次。
        #: 跨拍持续维护（不随 `_collect` 清空）：收尾要知道「还有没有话没说完」。
        self._active_runs = set()
        #: 最近一次 `input.speech.stopped` 之后服务端还没起轮的起始时刻（loop.time）。
        self._awaiting_since = None
        #: 被用户插话打断的轮次（`response.interrupted`，只记录，不评分）。
        self._interrupts = []
        self.last_settle = None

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
        return bool(self._active_runs)

    @property
    def instructions(self):
        return self._instructions

    @property
    def tools(self):
        return self._tools

    @property
    def audio_tap(self):
        return self._audio_tap

    @property
    def raw_events(self):
        """不经拍切片聚合的原始事件留痕（见 `agibot.core.raw_events`），只读拷贝。"""
        return list(self._raw_events)

    @property
    def last_tool_calls(self):
        return list(self._last_tool_calls)

    @property
    def interrupts(self):
        """被用户插话打断的轮次（`response.interrupted`，只记录）。"""
        return list(self._interrupts)

    @property
    def last_diagnostics(self):
        """这一拍的证据：`{event_types, tool_events, speech_started, speech_stopped}`。

        `turn_created` 用 `input.speech.stopped` 近似——服务端判定"用户说完了"是它起一轮的
        唯一条件，而我们没有别的可观测信号。
        """
        return dict(self._last_diagnostics)

    async def __aenter__(self):
        from agibot.providers.moss import DEFAULT_MODEL

        self._session = MossLiveSession(
            self._config or load_moss_credentials(), model=self._model or DEFAULT_MODEL,
            instructions=self._instructions, video=True,
            tools=self._tools, video_interval_ms=self._video_interval_ms,
            on_event=self._record_raw_event,
            **({"on_binary": self._tap_binary} if self._audio_tap is not None else {}))
        self._started = asyncio.get_running_loop().time()
        await self._session.__aenter__()
        # 与豆包那边同一个理由：直接 `wait_for(gen.__anext__())` 超时会取消生成器内部的
        # await，生成器就此终止，后面每一拍都是 StopAsyncIteration。抽成队列后取消的是
        # `queue.get()`，不影响泵。
        self._queue = asyncio.Queue()
        self._pump = asyncio.ensure_future(self._drain())
        return self

    def _tap_binary(self, data):
        self._audio_tap.feed_pcm(data, round(asyncio.get_running_loop().time() - self._started, 3))

    def _record_raw_event(self, kind, data):
        """`MossLiveSession._read_loop()` 已有的 `on_event` 回调（原本只为给
        `turn_created` 近似提供"到达时刻"而预留，这次直接复用）：消息刚解析完、还没进
        队列就调用，是最贴近真实到达时刻的点，见 `docs/shared/raw_events.md`。

        `kind == "binary"` 时 `data` 为 `None`（纯音频帧，本就没有解析出字节数，这里
        原样记 `None`，不额外读取帧体）。
        """
        loop = asyncio.get_running_loop()
        self._raw_events.append({
            "t_s": round(loop.time() - self._started, 3),
            "type": kind,
            "payload": redact_payload(kind, data),
        })

    async def _drain(self):
        async for kind, data in self._session.events():
            await self._queue.put((kind, data))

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

    async def push_audio(self, pcm):
        await self._session.push_audio(pcm)

    async def push_frame(self, jpeg):
        await self._session.push_frame(jpeg)

    async def commit(self):
        """空操作。**MOSS 没有 `commit`**——轮次全由服务端 VAD 判定。

        留着这个方法是让 `stream.py` 的三家驱动共用一条 `_exchange`；写成空操作而不是
        抛异常，是因为"不需要收口"就是这一家的正常语义，不是缺功能。
        """
        return None

    async def create_response(self, instructions=None):
        """空操作。逐拍下发指令在这一家的协议里不存在——`response.create` 只接受
        `call_ids`（工具续答），而量产驱动不回填，所以它一次都用不上。"""
        return None

    async def read_response(self, timeout=None):
        """把**上次调用到现在**到齐的工具调用与它说的话交出去，返回这一拍说出口的文本。

        归拍口径就是"到达时刻"：`stream.py` 在拍 N 的边界上调用一次，所以这一拍拿到的是
        区间 `(边界 N-1, 边界 N]` 内到达的事件。**不额外等待**——等一个 `beat_ms` 会让
        每拍的 FC 与它的拍错开一格，而这一家本来就没有"答完了"的信号可以等。

        `timeout` 只用来给排空队列一个很短的宽限（默认 50 ms），让同一批到达的事件能一起
        取走；给 0 会把同一次回答的最后一个事件漏到下一拍。

        **这个宽限只够"取走已经到齐的"，不够"等一次回答说完"**：服务端的转写是逐增量推的
        （`output.transcript.updated` 的 `text` 是完整快照），50 ms 只拿得到第一个快照。
        收尾落地由 `settle()` 负责。
        """
        text = await self._collect(0.05 if timeout is None else min(0.05, float(timeout)))
        return text, None

    async def settle(self, wait_s=SETTLE_MAX_S, quiet_ms=700, pending_s=SETTLE_PENDING_S,
                     until_turn_end=True):
        """**收尾窗口**：素材放完之后继续读下行，直到这一轮说完，再连续 `quiet_ms` 没有新事件。

        为什么非有不可：服务端起轮次晚于最后一个拍边界时，那半句会整个落在拍外。实测
        `P01_fire` 的尾拍（538 ms）只拿到一个字「前」——`response.audio.started` 已经发了，
        转写快照才刚出第一个增量，50 ms 的宽限立刻把它当成了全部内容。

        **按结束事件收，不按固定时长收**：转写跟着音频的播放节奏下行，一句长回复要好几秒；
        音频帧持续到达，`quiet_ms` 永远不会触发。原先 `wait_s=3.0` 的固定上限把 2026-11-18
        自主口径批里 36/96 场的回复截在半句（会话关时没收到 `response.ended`）。现在：
        有轮次在说（`_active_runs` 非空）或用户刚说完、服务端还没起轮（`pending_s` 内）时，
        静默不算收尾；`wait_s` 只是防卡死的硬上限。`last_settle` 记下等了多久、是不是撞了上限。

        `until_turn_end=False` 是**段间**用的旧口径（固定 `wait_s` + 静默即收）：后面还有用户
        语音要放，等它说完会推迟下一段、把本该发生的打断抹掉。没说完的部分会在下一段的拍里继续收到。

        **返回 `(text, continuation)`**：转写快照是完整文本，若这一轮在最后一拍已经露出一截，
        这里就只回它后面新增的部分（`continuation=True`），拼接时不会出现「前前面着火了」；
        若这一轮是全新的（最后一拍一个字都没露），`continuation=False`，拼接时要换行隔开。
        """
        loop = asyncio.get_running_loop()
        begin = loop.time()
        previous = dict(self._spoken)
        busy = (lambda: self._busy(pending_s)) if until_turn_end else None
        await self._collect(wait_s, quiet_ms=quiet_ms, busy=busy)
        self.last_settle = {"waited_s": round(loop.time() - begin, 3),
                            "ended_by": ("fixed_window" if busy is None
                                         else "cap" if busy() else "turn_end"),
                            "max_s": wait_s, "pending_s": pending_s, "quiet_ms": quiet_ms}
        parts = []
        continuation = False
        for run_id in sorted(self._spoken):
            text = self._spoken.get(run_id) or ""
            old = previous.get(run_id) or ""
            if old and text.startswith(old):
                parts.append(text[len(old):])
                continuation = continuation or bool(text[len(old):])
            else:
                parts.append(text)
        return "".join(parts), continuation

    def _track_turn(self, kind, data):
        run_id = (data or {}).get("run_id") if isinstance(data, dict) else None
        if kind == TYPE_AUDIO_STARTED:
            self._active_runs.add(run_id)
            self._awaiting_since = None
        elif kind in (TYPE_RESPONSE_ENDED, TYPE_RESPONSE_INTERRUPTED):
            self._active_runs.discard(run_id)
            if (kind == TYPE_RESPONSE_INTERRUPTED and self._started is not None):
                self._interrupts.append({
                    "at_s": round(asyncio.get_running_loop().time() - self._started, 3),
                    "cause": "response.interrupted"})
        elif kind == TYPE_SPEECH_STOPPED:
            self._awaiting_since = asyncio.get_running_loop().time()

    def _busy(self, pending_s):
        if self._active_runs:
            return True
        since = self._awaiting_since
        return since is not None and asyncio.get_running_loop().time() - since < pending_s

    async def _collect(self, grace_s, quiet_ms=None, busy=None):
        """收队列：`_spoken` / `_last_tool_calls` 换成**本次**窗口的内容，返回拼好的文本。

        `quiet_ms` 给了就按"连续这么久没事件"提前收，不给就只看 `grace_s` 一个总时限。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        types = {}
        for kind in self._pending_events:
            types[kind] = types.get(kind, 0) + 1
        self._pending_events = []
        self._last_tool_calls = []
        self._spoken = {}
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            per_wait = remaining if quiet_ms is None else min(quiet_ms / 1000.0, remaining)
            try:
                kind, data = await asyncio.wait_for(self._queue.get(), timeout=per_wait)
            except asyncio.TimeoutError:
                if busy is not None and busy():
                    continue
                break
            types[kind] = types.get(kind, 0) + 1
            self._track_turn(kind, data)
            if kind == "closed":
                raise RuntimeError(f"MOSS 连接已关闭：{data}")
            if kind == "error":
                raise RuntimeError(f"MOSS 会话错误：{data}")
            if kind == TYPE_FC_DONE:
                self._last_tool_calls.append(dict(data))
                if self._ack_tools and self._session is not None:
                    call_id = data.get("call_id") if isinstance(data, dict) else None
                    if call_id:
                        await self._session.push_tool_result(call_id, '{"ok": true}')
            elif kind in (TYPE_OUTPUT_DONE, TYPE_OUTPUT_UPDATED):
                # **它开口说话这件事必须留证据**。这一家按对话习惯说话，实测 8 拍里
                # 5 拍起了回复、只有 1~2 拍调了工具——只记 `tool_calls` 的话，"它说话了但
                # 没调工具"与"它什么也没做"会变成同一个空拍。
                #
                # `updated` 的 `text` 是**完整快照**（文档：`text` 为完整快照，覆盖显示），
                # 所以按 run_id 覆盖而不是拼接；`done` 是终稿，直接覆盖那一组。
                run_id = data.get("run_id") or ""
                self._spoken[run_id] = data.get("text") or ""
        self._last_diagnostics.update({
            "event_types": types,
            "tool_events": len(self._last_tool_calls),
            "speech_started": TYPE_SPEECH_STARTED in types,
            # 服务端这一拍判没判定"用户说完了"。**没起轮次与起了没调工具是两件事**：
            # 前者是它的轮次策略，后者才是要修的。
            "turn_created": TYPE_SPEECH_STOPPED in types,
            "spoke": TYPE_AUDIO_STARTED in types,
            "tools_confirmed": getattr(self._session, "confirmed_tools", None),
        })
        return "".join(self._spoken.get(key, "") for key in sorted(self._spoken))
