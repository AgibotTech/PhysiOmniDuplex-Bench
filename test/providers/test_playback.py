"""播放欠载（复核项 E）：`UnderrunTracker` 与「什么时候它让结论不可靠」。

2026-11-27 起口径改成**同一轮内、第一块音频之后**的中途空洞：首包等待（`lead_s`）与整轮
无音频（`empty_turns`）单列，不再混进 `underrun_s`。用例重心因此有四组：

1. 首音频之前补静音 = 首包等待，不是欠载；
2. 第一块音频本身（哪怕不足一拍）不是欠载；
3. 首音频之后的中途空洞才累计，且按最长连续判「不可靠」；
4. 整轮没出过声记一次空轮，不是欠载。
"""

import pytest

from agibot.providers.playback import BASIS, UNDERRUN_WARN_S, UnderrunTracker, unreliable


def _tracker(tick_ms=30):
    return UnderrunTracker(tick_ms)


def test_underrun_only_counts_inside_a_response_window():
    """整条轨一直在补静音是正常收尾，不是欠载。"""
    tracker = _tracker()
    for _ in range(10):
        assert tracker.tick(0, 960) is False
    assert tracker.underrun_s == 0.0
    assert tracker.summary()["episodes"] == 0


def test_a_full_tick_is_not_an_underrun():
    tracker = _tracker()
    tracker.start()
    assert tracker.tick(960, 960) is False
    assert tracker.underrun_s == 0.0
    assert tracker.summary()["lead_s"] == 0.0


def test_ticks_before_the_first_audio_are_lead_not_underrun():
    """开窗到第一块音频之间是首包等待：记 `lead_s`，不进 `underrun_s`。"""
    tracker = _tracker()
    tracker.start()
    for _ in range(10):
        assert tracker.tick(0, 960) is False
    summary = tracker.summary()
    assert summary["underrun_s"] == 0.0
    assert summary["max_continuous_s"] == 0.0
    assert summary["episodes"] == 0
    assert summary["lead_s"] == pytest.approx(0.3, abs=1e-6)
    assert summary["lead_max_s"] == pytest.approx(0.3, abs=1e-6)
    # 还没 stop：报告层也要能看见「这一轮至今一块音频都没到」
    assert summary["empty_turns"] == 1
    tracker.stop()
    assert tracker.summary()["empty_turns"] == 1      # 不重复计数


def test_first_audio_tick_is_not_underrun_even_if_partial():
    """首块音频可能不足一拍：它是开口，不是空洞。"""
    tracker = _tracker()
    tracker.start()
    assert tracker.tick(0, 960) is False             # 首包等待
    assert tracker.tick(480, 960) is False           # 第一块音频
    summary = tracker.summary()
    assert summary["underrun_s"] == 0.0
    assert summary["lead_s"] == pytest.approx(0.03, abs=1e-6)
    assert summary["empty_turns"] == 0


def test_partial_ticks_after_audio_accumulate_and_the_streak_is_tracked():
    tracker = _tracker()
    tracker.start()
    tracker.tick(960, 960)                         # 先开口
    for _ in range(5):
        tracker.tick(0, 960)
    summary = tracker.summary()
    assert summary["underrun_s"] == pytest.approx(0.15, abs=1e-6)
    assert summary["max_continuous_s"] == pytest.approx(0.15, abs=1e-6)
    assert summary["episodes"] == 1
    assert summary["lead_s"] == 0.0
    assert summary["empty_turns"] == 0


def test_two_separate_holes_after_audio_are_two_episodes():
    tracker = _tracker()
    tracker.start()
    tracker.tick(960, 960)                         # 开口
    tracker.tick(0, 960)                           # 一段 30 ms
    tracker.tick(960, 960)                         # 补齐
    for _ in range(4):
        tracker.tick(0, 960)                       # 一段 120 ms
    summary = tracker.summary()
    assert summary["episodes"] == 2
    assert summary["max_continuous_s"] == pytest.approx(0.12, abs=1e-6)
    assert summary["underrun_s"] == pytest.approx(0.15, abs=1e-6)


def test_stop_flushes_the_open_episode():
    """不 `stop()` 就取 summary 也要把最后一段收尾——否则最后一段欠载会永远不计数。"""
    tracker = _tracker()
    tracker.start()
    tracker.tick(960, 960)
    tracker.tick(0, 960)
    assert tracker.summary()["episodes"] == 1


def test_a_turn_without_any_audio_is_empty_not_underrun():
    """整轮一块音频都没到：这是空轮（取消 / 没开口），不是中途空洞。"""
    tracker = _tracker()
    tracker.start()
    for _ in range(10):
        tracker.tick(0, 960)
    tracker.stop()
    summary = tracker.summary()
    assert summary["underrun_s"] == 0.0
    assert summary["episodes"] == 0
    assert summary["lead_s"] == pytest.approx(0.3, abs=1e-6)
    assert summary["empty_turns"] == 1


def test_a_new_start_finalizes_an_unclosed_turn():
    """有的家不保证 start/stop 成对：新一轮不能把上一轮的首包等待混进来。"""
    tracker = _tracker()
    tracker.start()
    for _ in range(5):
        tracker.tick(0, 960)
    tracker.start()                                # 没 stop 就开下一轮
    tracker.tick(960, 960)
    tracker.stop()
    summary = tracker.summary()
    assert summary["empty_turns"] == 1
    assert summary["lead_s"] == pytest.approx(0.15, abs=1e-6)
    assert summary["underrun_s"] == 0.0


def test_after_stop_a_partial_tick_is_not_underrun():
    """收尾阶段的静音是驱协程主动推的，不是音频没到。"""
    tracker = _tracker()
    tracker.start()
    tracker.stop()
    assert tracker.tick(0, 960) is False
    assert tracker.underrun_s == 0.0


def test_summary_is_present_even_when_nothing_went_wrong():
    """「测了，是 0」与「没测」是两件事：没有欠载时也要有这份结构。"""
    summary = _tracker().summary()
    assert summary["underrun_s"] == 0.0
    assert summary["max_continuous_s"] == 0.0
    assert summary["episodes"] == 0
    assert summary["lead_s"] == 0.0
    assert summary["lead_max_s"] == 0.0
    assert summary["empty_turns"] == 0
    assert summary["tick_ms"] == 30.0
    assert summary["warn_s"] == UNDERRUN_WARN_S
    assert summary["basis"] == BASIS


def test_unreliable_is_none_when_the_batch_did_not_measure_it():
    """旧跑批没有这个字段：`None`（未知），不是「可靠」。"""
    assert unreliable(None) is None


def test_unreliable_uses_the_longest_hole_not_the_total():
    """累计 0.5 s 散在二十处是网络抖动；连成 0.3 s 一段才是真空洞。"""
    scattered = {"max_continuous_s": 0.03, "underrun_s": 0.5}
    hole = {"max_continuous_s": UNDERRUN_WARN_S, "underrun_s": UNDERRUN_WARN_S}
    assert unreliable(scattered) is False
    assert unreliable(hole) is True


def test_legacy_summary_without_basis_is_still_readable():
    """旧产物的 `max_continuous_s` 含首包等待，判定照旧；报告层按 `basis` 分开印。"""
    legacy = {"underrun_s": 9.3, "max_continuous_s": 3.57, "episodes": 7}
    assert "basis" not in legacy
    assert unreliable(legacy) is True


def test_the_warning_threshold_is_above_a_few_frames():
    """阈值要盖得住协程调度 + 网络抖动（几个 VAD 帧），又不能高到漏掉真正的空洞。"""
    assert 0.1 <= UNDERRUN_WARN_S <= 1.0
