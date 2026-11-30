"""`PendingAudio`：取消时只丢被取消那一轮，保留上一轮还没播完的尾巴。

三条守则，每条对应一种会静默出错的写法：

1. **按 id 丢，不按时间丢**。上一轮的段 id 不同，原样保留——那是它正常说完、还没播完的
   尾巴。实测 omni 10 个 / GPT 14 个 case 的取消属于这种（中位 4.2 s / 7.8 s，最长 23.4 s），
   一刀切 `clear()` 会把它们一并抹掉。
2. **取出跨段拼接**。写游标每拍要固定字节数，段边界不能变成静音。
3. **`drop_turn("")` 是空操作**。缺 id 的段只能被 `clear()` 带走——不能让「不知道 id」
   变成「丢掉所有没 id 的」。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agibot.providers.pending import PendingAudio  # noqa: E402


def test_add_merges_same_turn_and_keeps_order():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    buf.add(b"bb", "t1")
    buf.add(b"cc", "t2")
    assert buf.turns() == ["t1", "t2"]
    assert len(buf) == 6


def test_take_spans_segments():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    buf.add(b"bb", "t2")
    assert buf.take(3) == b"aab"
    assert buf.take(3) == b"b"
    assert len(buf) == 0


def test_take_returns_short_when_buffer_runs_out():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    assert buf.take(10) == b"aa"


def test_drop_turn_only_removes_that_turn():
    """核心用例：取消 t2，t1 的尾巴必须留着。"""
    buf = PendingAudio()
    buf.add(b"1111", "t1")
    buf.add(b"2222", "t2")
    assert buf.drop_turn("t2") == 4
    assert buf.take(10) == b"1111", "上一轮正常说完、还没播完的尾巴被误删了"


def test_drop_turn_keeps_other_turns_positionally():
    """丢掉中间那一段，前后两段的播放顺序不变。"""
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    buf.add(b"bb", "t2")
    buf.add(b"cc", "t3")
    buf.drop_turn("t2")
    assert buf.take(10) == b"aacc"


def test_drop_turn_with_empty_id_is_a_noop():
    """不知道 id 时不能顺手把「无名段」全丢了。"""
    buf = PendingAudio()
    buf.add(b"aa", "")
    assert buf.drop_turn("") == 0
    assert buf.take(10) == b"aa"


def test_discarded_accumulates_across_cancels():
    buf = PendingAudio()
    buf.add(b"1111", "t1")
    buf.drop_turn("t1")
    buf.add(b"222222", "t2")
    buf.drop_turn("t2")
    assert buf.discarded == 10


def test_clear_removes_everything_and_reports_bytes():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    buf.add(b"bbb", "t2")
    assert buf.clear() == 5
    assert not buf
    assert buf.take(10) == b""


# ---------------------------------------------------------------- take_ex
#
# 写游标要同时知道「取到了什么」和「这一段是谁说的」：取消后要能验收「该轮再没播出任何
# 一拍、别的轮尾巴还在」，只靠总字节数分不出来。`take` 保留原语义，行为必须与 `take_ex`
# 的第一项完全一致，否则老调用方（以及不关心归属的路径）会读到另一条通道的数。


def test_take_ex_reports_each_turn_it_spliced():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    buf.add(b"bbbb", "t2")
    piece, owners = buf.take_ex(3)
    assert piece == b"aab"
    assert owners == [("t1", 2), ("t2", 1)]


def test_take_ex_on_empty_buffer_is_empty():
    assert PendingAudio().take_ex(10) == (b"", [])


def test_take_ex_never_reports_more_bytes_than_it_returned():
    buf = PendingAudio()
    buf.add(b"aa", "t1")
    piece, owners = buf.take_ex(10)
    assert piece == b"aa"
    assert sum(count for _, count in owners) == len(piece)


def test_take_ex_agrees_with_take():
    def _filled():
        buf = PendingAudio()
        buf.add(b"aaa", "t1")
        buf.add(b"bbb", "t2")
        return buf

    assert _filled().take(4) == b"aaab"
    assert _filled().take_ex(4)[0] == b"aaab"


def test_take_ex_keeps_unnamed_segments_named_empty():
    """缺 id 的段照样报出来（`""`），调用方才能把它记成「未归属」而不是并进别人。"""
    buf = PendingAudio()
    buf.add(b"aa", "")
    piece, owners = buf.take_ex(10)
    assert piece == b"aa"
    assert owners == [("", 2)]
