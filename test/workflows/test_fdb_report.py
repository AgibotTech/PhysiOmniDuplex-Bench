"""FDB 批次 / 跨批次汇总 `fdb_report`：自动落点、总表口径、命令行校验（零网络：合成 run）。"""

import json

import pytest

from agibot.workflows._shared import batch_report
from agibot.workflows.full_duplex_bench import event_metrics, fdb_report


def _make_run(run_dir, *, created_at=3.0, model="m", turn_detection="server_vad"):
    """造一个最小 run：一个 user_request 窗口 + 写好 `_run/event_metrics.json`。"""
    case = run_dir / "001_cases" / "timing" / "c1"
    case.mkdir(parents=True)
    (case / "annotation.json").write_text(json.dumps(
        {"windows": [{"kind": "user_request", "start": 0.0, "end": 2.0}]}), encoding="utf-8")
    (case / "run.json").write_text(json.dumps({
        "sut": "gpt_realtime", "input_duration_s": 10.0,
        "session": {"model": model, "turn_detection": turn_detection},
        "events": [{"at_s": created_at, "type": "response.created",
                    "data": {"response": {"id": "r1"}}}],
        "audio_onsets": [{"at_s": created_at + 0.5, "response_id": "r1"}],
        "cancels": []}), encoding="utf-8")
    event_metrics.write(run_dir)
    return run_dir


@pytest.fixture
def output_root(tmp_path, monkeypatch):
    root = tmp_path / "output"
    root.mkdir()
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", root)
    return root


def test_event_metrics_json_carries_report_version(tmp_path):
    run = _make_run(tmp_path / "r")
    payload = json.loads((run / "_run" / "event_metrics.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == event_metrics.EVENT_METRICS_VERSION


def test_batched_run_refreshes_batch_report_with_rules_copy(output_root):
    batch = output_root / "fdb_batch"
    first = _make_run(batch / "omni_x", created_at=3.0)
    _make_run(batch / "gpt_x", created_at=4.0)

    md = fdb_report.write_for_run(first)

    assert md == batch / "_reports" / "FDB_REPORT.md"
    payload = json.loads((batch / "_reports" / "FDB_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == fdb_report.FDB_BATCH_REPORT_VERSION
    assert [row["label"] for row in payload["rows"]] == ["gpt_x", "omni_x"]
    # 总表口径只走 event_metrics.headline()，不另写一套
    omni = event_metrics.summarize(first / "001_cases")
    assert payload["rows"][1]["headline"] == event_metrics.headline(omni)
    assert payload["rows"][1]["note"] == "m · server_vad"
    assert (batch / "_reports" / "rule_fdb.md").is_file()
    text = md.read_text(encoding="utf-8")
    assert "Median response latency (signal, s)" in text


def test_bare_run_under_output_root_writes_no_batch_report(output_root):
    run = _make_run(output_root / "solo")
    assert fdb_report.write_for_run(run) is None
    assert not (output_root / "_reports").exists()


def test_cli_labels_order_rows_and_mark_sub_rows(output_root, tmp_path):
    base = _make_run(output_root / "b1" / "omni")
    variant = _make_run(output_root / "b2" / "omni_svad", turn_detection="semantic_vad")
    out = tmp_path / "x" / "FDB_REPORT.md"

    code = fdb_report.main([str(base), str(variant), "--label", "Qwen Omni",
                            "--label", "^Semantic VAD", "--out", str(out)])

    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert "| Qwen Omni |" in text and "| *Semantic VAD* |" in text
    rows = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))["rows"]
    assert rows[1]["sub_of"] == "Qwen Omni"


def test_cli_label_count_must_match_targets(output_root, capsys):
    run = _make_run(output_root / "b" / "r1")
    assert fdb_report.main([str(run), "--label", "a", "--label", "b", "--stdout"]) == 2
    assert "--label" in capsys.readouterr().err


def test_cli_first_label_cannot_be_a_sub_row(output_root):
    run = _make_run(output_root / "b" / "r1")
    assert fdb_report.main([str(run), "--label", "^x", "--stdout"]) == 2


def test_cli_cross_batch_without_out_refuses_output_root(output_root, capsys):
    a = _make_run(output_root / "b1" / "r1")
    b = _make_run(output_root / "b2" / "r2")

    assert fdb_report.main([str(a), str(b)]) == 2
    assert "--out" in capsys.readouterr().err
    assert not (output_root / "_reports").exists()


def test_cli_single_batch_without_out_writes_its_reports_dir(output_root):
    batch = output_root / "b"
    _make_run(batch / "r1")
    _make_run(batch / "r2")

    assert fdb_report.main([str(batch)]) == 0
    assert (batch / "_reports" / "FDB_REPORT.md").is_file()
    assert (batch / "_reports" / "FDB_REPORT.json").is_file()


# ---------------------------------------------------------------- 论文口径（tab:duplex-events-results）

FDB_PAPER_HEADER = ("| System / VAD mode | " + " | ".join(event_metrics.HEADLINE_COLUMNS) + " |")


def test_headline_columns_are_the_paper_headers_verbatim():
    assert event_metrics.HEADLINE_COLUMNS == (
        "Response rate (user-requests, signal, %)",
        "Response rate (user-requests, audio, %)",
        "Interruption cancellation signal rate (%)",
        "Response rate (non-requests, %)",
        "Response rate (user-pauses, %)",
        "Median response latency (signal, s)",
        "Median response latency (audio, s)",
    )


@pytest.mark.parametrize("turn_detection, name", [
    ("server_vad", "GPT Realtime (server VAD)"),
    ("semantic_vad", "GPT Realtime (Semantic VAD)"),
])
def test_single_run_event_metrics_open_with_a_paper_row(tmp_path, turn_detection, name):
    run = _make_run(tmp_path / "r", turn_detection=turn_detection)
    text = (run / "_run" / "event_metrics.md").read_text(encoding="utf-8")
    assert text.index("## 论文口径") < text.index("**窗口事件**")
    assert FDB_PAPER_HEADER in text
    values = event_metrics.headline(event_metrics.summarize(run / "001_cases"))
    cells = [event_metrics.headline_cell(c, values[c]) for c in event_metrics.HEADLINE_COLUMNS]
    assert f"| {name} | " + " | ".join(cells) + " |" in text
    paper = json.loads((run / "_run" / "event_metrics.json").read_text(encoding="utf-8"))["paper_headline"]
    assert paper["table"] == "tab:duplex-events-results"
    assert paper["groups"][0]["rows"] == [{"system": name, "cells": cells}]


def test_paper_row_names_only_spell_out_vad_for_the_two_configurable_systems():
    assert event_metrics.paper_row_name("dashscope_duplex", "semantic_vad_ec") == \
        "Qwen Omni (Semantic VAD EC)"
    assert event_metrics.paper_row_name("moss_live", "server_implicit") == "MOSS"
    assert event_metrics.paper_row_name("doubao_duplex", "server_vad") == "Doubao"


def test_batch_report_paper_section_and_json(output_root):
    batch = output_root / "fdb_batch"
    first = _make_run(batch / "omni_x", created_at=3.0)
    _make_run(batch / "gpt_x", created_at=4.0)
    text = fdb_report.write_for_run(first).read_text(encoding="utf-8")
    assert text.index("## 论文口径") < text.index("## 0. 口径")
    assert FDB_PAPER_HEADER in text
    payload = json.loads((batch / "_reports" / "FDB_REPORT.json").read_text(encoding="utf-8"))
    paper = payload["paper_headline"]
    assert paper["table"] == "tab:duplex-events-results"
    assert paper["columns"][0] == "System / VAD mode"
    assert [row["system"] for row in paper["groups"][0]["rows"]] == ["gpt_x", "omni_x"]
