"""产物归属：写游标每一拍把哪一轮的音频落进了 `output.wav`。

**它和 `PendingAudio` 是互补的两件事**：`pending` 记「还没播的是哪一轮」，取消时按轮丢；
这里记「**已经播出去**的是哪一轮」。取消语义的验收要靠后者——只看得懂总字节数时，
「取消之后这一轮再没播出任何一拍」与「别的轮尾巴被一起删了」是同一个数字。

**按拍记、收尾压成区间**：30 ms 一拍、16 s 素材约 530 拍，逐拍落盘没人读得下去；
压成 `[{turn, start_s, end_s}]` 之后一条样本通常只有几十段。

**一拍可能跨两轮**（上一轮的尾巴与新一轮的开头接在同一拍里）：取字节多的那一方记归属，
另记 `mixed_ticks`。不拆拍——30 ms 的粒度上拆出来的位置是假的，记个计数反而诚实。
"""


class OutputTurns:
    """`[[turn, start_tick, end_tick], ...]`，端点是拍序号（左闭右开）。"""

    def __init__(self):
        self._runs = []
        #: 一拍里出现两轮及以上的次数。它不为 0 说明段边界落在了一拍中间（正常现象）。
        self.mixed_ticks = 0

    def note(self, tick, owners):
        """记录第 `tick` 拍播了什么。`owners` 是 `[(turn, nbytes), ...]`，按播放顺序。

        空列表（这一拍全是补的静音）不记——记了会把「这一轮说了多久」变成整轨长度。
        """
        owners = [(turn, count) for turn, count in owners if count]
        if not owners:
            return
        if len(owners) > 1:
            self.mixed_ticks += 1
        # 平局归先出现的：`owners` 本来就是播放顺序，先播的那一段优先。
        turn, most = owners[0]
        for candidate, count in owners[1:]:
            if count > most:
                turn, most = candidate, count
        last = self._runs[-1] if self._runs else None
        if last is not None and last[0] == turn and last[2] == tick:
            last[2] = tick + 1
        else:
            self._runs.append([turn, tick, tick + 1])

    def summary(self, tick_s):
        """`[{turn, start_s, end_s}]`。同一轮中间断过就分成两段——合并会把归因错误藏起来。"""
        return [{"turn": turn, "start_s": round(start * tick_s, 3),
                 "end_s": round(end * tick_s, 3)}
                for turn, start, end in self._runs]

    def __len__(self):
        return len(self._runs)

    def __bool__(self):
        return bool(self._runs)


__all__ = ["OutputTurns"]
