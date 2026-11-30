"""`OutputTurns`：产物每一拍属于哪一轮，收尾压成区间。

它回答的是「**已经播出去**的是哪一轮」，与 `PendingAudio`（**还没播**的是哪一轮）互补。
取消语义要靠它验收：取消之后该轮不该再有任何一拍，别的轮该保留的尾巴要能数出来。

四条守则：

1. **连续同轮合并成一段**——逐拍记 530 条没人读得下去。
2. **断过就算两段**：同一轮中间夹了别的轮，不能合并（那说明归属记录错了，压成一段会把
   错误藏起来）。
3. **一拍跨两轮取字节多的一方**，另记 `mixed_ticks`——段边界跨拍时总会发生，既不丢也不夸。
4. **空 owners 不记**：静音拍不属于任何一轮，记了会让「这一轮说了多久」变成整轨长度。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agibot.providers.output_turns import OutputTurns  # noqa: E402


def test_consecutive_ticks_of_one_turn_merge():
    track = OutputTurns()
    for tick in range(5):
        track.note(tick, [("r1", 100)])
    assert track.summary(0.03) == [{"turn": "r1", "start_s": 0.0, "end_s": 0.15}]


def test_a_new_turn_breaks_the_interval():
    track = OutputTurns()
    track.note(0, [("r1", 100)])
    track.note(1, [("r1", 100)])
    track.note(2, [("r2", 100)])
    track.note(3, [("r2", 100)])
    assert track.summary(0.03) == [
        {"turn": "r1", "start_s": 0.0, "end_s": 0.06},
        {"turn": "r2", "start_s": 0.06, "end_s": 0.12},
    ]


def test_same_turn_reappearing_is_two_intervals():
    """中间夹过别的轮就不能合并：那一段真正的时间缝隙要留着，否则归因错误会被抹平。"""
    track = OutputTurns()
    track.note(0, [("r1", 100)])
    track.note(1, [("r2", 100)])
    track.note(2, [("r1", 100)])
    assert [item["turn"] for item in track.summary(0.03)] == ["r1", "r2", "r1"]


def test_silent_tick_is_not_recorded():
    track = OutputTurns()
    track.note(0, [])
    assert track.summary(0.03) == []
    assert track.mixed_ticks == 0


def test_mixed_tick_goes_to_the_larger_half_and_is_counted():
    """段边界跨拍：一拍里两轮的字节都可能有。取多的那方，另记 mixed。"""
    track = OutputTurns()
    track.note(0, [("r1", 30), ("r2", 70)])
    assert track.summary(0.03) == [{"turn": "r2", "start_s": 0.0, "end_s": 0.03}]
    assert track.mixed_ticks == 1


def test_tie_goes_to_the_earlier_turn():
    """字节一样多时取排在前面的那一段——那是先开始播的，优先归它。"""
    track = OutputTurns()
    track.note(0, [("r1", 50), ("r2", 50)])
    assert track.summary(0.03)[0]["turn"] == "r1"


def test_unnamed_turn_is_recorded_verbatim():
    """缺 id 的段记成空串，不并进别的轮，也不消失。"""
    track = OutputTurns()
    track.note(0, [("", 100)])
    assert track.summary(0.03) == [{"turn": "", "start_s": 0.0, "end_s": 0.03}]


def test_summary_is_rounded_to_milliseconds():
    track = OutputTurns()
    for tick in range(7):
        track.note(tick, [("r1", 100)])
    assert track.summary(1 / 3) == [{"turn": "r1", "start_s": 0.0, "end_s": 2.333}]
