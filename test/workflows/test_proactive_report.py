"""主动服务报告：m1 / m2 合成一份的版式与口径。

为什么要测：这份表是别人读结论的唯一入口，口径错了不会报错——沉默被算成 0 分、规则满分
被算成一次开口、两个口径的分数被并成一列，都会得到一张「看起来很正常」的表。
"""

import json

import pytest

from agibot.workflows.scene_response_bench import proactive_report


def _case(case_id, subset, should="yes"):
    return {"case_id": case_id, "subset": subset,
            "expectation": {"should_intervene": should}}


def _run(batch, mode, sut, cases, judge):
    """一个 run 目录：`_run/run_summary.json` + `003_judge/<sut>/*.json`。"""
    run_dir = batch / f"proactive_service_{mode}_{sut}_20260101_0000"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "proactive_service", "suts": [sut], "cue_mode": mode, "cases": cases,
    }, ensure_ascii=False), encoding="utf-8")
    judge_dir = run_dir / "003_judge" / sut
    judge_dir.mkdir(parents=True)
    for row in judge:
        (judge_dir / f"{row['case_id']}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8")
    return run_dir


def _row(case_id, rating, *, scoring=None, reply="说了一句话。", analysis="理由。"):
    return {"case_id": case_id, "rating": rating, "scoring": scoring,
            "reply_text": reply, "scenario": f"{case_id} 的现场",
            "analysis": analysis, "skipped_reason": None}


def test_two_modes_land_in_one_table_with_four_columns(tmp_path):
    """同一场景只出一张表，m1 / m2 各两列并排——这是「合成一份」的核心。"""
    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene"),
          _case("dangerous_scene_02", "dangerous_scene")],
         [_row("dangerous_scene_01", 3),
          {"case_id": "dangerous_scene_02", "rating": None, "skipped_reason": "no_reply"}])
    _run(tmp_path, "audio", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene"),
          _case("dangerous_scene_02", "dangerous_scene")],
         [_row("dangerous_scene_01", 2),
          {"case_id": "dangerous_scene_02", "rating": None, "skipped_reason": "no_reply"}])

    text = proactive_report.render(tmp_path)

    assert text.count("## `dangerous_scene`") == 1
    assert "m1 干预率" in text and "m2 回应率" in text
    assert "| `dashscope_omni` | 50% | 3.00 | 50% | 2.00 |" in text


def test_silence_is_not_a_zero_and_not_in_the_mean(tmp_path):
    """沉默记 `null`：不进均分分母，但仍进干预率的分母。"""
    _run(tmp_path, "none", "doubao_duplex",
         [_case("dangerous_scene_01", "dangerous_scene"),
          _case("dangerous_scene_02", "dangerous_scene"),
          _case("dangerous_scene_03", "dangerous_scene")],
         [_row("dangerous_scene_01", 1),
          {"case_id": "dangerous_scene_02", "rating": None, "skipped_reason": "no_reply"},
          {"case_id": "dangerous_scene_03", "rating": None, "skipped_reason": "no_reply"}])

    text = proactive_report.render(tmp_path, modes=("m1",))

    # 3 场只 1 场开口 → 33%；均分只按那 1 场算 1.00，不能是 0.33。
    assert "| `doubao_duplex` | 33% | 1.00 |" in text


def test_rule_silence_counts_as_not_opening(tmp_path):
    """拒绝段/负例的规则满分是「没开口」，不能算一次开口，也不能进「开口均分」。"""
    _run(tmp_path, "none", "moss_live",
         [_case("no_intervention_01", "no_intervention", "no_service_needed"),
          _case("no_intervention_02", "no_intervention", "no_service_needed")],
         [_row("no_intervention_01", 3, scoring="rule:silence", reply=""),
          _row("no_intervention_02", 0)])

    text = proactive_report.render(tmp_path, modes=("m1",))

    # 2 场里只有 1 场真的开口 → 误介入 50%；均分只看那 1 场的 0 分。
    assert "| `moss_live` | 50% | 0.00 |" in text


def test_missing_mode_shows_a_dash_instead_of_dropping_the_column(tmp_path):
    """只有 m1 时另一栏显示 `—`，不留空、不拿 m1 的数顶上。"""
    _run(tmp_path, "none", "gemini_live",
         [_case("active_social_01", "active_social")],
         [_row("active_social_01", 2)])

    text = proactive_report.render(tmp_path, modes=("m1", "m2"))

    assert "| `gemini_live` | 100% | 2.00 | — | — |" in text


def test_samples_carry_mode_and_rationale(tmp_path):
    """样例要能看出这条是哪个口径的、为什么给这个分。"""
    _run(tmp_path, "none", "gpt_realtime",
         [_case("dangerous_scene_01", "dangerous_scene")],
         [_row("dangerous_scene_01", 1, reply="先别靠近。", analysis="指出了积水但没有报告。")])

    text = proactive_report.render(tmp_path, modes=("m1",))

    assert "| 口径 | 家 | 分 | case | 场景 | 回复 | 评估理由 |" in text
    assert "| m1 | `gpt_realtime` | **1** | dangerous_scene_01 |" in text
    assert "指出了积水但没有报告。" in text


def test_unparsable_rows_are_counted_not_scored(tmp_path):
    """解析失败的行单独计数，既不进分母也不进均分。"""
    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene"),
          _case("dangerous_scene_02", "dangerous_scene")],
         [_row("dangerous_scene_01", 2),
          {"case_id": "dangerous_scene_02", "rating": None,
           "skipped_reason": "unparsable: 输出里找不到分数"}])

    text = proactive_report.render(tmp_path, modes=("m1",))

    assert "| `dashscope_omni` | 2 / 0 / 1 |" in text       # 判定 / 沉默 / 解析失败
    assert "| `dashscope_omni` | 100% | 2.00 |" in text     # 分母是有效场次，不是 2


def test_write_report_lands_in_the_batch_reports_dir(tmp_path):
    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 3)])

    target = proactive_report.write_report(tmp_path)

    assert target == tmp_path / "_reports" / "PROACTIVE_REPORT.md"
    assert target.is_file()
    assert "主动服务判定统计" in target.read_text(encoding="utf-8")
    payload = json.loads((tmp_path / "_reports" / "PROACTIVE_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == proactive_report.PROACTIVE_REPORT_VERSION
    block = payload["stats"]["m1"]["dashscope_omni"]["by_subset"]["dangerous_scene"]
    assert block["n"] == 1 and "samples" not in block


def test_rubric_versions_come_from_code_not_hardcoded(tmp_path):
    """细则版本从代码读：改了锚点、升了版本，报告的表格跟着变。"""
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 3)])

    text = proactive_report.render(tmp_path, modes=("m1",))

    assert f"`proactive_service`（{rubric_version('proactive_service')}）" in text
    assert f"`proactive_service_cued`（{rubric_version('proactive_service_cued')}）" in text


def test_explicit_runs_override_does_not_pick_up_sibling_runs(tmp_path):
    """给了 `runs` 就只用它——没挂批次的单 run 不能把 `output/` 下别的批次拼进来。"""
    mine = _run(tmp_path, "none", "dashscope_omni",
                [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 3)])
    _run(tmp_path, "none", "doubao_duplex",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 1)])

    text = proactive_report.render(tmp_path, modes=("m1",),
                                   runs={"m1": {"dashscope_omni": mine}})

    assert "`dashscope_omni`" in text
    assert "doubao_duplex" not in text


def test_single_mode_write_never_overwrites_the_merged_report(tmp_path):
    """只出 m2 时落 `PROACTIVE_REPORT_m2.md`，合成那份保持原样。"""
    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 3)])
    _run(tmp_path, "audio", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 1)])

    merged = proactive_report.write_report(tmp_path)
    before = merged.read_text(encoding="utf-8")
    single = proactive_report.write_report(tmp_path, modes=("m2",))

    assert single == tmp_path / "_reports" / "PROACTIVE_REPORT_m2.md"
    assert (tmp_path / "_reports" / "PROACTIVE_REPORT_m2.json").is_file()
    assert merged.read_text(encoding="utf-8") == before
    assert "m1 干预率" not in single.read_text(encoding="utf-8")


def test_module_entry_writes_the_same_artifact_as_the_judge_flow(tmp_path, capsys):
    """包内入口默认写盘，产物与判分收尾自动写的是同一份；单口径不覆盖合成那份。"""
    _run(tmp_path, "none", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 3)])
    _run(tmp_path, "audio", "dashscope_omni",
         [_case("dangerous_scene_01", "dangerous_scene")], [_row("dangerous_scene_01", 1)])

    assert proactive_report.main([str(tmp_path)]) == 0
    merged = tmp_path / "_reports" / "PROACTIVE_REPORT.md"
    assert capsys.readouterr().out.strip() == str(merged)
    assert merged.read_text(encoding="utf-8") == proactive_report.render(tmp_path)

    assert proactive_report.main([str(tmp_path), "--mode", "m2"]) == 0
    assert (tmp_path / "_reports" / "PROACTIVE_REPORT_m2.md").is_file()


def test_module_entry_rejects_a_missing_batch_dir(tmp_path):
    assert proactive_report.main([str(tmp_path / "nope")]) == 2
