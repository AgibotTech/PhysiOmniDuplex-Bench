"""按轮次分段的待播缓冲：取消时只丢**被取消那一轮**的音频。

**它替代的是什么**：原来的 `pending` 是一个裸 `bytearray`，取消时只有「全清」与「不清」
两种做法，两边都错：

- **不清**：服务端一次推完、客户端按墙钟重放，取消那一刻缓冲里积着几百毫秒到几秒的已收
  未播音频。不清就会继续写进 `output.wav`——实测 omni 97/159、GPT 54/280 的取消如此，
  中位 1.3 s，最长 3.9 s。
- **全清**：缓冲里**混着上一轮的音频**——上一轮正常说完、尾巴还在播时用户开口，服务端取消
  的是新一轮，全清会把上一轮那段没被要求停止的语音一并抹掉。实测 omni 10 个、GPT 14 个
  case 如此，中位 4.2 s / 7.8 s，最长 23.4 s。

**现状（2026-11-27）**：五家都用这个类。omni / GPT / gemini 的音频块自带 `response_id`，
按 id 归属；豆包 / MOSS 的音频块不带 id，归属按「`output_audio.started` 开的那一段」推出来
（顺序即归属，见各自 `_drain` 的模块注释）。**两种都要能按轮丢**，否则取消语义五家不齐。

**它不改变写游标**：`take()` / `take_ex()` 仍然是从头部按字节取，取不足就由调用方补静音。
取消只是把「某一轮的段」从队列里摘掉，其余段的位置不变——这正是「清空缓冲」在时间轴上的
效果，不做任何音频搬移。
"""


class PendingAudio:
    """`[(response_id, bytearray), ...]`，头部先播。

    一个 `response_id` 可以有多段（`response.done` 之后再来的同一轮音频不该发生，
    但拆开存不影响正确性）。
    """

    def __init__(self):
        self._segments = []
        #: 被取消时丢弃的累计字节数（与 `dropped` 分开：那个是「收尾裁掉/没播完」）
        self.discarded = 0

    # ---------------------------------------------------------------- 写入

    def add(self, piece, response_id=""):
        """追加一块音频；`response_id` 为空时归到「无名段」，只能被全清带走。"""
        if not piece:
            return
        rid = response_id or ""
        if self._segments and self._segments[-1][0] == rid:
            self._segments[-1][1].extend(piece)
            return
        self._segments.append((rid, bytearray(piece)))

    # ---------------------------------------------------------------- 读出

    def take(self, size):
        """从头部取至多 `size` 字节。跨段拼接；取到多少返回多少（不足由调用方补静音）。"""
        return self.take_ex(size)[0]

    def take_ex(self, size):
        """同 `take`，另外报出这`size`字节分别来自哪一轮：`(bytes, [(turn, nbytes), ...])`。

        写游标要同时回答两件事——这一拍播了多久、播的是谁。只给字节数时，「取消后该轮
        再没播出任何一拍」与「别的轮尾巴被一起删了」是同一个数字，验收无从下手。
        `owners` 按播放顺序，同一轮在一次取用里只可能出现一次（段是连续存的）。
        """
        out = bytearray()
        owners = []
        while self._segments and len(out) < size:
            turn, data = self._segments[0]
            want = size - len(out)
            if len(data) <= want:
                out.extend(data)
                owners.append((turn, len(data)))
                self._segments.pop(0)
            else:
                out.extend(data[:want])
                owners.append((turn, want))
                del data[:want]
        return bytes(out), owners

    # ---------------------------------------------------------------- 丢弃

    def drop_turn(self, response_id):
        """丢掉某一轮的全部待播音频，返回丢掉的字节数。其余段保持原位。

        **只按 id 匹配，不做时间近似**：上一轮的段 id 不同，原样保留——那是它正常说完、
        还没播完的尾巴，取消新一轮不该动它。
        """
        if not response_id:
            return 0
        keep, dropped = [], 0
        for rid, data in self._segments:
            if rid == response_id:
                dropped += len(data)
            else:
                keep.append((rid, data))
        self._segments = keep
        self.discarded += dropped
        return dropped

    def clear(self):
        """全清（收尾用）。返回字节数。"""
        total = sum(len(data) for _, data in self._segments)
        self._segments = []
        return total

    # ---------------------------------------------------------------- 查询

    def __len__(self):
        return sum(len(data) for _, data in self._segments)

    def __bool__(self):
        return bool(self._segments)

    def turns(self):
        """当前在缓冲里的 `response_id`（按出现顺序，去重）。诊断用。"""
        out = []
        for rid, data in self._segments:
            if data and rid not in out:
                out.append(rid)
        return out


__all__ = ["PendingAudio"]
