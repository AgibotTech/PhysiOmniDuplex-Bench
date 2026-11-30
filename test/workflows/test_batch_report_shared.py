"""`_shared/batch_report`：批次级报告的统一落点与「不写 output/ 根目录」约定。"""

import json

import pytest

from agibot.workflows._shared import batch_report as br


@pytest.fixture
def output_root(tmp_path, monkeypatch):
    root = tmp_path / "output"
    root.mkdir()
    monkeypatch.setattr(br, "OUTPUT_DIR", root)
    return root


def test_batch_dir_of_distinguishes_batched_and_bare_runs(output_root):
    batched = output_root / "batch_x" / "run_a"
    bare = output_root / "run_b"
    batched.mkdir(parents=True)
    bare.mkdir()

    assert br.batch_dir_of(batched) == (output_root / "batch_x").resolve()
    assert br.batch_dir_of(bare) is None


def test_write_batch_report_writes_md_and_json_with_version(output_root):
    batch = output_root / "batch_x"
    md = br.write_batch_report(batch, "OBJECT", "# t\n", {"suts": {}}, report_version="v1")

    assert md == batch / "_reports" / "OBJECT_REPORT.md"
    assert md.read_text(encoding="utf-8") == "# t\n"
    payload = json.loads((batch / "_reports" / "OBJECT_REPORT.json").read_text(encoding="utf-8"))
    assert payload == {"suts": {}, "report_version": "v1"}


def test_variant_goes_after_report(output_root):
    md, js = br.report_paths(output_root / "b", "PROACTIVE", "m2")
    assert md.name == "PROACTIVE_REPORT_m2.md" and js.name == "PROACTIVE_REPORT_m2.json"


def test_default_out_dir_never_points_at_output_root(output_root):
    a, b = output_root / "batch_x" / "r1", output_root / "batch_x" / "r2"
    c = output_root / "batch_y" / "r3"
    for path in (a, b, c):
        path.mkdir(parents=True)

    assert br.default_out_dir([a, b]) == (output_root / "batch_x" / "_reports").resolve()
    assert br.default_out_dir([output_root / "batch_x"]) == (output_root / "batch_x" / "_reports").resolve()
    assert br.default_out_dir([a, c]) is None
    assert br.default_out_dir([output_root]) is None
