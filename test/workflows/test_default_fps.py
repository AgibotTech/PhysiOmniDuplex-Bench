"""`--fps` 缺省时**逐家解析**：Gemini 1 FPS，其余 2 FPS。

依据是厂商文档三处都写明「服务端按 1 FPS 处理视频帧，再高也没用」
（Gemini Live 官方文档）。按 2 fps 推等于一半被服务端丢掉，
白付一半 video token 与上行带宽。

**为什么默认值必须写成 `None` 而不是直接写 2.0**：只有 `None` 才分得清「CLI 没指定」与
「人显式指定了 2.0」。写死 2.0 的话，`--fps 2` 与不写 `--fps` 长得一样，逐家默认就无从生效。
"""

import inspect
import json
from pathlib import Path

import pytest

from agibot.workflows._shared.realtime_session.session_factory import default_fps


def test_gemini_defaults_to_one_fps():
    assert default_fps("gemini_live") == 1.0


@pytest.mark.parametrize("sut", ["dashscope_omni", "doubao_duplex", "moss_live", "gpt_realtime"])
def test_others_default_to_two_fps(sut):
    assert default_fps(sut) == 2.0


def test_unknown_sut_falls_back_to_two():
    """`none` / `all` 这类跑批范围不是被测系统，兜底到 2.0，不抛。"""
    assert default_fps("none") == 2.0
    assert default_fps("all") == 2.0


def _case(tmp_path):
    case = tmp_path / "001_cases" / "timing" / "dq_001"
    case.mkdir(parents=True, exist_ok=True)
    (case / "input.wav").write_bytes(b"RIFF" + b"\0" * 32)
    return [{"case_id": "timing/dq_001", "case_dir": str(case), "subset": "timing"}]


def _fake_gemini(seen):
    def run(case_dir, **kwargs):
        seen.update(kwargs)
        (Path(case_dir) / "output.wav").write_bytes(b"RIFF" + b"\1" * 32)
        meta = {"sut": "gemini_live", "output_duration_s": 1.0, "playback": None}
        (Path(case_dir) / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        return meta

    return run


def test_fdb_resolves_gemini_fps_when_unset(tmp_path, monkeypatch):
    from agibot.workflows.full_duplex_bench import sut as fdb_sut
    from agibot.workflows.full_duplex_bench.run import run_sut

    seen = {}
    monkeypatch.setattr(fdb_sut, "run_gemini_live", _fake_gemini(seen), raising=True)
    run_sut(_case(tmp_path), kind="gemini_live", frames=True)

    assert seen["fps"] == 1.0


def test_fdb_explicit_fps_still_wins(tmp_path, monkeypatch):
    from agibot.workflows.full_duplex_bench import sut as fdb_sut
    from agibot.workflows.full_duplex_bench.run import run_sut

    seen = {}
    monkeypatch.setattr(fdb_sut, "run_gemini_live", _fake_gemini(seen), raising=True)
    run_sut(_case(tmp_path), kind="gemini_live", frames=True, fps=2.0)

    assert seen["fps"] == 2.0


def test_workflow_entrypoints_default_fps_to_none():
    """三条线的 `run()` 都必须以 `None` 作默认——写死 2.0 就没有「该家默认」这回事了。"""
    from agibot.workflows.full_duplex_bench.run import run as fdb_run
    from agibot.workflows.perception_bench.run import run as perceive_run
    from agibot.workflows.scene_response_bench.run import run as scene_run

    for func in (fdb_run, perceive_run, scene_run):
        assert inspect.signature(func).parameters["fps"].default is None, func.__module__


def test_scene_handler_does_not_restore_a_default(monkeypatch, tmp_path):
    """分发层曾经写 `fps=getattr(args, "fps", None) **or 2.0**`。

    那一行会把 `None` 变回 2.0，逐家解析整个失效——而 C6 只核对清单↔签名、签名测试
    只看 `run_workflow`，两处都查不出来。同一个 handler 还漏传过 `--regression-set`
    与 `--exclude-ids`，所以这里一并钉住。
    """
    import contextlib

    import bench_cli
    from agibot.cli import legacy_main
    from agibot.runtime import accounting
    from agibot.workflows import scene_response_bench

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(scene_response_bench, "run_workflow", fake_run, raising=True)
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir",
                        lambda *a, **k: tmp_path, raising=True)

    args = bench_cli.build_parser().parse_args(
        ["scene", "--task", "social_norm", "--exclude-ids", "a_01,a_02"])
    legacy_main._run_scene_response_bench_workflow(args)

    assert captured["fps"] is None
    assert captured["exclude_ids"] == "a_01,a_02"


def test_fdb_pushes_frames_unless_explicitly_told_not_to(monkeypatch, tmp_path):
    """`--frames` 是三态布尔、**默认开**：这条线测的是多模全双工，不推画面就只剩音频双工。

    钉三件事：不带开关时 `run()` 收到 `True`；`--no-frames` 真的传成 `False`；
    函数的默认值也是 `True`（否则直接调 Python 的人和走 CLI 的人拿到两份输入）。
    """
    import contextlib

    import bench_cli
    from agibot.cli import legacy_main
    from agibot.runtime import accounting
    from agibot.workflows import full_duplex_bench
    from agibot.workflows.full_duplex_bench.run import run as fdb_run
    from agibot.workflows.full_duplex_bench.run import run_sut

    captured = {}
    monkeypatch.setattr(full_duplex_bench, "run_workflow",
                        lambda **kwargs: captured.update(kwargs), raising=True)
    monkeypatch.setattr(accounting, "accounting_context",
                        lambda *a, **k: contextlib.nullcontext(), raising=True)
    monkeypatch.setattr(legacy_main, "resolve_run_dir",
                        lambda *a, **k: tmp_path, raising=True)

    parser = bench_cli.build_parser()
    for argv, expected in (([], True), (["--frames"], True), (["--no-frames"], False)):
        args = parser.parse_args(["fdb", "--case-spec", "data/cases/fdb", *argv])
        legacy_main._run_full_duplex_bench_workflow(args)
        assert captured["frames"] is expected, argv

    assert inspect.signature(fdb_run).parameters["frames"].default is True
    assert inspect.signature(run_sut).parameters["frames"].default is True
