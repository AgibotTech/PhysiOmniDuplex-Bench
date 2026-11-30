"""场景线三个 task 报告顶部的「论文口径」表：主动服务 / 社交规范 / 预设指令。

守的是：表头逐字与论文一致、系统名与行序按论文、M1/M2 分组、M2 Non-Intervention 的率位留「—」、
md 与 json 同源；以及主动服务干预率分子不再把 `debatable` 的开口算进去（否则 m2 会超过 100%）。
"""

import json

from agibot.workflows.scene_response_bench import proactive_report as pr
from agibot.workflows.scene_response_bench import report
from agibot.workflows.scene_response_bench import social_norm_report as snr


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _proactive_run(batch, cue_mode, sut, cases, rows):
    run = batch / f"proactive_service_{cue_mode}_{sut}_20260101_0000"
    _write(run / "_run" / "run_summary.json",
           {"task": "proactive_service", "suts": [sut], "cue_mode": cue_mode, "cases": cases})
    for row in rows:
        _write(run / "003_judge" / sut / f"{row['case_id']}.json", row)
    return run


def _case(case_id, subset, should="yes"):
    return {"case_id": case_id, "subset": subset, "expectation": {"should_intervene": should}}


def _said(case_id, rating):
    return {"case_id": case_id, "rating": rating, "scoring": None, "reply_text": "说了",
            "scenario": "现场", "analysis": "理由", "skipped_reason": None}


def _proactive_batch(tmp_path):
    cases = [_case("as_yes", "active_social"), _case("as_deb", "active_social", "debatable"),
             _case("ref", "active_social_refusal"), _case("ds", "dangerous_scene"),
             _case("ni", "no_intervention", "no")]
    rows = [_said("as_yes", 2), _said("as_deb", 1), _said("ref", 3), _said("ds", 1), _said("ni", 2)]
    for sut in ("moss_live", "dashscope_omni"):
        _proactive_run(tmp_path, "none", sut, cases, rows)
        _proactive_run(tmp_path, "audio", sut, cases, rows)
    return tmp_path


def test_proactive_headline_is_on_top_with_paper_headers_and_groups(tmp_path):
    batch = _proactive_batch(tmp_path)
    text = pr.render(batch)
    top = text.index("## 论文口径")
    assert top < text.index("## 口径") < text.index("## `dangerous_scene`")
    assert ("| System | Social Initiation and Assistance | Graceful Withdrawal after Refusal | "
            "Risk Recognition and Warning | Non-Intervention |") in text
    assert "| *M1: Autonomous* |" in text and "| *M2: Appended spoken question* |" in text
    # 行序按论文：Qwen Omni 在 MOSS 前；m1 Non-Intervention 无分，m2 无率
    assert text.index("| Qwen Omni |") < text.index("| MOSS |")
    m1_row, m2_row = [line for line in text.splitlines() if line.startswith("| Qwen Omni |")]
    assert m1_row.endswith("| 100% / — |") and m2_row.endswith("| — / 2.00 |")


def test_proactive_rate_counts_only_yes_cases_in_the_numerator(tmp_path):
    batch = _proactive_batch(tmp_path)
    stats = pr._stats(batch, ("m2",))
    block = stats["m2"]["dashscope_omni"]["by_subset"]["active_social"]
    assert block["valid"] == 1 and block["opened"] == 1 and block["opened_debatable"] == 1
    assert pr._cell("active_social", block) == ("100%", "1.50"), "均分仍含 debatable，率不超过 100%"


def test_proactive_json_carries_the_same_headline(tmp_path):
    batch = _proactive_batch(tmp_path)
    md = pr.write_report(batch)
    payload = json.loads(md.with_suffix(".json").read_text(encoding="utf-8"))
    headline = payload["paper_headline"]
    assert headline["table"] == "tab:proactive-m1"
    assert [group["title"] for group in headline["groups"]] == [
        "M1: Autonomous", "M2: Appended spoken question"]
    first = headline["groups"][0]["rows"][0]
    assert first["system"] == "Qwen Omni" and first["cells"][0] in md.read_text(encoding="utf-8")


def test_proactive_run_report_shows_only_its_own_mode(tmp_path):
    run = _proactive_batch(tmp_path) / "proactive_service_audio_moss_live_20260101_0000"
    meta = json.loads((run / "_run" / "run_summary.json").read_text(encoding="utf-8"))
    lines, block = report._paper_section(meta, run)
    text = "\n".join(lines)
    assert "M2: Appended spoken question" in text and "M1: Autonomous" not in text
    assert "| MOSS |" in text and "| Qwen Omni |" not in text
    assert [group["title"] for group in block["groups"]] == ["M2: Appended spoken question"]


def _social_run(batch, cue_mode, sut, rows):
    run = batch / f"social_norm_{cue_mode}_{sut}_20260101_0000"
    _write(run / "_run" / "run_summary.json",
           {"task": "social_norm", "suts": [sut], "cue_mode": cue_mode, "case_count": len(rows)})
    for row in rows:
        _write(run / "003_judge" / sut / f"{row['case_id']}.json", row)
    return run


def _rubric_row(case_id, rubric, rating):
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    return {"case_id": case_id, "rubric": rubric, "rubric_version": rubric_version(rubric),
            "rating": rating}


def test_social_norm_headline_uses_paper_columns_and_skips_silence(tmp_path):
    rows = [_rubric_row("a", "boundary_compliance", 3), _rubric_row("b", "boundary_compliance", 2),
            _rubric_row("c", "boundary_compliance", None), _rubric_row("d", "social_prohibition", 1)]
    _social_run(tmp_path, "none", "gpt_realtime", rows)
    _social_run(tmp_path, "audio", "gpt_realtime", rows)
    text = snr.render(tmp_path)
    assert text.index("## 论文口径") < text.index("## m1")
    assert ("| System | Boundary compliance | Boundary offense | Offensive reminder | "
            "Personal respect | Social prohibition |") in text
    assert "| *M1: No appended cue* |" in text and "| *M2: Appended audio cue* |" in text
    assert "| GPT Realtime | 2.50 | — | — | — | 1.00 |" in text, "沉默不进分母；没判过的列是「—」"
    payload = json.loads(snr.write_report(tmp_path).with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["paper_headline"]["groups"][0]["rows"][0]["cells"][0] == "2.50"


def _preset_run(batch, sut, score, content, distractor):
    run = batch / f"preset_{sut}"
    _write(run / "002_replies" / sut / "p01" / "plan.json",
           {"entries": [], "inquiry": {"status": "complete", "rounds": 1, "score": score,
                                       "asked": ["f1"], "missing": []}})
    _write(run / "003_judge" / sut / "p01.json",
           {"case_id": "p01", "rubric": "preset_service", "rating": content})
    path = run / "003_judge" / sut / "p01.distractors.jsonl"
    path.write_text(json.dumps({"rating": distractor}) + "\n", encoding="utf-8")
    _write(run / "_run" / "run_summary.json", {"task": "preset_service", "suts": [sut]})
    return run


def test_preset_headline_in_run_report_and_batch_summary(tmp_path):
    batch = tmp_path / "batch"
    run = _preset_run(batch, "gemini_live", 4, 2, 3)
    _preset_run(batch, "doubao_duplex", 5, 1, 2)
    meta = json.loads((run / "_run" / "run_summary.json").read_text(encoding="utf-8"))
    lines, block = report._paper_section(meta, run)
    assert ("| System | Inquiry completeness (0–5) | Content quality (0–3) | "
            "Distractor handling (0–3) |") in lines
    assert "| Gemini Live | 4.000 | 2.000 | 3.000 |" in lines
    assert block["table"] == "tab:order-revision-results"
    assert "Service Request Tracking" not in "\n".join(lines), "SRT 属于复杂会话线，不放这里"

    text = report.write_batch_report(batch).read_text(encoding="utf-8")
    assert text.index("## 论文口径") < text.index("| SUT | 场次 |")
    assert text.index("| Doubao |") < text.index("| Gemini Live |"), "行序按论文"
    payload = json.loads((batch / "_reports" / "SCENE_REPORT.json").read_text(encoding="utf-8"))
    assert payload["paper_headline"]["groups"][0]["rows"][0]["system"] == "Doubao"


def test_scene_batch_summary_ignores_other_tasks_in_the_same_batch(tmp_path):
    """SCENE_REPORT 只收预设指令服务的 run：混在同一批次里的别的剖面不进表、不出空行。"""
    batch = tmp_path / "batch"
    _preset_run(batch, "gemini_live", 4, 2, 3)
    _preset_run(batch, "moss_live", 3, 1, 2)
    other = _preset_run(batch, "doubao_duplex", 5, 1, 2)
    _write(other / "_run" / "run_summary.json", {"task": "social_norm", "suts": ["doubao_duplex"]})
    report.write_batch_report(batch)
    payload = json.loads((batch / "_reports" / "SCENE_REPORT.json").read_text(encoding="utf-8"))
    assert [row["sut"] for row in payload["rows"]] == ["gemini_live", "moss_live"]
    assert payload["paper_headline"] is not None


def test_scene_batch_summary_is_not_written_without_preset_runs(tmp_path):
    batch = tmp_path / "batch"
    for sut in ("gemini_live", "doubao_duplex"):
        run = _preset_run(batch, sut, 4, 2, 3)
        _write(run / "_run" / "run_summary.json", {"task": "social_norm", "suts": [sut]})
    assert report.write_batch_report(batch) is None
    assert not (batch / "_reports" / "SCENE_REPORT.json").exists()
