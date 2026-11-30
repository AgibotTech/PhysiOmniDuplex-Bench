"""全双工会话的收尾判定：输入放完之后，等到「这一轮说完」再关会话。

三家 fdb 会话（omni / 豆包 / MOSS）原先在「输入长度 + 固定 flush」处停止收音，再把模型轨裁到
输入长度。素材在事件之后只留几秒，被测系统在片尾才开口时，回答要么一帧都没收到、要么被裁掉——
MOSS 实测一轮在输入结束前 2 s 才 `response.audio.started`，flush 1 s 后会话关闭，那一轮的
音频一个字节都没落盘，打断后的回应被判成「没开口」。

规则：

- **输入结束前起的轮次录完**：有一轮在说（已起轮、未结束）或还有已收到、没按墙钟写进模型轨的
  音频（生成快于播放）→ 不收；二者都不成立后连续 `quiet_s` 没有新事件才收；
- **输入结束后才起、而且背后没有用户话语的轮次不等、不录**：它不是对素材的回应，而是对收尾
  静音、对我方 commit 的反应——豆包 1.3.0.0 必须在输入结束时发一次 commit，那一次本身就可能
  催出一轮回答。三家的固定 flush 又不同（豆包 8 s、另两家 1 s），录下来的话豆包被观察得更久。
  这类轮次的音频在到达时直接丢弃（`late_dropped_s` 记丢了多少），起轮时刻记进 `late_turn_at_s`；
- **背后有用户话语的迟到轮次照录**：用户在输入结束前说完了一句（`user_stopped`），服务端还没来得及
  回应（上一轮还在说、或判停有延迟），这一轮在输入结束之后才起——它回应的是素材里的话，丢掉就把
  「回答了」记成「没回答」。实测 omni `user_interruption_01a_e2`：用户 28.2 s 问完「能装酒吗」，
  上一轮讲到 33.9 s 才结束，下一轮「能啊，这种青铜器很多就是拿来装酒的」起轮时输入（33.58 s）
  刚好放完。判据：上一次起轮之后、输入结束之前有 `user_stopped`，且它还没被任何一轮认领；
- **「说完」按素材时间判，不按到达时刻**：服务端判停要等满自己的静默窗口才发事件，片尾就有人声
  的片段上，`speech_stopped` 一定落在输入结束之后。事件带得出素材位置的（Azure 的
  `audio_end_ms`）就换算成素材时间再判；带不出的（omni / 豆包 / MOSS）仍用到达时刻；
- `max_s` 是防卡死的硬上限，撞上限记 `ended_by="cap"`。

「输入结束前 / 后」按**起轮事件**判，不按模型轨上的能量判：服务端先发起轮事件、音频晚到是常态
（上面那条 MOSS 就是），按能量判会把它当成迟到的新一轮整段丢掉。

这里只做判定，不碰网络：各家把各自的事件翻译成 `turn_started` / `turn_ended` /
`user_stopped` / `activity`，音频到达时问一次 `recording`，在写游标每一拍问一次 `done()`。
"""

TAIL_MAX_S = 30.0
TAIL_QUIET_S = 0.7
TAIL_POLICY = "turn_end(max_s={:g},quiet_s={:g},late_turns=dropped_unless_owed)".format(
    TAIL_MAX_S, TAIL_QUIET_S)


class TailTracker:
    """一次会话的轮次状态 + 收尾判定。时间一律用调用方给的 `now`（秒，单调时钟）。"""

    def __init__(self, *, max_s=TAIL_MAX_S, quiet_s=TAIL_QUIET_S):
        self.max_s = float(max_s)
        self.quiet_s = float(quiet_s)
        self._active = set()
        self._last_activity = None
        self._tail_started = None
        self._t0 = None
        self._input_end_at = None
        self._input_s = None
        self._dropped_bytes = 0
        #: 输入结束前用户说完了、还没被任何一轮认领的那句话（`user_stopped` 的时刻）
        self._owed_since = None
        self._dropping = False
        self.late_turn_at_s = None
        self.owed_turns_kept = []
        self.ended_by = None

    def arm(self, t0, input_s):
        """写游标起点与输入时长：之后起的轮次算迟到。不调用就不判迟到（全部录）。"""
        self._t0 = t0
        self._input_s = float(input_s)
        self._input_end_at = t0 + self._input_s

    def user_stopped(self, now, media_s=None):
        """用户说完一句。只有输入结束之前说完的才算「欠一个回应」——之后的只可能是收尾静音。

        `media_s` 是**素材时间轴上**这句话结束的位置（毫秒级事件里带得出来，如 Azure 的
        `audio_end_ms`）。给了它就按素材时间判，不按到达时刻：服务端判停要等满
        `silence_duration_ms` 才发事件，答话也紧跟着这一刻起轮——对片尾就有人声的片段，
        到达时刻总是落在输入结束之后，按它判会把「回答素材里那句话」当成「对收尾静音的
        反应」丢掉（实测 Azure `background_speech_04a_e1`：人声 6.99 s 说完、输入 7.31 s
        放完，`speech_stopped` 7.654 s 到、`response.created` 7.659 s 起，整条模型轨被判成
        静默）。
        """
        if self._input_end_at is None:
            self._owed_since = now
        elif media_s is not None:
            if media_s <= self._input_s:
                self._owed_since = now
        elif now < self._input_end_at:
            self._owed_since = now
        self.activity(now)

    def turn_started(self, key, now):
        """登记一轮开始。返回 False 表示它是输入结束之后才起、背后没有用户话语的一轮，不等、不录。"""
        late = self._input_end_at is not None and now >= self._input_end_at
        if late and self._owed_since is None:
            if self.late_turn_at_s is None:
                self.late_turn_at_s = round(now - self._t0, 3)
            self._dropping = True
            return False
        if late:
            self.owed_turns_kept.append(round(now - self._t0, 3))
        self._owed_since = None
        self._dropping = False
        self._active.add(key)
        self.activity(now)
        return True

    def turn_ended(self, key, now):
        self._active.discard(key)
        self.activity(now)

    def turn_ended_all(self, now):
        """结束事件不带轮次标识的一家（豆包的 `response.done`）用这个。"""
        self._active.clear()
        self.activity(now)

    def activity(self, now):
        # 被丢弃的那一轮的事件不推迟收尾（它不录，也就没有理由为它多等）
        if not self._dropping:
            self._last_activity = now

    @property
    def recording(self):
        """到达的音频还要不要进模型轨：正在丢弃的那一轮的音频不要。"""
        return not self._dropping

    def drop(self, size):
        self._dropped_bytes += int(size)

    @property
    def speaking(self):
        return bool(self._active)

    def start_tail(self, now):
        """输入（含原有的固定 flush）放完，开始收尾。"""
        if self._tail_started is None:
            self._tail_started = now

    def done(self, now, *, buffered=False):
        """收尾阶段每拍调用一次。返回 True 时停止收音。

        `buffered` 是「已收到、还没按墙钟写进模型轨」的音频是否还有。**结束事件不等于说完**：
        omni 的生成快于播放（实测 33 s 输入结束时还压着 29.5 s 没播的音频），`response.done`
        早就到了；只看事件收尾，这一段照样被丢掉。
        """
        if self._tail_started is None:
            return False
        if now - self._tail_started >= self.max_s:
            self.ended_by = "cap"
            return True
        if self._active or buffered:
            return False
        quiet_from = max(self._tail_started, self._last_activity or self._tail_started)
        if now - quiet_from >= self.quiet_s:
            self.ended_by = "turn_end"
            return True
        return False

    def summary(self, now, *, bytes_per_s=None):
        return {"policy": TAIL_POLICY,
                "tail_s": (None if self._tail_started is None
                           else round(now - self._tail_started, 3)),
                "ended_by": self.ended_by,
                "open_turns_at_close": len(self._active),
                "late_turn_at_s": self.late_turn_at_s,
                "late_dropped_s": (round(self._dropped_bytes / bytes_per_s, 3)
                                   if bytes_per_s else None),
                # 输入结束后才起、但回应的是素材里那句话的轮次（照录）
                "owed_turns_kept_at_s": list(self.owed_turns_kept)}
