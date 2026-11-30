"""豆包的会话适配：把它的协议包成与 omni-realtime 同一套接口。

**为什么走 Function Calling 而不是"要求它输出 JSON"**：实测（`probe_doubao_duplex.py
--probe tools / --probe backfill`，2026-11-15）自由文本那条路在长对话素材上只有 9.9% 的拍
能解析出 JSON，而同一份素材、同一套驱动换成 `session.tools` 之后**3/3 拍都调了工具**、
`arguments` 直接是结构化对象。差别不在模型能力，在输出通道。

三条实测约束，缺一条就拿不到稳定结果：

1. **必须回填 `conversation.item.create(role=tool)`**。不回填时服务端在等工具结果，轮次
   不闭合——第 1 拍之后整条会话就哑了（实测调用率 1/3，回填后 3/3）。
2. **回填后立刻 `response.cancel`**。文档说回填「模型再继续生成回复」，实测每拍因此多花
   4~8 s，还会吐一段 TTS 和一句对话式回答（正是当年让它退回聊天模式的那个行为）。感知
   评测只要工具参数，掐掉第二轮后每拍实占 1.4~2.0 s。
3. **一拍的结束判据是"队列静下来"，不是 `response.done`**。cancel 之后它根本不发 done
   （实测 3/3 拍 `done_arrived=False`），死等它会把每拍记成 11 s 的假数字。

**`arguments` 可能被二次编码**：实测 `report_speakers` 回的是
`{"speakers": "[{\\"id\\": \\"0\\", ...}]"}` —— 外层解开后值仍是一串 JSON 文本。展开在
`parse.parse_tool_calls` 里做，这一层只负责把原始 `items` 交出去。

**会话级指令必须一次说完**：豆包只认 `session.create` 里的 `instructions`，逐拍改不了。
所以人设与任务指令在连接前拼成一段，`create_response(instructions=…)` 收到的东西一律忽略。
这一点写进 `run.json.session.instruction_channel = "session"`，与 omni 的 `"per_response"`
并列陈述——两家的指令时机不同，指标不能默认可比。
"""

import asyncio

from agibot.core.raw_events import AudioTap, redact_payload
from agibot.providers.doubao import load_doubao_credentials
from agibot.providers.doubao.live_session import DoubaoDuplexSession

TYPE_TEXT_DONE = "response.output_text.done"
TYPE_TEXT_DELTA = "response.output_text.delta"
TYPE_RESPONSE_DONE = "response.done"
TYPE_FC_DONE = "response.function_call_arguments.done"
TYPE_COMMITTED = "input_audio_buffer.committed"
TYPE_RESPONSE_CREATED = "response.created"

#: 每拍"强制周期返回"时插入的用户消息内容。`instructions` 里写死"看到它必须调工具"，
#: 两者是一对契约，改一个必须改另一个。
TICK_TEXT = "[系统节拍]"

#: 等 `input_audio_buffer.committed` 回执的上限。实测回执在 commit 后几十毫秒内到；
#: 给 3 s 是"素材尾部音频太短"那种情形的兜底——超时按空拍处理，不抛错。
COMMIT_ACK_TIMEOUT_S = 3.0

#: 队列连续这么久没有新事件，就当 cancel 已落地。
QUIET_MS = 600
#: 等静默的硬上限。**必须远小于一拍**：投喂协程在等待期间一直在推真实音频，服务端会因此
#: 不停起新轮次，"彻底安静"根本不会发生——实测不设上限时 beat 3 阻塞 9.67 s，把后面两拍
#: 的音频全吞了（beat 4 吃了 9014 ms、beat 5/6 没音频）。真正清残留的是 `commit()` 里的
#: 队列清空，这里只负责让 `response.cancel` 落地、别把迟到事件串到下一拍。
QUIET_MAX_S = 1.5


class DoubaoStreamSession:
    """`async with` 进出；对上暴露 `push_audio` / `push_frame` / `commit` /
    `create_response` / `read_response`，与 `OmniStreamSession` 同形。

    `tools` 非空时走 Function Calling 通道：`read_response` 返回的最后一段文本是空串，
    真正的结果在 `last_tool_calls` 里（`stream.py` 用它填 `beat.tool_calls`）。
    """

    def __init__(self, *, model, instructions, voice=None, config=None, tools=None,
                 cancel_after_tool=True, autonomous=False, ack_tools=True, capture_audio=False):
        #: 自主口径（`window="autonomous"`）：不 commit、不催，`read_response` 只被动排空队列，
        #: 轮次完全由服务端 VAD 判定。强制模式（默认）的所有行为不变。
        self._autonomous = bool(autonomous)
        self._model = model
        self._instructions = instructions
        self._voice = voice
        self._config = config
        self._tools = tuple(tools or ())
        self._cancel_after_tool = cancel_after_tool
        #: 收到工具调用后要不要回填 `{"ok": true}`。回填让服务端闭合这一轮；**不接着发
        #: `response.create`**（那会让它多起一轮，同一次发言会被算成两次）。
        self._ack_tools = bool(ack_tools)
        #: 被服务端打断的轮次（`response.canceled`，只记录，不评分）。
        self._interrupts = []
        self._session = None
        self._queue = None
        self._pump = None
        self._skip_done = 0
        self._stale_dropped = 0
        self._last_tool_calls = []
        self._last_diagnostics = {}
        self._pending_events = []
        #: 自主口径下服务端是否正处在一轮回复里（`response.created` → `done`/`canceled`），
        #: `settle` 用它判 `continuation`。强制模式不读它。
        self._generating = False
        #: 服务端开始转写用户这句话、还没 `response.created` 的起始时刻（loop.time）。
        self._awaiting_since = None
        self.last_settle = None
        #: 会话起始的墙钟基准，`raw_events` 的 `t_s` 相对它计算。
        self._started = None
        self._raw_events = []
        #: 落盘系统返回的语音（只有翻译线开）；`None` = 不留。
        self._audio_tap = AudioTap() if capture_audio else None
        self._capture_audio = bool(capture_audio)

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
    def tools(self):
        return self._tools

    @property
    def audio_tap(self):
        """下行语音留痕（`capture_audio=True` 才有，否则 `None`）。"""
        return self._audio_tap

    @property
    def raw_events(self):
        """不经拍切片聚合的原始事件留痕（见 `agibot.core.raw_events`），只读拷贝。"""
        return list(self._raw_events)

    @property
    def last_tool_calls(self):
        """最近一拍 `response.function_call_arguments.done` 的 `items`（已摊平丢失的包装层）。"""
        return list(self._last_tool_calls)

    @property
    def interrupts(self):
        return list(self._interrupts)

    @property
    def last_diagnostics(self):
        """最近一拍的时序诊断：`{fc_latency_s, quiet_s, event_types, tts_started}`。

        `event_types` 是这一拍收到的全部事件类型。**空拍的原因只能靠它分辨**——
        "服务端什么都没发"与"服务端发了别的东西而我没认"是两个完全不同的故障。
        """
        return dict(self._last_diagnostics)

    @property
    def stale_dropped(self):
        """commit 前清掉的残留事件数。恒为大数说明服务端在持续吐上一拍的东西，
        读数字的人要知道这条依据是"清干净的队列"。"""
        return self._stale_dropped

    async def __aenter__(self):
        from agibot.providers.doubao import DEFAULT_VOICE

        self._session = DoubaoDuplexSession(
            self._config or load_doubao_credentials(), model=self._model,
            voice=self._voice or DEFAULT_VOICE, instructions=self._instructions,
            # 不声明 video 块时推帧不报错、但模型当没看见——所以有帧就必须声明
            video=True, frame_rate=2, tools=self._tools, on_event=self._record_raw_event)
        self._started = asyncio.get_running_loop().time()
        await self._session.__aenter__()
        # **必须自己抽一层队列**：直接 `wait_for(gen.__anext__())` 超时会取消生成器内部的
        # `await`，生成器就此终止，后面每一拍都立刻 StopAsyncIteration（实测第 3 拍起全是
        # `elapsed_ms=0.6`、文本空）。抽成队列后取消的是 `queue.get()`，不影响泵。
        self._queue = asyncio.Queue()
        self._pump = asyncio.ensure_future(self._drain())
        return self

    def _record_raw_event(self, kind, data):
        """`DoubaoDuplexSession._read_loop()` 的回调：消息刚解析完、还没进队列就调用，
        是整条链路里离"消息真正到达"最近的点——`events()`/`_drain()`/`read_response()`
        都已经是被拍切片推迟的消费点，时间戳打在那边会把"下一拍才取到"误记成"这时才发生"
        （见 `docs/shared/raw_events.md`）。`self._started` 在构造 `DoubaoDuplexSession` 之后、
        `__aenter__` 之前打点，三家统一在"会话开始"这同一个相对位置起算。
        """
        loop = asyncio.get_running_loop()
        if self._audio_tap is not None:
            self._audio_tap.feed(kind, data, round(loop.time() - self._started, 3))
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

    async def commit(self, clear_stale=True):
        """切拍的唯一手段：服务端收到 commit 才把这一拍当完整一问。

        **`clear_stale=True`（默认）时 commit 之前清空队列**。上一拍收尾会留下十来条
        `response.done` / 转写增量 / 音频事件，而这一拍的音频推流期间还会继续到。不清掉的
        话 `read_response` 第一件事就是读到上一条 `response.done`，立刻返回空串并按
        "这一拍它没说话"记账。

        安全性：结论事件（FC / 文本 / done）只会在 commit 之后才来（服务端要等到这边把
        这一拍音频交完），所以清空的只可能是上一拍或推流期间的残留。

        **`clear_stale=False` 只有 `window=end_only` 用**。那种口径下整段素材只邀请一次，
        中间没有任何一拍在读队列——而豆包的服务端 VAD 在**投喂期间就会自己判停起轮次**，
        那几条 `response.created` / 文本增量 / `done` 是**它自发说的话**，正是这个口径要测的
        东西。清掉它们等于把「不邀请它会不会开口」的答案扔了（实测 9 场里 3 场被倒掉
        40~52 条事件，全部记成 `no_reply`）。
        """
        stale = 0
        if clear_stale:
            while not self._queue.empty():
                self._queue.get_nowait()
                stale += 1
            self._stale_dropped += stale
        self._last_diagnostics["stale_dropped_this_beat"] = stale
        self._last_tool_calls = []
        await self._session.commit()

    async def commit_and_wait(self, timeout=COMMIT_ACK_TIMEOUT_S, tail_silence_ms=0,
                              clear_stale=True):
        """`commit()` + **等 `input_audio_buffer.committed` 回执**。

        这是修 `response.created` 紧接着 `response.canceled` 那个病的关键：

        1. 我方发 `input_audio_buffer.commit`；
        2. 服务端回 `input_audio_buffer.committed`（"这一拍音频我收齐了"），**然后**才起轮次；
        3. 如果不等这个回执就继续做别的（尤其继续推音频），服务端会把自己刚起的轮次取消掉。

        实测：POV_04 六拍全是 `created:1 / canceled:1 / done:1`、`elapsed` 只有 1.1~1.9 s；
        POV_13 更是第一次取消之后整场 10 拍服务端零响应。两场都是同一机制的不同程度。

        `tail_silence_ms` **默认 0，量产不走这条路**。试过每拍补 500 ms 静音（想让"连续
        说话、无停顿"的场次也能被判停）：POV_01 从 0/7 修到 5/7，但 POV_09 从 8/9 掉到
        1/9、POV_07 从 6/9 掉到 1/9，全量 79/157 → 61/157。这一家对音频切分方式极其敏感，
        补静音把本来就停顿充足的场次的自然判停节奏推乱了。参数留着是为了能复现那组对照。

        回执超时不抛错：那说明这一拍服务端没接（可能音频太短），记进 `last_diagnostics`
        让上层按空拍处理，比把整场带断强。
        """
        if tail_silence_ms > 0:
            await self._push_silence(tail_silence_ms)
        await self.commit(clear_stale=clear_stale)
        acked = await self._await_event(TYPE_COMMITTED, timeout)
        self._last_diagnostics["commit_acked"] = acked
        return acked

    async def request_turn(self, tick_text=TICK_TEXT):
        """**强制周期返回**：插一条 `role=user` 的节拍消息，催这一拍立刻回答。

        与 `commit_and_wait` 的区别是这一步**不依赖服务端 VAD 判停**。豆包的轮次本来由
        服务端 VAD 决定，而我们按固定 `beat_ms` 硬切音频、拍间没有间隙时它判不出停——
        实测「解析拍数」与「ASR 定稿次数」Pearson r=0.896，POV_01（连续说话、无停顿）
        七拍 0 解析。探针 `--probe beat` 证明：每拍插一条 `[系统节拍]` + instructions 里
        写死"看到它必须调工具"，POV_01 从 0/7 变 4/4，且一次都没退回闲聊。

        **这是强制行为，不是标准工具通道行为**：标准通道是"模型自己决定何时调"，这里
        由驱动方每拍无条件催一次。所以它是豆包这一家的驱动参数，不该当成通用做法。

        **顺序是「先插消息、再 commit」**，与探针 `--probe beat` 里验证通过的那一版逐字
        一致。反过来（先 commit 再插消息）实测 8 拍 0 次工具调用：服务端已经把这一拍
        收口完、起了轮次，此时再进来一条用户消息会被当成新的插话，于是把自己刚起的那轮
        `response.canceled` 掉（`8/8` 拍都是 `created:1 / canceled:1 / done:1`）。
        """
        await self._session.push_user_text(tick_text)
        await self.commit()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + COMMIT_ACK_TIMEOUT_S
        acked = False
        # **等回执期间必须继续推音频**。调用方持有 `io_lock`，投喂协程的暂停分支拿不到锁，
        # 所以这里不推的话服务端在 commit 之后收不到任何上行音频——它会把自己刚起的轮次
        # `response.canceled` 掉（实测每拍都是 `created:1 / canceled:1 / done:1`、0 次工具调用）。
        # 推静音即可：目的是保活 + 让 VAD 有东西可判，不是引入新语音。
        silence = b"\x00" * int(16000 * 20 / 1000) * 2
        while loop.time() < deadline:
            await self._session.push_audio(silence)
            try:
                kind, data = await asyncio.wait_for(self._queue.get(), timeout=0.02)
            except asyncio.TimeoutError:
                continue
            if kind == "closed":
                raise RuntimeError(f"豆包连接已关闭：{data}")
            if kind == "error":
                raise RuntimeError(f"豆包会话错误：{data}")
            if kind == TYPE_COMMITTED:
                acked = True
                break
            if kind == TYPE_RESPONSE_CREATED:
                # 服务端已经起轮次了，回执可能根本不发——这比回执更强的信号
                self._pending_events.append((kind, data))
                acked = True
                break
            self._pending_events.append((kind, data))
        self._last_diagnostics["commit_acked"] = acked
        return acked

    async def _await_event(self, etype, timeout):
        """等指定事件，同时把其它到达的事件记进 `last_diagnostics` 的待办队列。
        回执之前来的事件（上一拍迟到的 done、ASR 增量）**不能直接丢**：丢掉会让
        `event_types` 里的计数对不上实际收到的东西，空拍归因就失灵了。这里先暂存，
        由 `read_response` 合并进它自己的统计。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                kind, data = await asyncio.wait_for(
                    self._queue.get(), timeout=max(0.0, deadline - loop.time()))
            except asyncio.TimeoutError:
                return False
            if kind == "closed":
                raise RuntimeError(f"豆包连接已关闭：{data}")
            if kind == "error":
                raise RuntimeError(f"豆包会话错误：{data}")
            if kind == etype:
                return True
            self._pending_events.append((kind, data))
        return False

    async def _push_silence(self, ms, chunk_ms=20):
        """按实时节奏推 `ms` 毫秒静音。

        豆包靠上行音频流保活，也靠"听到静音"判停——所以补的静音必须**按真实节奏推**，
        一次性灌进去服务端反而可能当成突发噪声。
        """
        chunk = b"\x00" * int(16000 * chunk_ms / 1000) * 2
        loop = asyncio.get_running_loop()
        started = loop.time()
        sent = 0
        while sent < ms:
            await self._session.push_audio(chunk)
            sent += chunk_ms
            delay = started + sent / 1000.0 - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)

    async def create_response(self, instructions=None):
        """空操作。指令只能在 `session.create` 给一次，逐拍下发这里做不到。"""
        return None

    async def _quiet(self, quiet_ms=QUIET_MS, max_s=QUIET_MAX_S, types=None):
        """等 cancel 落地：最多 `max_s`，其间连续 `quiet_ms` 没事件就提前收。

        **这不是"这一拍结束了"的判据**——投喂协程一直在推真实音频，服务端会因为新音频
        不断起新轮次，"彻底安静"永远不会发生（实测无上限时 beat 3 阻塞 9.67 s，把后面两拍
        的音频全吞了）。这里只做两件事：给 `response.cancel` 一点落地时间、把已经在路上的
        迟到事件吃掉，别让它们串到下一拍的基线里。

        真正的清残留是 `commit()` 里的队列清空。

        返回 `(收到的事件数, 是否因超时退出)`。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_s
        seen = 0
        timed_out = True
        while loop.time() < deadline:
            try:
                kind, _data = await asyncio.wait_for(self._queue.get(), timeout=quiet_ms / 1000.0)
            except asyncio.TimeoutError:
                timed_out = False
                break
            seen += 1
            if types is not None:
                types[kind] = types.get(kind, 0) + 1
        return seen, timed_out

    async def read_response(self, timeout=None):
        """读到本拍结论为止，返回 `(text, None)`。

        `autonomous=True` 时走 `_read_passive`：只排空队列，不等任何结论事件。

        两条路，按会话有没有配 `tools` 分：

        - **工具通道**（本任务用的）：等到 `response.function_call_arguments.done` →
          立即回填 `role=tool` → 立刻 `response.cancel` 掐掉第二轮 → 等队列静默。
          `items` 存进 `last_tool_calls`，返回值是空串（这一拍没有"文本回复"）。
        - **文本通道**（`tools` 为空时，留着给别的用途）：等到 `output_text.done` 就返回。

        超时或没等到结论事件时，返回这一拍已收到的 `output_text.delta` 拼接（可能是半句），
        不丢弃。迟到的结论仍会在下一拍 `commit` 时作为 stale 清掉——跨拍归属不变。

        两条路都**不等 `response.done`**：实测它比结论晚 3~14 s（音频要先合成完），
        而且 cancel 之后压根不来。
        """
        if self._autonomous:
            return await self._read_passive(0.1 if timeout is None else min(0.1, float(timeout)))
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        started = loop.time()
        # 这一拍收到的全部事件类型。空拍归因只能靠它：`{"response.created": 1}` 说明服务端
        # 起了一轮但没调工具；空字典说明它连轮次都没起。
        types = {}
        # 回执等待期间收到的事件也算这一拍的（否则 `event_types` 与实际收到的对不上）。
        # **带 payload**：`end_only` 口径下这些事件里就有它说过的话本身。
        pending, self._pending_events = self._pending_events, []
        queue = list(pending)
        tts_started = 0
        fc_latency = None
        # `output_text.delta` 逐条累积：`end_only` 口径下服务端自发的轮次可能在投喂期间
        # 就结束了，只剩一堆 delta 和一条 done；万一 done 没来（被打断 / 连接抖动），
        # 至少还有这些增量可以拼出它说过的话，不至于整场记成「没开口」。
        deltas = []
        while True:
            if queue:
                kind, data = queue.pop(0)
            else:
                remaining = None if deadline is None else max(0.0, deadline - loop.time())
                try:
                    kind, data = await asyncio.wait_for(self._queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
            types[kind] = types.get(kind, 0) + 1
            if kind == "closed":
                raise RuntimeError(f"豆包连接已关闭：{data}")
            if kind == "error":
                raise RuntimeError(f"豆包会话错误：{data}")
            if kind == "response.output_audio.started":
                tts_started += 1
                continue
            if kind == TYPE_TEXT_DELTA:
                deltas.append((data or {}).get("delta") or "")
                continue
            if kind == TYPE_FC_DONE:
                fc_latency = round(loop.time() - started, 2)
                await self._consume_tool_call(data, types)
                break
            if kind == TYPE_TEXT_DONE:
                self._skip_done += 1
                self._last_diagnostics.update({"fc_latency_s": None,
                                               "quiet_s": None,
                                               "event_types": types,
                                               "tts_started": tts_started,
                                               "turn_created": "response.created" in types})
                text = data.get("text") or "".join(deltas)
                return text, None
            if kind == TYPE_RESPONSE_DONE:
                if self._skip_done:
                    self._skip_done -= 1
                    continue
                # **本拍没见过 `response.created` 的 done 是上一拍的尾巴**。服务端 cancel
                # 之后隔一会儿才补 done，它会落在下一拍的窗口里；把它当成本拍结束会让这一拍
                # 记成"服务端没起轮次"（实测 37 拍是这么误判的）。
                if "response.created" not in types:
                    continue
                break
        self._last_diagnostics.update(
            {"fc_latency_s": fc_latency,
             "quiet_s": round(loop.time() - started, 2),
             "event_types": types,
             "tts_started": tts_started,
             # 服务端这一拍有没有起轮次。**没起轮次与起了没调工具是两种完全不同的空拍**：
             # 前者是它的轮次策略（豆包由服务端 VAD 判停），后者才是我们要修的。
             "turn_created": "response.created" in types,
             # 这一拍服务端有没有对这段音频做 ASR 定稿。**是与工具调用相关最强的信号**
             # （实测 19 场 Pearson r=0.896）：没有定稿就没有轮次，没有轮次就没有工具调用。
             "asr_completed": "conversation.item.input_audio_transcription.completed" in types})
        # **超时 / 没等到 `output_text.done` 时交出已收到的增量**，不返回空串：原先这里
        # `return ""`，一句说到一半的回复（或被 cancel 掉、done 没来的那一轮）整段丢弃，
        # 记成「没开口」（见 `docs/implementations/scene_window_impl.md` §5）。
        return "".join(deltas), None

    async def _read_passive(self, grace_s, quiet_ms=None, busy=None):
        """自主口径的读取：排空队列、累加 `output_text.delta`，不等结论、不 commit、不清 stale。

        为什么不能复用强制模式的 `read_response`：它读到「结论事件」才返回，超时则 `return ""`，
        **已消费的 delta 全部丢弃**——自主口径下一句话常常跨拍，丢了就是丢回复。这里每次调用
        只拿「上次调用到现在」到达的增量，由调用方（`_exchange` 按拍、`settle` 收尾）拼接。
        `output_text.done` 只在本窗口没有任何 delta 时兜底（与强制模式同一个理由）。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace_s
        pending, self._pending_events = self._pending_events, []
        queue = list(pending)
        types, deltas, done_text = {}, [], None
        # 上一个窗口的工具调用不带到这个窗口（与 MOSS / omni 同一套归属语义）。
        self._last_tool_calls = []
        tts_started = 0
        while True:
            if queue:
                kind, data = queue.pop(0)
            else:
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
            if kind == "closed":
                raise RuntimeError(f"豆包连接已关闭：{data}")
            if kind == "error":
                raise RuntimeError(f"豆包会话错误：{data}")
            if kind == "response.output_audio.started":
                tts_started += 1
            elif kind == "conversation.item.input_audio_transcription.started":
                self._awaiting_since = loop.time()
            elif kind == TYPE_RESPONSE_CREATED:
                self._awaiting_since = None
                self._generating = True
            elif kind in (TYPE_RESPONSE_DONE, "response.canceled"):
                if kind == "response.canceled":
                    self._interrupts.append({
                        "at_s": round(loop.time() - self._started, 3),
                        "cause": "response.canceled"})
                self._generating = False
            elif kind == TYPE_TEXT_DELTA:
                deltas.append((data or {}).get("delta") or "")
            elif kind == TYPE_TEXT_DONE:
                done_text = (data or {}).get("text")
            elif kind == TYPE_FC_DONE:
                # **自主口径原先完全没有这个分支**，所以 FC 在这一家完全不可见。自由会话
                # 口径靠工具回报，必须收；回填让这一轮闭合，但不 cancel（它正在说的话要留着）。
                items = (data or {}).get("items")
                self._last_tool_calls.extend(items if isinstance(items, list) else [])
                if self._ack_tools and self._session is not None:
                    for item in items or ():
                        call_id = item.get("call_id") if isinstance(item, dict) else None
                        if call_id:
                            await self._session.push_tool_result(call_id, '{"ok": true}')
        self._last_diagnostics.update({
            "event_types": types, "tts_started": tts_started,
            "turn_created": TYPE_RESPONSE_CREATED in types,
            "spoke": TYPE_RESPONSE_CREATED in types or bool(deltas) or bool(done_text),
            "tool_events": types.get(TYPE_FC_DONE, 0),
            "asr_completed": "conversation.item.input_audio_transcription.completed" in types,
        })
        return ("".join(deltas) or (done_text or "")), None

    async def settle(self, wait_s=30.0, quiet_ms=700, pending_s=3.0, until_turn_end=True):
        """片尾收口：只在自主口径下有意义，返回 `(text, continuation)`。

        强制模式下 `read_response` 已经读到「这次回答结束了」，没有收尾可做，返回空——
        **不改变强制模式的任何行为**。自主口径下继续被动读取，读到这一轮 `response.done` /
        `response.canceled`、再连续 `quiet_ms` 没有新事件才收；服务端已开始转写用户这句话、
        还没 `response.created`（`pending_s` 内）也不算收尾。`wait_s` 只是防卡死的硬上限。
        `continuation` 用「收口开始时服务端是否已起轮次但还没 done」判定。
        `until_turn_end=False` 是段间用的旧口径（固定 `wait_s` + 静默即收），不改变打断行为。
        """
        if not self._autonomous:
            return "", False
        loop = asyncio.get_running_loop()
        begin = loop.time()
        continuation = self._generating

        def busy():
            since = self._awaiting_since
            return self._generating or (since is not None and loop.time() - since < pending_s)

        text, _ = await self._read_passive(wait_s, quiet_ms=quiet_ms,
                                           busy=busy if until_turn_end else None)
        self.last_settle = {"waited_s": round(loop.time() - begin, 3),
                            "ended_by": ("fixed_window" if not until_turn_end
                                         else "cap" if busy() else "turn_end"),
                            "max_s": wait_s, "pending_s": pending_s, "quiet_ms": quiet_ms}
        return text, continuation

    async def _consume_tool_call(self, data, types=None):
        """回填 + 掐掉第二轮，把 `items` 记进 `last_tool_calls`。

        为什么要 cancel：回填会让模型开始第二轮生成（文档 p.17「模型再继续生成回复」），
        实测每拍多 4~8 s 并可能吐一段 TTS。感知评测只要工具参数。
        为什么 cancel 之后要等静默：`response.canceled` 之后服务端还要把队列里剩下的音频
        /事件吐完，不等的话它们会串到下一拍的基线里。
        """
        items = data.get("items")
        self._last_tool_calls = list(items) if isinstance(items, list) else []
        call_ids = [item.get("call_id") for item in self._last_tool_calls
                    if isinstance(item, dict) and item.get("call_id")]
        for call_id in call_ids:
            await self._session.push_tool_result(call_id, '{"ok": true}')
        if call_ids and self._cancel_after_tool:
            await self._session.cancel()
        await self._quiet(types=types)