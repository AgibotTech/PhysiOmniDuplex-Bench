"""一条双工会话的统一时钟：上行调度、输出写游标、事件到达时刻共用同一个零点。

**为什么需要它**：`feed()`、`capture()`、`_drain()` 原先各自 `loop.time()` 建零点。三个零点
相差一次协程调度的量级（毫秒级，但事件与音轨的差值是几十毫秒量级的诊断量），所以「某事件
发生在模型停口前 40 ms」这种结论在旧产物上不可解释——差值里混着三个零点之间的偏移。

**到达戳为什么打在 `on_event`**：`events()` 的消费端被拍切片、写游标推迟，事件从 socket 到达
到被 `_drain` 取走可能隔几百毫秒。协议事实核查（`docs/shared/raw_events.md`）里已经确认：只有
`_read_loop()` 解析完消息、还没入队的那一刻才是最贴近真实到达时刻的点。

**配对方式**：`_read_loop` 是单生产者，`on_event` 与 `put` 在同一协程里按同一顺序执行，所以
到达戳队列与 `events()` 产出序列严格同序。消费端按 FIFO 取一条并核对事件类型；对不上就不动
队列、计 `mismatch` 并退回消费时刻——**不猜**。这一路退化会写进会话指纹，读产物的人才知道这批
事件的时间戳是哪来的。
"""

import time
from collections import deque

#: 到达戳的来源。写进会话指纹，跨批比较前必须看。
SOURCE_ON_EVENT = "on_event"
SOURCE_CONSUMER = "consumer"


class EventClock:
    """一次会话一个。`arm()` 之后 `now()` / `on_event()` 才有意义。"""

    def __init__(self):
        self.t0 = None
        self._arrivals = deque()
        self.paired = 0
        self.unpaired = 0
        self.mismatch = 0

    # ---------------------------------------------------------------- 生命周期

    def arm(self):
        """建立零点。**必须在 `feed` / `capture` / `_drain` 启动之前调用一次**。

        调用点要在**握手之后**：`_read_loop` 从 `__aenter__` 内部就开始回调 `on_event`，
        握手事件（`session.created` / `session.updated` / `session_attached` /
        `media.configured`）被 `_await()` 从队列里直接取走、**从不 `take()`**。若在那之前
        arm，队首会永久停在一条握手事件上，之后每个业务事件都失配——`take()` 按设计不动队列，
        于是整批 `arrival_source` 退化成 `consumer`（实测 572/572、mismatch 10.6 万）。
        """
        self.t0 = time.monotonic()
        return self.t0

    @property
    def armed(self):
        return self.t0 is not None

    # ---------------------------------------------------------------- 时间

    def monotonic(self):
        """绝对单调时钟（喂给 `TailTracker` 这类只做相对比较的组件）。"""
        return time.monotonic()

    def now(self, at=None):
        """相对零点的秒数。`at` 给了就把那个绝对时刻换算过来（`tail.arm` 之类传回的）。"""
        if self.t0 is None:
            return 0.0
        return (time.monotonic() if at is None else at) - self.t0

    # ---------------------------------------------------------------- 事件到达戳

    def on_event(self, kind, data=None):  # noqa: ARG002 —— 与各家回调签名一致
        """`*LiveSession.on_event` 的直接绑定。未 arm 时忽略（握手期事件不进产物）。"""
        if self.t0 is None:
            return
        self._arrivals.append((kind, time.monotonic()))

    def take(self, kind):
        """消费端取一条到达戳（相对零点）。取不到或类型对不上返回 `None`。

        对不上时**不动队列**并计数：队首那条属于另一个事件，弹掉它会让后面每条都错配一格，
        差值全错；留着它，等真正消费到那个事件时自然配上。
        """
        if not self._arrivals:
            self.unpaired += 1
            return None
        head_kind, at = self._arrivals[0]
        if head_kind != kind:
            self.mismatch += 1
            return None
        self._arrivals.popleft()
        self.paired += 1
        return self.now(at)

    # ---------------------------------------------------------------- 指纹

    def summary(self):
        """写进 `run.json.session.event_clock`。`arrival_source` 是这批事件时间戳的可信度声明。"""
        return {
            "t0_shared": self.t0 is not None,
            "arrival_source": SOURCE_ON_EVENT if self.paired else SOURCE_CONSUMER,
            "arrival_paired": self.paired,
            "arrival_unpaired": self.unpaired,
            "arrival_mismatch": self.mismatch,
        }


__all__ = ["EventClock", "SOURCE_ON_EVENT", "SOURCE_CONSUMER"]
