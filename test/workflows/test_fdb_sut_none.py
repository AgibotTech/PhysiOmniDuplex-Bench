"""`fdb --sut none` 是「只摊平不跑」：摊完素材就收，不判分、不出报告。

回归点：以前 `none` 照样走判据，写出一堆 `status: error` 的占位记录，收尾的报告
（只认事件口径、要求每条都有 `windows`）随即抛 `ValueError`，README 里的零成本试跑因此失败。
"""

from agibot.workflows.full_duplex_bench import run as fdb_run


def test_sut_none_only_materialises(tmp_path, monkeypatch):
    prepared = [{"case_id": "ch_001", "case_dir": str(tmp_path / "001_cases" / "ch" / "ch_001")}]
    calls = []
    monkeypatch.setattr(fdb_run, "import_cases",
                        lambda *a, **k: calls.append("import") or prepared)

    def _forbidden(*a, **k):
        raise AssertionError("--sut none 不应进入判据 / 报告")

    monkeypatch.setattr(fdb_run, "evaluate", _forbidden)
    monkeypatch.setattr(fdb_run, "write_report", _forbidden)

    run_dir, report = fdb_run.run(tmp_path / "run", case_spec=tmp_path / "cases", sut_kind="none")

    assert calls == ["import"]
    assert run_dir == tmp_path / "run"
    assert report is None
    assert not (run_dir / "002_metrics").exists()
