"""`--retry-transient`：瞬态失败当场重试，确定性失败立刻记下。

**为什么要有它**：2026-11-27 批 omni 的 `m2_social` 约一半场次在建连阶段被
`1007 Allocated quota exceeded` 拒绝，成功与失败交替出现（最长连续失败 7 场，之后又成功）。
不重试就只能等整批跑完再补跑，而补跑用同样的节奏还会再撞一半——每轮只补回余下的一半。
重试带退避（默认 20 s，落在 DashScope 的分钟级窗口之外）能当场把这一类收掉。

守五件事：

1. **只重试瞬态**：`1007` 配额/限流、`ConnectionReset`、`gaierror`、`TimeoutError`、`1006`；
2. **确定性失败不重试**：`1009` 帧上限、鉴权错——重试只是把同一条错再犯一遍，还把这一场的时间赔进去；
3. **默认 0 = 不重试**，改前行为不变（这一点必须钉住：默认重试会把「这家真的不行」拖成五倍时长）；
4. **退避是线性的**：第 n 次等 n 倍，可以用时间预算估出总耗时；
5. **CLI 的开关真的传到 workflow**（handler 逐个 dest 读，漏一行就静默按默认跑，本仓库踩过三次）。
"""

import contextlib
import importlib

import pytest

import bench_cli
from agibot.cli import legacy_main
from agibot.runtime import accounting
from agibot.workflows import scene_response_bench as scene_pkg

run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")
driver = run_mod.driver


# ---------------------------------------------------------------------------
# 分类：哪些失败值得再跑一次
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("message", [
    "OmniLiveError: 连接已关闭: {'code': 1007, 'reason': 'Allocated quota exceeded'}",
    "ConnectionResetError: [Errno 54] Connection reset by peer",
    "gaierror: [Errno 8] nodename nor servname provided, or not known",
    "TimeoutError: ",
    "ConnectionClosedError: code = 1006 (abnormal closure)",
])
def test_transient_failures_are_retryable(message):
    assert driver.transient_error(RuntimeError(message)) is True


@pytest.mark.parametrize("message", [
    "OmniLiveError: 连接已关闭: {'code': 1009, 'reason': 'Max frame length of 262144 has been exceeded.'}",
    "AuthenticationError: invalid_api_key",
    "GptRealtimeError: status_code 401",
])
def test_deterministic_failures_are_never_retried(message):
    """`1009` 换不了素材就永远失败，鉴权错也一样——重试只赔时间。"""
    assert driver.transient_error(RuntimeError(message)) is False


def test_an_unrelated_error_is_not_retried():
    """没见过的错误不猜。宁可记下来人工看，也别把一场跑三遍。"""
    assert driver.transient_error(ValueError("case 缺少 input.wav")) is False


# ---------------------------------------------------------------------------
# 重试循环
# ---------------------------------------------------------------------------


class _Beat:
    def __init__(self, text=""):
        self.text = text


class _State:
    def __init__(self):
        self.beats = [_Beat()]
        self.frame_sent = []
        self.feed_error = None


def _case(case_id="social_prohibition_01"):
    return {"case_id": case_id, "subset": "social_prohibition", "case_dir": "x",
            "scenario": "", "expectation": {}, "judge_focus": ""}


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    """把 `run_case` 换成按脚本抛错/成功的替身；退避被记账而不是真睡。"""
    calls = {"n": 0, "sleeps": []}

    monkeypatch.setattr(driver, "replies_of", lambda case_out: {}, raising=False)
    monkeypatch.setattr(driver.time, "sleep", lambda s: calls["sleeps"].append(s))

    def make(*outcomes):
        """outcomes 里的每一项：异常（抛）或 None（成功）。`run_case` 是 async，替身也要是。"""
        async def fake_run_case(*args, **kwargs):
            index = calls["n"]
            calls["n"] += 1
            outcome = outcomes[min(index, len(outcomes) - 1)]
            if outcome is not None:
                raise outcome
            return _State(), True, {}
        return fake_run_case

    calls["make"] = make

    def install(*outcomes):
        """装上替身。**必须走 monkeypatch**：直接赋 `driver.run_case` 会漏给后面的测试，
        让它们拿一个空的 `run_case` 跑（`test_sequence_final_settle` 就这么静默失败过）。"""
        monkeypatch.setattr(driver, "run_case", make(*outcomes))

    calls["install"] = install
    return calls, tmp_path


def _run(calls, out, **kwargs):
    return driver.run([_case()], out, sut="dashscope_omni", model="m", system="s",
                      beat_ms=500, chunk_ms=20, fps=2.0, window="autonomous",
                      **kwargs)


def test_a_transient_failure_is_retried_and_can_succeed(scripted, tmp_path):
    calls, _ = scripted
    quota = RuntimeError("OmniLiveError: 1007 Allocated quota exceeded")
    calls["install"](quota, None)

    result = _run(calls, tmp_path / "out", retry_transient=2, retry_backoff_s=5)

    assert [item["case_id"] for item in result["ran"]] == ["social_prohibition_01"]
    assert result["failed"] == []
    assert calls["n"] == 2                       # 失败一次、成功一次
    assert calls["sleeps"] == [5]                # 第一次重试前等 1×5 s


def test_backoff_grows_linearly(scripted, tmp_path):
    """第 n 次重试等 n 倍：短时间内爆发失败时，间隔要跟着拉长才躲得开分钟级窗口。"""
    calls, _ = scripted
    quota = RuntimeError("1007 Allocated quota exceeded")
    calls["install"](quota, quota, None)

    _run(calls, tmp_path / "out", retry_transient=2, retry_backoff_s=20)

    assert calls["sleeps"] == [20, 40]


def test_default_is_no_retry(scripted, tmp_path):
    """默认 0：改前行为不变。默认重试会把「这家真的不行」拖成五倍时长。"""
    calls, _ = scripted
    calls["install"](RuntimeError("1007 Allocated quota exceeded"))

    result = _run(calls, tmp_path / "out")

    assert calls["n"] == 1
    assert calls["sleeps"] == []
    assert len(result["failed"]) == 1


def test_a_deterministic_failure_is_not_retried_even_when_retry_is_on(scripted, tmp_path):
    calls, _ = scripted
    calls["install"](
        RuntimeError("1009 Max frame length of 262144 has been exceeded."))

    result = _run(calls, tmp_path / "out", retry_transient=3)

    assert calls["n"] == 1                       # 一次都不多试
    assert calls["sleeps"] == []
    assert "1009" in result["failed"][0]["error"]


def test_exhausted_retries_record_how_many_attempts(scripted, tmp_path):
    """试满仍失败：记下试了几次，读的人才知道这不是「一次没跑通」。"""
    calls, _ = scripted
    calls["install"](RuntimeError("1007 Allocated quota exceeded"))

    result = _run(calls, tmp_path / "out", retry_transient=2, retry_backoff_s=1)

    assert calls["n"] == 3                       # 首跑 + 2 次重试
    assert result["failed"][0]["attempts"] == 3


def test_a_first_try_success_records_no_attempts_key(scripted, tmp_path):
    """一次就成的场次多一个 `attempts` 字段只会让读的人以为它重试过。"""
    calls, _ = scripted
    calls["install"](None)

    result = _run(calls, tmp_path / "out", retry_transient=2)

    assert "attempts" not in result["ran"][0]


# ---------------------------------------------------------------------------
# CLI 接线
# ---------------------------------------------------------------------------


def test_the_flags_survive_the_cli_handler(monkeypatch, tmp_path):
    """清单加了参数、handler 漏一行，CLI 会解析成功却静默按 0 次重试跑——成片失败还看不出来。"""
    captured = {}
    monkeypatch.setattr(scene_pkg, "run_workflow", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir", lambda *a, **k: tmp_path, raising=True)

    args = bench_cli.build_parser().parse_args(
        ["scene", "--task", "social_norm", "--retry-transient", "3", "--retry-backoff-s", "15"])
    legacy_main._run_scene_response_bench_workflow(args)

    assert captured["retry_transient"] == 3
    assert captured["retry_backoff_s"] == 15.0

    args = bench_cli.build_parser().parse_args(["scene", "--task", "social_norm"])
    legacy_main._run_scene_response_bench_workflow(args)
    assert captured["retry_transient"] == 0      # 默认关
    assert captured["retry_backoff_s"] is None   # None = 用 driver 的 20 s
