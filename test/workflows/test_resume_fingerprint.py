"""续跑判据：换了会话配置的旧产物不许复用。

**为什么值得单独测**：这两条线过去只判 `beats.jsonl` 在不在。同一个 run 目录里换
`--model` / `--window` / `--instructions` 重跑，旧回复会被当成新的复用——报告头写新口径、
数字来自旧口径，而那种偏差看起来像"模型行为变了"。

每组用例都成对：**该复用的必须复用**（不然每次重跑都重新计费），**该重跑的必须重跑**。
"""

import importlib
import json


def _perception():
    return importlib.import_module("agibot.workflows.perception_bench.run")


def _scene():
    return importlib.import_module("agibot.workflows.scene_response_bench.driver")


def _write_run_json(case_dir, session):
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "run.json").write_text(
        json.dumps({"session": session}, ensure_ascii=False), encoding="utf-8")


# --- perception -------------------------------------------------------------

def test_perception_expected_session_matches_what_a_run_would_record(tmp_path):
    """预期指纹与真实产物必须同口径，否则每条都会被判成"变了"。"""
    from agibot.workflows._shared.realtime_session.session_factory import default_model

    run = _perception()
    expected = run.expected_session("dashscope_omni", model=None, instructions="P",
                                    beat_ms=3000, chunk_ms=20, fps=2.0)
    assert expected["model"] == default_model("dashscope_omni")
    # 自由会话口径：指令走 session 级工具通道（四家统一）
    assert expected["instruction_channel"] == "session_tools"
    assert expected["drive"] == "free"
    assert expected["invitation_mode"] == "autonomous"
    recorded = dict(expected, frames=str(tmp_path / "frames"))
    assert run._resume_changed(_with_run_json(tmp_path, recorded), expected) == []


def test_perception_resume_detects_each_changed_knob(tmp_path):
    run = _perception()
    base = run.expected_session("dashscope_omni", model="m", instructions="P",
                                beat_ms=3000, chunk_ms=20, fps=2.0)
    case_out = _with_run_json(tmp_path, base)
    for key, value in (("model", "other"), ("instructions_sha256", "sha256:deadbeef"),
                       ("beat_ms", 1500), ("chunk_ms", 100), ("fps", 1.0),
                       ("instruction_channel", "session"), ("drive", "per_beat"),
                       ("invitation_mode", "per_beat"), ("interrupt_response", False)):
        assert run._resume_changed(case_out, dict(base, **{key: value})) == [key]


def test_perception_resume_ignores_keys_the_artifact_never_recorded(tmp_path):
    """老产物缺新加的键时**不算变了**——那会把整批历史产物判成过期，白花一次钱。"""
    run = _perception()
    expected = run.expected_session("dashscope_omni", model="m", instructions="P",
                                    beat_ms=3000, chunk_ms=20, fps=2.0)
    case_out = _with_run_json(tmp_path, {"model": "m"})
    assert run._resume_changed(case_out, expected) == []


def test_perception_missing_run_json_is_not_a_mismatch(tmp_path):
    """只有 `beats.jsonl`、没有 `run.json` 的老产物：判据不该凭空造一个"变了"。"""
    run = _perception()
    expected = run.expected_session("dashscope_omni", model="m", instructions="P",
                                    beat_ms=3000, chunk_ms=20, fps=2.0)
    assert run._resume_changed(tmp_path, expected) == []


def test_perception_free_instruction_is_identical_across_suts():
    """自由会话口径四家收到同一份指令——指纹里的 sha256 必须相同，否则跨家不可比。"""
    run = _perception()
    digests = {sut: run.expected_session(sut, model=None, instructions=None,
                                         beat_ms=3000, chunk_ms=20, fps=2.0)["instructions_sha256"]
               for sut in ("dashscope_omni", "doubao_duplex", "moss_live", "gpt_realtime",
                           "gemini_live")}
    assert len(set(digests.values())) == 1
    # beat_ms 不再渲染进指令（自由会话下它只是内部收集窗口）
    other = run.expected_session("dashscope_omni", model=None, instructions=None,
                                 beat_ms=1500, chunk_ms=20, fps=2.0)
    assert other["instructions_sha256"] == digests["dashscope_omni"]


# --- scene ------------------------------------------------------------------

def test_scene_expected_fingerprint_matches_fingerprint():
    scene = _scene()
    expected = scene.expected_fingerprint(
        sut="dashscope_omni", model=None, system="S", beat_ms=1500, chunk_ms=20,
        fps=2.0, window="autonomous")
    recorded = scene.fingerprint(model=expected["model"], system="S", beat_ms=1500,
                                 chunk_ms=20, fps=2.0, window="autonomous", channel="session")
    assert expected == recorded


def test_scene_resume_detects_the_invitation_mode(tmp_path):
    """三档邀请口径的开口率不是同一把尺子：混进一批就再也分不开。"""
    scene = _scene()
    base = scene.expected_fingerprint(sut="dashscope_omni", model="m", system="S",
                                      beat_ms=1500, chunk_ms=20, fps=2.0,
                                      window="autonomous")
    case_out = _with_run_json(tmp_path, base)
    per_beat = scene.expected_fingerprint(sut="dashscope_omni", model="m", system="S",
                                          beat_ms=1500, chunk_ms=20, fps=2.0,
                                          window="per_beat")
    assert scene._resume_changed(case_out, per_beat) == ["invitation_mode", "turn_detection"]


def test_scene_judge_rejudges_only_when_the_rubric_version_changed(tmp_path):
    from agibot.capabilities.evaluation.scene_response_judge import RUBRIC_VERSION
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version
    from agibot.workflows.scene_response_bench.run import _judge_stale

    current = tmp_path / "current.json"
    current.write_text(json.dumps({"rubric_version": RUBRIC_VERSION,
                                   "judge_scope": "whole"}), encoding="utf-8")
    assert _judge_stale(current) == []

    old = tmp_path / "old.json"
    old.write_text(json.dumps({"rubric_version": "scene-0", "judge_scope": "whole"}),
                   encoding="utf-8")
    assert _judge_stale(old) == ["rubric_version"]

    # 历史产物的 `judge_scope` 是空的（那个字段后来才加）；缺键不算变了。
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"rubric_version": RUBRIC_VERSION}), encoding="utf-8")
    assert _judge_stale(legacy) == []

    # 细则名变了也要重判：m2 把 `proactive_service` 换成 `proactive_service_cued`。
    renamed = tmp_path / "renamed.json"
    renamed.write_text(json.dumps({"rubric": "proactive_service",
                                   "rubric_version": rubric_version(
                                       "proactive_service_cued"),
                                   "judge_scope": "whole"}), encoding="utf-8")
    assert _judge_stale(renamed, expected_rubric="proactive_service_cued") == ["rubric"]


def _with_run_json(case_dir, session):
    _write_run_json(case_dir, session)
    return case_dir
