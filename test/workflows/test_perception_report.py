"""感知线的报告产出：口径段、状态表、版本号、附录（整场回合归属）、细则同步。

守的几件事都是「不测就只能等人读到错报告才发现」的类型：

1. **口径必须印在报告里**——三项主指标的文字口径与公式口径各出现一次，分母不能靠读的人猜；
2. **缺失值不是 0 分**——状态表的措辞要在，`no_scored_turns` 尤其容易被当成 0；
3. **版本号两边都在**——`report_version` 同时进 md 头与 `report.json`，下游按它读数；
4. **附录要含没被回复到的 GT**——只列回报会让人以为那些话不存在；
5. **产物不全时报告仍要出**——缺 `000_gt` / `001_beats` 是常态（`--sut none`），不能抛；
6. **细则与报告同源**——`render_rules()` 与 `_run/rule_speaker.md`、批次 `_reports/rule_speaker.md`
   必须逐字节一致，否则两份文档就开始各说各话；且**不再写 `output/` 根目录**；
7. **批次报告按子集分表**——`<批次>/_reports/PERCEPTION_REPORT.{md,json}` 不跨子集、不跨家平均。
"""

import json
from pathlib import Path

import pytest

from agibot.workflows._shared import batch_report
from agibot.workflows.perception_bench import metrics_doc, report

SUT = "dashscope_omni"
CASE = "raw_01_a001"


def _gold(turns, speakers=None):
    return {
        "case_id": CASE,
        "turns": [{"start": start, "end": end, "speaker": speaker, "text": text,
                   "kind": "user_request", "facing": "camera"}
                  for start, end, speaker, text in turns],
        "speakers": speakers or [{"id": "SPK1", "description": "戴眼镜的长发女性"},
                                 {"id": "SPK2", "description": "深灰外套的男子"}],
        "expected_people": 2,
        "speaker_gt_source": "inline:human_gold",
    }


def _write_turns(run_dir, reports, sut=SUT, case_id=CASE):
    d = Path(run_dir) / "001_beats" / sut / case_id
    d.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"at_s": at, "speaker_id": speaker_id, "ok": ok,
                         "utterance": "你好", "appearance": "戴眼镜的女士",
                         "addressed_to": "camera", "cancelled": False, "tool":
                         "report_current_speaker"}, ensure_ascii=False)
             for at, speaker_id, ok in reports]
    (d / "turns.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_gold(run_dir, gold):
    d = Path(run_dir) / "000_gt"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{gold['case_id']}.json").write_text(
        json.dumps(gold, ensure_ascii=False), encoding="utf-8")


def _write_metrics(run_dir, case_id=CASE, sut=SUT, **override):
    d = Path(run_dir) / "002_metrics" / sut
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "case_id": case_id, "subtask": "raw", "sut": sut, "model": "fake-model",
        "instruction_channel": "session_tools", "drive": "free",
        "report_count": 2, "valid_reports": 2, "truncated_reports": 0,
        "speaker_gt_source": "inline:human_gold",
        "attribution": {"status": "measured", "attribution_accuracy": 0.5,
                        "attribution_accuracy_mapped": 0.75, "spurious_reports": 0,
                        "turns_used": 2},
        "addressed": {"status": "measured", "addressed_accuracy": 0.5,
                      "addressed_accuracy_all": 0.5},
        "transcription": {"status": "measured", "cer": 0.2},
        "coverage": {"status": "measured", "coverage": 1.0},
        "description": {"status": "no_gt_descriptions"},
    }
    payload.update(override)
    (d / f"{case_id}.json").write_text(json.dumps(payload, ensure_ascii=False),
                                       encoding="utf-8")


def _meta():
    return {"cases_root": "x", "case_count": 1, "sut": SUT, "suts": [SUT],
            "chunk_ms": 20, "fps": 2.0, "re_evaluate": True,
            "interrupt_response": True, "tools": ["report_current_speaker"],
            "params": {"model": None}}


@pytest.fixture
def bare_run(tmp_path, monkeypatch):
    """run 直接挂在（临时的）`output/` 下：不写任何批次产物，也不碰仓库的 output/。"""
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", tmp_path.parent)
    return tmp_path


# ------------------------------------------------------------ 口径段与版本号


def test_report_carries_both_prose_and_formula_for_each_kept_metric(tmp_path):
    """三项主指标各要有文字口径与公式口径——只给数字的报告，读的人没法判断分母。"""
    _write_metrics(tmp_path)
    text = report.render_markdown(_meta(), tmp_path / "002_metrics")

    for key in ("attribution_accuracy_mapped", "addressed_accuracy", "cer"):
        assert key in text, key
    # 公式的符号本身要出现，而不只是名字
    assert "μ = 在 (m, g) 上做一对一贪心匹配" in text
    assert "addressed_accuracy =" in text
    assert "Levenshtein( normalize(R), normalize(H) )" in text
    assert "分母：" in text and "分子：" in text


def test_status_table_is_present_and_missing_is_not_zero(tmp_path):
    _write_metrics(tmp_path)
    text = report.render_markdown(_meta(), tmp_path / "002_metrics")
    assert "### 判据状态（缺失值不是 0 分）" in text
    assert "`no_scored_turns`" in text
    assert "**不是 0 分**" in text


def test_report_version_lands_in_markdown_and_json(bare_run):
    tmp_path = bare_run
    _write_metrics(tmp_path)
    report.write_report(tmp_path, _meta())

    text = (tmp_path / "_run" / "report.md").read_text(encoding="utf-8")
    payload = json.loads((tmp_path / "_run" / "report.json").read_text(encoding="utf-8"))
    assert f"`{report.REPORT_VERSION}`" in text
    assert payload["report_version"] == report.REPORT_VERSION


# ------------------------------------------------------------------ 附录


def _mixed_session(run_dir):
    """10 句 GT、6 条回报、3 对 3 错——正好落在附录的挑选窗口里。

    偶数句是 SPK1（编号 1），报 `speaker_id=0` 就对；奇数句是 SPK2（编号 2），
    同样报 0 就错。6 条里 3 对 3 错，命中率 0.5。
    """
    turns = [(i * 6 + 1, i * 6 + 5, "SPK1" if i % 2 == 0 else "SPK2",
              f"第{i}句原话") for i in range(10)]
    _write_gold(run_dir, _gold(turns))
    reports = [((i + 1) * 6, 0, True) for i in range(6)]
    _write_turns(run_dir, reports)
    _write_metrics(run_dir, report_count=len(reports), valid_reports=len(reports))


def test_appendix_shows_the_timeline_and_the_unreplied_gt(tmp_path):
    _mixed_session(tmp_path)
    text = report.render_markdown(_meta(), tmp_path / "002_metrics")

    assert "## 附录：一整场的回合归属" in text
    assert "**时间轴**" in text
    # GT 原话与回报必须同时出现，否则对不上「谁说的 / 它报的是谁」
    assert "第0句原话" in text
    assert "`speaker_id=" in text
    assert "**系统没回复到的 GT**" in text


def test_appendix_lists_gt_that_falls_after_the_last_report(tmp_path):
    """最后一条回报之后的句子必须单列——它们是覆盖率掉下去的直接原因。"""
    turns = [(i * 6 + 1, i * 6 + 5, "SPK1" if i % 2 == 0 else "SPK2",
              f"第{i}句原话") for i in range(10)]
    _write_gold(tmp_path, _gold(turns))
    # 只报 6 条（附录要求 5–10 条窗口），最后 4 句落在所有窗口之外
    reports = [((i + 1) * 6, 0, True) for i in range(6)]
    _write_turns(tmp_path, reports)
    _write_metrics(tmp_path, report_count=len(reports), valid_reports=len(reports))

    text = report.render_markdown(_meta(), tmp_path / "002_metrics")
    assert "落在所有回报窗口之后" in text
    assert "句没被合规回报覆盖" in text


def test_appendix_says_so_when_every_gt_is_covered(tmp_path):
    """全被覆盖时也要有一句话——否则读的人分不清「没漏」和「附录没生成」。"""
    from agibot.workflows.perception_bench import session_view

    turns = [(i * 6 + 1, i * 6 + 5, "SPK1", f"第{i}句原话") for i in range(3)]
    _write_gold(tmp_path, _gold(turns))
    _write_turns(tmp_path, [((i + 1) * 6, 0, True) for i in range(3)])

    text = "\n".join(session_view.render_session(tmp_path, SUT, CASE))
    assert "每一句 GT 都落在至少一条合规回报的窗口里" in text
    assert "落在所有回报窗口之后" not in text


# ------------------------------------------------------------- 产物不全时


def test_report_still_renders_without_gt_or_beats(tmp_path):
    """`--sut none` 或刚起批时这两层都可能没有；报告要出，附录与实例缺席即可。"""
    _write_metrics(tmp_path)
    text = report.render_markdown(_meta(), tmp_path / "002_metrics")
    assert "## 一、指标口径" in text
    assert "## 附录：一整场的回合归属" not in text
    assert "### 覆盖怎么判：一个真实例子" not in text


def test_empty_batch_says_empty_is_not_zero(tmp_path):
    meta = _meta()
    (tmp_path / "002_metrics" / SUT).mkdir(parents=True)
    text = report.render_markdown(meta, tmp_path / "002_metrics")
    assert "空表不是 0 分" in text


def test_coverage_example_is_skipped_without_artifacts(tmp_path):
    (tmp_path / "002_metrics").mkdir()
    assert metrics_doc.coverage_example(tmp_path) == []
    assert metrics_doc.pick_appendix_session(tmp_path) is None


# -------------------------------------------------------------- 细则同步


def test_rules_doc_has_the_round_attribution_sections_and_formulas():
    text = metrics_doc.render_rules()
    assert "# 说话人感知评分细则（回合口径）" in text
    assert "## 一、轮次是怎么归属的" in text
    for title in ("回合与窗口", "窗口里有哪些 GT", "主说话人怎么选", "编号怎么对齐"):
        assert title in text, title
    assert "## 二、指标" in text
    assert "**文字口径**" in text and "**公式口径**" in text
    assert "## 三、从回合到子集均值" in text
    assert "## 四、舍入" in text


def test_rules_doc_is_copied_into_the_batch_reports_and_stays_byte_identical(tmp_path,
                                                                              monkeypatch):
    output_root = tmp_path / "output"
    run = output_root / "batch_x" / "run_a"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", output_root)
    _write_metrics(run)
    report.write_report(run, _meta())

    local = (run / "_run" / "rule_speaker.md").read_text(encoding="utf-8")
    copied = (output_root / "batch_x" / "_reports" / "rule_speaker.md").read_text(encoding="utf-8")
    assert local == copied == metrics_doc.render_rules()
    assert not (output_root / "rule_speaker.md").exists(), "不再写 output/ 根目录"


def test_bare_run_writes_nothing_outside_its_own_run_dir(tmp_path, monkeypatch):
    output_root = tmp_path / "output"
    run = output_root / "run_a"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", output_root)
    _write_metrics(run)
    report.write_report(run, _meta())

    assert (run / "_run" / "rule_speaker.md").is_file()
    assert sorted(path.name for path in output_root.iterdir()) == ["run_a"]


def test_batch_report_puts_runs_side_by_side_per_subtask(tmp_path, monkeypatch):
    output_root = tmp_path / "output"
    batch = output_root / "batch_x"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", output_root)
    a, b = batch / "run_omni", batch / "run_moss"
    _write_metrics(a)
    _write_metrics(a, case_id="denoised_01", subtask="denoised",
                   transcription={"status": "measured", "cer": 0.4})
    _write_metrics(b, sut="moss_live", transcription={"status": "measured", "cer": 0.1})
    report.write_report(a, _meta())
    meta_b = dict(_meta(), sut="moss_live", suts=["moss_live"])
    report.write_report(b, meta_b)

    text = (batch / "_reports" / "PERCEPTION_REPORT.md").read_text(encoding="utf-8")
    payload = json.loads((batch / "_reports" / "PERCEPTION_REPORT.json").read_text(
        encoding="utf-8"))
    assert payload["report_version"] == "perception-batch-2" and "perception-batch-2" in text
    rows = {(row["run"], row["sut"], row["subtask"]): row for row in payload["rows"]}
    assert rows[("run_omni", SUT, "raw")]["cer"] == 0.2
    assert rows[("run_omni", SUT, "denoised")]["cer"] == 0.4      # 子集分开，不是 0.3
    assert rows[("run_moss", "moss_live", "raw")]["cer"] == 0.1
    assert text.index("原声") < text.index("降噪")
    assert "不跨子集、不跨家求总分" in text


def test_batch_report_needs_two_groups(tmp_path):
    batch = tmp_path / "batch"
    _write_metrics(batch / "only")
    (batch / "only" / "_run").mkdir(parents=True)
    (batch / "only" / "_run" / "report.json").write_text(json.dumps(
        {"rows": {SUT: [{"case_id": CASE, "subtask": "raw"}]}}), encoding="utf-8")
    assert report.write_batch_report(batch) is None
    assert report.write_batch_report(tmp_path / "missing") is None


# ------------------------------------------------------------ 论文口径（tab:speaker-results 前三列）

PAPER_HEADER = "| System | Mapped speaker accuracy (%) | Addressee accuracy (%) | CER (%) |"


def test_paper_headline_sits_on_top_with_paper_headers_and_raw_to_denoised(bare_run):
    _write_metrics(bare_run)
    _write_metrics(bare_run, case_id="denoised_01", subtask="denoised",
                   attribution={"status": "measured", "attribution_accuracy": 0.5,
                                "attribution_accuracy_mapped": 0.5, "spurious_reports": 0,
                                "turns_used": 2},
                   transcription={"status": "measured", "cer": 0.4})
    report.write_report(bare_run, _meta())

    text = (bare_run / "_run" / "report.md").read_text(encoding="utf-8")
    assert text.index("## 论文口径") < text.index("## 二、结果")
    assert PAPER_HEADER in text
    assert "Service Request Tracking" not in text           # 属于复杂会话线，不放感知报告
    assert "| Qwen Omni | 75.00 → 50.00 (-25.00) | 50.00 → 50.00 (+0.00) | 20.00 → 40.00 (+20.00) |" \
        in text
    paper = json.loads((bare_run / "_run" / "report.json").read_text(encoding="utf-8"))["paper_headline"]
    assert paper["table"] == "tab:speaker-results"
    assert paper["groups"][0]["rows"][0] == {
        "system": "Qwen Omni",
        "cells": ["75.00 → 50.00 (-25.00)", "50.00 → 50.00 (+0.00)", "20.00 → 40.00 (+20.00)"]}


def test_paper_headline_one_side_only_does_not_fake_a_change(bare_run):
    _write_metrics(bare_run)                                  # 只有 raw
    report.write_report(bare_run, _meta())
    text = (bare_run / "_run" / "report.md").read_text(encoding="utf-8")
    assert "| Qwen Omni | 75.00 → — | 50.00 → — | 20.00 → — |" in text


def test_paper_headline_is_skipped_without_raw_or_denoised(bare_run):
    _write_metrics(bare_run, subtask="dq")
    report.write_report(bare_run, _meta())
    assert "## 论文口径" not in (bare_run / "_run" / "report.md").read_text(encoding="utf-8")
    assert json.loads((bare_run / "_run" / "report.json").read_text(
        encoding="utf-8"))["paper_headline"] is None


def test_batch_paper_headline_follows_paper_row_order(tmp_path, monkeypatch):
    output_root = tmp_path / "output"
    batch = output_root / "batch_x"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", output_root)
    _write_metrics(batch / "run_moss", sut="moss_live")
    _write_metrics(batch / "run_omni")
    report.write_report(batch / "run_moss", dict(_meta(), sut="moss_live", suts=["moss_live"]))
    report.write_report(batch / "run_omni", _meta())

    text = (batch / "_reports" / "PERCEPTION_REPORT.md").read_text(encoding="utf-8")
    assert PAPER_HEADER in text
    assert text.index("| Qwen Omni |") < text.index("| MOSS |") < text.index("## 多模感知")
    payload = json.loads((batch / "_reports" / "PERCEPTION_REPORT.json").read_text(encoding="utf-8"))
    assert [row["system"] for row in payload["paper_headline"]["groups"][0]["rows"]] == [
        "Qwen Omni", "MOSS"]
