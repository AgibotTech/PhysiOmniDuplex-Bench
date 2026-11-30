"""墙钟 ↔ 上行素材时刻的映射：每条会话一份，每次推音频记一行。

**为什么需要**：产物里有两套时间轴，中间没有桥。

- `run.json.events[].at_s` 与 `raw_events.jsonl` 的 `t_s` 是**墙钟**（`EventClock` 在消息
  到达那一刻打戳），零点 = `clock.t0`；
- 素材与模型轨是**素材时刻**（第 k 个推块 / 写游标）。

fdb 线的映射本来是恒等式（写游标就是墙钟推的），但它建立在「投喂严格按计划走」这个前提上。
实测投喂会落后再成串补推，落差值到过 1.5 s——于是「某个事件到达时，素材推到了第几秒」
只能靠这张表反查，不能靠算术假设。

**零点必须与会话的 `clock.t0` 相同**，否则与 `events[].at_s` 合不上。各家在 `run_duplex`
里 `clock.arm()` 之后调 `set_origin(clock.t0)`。

**体积**：每块一行。五家都是 `chunk_ms=20`（`161bc52` 把 omni / MOSS / GPT / Gemini
从 100 统一到 20，与豆包同档），21 s 素材约 1,050 行 ≈ 19 KB——与 `raw_events.jsonl`
同一量级，不算负担。逐拍驱动（场景 / 感知线）用的是同一套格式，见
`stream._write_feed_timeline`。
"""

import time
from pathlib import Path


class FeedTimeline:
    """一次会话一个。调用方创建并传进 `run_duplex`，由 provider 在 `clock.arm()` 后设零点。"""

    def __init__(self):
        #: 与 `events[].at_s` 同源的绝对单调时刻。没设之前 `mark()` 静默跳过——
        #: 宁可少记，也不要记出一张对不上事件的表。
        self.origin = None
        self.rows = []

    def set_origin(self, origin):
        """`clock.t0`。必须在 `mark()` 之前调用（各家在 `clock.arm()` 之后立刻调）。"""
        self.origin = origin

    def mark(self, media_ms, kind="audio", now=None):
        """记一行「此刻推了什么」。

        `kind` 分两种，同一个时间轴上的两条流：

        - `audio`：推了一块上行音频，`media_ms` = 这一块的**末尾**素材位置；
        - `frame`：推了一张画面，`media_ms` = 这张帧的**名义素材位置**（`index / fps × 1000`）。

        记帧是为了回答「事件到达时屏幕上是哪一帧」。帧按素材时刻确定性投放，本来也能推出来；
        记下来是为了留**实际推送时刻**（循环调度与网络发送会差几毫秒），不需要再从名义时刻猜。

        **在 push 成功之后调**：记的是服务端收下这一块的时刻。
        """
        if self.origin is None:
            return
        now = time.monotonic() if now is None else now
        self.rows.append((round(now - self.origin, 3), int(media_ms), kind))

    def write(self, dest):
        """落 `feed_timeline.csv`。返回写出的路径。"""
        return write_feed_timeline(self.rows, dest)


def write_feed_timeline(rows, dest):
    """`[(t_s, media_ms, kind), …]` → CSV（带表头）。

    三列都是小整数/短串，1,050 行 ≈ 24 KB；加帧（2 fps × 21 s ≈ 42 行）可忽略。
    `kind` 缺省按 `audio` 写，兼容只有两列的旧调用。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = ["t_s,media_ms,kind"]
    for row in rows:
        if len(row) == 3:
            t_s, media_ms, kind = row
        else:
            t_s, media_ms = row
            kind = "audio"
        lines.append(f"{t_s:.3f},{media_ms},{kind}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


__all__ = ["FeedTimeline", "write_feed_timeline"]
