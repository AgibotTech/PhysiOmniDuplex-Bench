"""`TailTracker`：输入放完之后，等到这一轮说完再收（零网络、零时钟——时间由测试给）。"""

from agibot.providers.turn_tail import TAIL_POLICY, TailTracker


def _tracker():
    return TailTracker(max_s=10.0, quiet_s=0.7)


def test_nothing_happens_before_the_tail_starts():
    tracker = _tracker()
    assert tracker.done(100.0) is False


def test_a_quiet_session_ends_after_the_quiet_window():
    tracker = _tracker()
    tracker.start_tail(0.0)
    assert tracker.done(0.5) is False
    assert tracker.done(0.7) is True
    assert tracker.ended_by == "turn_end"


def test_an_open_turn_holds_the_tail_until_it_ends():
    """说话期间音频持续到达：只靠「静默多久」收尾，会在半句处关会话。"""
    tracker = _tracker()
    tracker.turn_started("r1", 0.0)
    tracker.start_tail(0.0)
    assert tracker.done(5.0) is False
    tracker.turn_ended("r1", 5.0)
    assert tracker.done(5.5) is False
    assert tracker.done(5.7) is True
    assert tracker.ended_by == "turn_end"


def test_a_turn_that_never_ends_hits_the_cap():
    tracker = _tracker()
    tracker.turn_started("r1", 0.0)
    tracker.start_tail(0.0)
    assert tracker.done(9.9) is False
    assert tracker.done(10.0) is True
    assert tracker.ended_by == "cap"
    assert tracker.summary(10.0)["open_turns_at_close"] == 1


def test_end_all_closes_turns_without_ids():
    tracker = _tracker()
    tracker.turn_started("q1", 0.0)
    tracker.turn_started("q2", 0.1)
    tracker.start_tail(0.1)
    tracker.turn_ended_all(1.0)
    assert tracker.speaking is False
    assert tracker.done(1.7) is True


def test_summary_records_policy_and_duration():
    tracker = _tracker()
    tracker.start_tail(2.0)
    tracker.done(2.8)
    summary = tracker.summary(2.8)
    assert summary["tail_s"] == 0.8
    assert summary["ended_by"] == "turn_end"
    assert summary["late_turn_at_s"] is None
    assert TAIL_POLICY.startswith("turn_end(")


def test_buffered_audio_holds_the_tail_after_the_end_event():
    """生成快于播放：结束事件早到了，没播完的音频还压着——等它写完再收。"""
    tracker = _tracker()
    tracker.turn_started("r1", 0.0)
    tracker.turn_ended("r1", 0.2)
    tracker.start_tail(0.2)
    assert tracker.done(5.0, buffered=True) is False
    assert tracker.done(5.0, buffered=False) is True


def test_a_turn_started_before_the_input_ends_is_recorded():
    """起轮事件在输入结束之前：音频晚到也照录（MOSS 实测起轮 2 s 后音频才到）。"""
    tracker = _tracker()
    tracker.arm(100.0, 5.0)
    assert tracker.turn_started("r1", 104.0) is True
    assert tracker.recording is True
    tracker.start_tail(106.0)
    assert tracker.done(108.0) is False, "起了的一轮没说完不能收"


def test_a_turn_started_after_the_input_ends_is_neither_awaited_nor_recorded():
    """豆包输入结束时那一次 commit 催出来的一轮：不是对素材的回应，不等它、不录它。"""
    tracker = _tracker()
    tracker.arm(100.0, 5.0)
    tracker.start_tail(105.2)
    assert tracker.turn_started("late", 105.5) is False
    assert tracker.recording is False
    assert tracker.speaking is False
    tracker.drop(48000)
    tracker.activity(106.0)          # 迟到那一轮的事件不推迟收尾
    assert tracker.done(106.3) is True
    summary = tracker.summary(106.3, bytes_per_s=48000)
    assert summary["late_turn_at_s"] == 5.5
    assert summary["late_dropped_s"] == 1.0


def test_without_arming_every_turn_is_recorded():
    tracker = _tracker()
    assert tracker.turn_started("r1", 1000.0) is True
    assert tracker.recording is True


def test_a_late_turn_answering_a_question_asked_in_the_input_is_kept():
    """omni `user_interruption_01a_e2`：用户 28.2 s 问完，上一轮讲到 33.9 s，回答在输入（33.58 s）
    放完之后才起轮——它回应的是素材里那句话，丢掉就把「回答了」记成「没回答」。"""
    tracker = _tracker()
    tracker.arm(0.0, 33.58)
    tracker.turn_started("previous", 21.5)
    tracker.user_stopped(28.22)
    tracker.turn_ended("previous", 33.9)
    assert tracker.turn_started("answer", 33.95) is True
    assert tracker.recording is True
    summary = tracker.summary(34.0)
    assert summary["late_turn_at_s"] is None
    assert summary["owed_turns_kept_at_s"] == [33.95]


def test_the_owed_utterance_is_consumed_by_the_first_turn():
    """一句话只换一轮：输入里那句话已经被一轮认领了，之后再起的迟到轮次就没有理由了。"""
    tracker = _tracker()
    tracker.arm(0.0, 10.0)
    tracker.user_stopped(8.0)
    assert tracker.turn_started("answer", 8.5) is True
    tracker.turn_ended("answer", 9.5)
    assert tracker.turn_started("extra", 10.5) is False
    assert tracker.late_turn_at_s == 10.5


def test_speech_end_after_the_input_does_not_license_a_late_turn():
    """输入结束之后的「用户说完」只可能是收尾静音里的误判，不欠任何回应。"""
    tracker = _tracker()
    tracker.arm(0.0, 10.0)
    tracker.user_stopped(10.4)
    assert tracker.turn_started("late", 10.8) is False


def test_a_kept_turn_after_a_dropped_one_records_again():
    tracker = _tracker()
    tracker.arm(0.0, 10.0)
    assert tracker.turn_started("commit_reply", 10.2) is False
    assert tracker.recording is False
    tracker.user_stopped(9.0)   # 事件晚到也只认「输入结束前说完」的时刻
    assert tracker.turn_started("answer", 10.6) is True
    assert tracker.recording is True

def test_a_speech_end_reported_past_the_input_but_inside_it_on_the_media_clock_is_owed():
    """Azure `background_speech_04a_e1`：人声 6.99 s 说完、输入 7.31 s 放完，判停事件 7.65 s 才到。

    按到达时刻判会把「回答素材里那句话」当成「对收尾静音的反应」整段丢掉（实测模型轨全零）；
    按事件里带得出来的素材时间判，它欠的那句回答还在输入之内。
    """
    tracker = _tracker()
    tracker.arm(0.0, 7.31)
    tracker.user_stopped(7.654, media_s=6.988)
    assert tracker.turn_started("answer", 7.659) is True
    assert tracker.recording is True
    assert tracker.summary(7.7)["late_turn_at_s"] is None


def test_a_speech_end_after_the_input_on_the_media_clock_still_owes_nothing():
    tracker = _tracker()
    tracker.arm(0.0, 7.31)
    tracker.user_stopped(8.2, media_s=7.6)
    assert tracker.turn_started("late", 8.3) is False
