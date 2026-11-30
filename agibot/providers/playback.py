"""播放欠载（复核项 E）：**同一轮内、第一块音频到达之后**、待播缓冲不够一个 tick 的那些拍。

**为什么要它**：写游标每拍从缓冲里取一帧，不够就补静音。补出来的静音在产物里和「模型真的
没说话」长得一模一样——而它可能只是音频还没到。所以「模型这一段中间有停顿」这条结论在欠载
多的样本上不可靠，得先知道欠载有多少。

**原口径的问题（2026-11-27 改）**：旧实现把「回复窗口」整段都算进来，而五家的窗口起点不同
（omni / GPT / Gemini 从 `response.created` 起，豆包从 `output_audio.started` 起，MOSS 从
`response.audio.started` 起）。于是：

- omni / GPT 的「欠载」里混着**首包等待**（`response.created` → 第一块音频），那本来是首响
  延迟，不是音频断点；
- GPT 一轮开了又取消、一块音频都没出，整段也被记成欠载；
- 五家窗口起点不一，`unreliable` 比例不能横比。

现在只数**第一块音频之后**的中途空洞。被排除的两段单独记：`lead_s`（首包等待合计）、
`lead_max_s`（单轮最长）、`empty_turns`（整轮无音频的轮数）。它们**不是欠载**，但都是诊断量。

判定口径（四个条件同时成立才算一拍欠载）：

1. **回复进行中**：只有模型这一轮正在产出的时间里，缓冲不够才叫欠载。整条轨一直补静音
   是正常收尾，不是欠载。
2. **这一轮已经出过声**：第一块音频之前是首包等待，记 `lead_s`，不记欠载。
3. **缓冲不够一个 tick**：`len(piece) < tick_bytes`，也就是这一次写进去的静音不是"设计内"的。
4. **不是收尾静音**：`keep_tail` 阶段的静音是驱协程主动推的，不属于欠载——那一阶段
   `active` 已经关掉。

产物字段：累计秒数、最大连续欠载、欠载段数，加上 `lead_s` / `lead_max_s` / `empty_turns`。
`basis="mid_turn_gap"` 标记新口径；**没有 `basis` 的是旧产物**（窗口从回复开始算，含首包等待），
两者不能横比。「最大连续」比累计更能说明问题——累计 0.5 s 散在二十处是网络抖动，连成 0.5 s
一段是真正的空洞。
"""

#: 单段欠载超过这个时长就加一条 degradation。10 个 tick（30 ms ×10 = 0.3 s）以下属于
#: 协程调度 + 网络抖动，报出来只会淹没真正的空洞。
UNDERRUN_WARN_S = 0.3

#: 新口径的标记。报告层按它区分「中途空洞」与旧产物的「整段回复窗口」。
BASIS = "mid_turn_gap"


class UnderrunTracker:
    """一次会话一个。驱动在每拍写盘时喂一次 `tick()`，回复的起止用 `start()` / `stop()`。"""

    def __init__(self, tick_ms=30):
        self.tick_s = float(tick_ms) / 1000.0
        self.active = False
        self.underrun_s = 0.0
        self.max_continuous_s = 0.0
        self.episodes = 0
        #: 已收尾轮次的首包等待合计与单轮最长；第一块音频之后的部分不进这里。
        self.lead_s = 0.0
        self.lead_max_s = 0.0
        #: 整轮一块音频都没到的轮数（取消 / 空回复）。不是欠载。
        self.empty_turns = 0
        self._current_s = 0.0
        self._lead_s = 0.0
        self._seen_audio = False
        self._ticks = 0

    def start(self):
        """回复窗口打开：记首包等待，但第一块音频之前不判欠载。"""
        if self.active:
            # 上一轮没收尾（有的家不保证 `stop()` 与 `start()` 成对）：先结账，别把两轮
            # 的首包等待混成一段；已经开着的空洞也要收成一段，不能只留在累计秒数里。
            self._close_turn()
            self._flush()
        self.active = True
        self._current_s = 0.0
        self._lead_s = 0.0
        self._seen_audio = False

    def stop(self):
        """回复窗口关闭：把最后一段欠载收尾；整轮没出过声的记一次空轮。"""
        if self.active:
            self._close_turn()
        self.active = False
        self._flush()

    def _close_turn(self):
        """收尾当前轮：没出过声的记 `empty_turns`；首包等待并进累计。"""
        if not self._seen_audio:
            self.empty_turns += 1
        self.lead_s += self._lead_s
        if self.lead_max_s < self._lead_s:
            self.lead_max_s = self._lead_s
        self._lead_s = 0.0

    def tick(self, piece_bytes, tick_bytes):
        """写游标每一拍调一次。`piece_bytes` 是**这一拍实际取到的**字节数。

        返回这一拍是不是欠载（便于调用方按需记日志）。
        """
        self._ticks += 1
        if not self.active:
            self._flush()
            return False
        if not self._seen_audio:
            if piece_bytes == 0:
                # 还没开口：这是首包等待，不是中途空洞。
                self._lead_s += self.tick_s
                return False
            # 第一块音频到了（哪怕不足一拍）：首包等待到此为止，这一拍本身也不算欠载。
            self._seen_audio = True
            self.lead_s += self._lead_s
            if self.lead_max_s < self._lead_s:
                self.lead_max_s = self._lead_s
            self._lead_s = 0.0
            self._flush()
            return False
        underrun = piece_bytes < tick_bytes
        if underrun:
            self.underrun_s += self.tick_s
            self._current_s += self.tick_s
            if self.max_continuous_s < self._current_s:
                self.max_continuous_s = self._current_s
        else:
            self._flush()
        return underrun

    def _flush(self):
        if self._current_s > 0.0:
            self.episodes += 1
            self._current_s = 0.0

    def summary(self):
        """写进 `run.json.playback`。**没有任何欠载时也返回这份结构**——
        「测了，是 0」与「没测」是两件事，缺字段会被读成后者。
        """
        self._flush()
        # 还没 `stop()` 的窗口也要算进去：capture 结束时最后一轮未必有收尾事件。
        lead_s = self.lead_s + self._lead_s
        lead_max_s = max(self.lead_max_s, self._lead_s)
        empty_turns = self.empty_turns + (1 if self.active and not self._seen_audio else 0)
        return {
            "underrun_s": round(self.underrun_s, 3),
            "max_continuous_s": round(self.max_continuous_s, 3),
            "episodes": self.episodes,
            "lead_s": round(lead_s, 3),
            "lead_max_s": round(lead_max_s, 3),
            "empty_turns": empty_turns,
            "tick_ms": round(self.tick_s * 1000.0, 1),
            "ticks": self._ticks,
            "warn_s": UNDERRUN_WARN_S,
            "basis": BASIS,
        }


def unreliable(summary):
    """这份欠载记录是否让样本的「停口/停顿」结论不可靠。`None` 表示没测，不是可靠。

    **旧产物**（没有 `basis`）的 `max_continuous_s` 含首包等待与空回复窗口，判定照旧、
    但含义与新口径不同；报告层按 `basis` 分开印，不能横比。
    """
    if not summary:
        return None
    return summary.get("max_continuous_s") is not None \
        and summary["max_continuous_s"] >= UNDERRUN_WARN_S


__all__ = ["BASIS", "UNDERRUN_WARN_S", "UnderrunTracker", "unreliable"]
