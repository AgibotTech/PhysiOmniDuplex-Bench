"""`EventClock`：一条双工会话的统一零点与事件到达戳（零网络、零睡眠）。

B 项的验收口径是「事件与音轨共用同一零点、到达戳打在入队之前、配对失败不猜」。
这里把这三条写成断言，另外钉住两件容易被顺手改坏的事：

- 未 arm 时的回调必须被忽略（`arm()` 在握手之后，握手事件不进产物）；
- 握手事件若真进了队列，`take()` 会永久失配——这是真跑批里踩过的坑，见
  `test_a_handshake_event_at_the_head_blocks_every_later_pickup`；
- 配对失败要**丢弃这一条**，不能继续往下取——继续取会让后面每条都错配一格。
"""

import time

import pytest

from agibot.providers.event_clock import SOURCE_CONSUMER, SOURCE_ON_EVENT, EventClock


def test_arm_establishes_one_origin_and_now_advances_from_it():
    clock = EventClock()
    assert not clock.armed
    origin = clock.arm()
    assert clock.armed
    assert origin == clock.t0
    assert 0.0 <= clock.now() < 0.5


def test_callback_before_arm_is_ignored():
    """握手期（`session.created` / `session.updated`）还没 arm，那些事件不该进产物。"""
    clock = EventClock()
    clock.on_event("session.created")
    assert list(clock._arrivals) == []


def test_a_handshake_event_at_the_head_blocks_every_later_pickup():
    """握手事件留在队首时，后面每条业务事件都配不上——这是 2026-11-22 那批的真实故障。

    572 份产物 `arrival_source` 全是 `consumer`、`arrival_paired` 全 0、mismatch 累计 10.6 万，
    根因就是 `arm()` 排在 `__aenter__` 之前：握手事件被 `_await()` 从队列取走，却从没
    `take()` 过，于是 `_arrivals` 的队首永远停在 `session.created` 上。

    修法不是让 `take()` 猜，而是**把 `arm()` 挪到握手之后**——这条用例钉住的是「在那之前
    arm 会发生什么」，防止有人把调用顺序改回去。
    """
    clock = EventClock()
    clock.arm()                            # ← 错误顺序：握手之前
    clock.on_event("session.created")
    clock.on_event("session.updated")
    clock.on_event("response.created")
    assert clock.take("response.created") is None
    assert clock.paired == 0
    assert clock.summary()["arrival_source"] == SOURCE_CONSUMER


def test_arming_after_the_handshake_pairs_every_business_event():
    """正确顺序：握手事件在 arm 之前到达（被忽略），之后第一条业务事件就能配上。"""
    clock = EventClock()
    clock.on_event("session.created")      # 握手期：还没 arm，忽略
    clock.on_event("session.updated")
    clock.arm()                            # ← 握手之后
    clock.on_event("response.created")
    stamp = clock.take("response.created")
    assert stamp is not None
    assert clock.paired == 1 and clock.mismatch == 0
    assert clock.summary()["arrival_source"] == SOURCE_ON_EVENT


def test_take_returns_the_arrival_stamp_not_the_consumption_time():
    """到达戳与消费时刻必须能分开：这里是「到达后在队列里躺了 200 ms」的那种情况。"""
    clock = EventClock()
    clock.arm()
    clock.on_event("response.created")
    time.sleep(0.2)                       # 消费端来得晚
    stamp = clock.take("response.created")
    assert stamp is not None
    assert stamp < 0.1, "取的是入队前那一刻，不是取队列那一刻"


def test_a_kind_mismatch_is_dropped_and_counted():
    """对不上就退回消费时刻并计数，**队首那条留着**——弹掉它后面每条都会错配一格。"""
    clock = EventClock()
    clock.arm()
    clock.on_event("response.created")
    clock.on_event("response.done")
    assert clock.take("response.done") is None, "队首是 created，不能拿它顶 done"
    assert clock.mismatch == 1
    # 队首还是 created：等真正消费到它时自然配上
    assert clock.take("response.created") is not None
    assert clock.take("response.done") is not None
    assert clock.paired == 2


def test_take_without_arrival_is_counted_as_unpaired():
    clock = EventClock()
    clock.arm()
    assert clock.take("anything") is None
    assert clock.unpaired == 1
    assert clock.paired == 0


def test_summary_declares_where_the_stamps_came_from():
    clock = EventClock()
    clock.arm()
    assert clock.summary()["arrival_source"] == SOURCE_CONSUMER, "一条都没配上时不能声称是到达戳"
    clock.on_event("response.created")
    clock.take("response.created")
    summary = clock.summary()
    assert summary["arrival_source"] == SOURCE_ON_EVENT
    assert summary["t0_shared"] is True
    assert summary["arrival_paired"] == 1
    assert summary["arrival_unpaired"] == 0
    assert summary["arrival_mismatch"] == 0


def test_now_at_accepts_an_absolute_instant():
    """`TailTracker.arm(t0, …)` 这类组件传的是绝对时刻，要能换算回相对零点。"""
    clock = EventClock()
    origin = clock.arm()
    assert clock.now(origin) == pytest.approx(0.0, abs=1e-6)
    assert clock.now(origin + 1.5) == pytest.approx(1.5, abs=1e-6)
