"""`--no-judge`：两阶段跑批的第一阶段——只跑被测系统、不判分。

**为什么要有它**：一个 run 内「回复 → 判分」是串行的，实测判分占整个 run 墙钟近一半
（上次批 `m2_proactive_gemini_live` 回复 1h41、整 run 3h04）。判分调的是裁判模型，与被测系统
的限流互不相干，那段时间这一家的配额是闲着的。拆开之后回复链连续跑，判分另开进程用
`--re-evaluate` 补（它不重跑 SUT）。

**守四件事**：

1. `no_judge=True` 时**回复照跑、判分一次都不调**（含逐段判分）；
2. 默认（`False`）行为不变：回复与判分都跑；
3. 与 `re_evaluate` **互斥**——语义相反，同时给等于静默空跑；
4. CLI 的 `--no-judge` 真的传到 `run_workflow`（handler 是逐个 dest 读的，漏一行就静默无效，
   本仓库已因同类漏传踩过三次）。
"""

import contextlib
import importlib

import pytest

import bench_cli
from agibot.cli import legacy_main
from agibot.runtime import accounting
from agibot.workflows import scene_response_bench as scene_pkg

# 包里导出了同名函数 `run`，`from pkg import run` 拿到的是函数不是模块
run_mod = importlib.import_module("agibot.workflows.scene_response_bench.run")


def _case():
    return {"case_id": "social_prohibition_01", "subset": "social_prohibition", "case_dir": "x",
            "scenario": "", "expectation": {}, "judge_focus": ""}


@pytest.fixture
def counted(tmp_path, monkeypatch):
    """把摊素材、回复、判分三步换成计数替身，只验证调度，不碰网络与磁盘产物。"""
    from agibot.core.io_utils import dumps_json

    calls = {"replies": 0, "judge": 0, "segments": 0}

    monkeypatch.setattr(run_mod, "import_cases", lambda cases, cases_root, ctx=None: [])
    monkeypatch.setattr(run_mod, "_cases", lambda cases_root, **kwargs: [_case()])

    def fake_replies(*args, **kwargs):
        calls["replies"] += 1
        return {"ran": ["social_prohibition_01"], "skipped": 0, "failed": []}

    def fake_judge(*args, **kwargs):
        calls["judge"] += 1
        return {"ran": [], "skipped": 0, "failed": []}

    def fake_segments(*args, **kwargs):
        calls["segments"] += 1
        return {}

    monkeypatch.setattr(run_mod.driver, "run", fake_replies)
    monkeypatch.setattr(run_mod, "judge", fake_judge)
    monkeypatch.setattr(run_mod, "judge_segments", fake_segments)

    # `run()` 要求 case 集真实存在
    case_dir = tmp_path / "cases" / "social_norm" / "social_prohibition"
    case_dir.mkdir(parents=True)
    (case_dir / "social_prohibition_01.json").write_text(dumps_json({
        "schema_version": "1", "version": "0.0.1", "case_id": "social_prohibition_01",
        "eval_line": "social_norm", "subtask": "social_prohibition", "subset": "social_prohibition",
        "task": "social_norm", "media": {"video": "x.mp4"}, "annotation": {}}),
        encoding="utf-8")
    return calls, tmp_path / "cases"


def test_no_judge_runs_replies_but_never_judges(counted, tmp_path):
    calls, spec = counted
    _, meta = run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm",
                          sut="dashscope_omni", window="autonomous", no_judge=True)

    assert calls["replies"] == 1          # 被测系统照跑
    assert calls["judge"] == 0            # 判分一次都不调
    assert calls["segments"] == 0         # 逐段判分也不调
    assert "no_judge" in str(meta["judge"]["dashscope_omni"])    # run_summary 里看得出是主动跳过


def test_default_still_runs_both(counted, tmp_path):
    calls, spec = counted
    run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm",
                sut="dashscope_omni", window="autonomous")

    assert calls["replies"] == 1
    assert calls["judge"] == 1


def test_no_judge_and_re_evaluate_are_mutually_exclusive(counted, tmp_path):
    """语义相反：同时给等于什么都不做，却会写出一份看起来正常的 run_summary。"""
    calls, spec = counted
    with pytest.raises(ValueError, match="不能同时给"):
        run_mod.run(case_spec=spec, run_dir=tmp_path / "out", task="social_norm",
                    sut="dashscope_omni", window="autonomous", re_evaluate=True, no_judge=True)

    assert calls == {"replies": 0, "judge": 0, "segments": 0}      # 校验在任何花钱动作之前


def test_the_flag_survives_the_cli_handler(monkeypatch, tmp_path):
    """清单加了参数、handler 漏一行，CLI 就**解析成功却静默按默认值跑**——判分照跑，白白占着。"""
    captured = {}
    monkeypatch.setattr(scene_pkg, "run_workflow", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir", lambda *a, **k: tmp_path, raising=True)

    args = bench_cli.build_parser().parse_args(
        ["scene", "--task", "social_norm", "--no-judge"])
    legacy_main._run_scene_response_bench_workflow(args)

    assert captured["no_judge"] is True

    args = bench_cli.build_parser().parse_args(["scene", "--task", "social_norm"])
    legacy_main._run_scene_response_bench_workflow(args)
    assert captured["no_judge"] is False


def test_re_evaluate_survives_the_cli_handler_and_the_old_name_is_gone(monkeypatch, tmp_path):
    """重算开关与感知 / 物品感知线统一叫 `--re-evaluate`（2026-11-30）；旧名 `--re-judge` 已删，不留别名。"""
    captured = {}
    monkeypatch.setattr(scene_pkg, "run_workflow", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir", lambda *a, **k: tmp_path, raising=True)

    args = bench_cli.build_parser().parse_args(
        ["scene", "--task", "social_norm", "--re-evaluate"])
    legacy_main._run_scene_response_bench_workflow(args)
    assert captured["re_evaluate"] is True

    with pytest.raises(SystemExit):
        bench_cli.build_parser().parse_args(["scene", "--task", "social_norm", "--re-judge"])


# ---------------------------------------------------------------------------
# 两阶段接力不能丢阶段 1 的回复记录
# ---------------------------------------------------------------------------
#
# 2026-11-27 批实测：阶段 2 的 `--re-evaluate` 整份重写 `run_summary.json`，`replies` 被写成
# `{"ran": [], "skipped": ...}`，阶段 1 记下的 `failed`（失败场次清单）就没了——报告里再也看不出
# 哪些场次回复失败（omni 的 16 条 1009 就是这样从汇总里消失的）。


def _read_summary(path):
    import json

    return json.loads((path / "_run" / "run_summary.json").read_text(encoding="utf-8"))


def test_re_evaluate_keeps_the_failures_recorded_by_the_reply_stage(counted, tmp_path, monkeypatch):
    calls, spec = counted
    run_dir = tmp_path / "out"

    # 阶段 1：回复阶段记下一条失败
    def stage1_replies(*args, **kwargs):
        calls["replies"] += 1
        return {"ran": [], "skipped": 0,
                "failed": [{"case_id": "social_prohibition_01", "error": "OmniLiveError: 1009"}]}

    # 用 monkeypatch 而不是 `import ... as mod`：包里导出了同名函数 `run`，别名会拿到函数
    monkeypatch.setattr(run_mod.driver, "run", stage1_replies)
    run_mod.run(case_spec=spec, run_dir=run_dir, task="social_norm", sut="dashscope_omni",
                window="autonomous", no_judge=True)
    assert _read_summary(run_dir)["replies"]["dashscope_omni"]["failed"][0]["case_id"] \
        == "social_prohibition_01"

    # 阶段 2：只判分
    run_mod.run(case_spec=spec, run_dir=run_dir, task="social_norm", sut="dashscope_omni",
                window="autonomous", re_evaluate=True)
    kept = _read_summary(run_dir)["replies"]["dashscope_omni"]

    assert kept["failed"][0]["case_id"] == "social_prohibition_01"     # 失败清单还在
    assert kept["preserved_by_re_judge"] is True                       # 看得出是沿用的（落盘键名未随开关改名）
    assert calls["replies"] == 1                                       # 阶段 2 没重跑被测系统


def test_re_evaluate_without_a_previous_summary_still_records_skipped(counted, tmp_path):
    """老用法：没有阶段 1 的记录（直接对旧批 --re-evaluate）——行为与改前一致。"""
    calls, spec = counted
    run_dir = tmp_path / "out"
    run_mod.run(case_spec=spec, run_dir=run_dir, task="social_norm", sut="dashscope_omni",
                window="autonomous", re_evaluate=True)

    rec = _read_summary(run_dir)["replies"]["dashscope_omni"]
    assert rec == {"ran": [], "skipped": "re_evaluate：不重跑 SUT"}
    assert calls["replies"] == 0


def test_a_previous_summary_with_only_skipped_is_not_treated_as_a_record(counted, tmp_path):
    """上一次也是 re-evaluate 写下的 `skipped`：它不是真实的回复记录，不该被当成「保留」。"""
    calls, spec = counted
    run_dir = tmp_path / "out"
    run_mod.run(case_spec=spec, run_dir=run_dir, task="social_norm", sut="dashscope_omni",
                window="autonomous", re_evaluate=True)
    run_mod.run(case_spec=spec, run_dir=run_dir, task="social_norm", sut="dashscope_omni",
                window="autonomous", re_evaluate=True)

    rec = _read_summary(run_dir)["replies"]["dashscope_omni"]
    assert "preserved_by_re_judge" not in rec
    assert rec["skipped"].startswith("re_evaluate")
