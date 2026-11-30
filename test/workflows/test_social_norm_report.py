"""社交规范报告（`social_norm_report`）：口径分节、沉默不进均分、落点在批次 `_reports/`。"""

import json

from agibot.workflows.scene_response_bench import social_norm_report as snr


def _run(batch, cue_mode, sut, judge, case_count=None):
    run_dir = batch / f"social_norm_{cue_mode}_{sut}_20260101_0000"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "social_norm", "suts": [sut], "cue_mode": cue_mode,
        "case_count": case_count if case_count is not None else len(judge)}), encoding="utf-8")
    judge_dir = run_dir / "003_judge" / sut
    judge_dir.mkdir(parents=True)
    for row in judge:
        (judge_dir / f"{row['case_id']}.json").write_text(json.dumps(row, ensure_ascii=False),
                                                          encoding="utf-8")
    return run_dir


def _row(case_id, rubric, rating):
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    return {"case_id": case_id, "rubric": rubric, "rubric_version": rubric_version(rubric),
            "rating": rating, "scenario": "现场", "reply_text": "回复", "analysis": "理由"}


def test_silence_is_counted_separately_and_kept_out_of_the_mean(tmp_path):
    _run(tmp_path, "audio", "omni", [_row("a", "social_prohibition", 3),
                                     _row("b", "social_prohibition", 1),
                                     _row("c", "social_prohibition", None)])
    stats = snr._stats(tmp_path, ("m2",))["m2"]["omni"]
    assert stats["silent"] == 1 and stats["scored"] == 2
    assert stats["by_rubric"]["social_prohibition"]["mean"] == 2.0


def test_modes_are_separate_sections_and_found_by_run_summary_not_dir_name(tmp_path):
    run = _run(tmp_path, "none", "omni", [_row("a", "personal_respect", 2)])
    run.rename(tmp_path / "whatever_name")
    _run(tmp_path, "audio", "doubao", [_row("a", "personal_respect", 3)])
    text = snr.render(tmp_path)
    assert "## m1（`cue_mode=none`）" in text and "## m2（`cue_mode=audio`）" in text
    assert "`omni`" in text and "`doubao`" in text


def test_write_report_lands_in_batch_reports_with_json(tmp_path):
    _run(tmp_path, "audio", "omni", [_row("a", "boundary_offense", 2)])
    md = snr.write_report(tmp_path)
    assert md == tmp_path / "_reports" / "SOCIAL_NORM_REPORT.md"
    payload = json.loads((tmp_path / "_reports" / "SOCIAL_NORM_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == snr.SOCIAL_NORM_REPORT_VERSION
    assert payload["stats"]["m2"]["omni"]["scored"] == 1

    single = snr.write_report(tmp_path, modes=("m2",))
    assert single == tmp_path / "_reports" / "SOCIAL_NORM_REPORT_m2.md"


def test_incomplete_runs_are_flagged(tmp_path):
    _run(tmp_path, "audio", "omni", [_row("a", "social_prohibition", 2)], case_count=400)
    assert "进行中" in snr.render(tmp_path, modes=("m2",))


def test_module_entry_writes_to_the_batch_and_rejects_batches_without_runs(tmp_path, capsys):
    _run(tmp_path, "audio", "omni", [_row("a", "social_prohibition", 2)])
    assert snr.main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "_reports" / "SOCIAL_NORM_REPORT.md")

    empty = tmp_path / "empty_batch"
    empty.mkdir()
    assert snr.main([str(empty)]) == 2
    assert snr.main([str(tmp_path / "nope")]) == 2


def test_judge_flow_writes_it_for_batched_social_norm_runs(tmp_path, monkeypatch):
    from agibot.workflows._shared import batch_report
    from agibot.workflows.scene_response_bench import report

    root = tmp_path / "output"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", root)
    batch = root / "scene_x"
    run = _run(batch, "audio", "omni", [_row("a", "social_prohibition", 2)])
    report.write_report(run, {"task": "social_norm", "suts": ["omni"], "cue_mode": "audio"})
    assert (batch / "_reports" / "SOCIAL_NORM_REPORT.md").is_file()

    bare = _run(root, "audio", "doubao", [_row("a", "social_prohibition", 2)])
    report.write_report(bare, {"task": "social_norm", "suts": ["doubao"], "cue_mode": "audio"})
    assert not (root / "_reports").exists()
