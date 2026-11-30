"""`--retry-underrun`：欠载一场重跑一次，但**只重跑、不改口径**。

**要守住的四条**：

1. 判据只看到达节奏（`playback.max_continuous_s`），**不看模型说了什么**——
   否则就成了「答得不好就重跑」的选择偏差；
2. 默认关闭（`retry_underrun=0`），不改变既有批次的任何行为；
3. 首跑产物**留档**在 `_attempt1/`，重跑不覆盖它——时序类指标要从首跑读；
4. 重跑本身失败时，首跑的 `output.wav` 必须能恢复，不能把这一场记成失败。
"""

import json
from pathlib import Path

import pytest

CLEAN = {"underrun_s": 0.06, "max_continuous_s": 0.06, "episodes": 1, "warn_s": 0.3}
SLOW = {"underrun_s": 11.67, "max_continuous_s": 1.86, "episodes": 14, "warn_s": 0.3}
SLOWER = {"underrun_s": 18.2, "max_continuous_s": 3.4, "episodes": 20, "warn_s": 0.3}


class _Scripted:
    """替身 SUT：按脚本回放 `playback`，并像真实现那样写出 `output.wav` 与 `run.json`。

    `default_flush` 模拟该家默认值：真实现会把 `flush_s=None` 解析成默认再写进指纹，
    续跑判据比的就是这个**落地后的值**，不是 CLI 原值。
    """

    def __init__(self, series, *, fail_at=None, default_flush=8.0):
        self.series = list(series)
        self.fail_at = fail_at
        self.default_flush = default_flush
        self.calls = 0
        self.flushes = []

    def __call__(self, case_dir, **kwargs):
        self.calls += 1
        flush = kwargs.get("flush_s")
        self.flushes.append(flush)
        if self.fail_at == self.calls:
            raise RuntimeError("boom")
        playback = self.series[min(self.calls - 1, len(self.series) - 1)]
        case_dir = Path(case_dir)
        # 每轮内容不同，测试才能断言「盘上留下的是第几次」
        (case_dir / "output.wav").write_bytes(b"RIFF" + bytes([self.calls]) * 32)
        meta = {"sut": "dashscope_duplex", "output_duration_s": 16.0, "text": "",
                "playback": playback,
                # `pending_policy` 是续跑的**必填**键（见 `run.py` 的 `_REQUIRED_SESSION_KEYS`）：
                # 假产物也要写，否则「缺键 = 旧代码」的保护会把这里全部拦成需要重跑
                "session": {"flush_s": (self.default_flush if flush is None else flush),
                            "pending_policy": "per_turn"}}
        (case_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        return meta


def _cases(tmp_path):
    case = tmp_path / "001_cases" / "timing" / "dq_001"
    case.mkdir(parents=True, exist_ok=True)
    (case / "input.wav").write_bytes(b"RIFF" + b"\0" * 32)
    return [{"case_id": "timing/dq_001", "case_dir": str(case), "subset": "timing"}]


def _run(tmp_path, monkeypatch, scripted, **kwargs):
    from agibot.workflows.full_duplex_bench import sut
    from agibot.workflows.full_duplex_bench.run import run_sut

    monkeypatch.setattr(sut, "run_dashscope_duplex", scripted, raising=True)
    return run_sut(_cases(tmp_path), kind="dashscope_duplex", **kwargs)


def test_clean_playback_is_not_retried(tmp_path, monkeypatch):
    scripted = _Scripted([CLEAN])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 1
    assert result["retried"] == []
    case_dir = _case_dir(tmp_path)
    assert "retry" not in json.loads((case_dir / "run.json").read_text())
    assert not (case_dir / "_attempt1").exists()


def test_default_is_off(tmp_path, monkeypatch):
    """不给这个开关时，欠载也不重跑——默认行为与改动前一致。"""
    scripted = _Scripted([SLOW])
    result = _run(tmp_path, monkeypatch, scripted)

    assert scripted.calls == 1
    assert result["retried"] == []
    assert "retry" not in json.loads((_case_dir(tmp_path) / "run.json").read_text())


def test_zero_is_explicitly_off(tmp_path, monkeypatch):
    scripted = _Scripted([SLOW])
    _run(tmp_path, monkeypatch, scripted, retry_underrun=0)

    assert scripted.calls == 1


def test_slow_then_clean_retries_once_and_keeps_the_first_attempt(tmp_path, monkeypatch):
    scripted = _Scripted([SLOW, CLEAN])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 2
    case_dir = _case_dir(tmp_path)

    # 盘上留下的是重跑那一次
    assert (case_dir / "output.wav").read_bytes()[4] == 2
    payload = json.loads((case_dir / "run.json").read_text())
    assert payload["retry"]["attempts"] == 2
    assert payload["retry"]["recovered"] is True
    assert payload["retry"]["history"][0]["max_continuous_s"] == SLOW["max_continuous_s"]

    # 首跑留档：报告要按「时序读首跑、内容读重跑」分开取
    stashed = json.loads((case_dir / "_attempt1" / "run.json").read_text())
    assert stashed["playback"] == SLOW
    assert (case_dir / "_attempt1" / "output.wav").read_bytes()[4] == 1

    assert result["retried"][0]["case_id"] == "timing/dq_001"
    assert result["retried"][0]["recovered"] is True


def test_still_slow_after_retry_is_reported_not_retried_again(tmp_path, monkeypatch):
    scripted = _Scripted([SLOW, SLOWER])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 2                      # 上限 1 次，不会再跑第三次
    payload = json.loads((_case_dir(tmp_path) / "run.json").read_text())
    assert payload["retry"]["attempts"] == 2
    assert payload["retry"]["recovered"] is False
    assert result["retried"][0]["recovered"] is False


def test_budget_of_two_allows_two_retries(tmp_path, monkeypatch):
    scripted = _Scripted([SLOW, SLOWER, CLEAN])
    _run(tmp_path, monkeypatch, scripted, retry_underrun=2)

    assert scripted.calls == 3
    payload = json.loads((_case_dir(tmp_path) / "run.json").read_text())
    assert payload["retry"]["attempts"] == 3
    assert payload["retry"]["recovered"] is True
    assert [item["max_continuous_s"] for item in payload["retry"]["history"]] == [
        SLOW["max_continuous_s"], SLOWER["max_continuous_s"], CLEAN["max_continuous_s"]]


def test_missing_playback_is_not_a_reason_to_retry(tmp_path, monkeypatch):
    """没测过欠载（`playback=None`）不等于欠载——与 `playback.unreliable()` 同一个口径。"""
    scripted = _Scripted([None])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 1
    assert result["retried"] == []


def test_lead_and_empty_turns_do_not_trigger_a_retry(tmp_path, monkeypatch):
    """首包等待与空取消轮不是「服务端吐得比实时慢」：重跑一次也不会变。

    新口径下它们进 `lead_s` / `empty_turns`，不进 `max_continuous_s`——所以不会触发重跑，
    也就不会把「模型起轮又取消」这一现象洗掉。
    """
    lead_only = {"underrun_s": 0.0, "max_continuous_s": 0.0, "episodes": 0,
                 "lead_s": 3.5, "lead_max_s": 3.5, "empty_turns": 6,
                 "warn_s": 0.3, "basis": "mid_turn_gap"}
    scripted = _Scripted([lead_only])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 1
    assert result["retried"] == []


def test_mid_turn_gap_still_triggers_a_retry(tmp_path, monkeypatch):
    """真中途空洞照旧重跑——新口径只是把首包/空轮排除，不是把重跑关掉。"""
    mid_gap = dict(SLOW, basis="mid_turn_gap", lead_s=0.8, empty_turns=0)
    scripted = _Scripted([mid_gap, CLEAN])
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 2
    payload = json.loads((_case_dir(tmp_path) / "run.json").read_text())
    assert payload["retry"]["history"][0]["lead_s"] == 0.8
    assert payload["retry"]["history"][0]["empty_turns"] == 0


def test_failed_retry_restores_the_first_attempt_and_does_not_fail_the_case(tmp_path, monkeypatch):
    scripted = _Scripted([SLOW, CLEAN], fail_at=2)
    result = _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.calls == 2
    assert result["failed"] == []                   # 首跑是可用的，不能整条记失败
    case_dir = _case_dir(tmp_path)
    assert (case_dir / "output.wav").read_bytes()[4] == 1     # 已恢复成首跑
    payload = json.loads((case_dir / "run.json").read_text())
    assert payload["playback"] == SLOW
    assert "boom" in payload["retry"]["error"]
    assert payload["retry"]["recovered"] is False


def test_retry_is_idempotent_on_resume(tmp_path, monkeypatch):
    """重跑过一次的样本已经是可用产物，第二次 `run_sut` 不该再跑模型。"""
    first = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, first, retry_underrun=1)
    assert first.calls == 2

    second = _Scripted([CLEAN])
    result = _run(tmp_path, monkeypatch, second, retry_underrun=1)
    assert second.calls == 0
    assert result["ran"] == []


def test_retry_uses_a_larger_flush(tmp_path, monkeypatch):
    """重跑那一次放大收尾窗口：8 s 会把「起轮晚、一轮说 18 s」的场次硬切在 `total_ticks` 上。

    首跑必须是 `None`（= 该家默认）：正常场不能因为加了重跑能力就多拿窗口，
    否则 `underrun_s` 的统计区间整批都变了。
    """
    from agibot.workflows.full_duplex_bench.run import RETRY_FLUSH_S

    scripted = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    assert scripted.flushes == [None, RETRY_FLUSH_S]


def test_explicit_larger_flush_is_kept(tmp_path, monkeypatch):
    """CLI 显式给了更大的窗口就尊重它——合成一个值，而不是写死。"""
    scripted = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, scripted, retry_underrun=1, flush_s=30.0)

    assert scripted.flushes == [30.0, 30.0]


def test_retry_records_the_flush_it_used(tmp_path, monkeypatch):
    """两次的窗口不同，不记下来 `underrun_s` 就没法比：统计区间变了。"""
    scripted = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, scripted, retry_underrun=1)

    payload = json.loads((_case_dir(tmp_path) / "run.json").read_text())
    history = payload["retry"]["history"]
    assert history[0]["flush_s"] is None            # 首跑：没显式指定，用该家默认
    assert history[1]["flush_s"] == 20.0            # 重跑：RETRY_FLUSH_S
    assert payload["session"]["flush_s"] == 20.0


def test_retried_product_is_not_rerun_on_resume(tmp_path, monkeypatch):
    """重跑过的产物刻意用了更大的窗口。

    续跑若拿首跑的默认 8 s 去比指纹，会把它判成「配置变了」而重跑——重跑也就白做了。
    """
    first = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, first, retry_underrun=1)
    assert first.calls == 2

    second = _Scripted([CLEAN])
    result = _run(tmp_path, monkeypatch, second, retry_underrun=1)
    assert second.calls == 0
    assert result["ran"] == []


def test_explicit_flush_change_still_forces_a_rerun(tmp_path, monkeypatch):
    """但人显式改了 `--flush-s` 就该重跑——那不是重跑留下的窗口，是新的配置。"""
    first = _Scripted([SLOW, CLEAN])
    _run(tmp_path, monkeypatch, first, retry_underrun=1)
    assert first.calls == 2

    second = _Scripted([CLEAN])
    result = _run(tmp_path, monkeypatch, second, retry_underrun=1, flush_s=5.0)
    assert second.calls == 1
    assert result["restaled"][0]["changed"] == ["flush_s"]


def _case_dir(tmp_path):
    return tmp_path / "001_cases" / "timing" / "dq_001"


def test_cli_flag_reaches_the_workflow(monkeypatch, tmp_path):
    """清单加了参数、handler 漏一行，CLI 就**静默按默认值跑**。

    这个 bug 真的发生过：第一版只改了 `capability.json` 与 `run()`，`legacy_main` 的
    handler 是逐个 dest 读的，没列 `retry_underrun`，于是 `--retry-underrun 1` 解析成功、
    实际按 0 执行（首批复验就是这么白跑的）。所以这条测试盯的是**接线**，不是逻辑。
    """
    import contextlib

    import bench_cli
    from agibot.cli import legacy_main
    from agibot.runtime import accounting
    from agibot.workflows import full_duplex_bench as fdb

    captured = {}

    def fake_run_workflow(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(fdb, "run_workflow", fake_run_workflow, raising=True)
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir",
                        lambda *a, **k: tmp_path, raising=True)

    args = bench_cli.build_parser().parse_args(
        ["fdb", "--case-spec", "data/cases/fdb", "--sut", "gemini_live",
         "--retry-underrun", "2"])
    legacy_main._run_full_duplex_bench_workflow(args)

    assert captured["retry_underrun"] == 2
    assert captured["sut_kind"] == "gemini_live"
