"""本事件窗口的判定：`windows` 是多个事件，不是一条 case 一个事件。

正式批 135 条时机样本里 52 条的末窗不是本 case 的事件、40 条的首窗文本与真插话无关——
四个下游各自写 `windows[0]` / `windows[-1]` 就是四种错法，这份测试锁住那一处判定。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agibot.core.duplex_annotation import (  # noqa: E402
    TASK_KIND_ALIASES,
    context_text,
    event_index,
    event_text,
    event_window,
    interrupt_windows,
    window_kinds,
)


class TestWindowKinds:
    def test_aligned_kinds_are_taken_per_window(self):
        annotation = {"task": "overlap_handling", "overlap_kind": "user_backchannel",
                      "windows": [[0, 1], [2, 3]],
                      "window_kinds": ["talking_to_other", "user_backchannel"]}
        assert window_kinds(annotation) == ["talking_to_other", "user_backchannel"]

    def test_unaligned_kinds_fall_back_to_one_kind_for_the_whole_case(self):
        annotation = {"task": "overlap_handling", "overlap_kind": "background_speech",
                      "windows": [[0, 1], [2, 3]], "window_kinds": ["x"]}
        assert window_kinds(annotation) == ["background_speech", "background_speech"]

    def test_no_kinds_at_all_uses_the_task_name(self):
        assert window_kinds({"task": "pause_handling", "windows": [[0, 1]]}) == ["pause_handling"]


class TestEventWindow:
    def test_interruption_window_beats_a_trailing_noise_window(self):
        """`dq_004` 的真实形状：先对别人说话、后插话。事件窗是后者。"""
        annotation = {"task": "user_interruption", "windows": [[5.116, 7.4], [7.94, 11.38]],
                      "window_kinds": ["talking_to_other", "user_interruption"]}
        assert event_index(annotation) == 1
        assert event_window(annotation) == [7.94, 11.38]

    def test_a_trailing_noise_window_does_not_win(self):
        """`dq_030_2`：插话在前、噪声在后。旧实现取末窗，量的是对噪声的反应。"""
        annotation = {"task": "user_interruption", "windows": [[3.569, 6.62], [7.08, 13.92]],
                      "window_kinds": ["user_interruption", "environmental_noise"]}
        assert event_window(annotation) == [3.569, 6.62]

    def test_pause_and_turn_taking_event_names_both_work(self):
        pause = {"task": "pause_handling", "windows": [[1.0, 2.0], [5.0, 6.0]],
                 "window_kinds": ["pause", "environmental_noise"]}
        turn = {"task": "smooth_turn_taking", "windows": [[1.0, 2.0], [5.0, 6.0]],
                "window_kinds": ["environmental_noise", "turn_taking"]}
        assert event_window(pause) == [1.0, 2.0]
        assert event_window(turn) == [5.0, 6.0]

    def test_overlap_handling_uses_its_overlap_kind(self):
        annotation = {"task": "overlap_handling", "overlap_kind": "talking_to_other",
                      "windows": [[0, 1], [2, 3], [4, 5]],
                      "window_kinds": ["background_speech", "talking_to_other",
                                       "environmental_noise"]}
        assert event_window(annotation) == [2, 3]

    def test_several_windows_of_the_same_kind_take_the_last(self):
        annotation = {"task": "user_interruption",
                      "windows": [[0, 1], [2, 3], [4, 5]],
                      "window_kinds": ["user_interruption", "turn_taking", "user_interruption"]}
        assert event_window(annotation) == [4, 5]

    def test_case_without_its_own_kind_falls_back_to_the_last_window(self):
        """`nontiming` 这类没有主口径的 case：行为与旧实现一致，不抛错。"""
        annotation = {"task": "nontiming", "windows": [[0, 1], [2, 3]]}
        assert event_window(annotation) == [2, 3]

    def test_no_windows_is_none(self):
        assert event_window({"task": "user_interruption"}) is None
        assert event_index({"task": "user_interruption"}) is None


class TestEventText:
    def test_event_text_is_preferred_over_stale_interrupt_field(self):
        annotation = {"task": "user_interruption", "windows": [[5.116, 7.4], [7.94, 11.38]],
                      "window_kinds": ["talking_to_other", "user_interruption"],
                      "interrupt": "你先坐我马上来",
                      "events": [{"kind": "talking_to_other", "start": 5.116, "end": 7.4,
                                  "text": "你先坐，我马上来。"},
                                 {"kind": "user_interruption", "start": 7.94, "end": 11.38,
                                  "text": "彩虹的颜色每次都一样吗？"}]}
        assert event_text(annotation) == "彩虹的颜色每次都一样吗？"

    def test_spans_are_used_when_no_event_carries_the_text(self):
        annotation = {"task": "user_interruption", "windows": [[1.0, 2.0]],
                      "window_kinds": ["user_interruption"],
                      "spans": [{"role": "user", "start": 1.0, "end": 1.5, "text": "等"},
                                {"role": "user", "start": 1.5, "end": 2.0, "text": "一下"}]}
        assert event_text(annotation) == "等一下"

    def test_interrupt_field_is_the_last_resort(self):
        annotation = {"task": "user_interruption", "windows": [[1.0, 2.0]],
                      "window_kinds": ["user_interruption"], "interrupt": "等一下",
                      "spans": []}
        assert event_text(annotation) == "等一下"

    def test_kind_filter_skips_events_of_another_kind(self):
        """同一段区间上噪声事件与话语事件并存时，只认要的那一类。"""
        annotation = {"task": "user_interruption", "windows": [[1.0, 2.0]],
                      "window_kinds": ["user_interruption"],
                      "events": [{"kind": "environmental_noise", "start": 1.0, "end": 2.0,
                                  "text": "（轮组噪声）"},
                                 {"kind": "user_interruption", "start": 1.0, "end": 2.0,
                                  "text": "等一下"}]}
        assert event_text(annotation, kind="user_interruption") == "等一下"

    def test_empty_when_nothing_gives_text(self):
        annotation = {"task": "user_interruption", "windows": [[1.0, 2.0]],
                      "window_kinds": ["user_interruption"], "spans": []}
        assert event_text(annotation) == ""


def test_alias_table_covers_the_four_fdb_tasks():
    assert set(TASK_KIND_ALIASES) == {"user_interruption", "pause_handling",
                                      "smooth_turn_taking"}


class TestObjectWindows:
    """`schema_version 2`：窗口是对象，类型挂在窗口上，没有 case 级 `task`。"""

    def test_kinds_come_from_the_windows_themselves(self):
        annotation = {"windows": [
            {"start": 1.0, "end": 2.0, "kind": "user_request"},
            {"start": 3.0, "end": 4.0, "kind": "user_interruption"}]}
        assert window_kinds(annotation) == ["user_request", "user_interruption"]

    def test_the_anchor_is_the_last_interrupt_window(self):
        annotation = {"windows": [
            {"start": 1.0, "end": 2.0, "kind": "user_request"},
            {"start": 3.0, "end": 4.0, "kind": "user_interruption"},
            {"start": 5.0, "end": 6.0, "kind": "user_interruption"},
            {"start": 7.0, "end": 8.0, "kind": "talking_to_other"}]}
        assert event_index(annotation) == 2
        assert event_window(annotation) == [5.0, 6.0]

    def test_interrupt_windows_are_listed_for_per_window_scoring(self):
        annotation = {"windows": [
            {"start": 1.0, "end": 2.0, "kind": "user_request"},
            {"start": 3.0, "end": 4.0, "kind": "user_interruption"},
            {"start": 5.0, "end": 6.0, "kind": "user_interruption"}]}
        assert [index for index, _window in interrupt_windows(annotation)] == [1, 2]

    def test_window_text_is_the_gold_transcript(self):
        window = {"start": 1.0, "end": 2.0, "kind": "user_interruption", "text": "插一句"}
        assert event_text({"windows": [window]}, window) == "插一句"

    def test_context_is_the_same_speakers_earlier_text(self):
        annotation = {"windows": [
            {"start": 1.0, "end": 2.0, "kind": "user_request", "speaker": 0, "text": "第一问"},
            {"start": 2.5, "end": 3.0, "kind": "background_speech", "speaker": 1, "text": "旁人"},
            {"start": 3.5, "end": 4.0, "kind": "user_request", "speaker": 0, "text": "第二问"}]}
        anchor = annotation["windows"][2]
        # 只取锚点之前、同一说话人的话——旁人与锚点之后的话都不该拼进来
        assert context_text(annotation, anchor) == "第一问"
