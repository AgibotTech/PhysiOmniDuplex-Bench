"""模式 2 的第一段回应宽限（`first_response_s`）。

**为什么要它**：2026-11-27 查出的一条真实丢数据路径。原来的收口只看 `quiet_ms=700` /
`pending_s=3`，实测 omni / gpt 在 cue 结束 **0.7 s** 就关会话，gemini / moss 约 3.2–3.7 s。
cue 本身长 2.48 s，模型完全可能听完再组织语言——晚于窗口的那段回应**不留任何痕迹**，
事后读成「它没回答」。

守四件事：

1. 没见到生成时**确实等**到宽限用尽；
2. 一旦见到生成**立刻**退出等待（不多等）；
3. 只影响模式 2 的指纹（模式 1 的 `settle_policy` 一个字都不能变，否则整批 m1 判过期）；
4. 宽限值进指纹——两批不能长得一样。
"""

import asyncio
import importlib

import pytest

from agibot.workflows._shared.realtime_session import stream
from agibot.workflows.scene_response_bench import driver

run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")


class _Session:
    """最小会话替身：`push_audio` 记数，`settle` 立刻返回。"""

    def __init__(self, generating_after_s=None):
        self.pushed = 0
        self.generating = False
        self._generating = False
        self._after = generating_after_s
        self._t0 = asyncio.get_event_loop().time()
        self.last_settle = None

    async def push_audio(self, pcm):
        self.pushed += 1
        if self._after is not None:
            import time
            if time.monotonic() - self._t0 >= self._after:
                # 两个名字都置：`_is_generating` 先看公开的 `generating`，取不到才退回
                # `_generating`。替身只设一个会让「早退」那条路径永远走不到。
                self.generating = self._generating = True

    async def settle(self, **kwargs):
        self.last_settle = dict(kwargs)
        return "", False


def test_the_grace_waits_when_nothing_is_generating():
    session = _Session()

    async def go():
        return await stream.settle_with_silence(session, chunk_ms=20, first_response_s=0.3)

    asyncio.run(go())
    # 宽限期间也在推静音：0.3 s / 20 ms ≈ 15 次
    assert session.pushed >= 10


def test_the_grace_exits_as_soon_as_generation_starts():
    session = _Session(generating_after_s=0.05)

    async def go():
        import time
        t0 = time.monotonic()
        await stream.settle_with_silence(session, chunk_ms=20, first_response_s=3.0)
        return time.monotonic() - t0

    assert asyncio.run(go()) < 1.0          # 3 s 的宽限，见到生成就该早退


def test_no_grace_means_the_old_behaviour():
    session = _Session()

    async def go():
        import time
        t0 = time.monotonic()
        await stream.settle_with_silence(session, chunk_ms=20)
        return time.monotonic() - t0

    assert asyncio.run(go()) < 0.3          # 不传就不等


def test_the_policy_string_only_changes_for_cue_mode():
    """模式 1 的 `settle_policy` 一个字都不能变：变了整批 m1 会被判成过期而重跑。"""
    assert driver.settle_policy_for("none") == driver.SETTLE_POLICY
    assert "first_response_s" not in driver.settle_policy_for("none")
    assert "first_response_s=5" in driver.settle_policy_for("audio")


def test_the_fingerprint_carries_the_grace_for_mode_two():
    base = dict(model="m", system="s", beat_ms=1500, chunk_ms=20, fps=2.0,
                window="autonomous", channel="session")
    m1 = driver.fingerprint(cue_mode="none", **base)
    m2 = driver.fingerprint(cue_mode="audio", **base)

    assert "first_response_s" not in m1["settle_policy"]
    assert "first_response_s=5" in m2["settle_policy"]
    # 其余键必须一致，否则两批会因为一个无关字段整体不可比
    skip = ("settle_policy", "cue_mode", "cue_sha256")   # cue 只影响这两项与提示音哈希
    assert {k: v for k, v in m1.items() if k not in skip} == \
           {k: v for k, v in m2.items() if k not in skip}


def test_the_grace_is_inside_the_settle_policy_resume_key():
    """`settle_policy` 已在 `_RESUME_KEYS` 里：宽限改了会触发重跑，不会静默混用。"""
    assert "settle_policy" in driver._RESUME_KEYS


# ---------------------------------------------------------------------------
# 五家同构：`generating` 是统一的「已经开口了」信号；`_settle` 原样转发宽限
# ---------------------------------------------------------------------------


def test_all_five_streams_expose_the_same_generating_signal():
    """收口宽限靠它判断「已经开口了，不用再等」。五家必须同名同义——
    少一家就会退化成「每场都等满 5 s」（MOSS 原来就是，它没有 `response.created`）。"""
    from agibot.workflows._shared.realtime_session import (
        doubao_stream,
        gemini_stream,
        gpt_realtime_stream,
        moss_stream,
        omni_stream,
    )

    for module, cls in ((omni_stream, "OmniStreamSession"),
                        (gpt_realtime_stream, "GptRealtimeStreamSession"),
                        (doubao_stream, "DoubaoStreamSession"),
                        (gemini_stream, "GeminiStreamSession")):
        assert isinstance(getattr(getattr(module, cls), "generating", None), property), cls

    # MOSS 用 `_active_runs`（`response.audio.started` 起、`response.ended` 止）
    session = moss_stream.MossStreamSession.__new__(moss_stream.MossStreamSession)
    session._active_runs = set()
    assert session.generating is False
    session._active_runs = {"run_1"}
    assert session.generating is True


def test_settle_forwards_the_grace_untouched(monkeypatch):
    captured = {}

    async def fake_settle(session, **kwargs):
        captured.update(kwargs)
        return "", False

    monkeypatch.setattr(stream, "settle_with_silence", fake_settle)
    asyncio.run(driver._settle(object(), None, "autonomous", 20, first_response_s=5.0))

    assert captured["first_response_s"] == 5.0
    assert captured["push_silence"] is True
