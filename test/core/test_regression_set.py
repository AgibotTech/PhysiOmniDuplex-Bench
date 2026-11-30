"""回归集：加载、按 case_id 过滤、C16 的目录核对。

守的三件事：

1. **回归集文件不重复、不缺字段** —— `load_regression_set` 要在这里就报错，不能拖到
   跑批跑到一半才炸；
2. **`filter_cases(case_ids=...)` 精确命中，不多不少** —— 这是回归集落地到真实跑批的
   唯一接口；
3. **C16 能查出"回归集指到了不存在的 case"** —— 这是回归集与 `data/cases/` 失步之后
   唯一的提前预警。
"""

import json

import pytest

from agibot.core.case_set import filter_cases
from agibot.core.regression_set import (
    RegressionSetError,
    case_ids_of,
    entries_by_eval_line,
    list_regression_sets,
    load_regression_set,
)
from test.conftest import requires_cases


def _write_set(tmp_path, cases, name="demo"):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"schema_version": "1", "name": name, "cases": cases},
                               ensure_ascii=False), encoding="utf-8")
    return path


def test_load_reads_back_the_cases(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [
        {"eval_line": "social_norm", "subtask": "offensive_reminder", "subset": "offensive_reminder",
         "case_id": "offensive_reminder_03", "picked_because": "分歧 5.0"},
    ])
    payload = load_regression_set("demo")
    assert payload["cases"][0]["case_id"] == "offensive_reminder_03"


def test_missing_file_names_the_available_sets(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [{"eval_line": "x", "case_id": "x_01"}], name="other")
    with pytest.raises(RegressionSetError, match="other"):
        load_regression_set("nope")


def test_duplicate_case_id_is_rejected(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [
        {"eval_line": "social_norm", "case_id": "x_01"},
        {"eval_line": "social_norm", "case_id": "x_01"},
    ])
    with pytest.raises(RegressionSetError, match="重复"):
        load_regression_set("demo")


def test_a_set_without_a_cases_array_is_rejected(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path)
    (tmp_path / "demo.json").write_text(json.dumps({"schema_version": "1"}), encoding="utf-8")
    with pytest.raises(RegressionSetError, match="cases"):
        load_regression_set("demo")


def test_case_ids_of_can_scope_to_one_eval_line():
    regset = {"cases": [
        {"eval_line": "proactive_service", "case_id": "a_01"},
        {"eval_line": "social_norm", "case_id": "b_01"},
    ]}
    assert case_ids_of(regset) == {"a_01", "b_01"}
    assert case_ids_of(regset, eval_line="social_norm") == {"b_01"}


def test_entries_by_eval_line_groups_without_losing_fields():
    regset = {"cases": [
        {"eval_line": "proactive_service", "case_id": "a_01", "picked_because": "分歧 3.0"},
        {"eval_line": "proactive_service", "case_id": "a_02", "picked_because": "分歧 2.0"},
    ]}
    grouped = entries_by_eval_line(regset)
    assert [e["case_id"] for e in grouped["proactive_service"]] == ["a_01", "a_02"]
    assert grouped["proactive_service"][0]["picked_because"] == "分歧 3.0"


def test_list_regression_sets_is_alphabetical(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [{"eval_line": "x", "case_id": "x_01"}], name="zeta")
    _write_set(tmp_path, [{"eval_line": "x", "case_id": "x_01"}], name="alpha")
    assert list_regression_sets() == ["alpha", "zeta"]


def test_list_regression_sets_is_empty_when_directory_is_absent(tmp_path, monkeypatch):
    import agibot.core.regression_set as regset_mod

    monkeypatch.setattr(regset_mod, "REGRESSION_SETS_DIR", tmp_path / "nope")
    assert list_regression_sets() == []


# ---------------------------------------------------------------- filter_cases(case_ids=…)

def test_filter_cases_keeps_only_the_named_ids():
    cases = [{"case_id": "a_01"}, {"case_id": "a_02"}, {"case_id": "a_03"}]
    assert [c["case_id"] for c in filter_cases(cases, case_ids={"a_01", "a_03"})] == \
        ["a_01", "a_03"]


def test_filter_cases_with_an_unmatched_id_is_silently_empty_not_an_error():
    """回归集里有一条在这批素材里本来就不该出现（比如按 task 过滤后的子集）——
    这不是错误，是 C16 的职责范围，`filter_cases` 只负责过滤。"""
    cases = [{"case_id": "a_01"}]
    assert filter_cases(cases, case_ids={"zzz_not_here"}) == []


def test_filter_cases_combines_with_other_filters():
    cases = [{"case_id": "a_01", "eval_line": "x"}, {"case_id": "a_02", "eval_line": "y"}]
    assert [c["case_id"] for c in filter_cases(cases, eval_line="x", case_ids={"a_01", "a_02"})] == \
        ["a_01"]


# ---------------------------------------------------------------- C16

@requires_cases
def test_c16_flags_a_case_id_that_no_longer_exists(tmp_path, monkeypatch):
    import agibot.checks.regression_sets as c16_mod

    monkeypatch.setattr(c16_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [
        {"eval_line": "proactive_service", "subtask": "dangerous_scene",
         "case_id": "dangerous_scene_does_not_exist"},
    ])
    from agibot.checks import Report

    report = Report()
    c16_mod.check_regression_sets(catalog=None, report=report, options={})
    assert report.errors, "不存在的 case_id 必须报错"
    assert "dangerous_scene_does_not_exist" in report.errors[0].message


@requires_cases
def test_c16_flags_an_unknown_eval_line(tmp_path, monkeypatch):
    import agibot.checks.regression_sets as c16_mod

    monkeypatch.setattr(c16_mod, "REGRESSION_SETS_DIR", tmp_path)
    _write_set(tmp_path, [{"eval_line": "not_a_real_line", "case_id": "x_01"}])
    from agibot.checks import Report

    report = Report()
    c16_mod.check_regression_sets(catalog=None, report=report, options={})
    assert report.errors
    assert "not_a_real_line" in report.errors[0].message


@requires_cases
def test_c16_passes_on_a_real_case_from_the_live_store():
    """用真实 `data/cases/` 里确实存在的一条 case 验证"不报假阳性"。"""
    from agibot.checks import Report
    from agibot.checks.regression_sets import check_regression_sets

    report = Report()
    check_regression_sets(catalog=None, report=report, options={})
    assert report.ok, report.lines()


def test_c16_is_a_noop_when_no_regression_sets_exist(tmp_path, monkeypatch):
    import agibot.checks.regression_sets as c16_mod

    monkeypatch.setattr(c16_mod, "REGRESSION_SETS_DIR", tmp_path / "does_not_exist")
    from agibot.checks import Report

    report = Report()
    c16_mod.check_regression_sets(catalog=None, report=report, options={})
    assert report.ok and report.checked == 0
