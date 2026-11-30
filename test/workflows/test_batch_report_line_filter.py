"""一个 `--batch` 里混放多条评测线 / 多个剖面时，各线的批次报告只认自己的 run。

回归点（2026-11-30 README 冒烟实测）：批次报告曾只看「目录下有没有 `run_summary.json` /
`report.json`」——物品感知读到感知线的真值崩在 `KeyError: 'bbox_xyxy'`；复杂会话把主动服务、
翻译 run 的分数当成终态汇总分进了论文口径表；SCENE_REPORT 多出一排空行；主动服务只认
`proactive_service_<cue_mode>_*` 这种目录名，换个 `--name` 就整份报告为空。
"""

import json

from agibot.workflows.object_perception_bench import report as object_report
from agibot.workflows.perception_bench import report as perception_report
from agibot.workflows.scene_response_bench import complex_report, proactive_report
from agibot.workflows.scene_response_bench import report as scene_report


def _run(batch, name, summary, report=None):
    run = batch / name
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    if report is not None:
        (run / "_run" / "report.json").write_text(json.dumps(report), encoding="utf-8")
    return run


def _mixed_batch(tmp_path):
    batch = tmp_path / "mixed_batch"
    runs = {
        "perceive": _run(batch, "perceive_x", {"suts": ["moss_live"]},
                         {"report_version": "perception-report-2",
                          "rows": {"moss_live": [{"case_id": "raw_01"}]}}),
        "object": _run(batch, "object_x", {"suts": ["moss_live"], "coord_contract": "norm1000"},
                       {"report_version": "object-report-2", "summary": {}}),
        "pro_m1": _run(batch, "pro_m1_x", {"task": "proactive_service", "cue_mode": "none",
                                           "suts": ["moss_live"]},
                       {"report_version": "scene-report-2", "rows": {"moss_live": []}}),
        "pro_m2": _run(batch, "pro_m2_x", {"task": "proactive_service", "cue_mode": "audio",
                                           "suts": ["gemini_live"]},
                       {"report_version": "scene-report-2", "rows": {"gemini_live": []}}),
        "complex": _run(batch, "complex_x", {"task": "complex_request", "cue_mode": "audio",
                                             "suts": ["moss_live"]},
                        {"report_version": "scene-report-2", "rows": {"moss_live": []}}),
        "preset": _run(batch, "preset_x", {"task": "preset_service", "cue_mode": "none",
                                           "suts": ["moss_live"]},
                       {"report_version": "scene-report-2", "rows": {"moss_live": []}}),
    }
    # 真值：物品感知是一个框，感知线是说话人/回合（没有 `bbox_xyxy`，旧代码正是读它崩的）。
    for key, gt in (("object", {"case_id": "c1", "bbox_xyxy": [0, 0, 10, 10]}),
                    ("perceive", {"case_id": "raw_01", "speakers": [], "turns": []})):
        (runs[key] / "000_gt").mkdir()
        (runs[key] / "000_gt" / f"{gt['case_id']}.json").write_text(json.dumps(gt), encoding="utf-8")
    return batch, runs


def test_object_batch_only_reads_object_runs(tmp_path):
    batch, runs = _mixed_batch(tmp_path)
    assert object_report._batch_run_dirs(batch) == [runs["object"]]


def test_perception_batch_only_reads_perception_runs(tmp_path):
    batch, _ = _mixed_batch(tmp_path)
    entries = perception_report._batch_entries(batch)
    assert [entry["run"] for entry in entries] == ["perceive_x"]


def test_scene_batch_only_reads_preset_runs(tmp_path):
    batch, runs = _mixed_batch(tmp_path)
    assert scene_report._batch_run_dirs(batch) == [runs["preset"]]


def test_complex_batch_only_reads_complex_runs(tmp_path):
    batch, runs = _mixed_batch(tmp_path)
    assert complex_report._batch_run_dirs(batch) == [runs["complex"]]


def test_proactive_batch_reads_by_task_and_cue_mode_not_dir_name(tmp_path):
    batch, runs = _mixed_batch(tmp_path)
    assert proactive_report._run_dir(batch, "m1") == {"moss_live": runs["pro_m1"]}
    assert proactive_report._run_dir(batch, "m2") == {"gemini_live": runs["pro_m2"]}
