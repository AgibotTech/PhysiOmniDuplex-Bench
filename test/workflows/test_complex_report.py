"""复杂会话标准报告的口径守卫：沉默不记 0、原声/降噪分行、配对只在双有效场次上算。

守的是三件事，读错任何一件都会把报告当成绩单读歪：

1. 均分分母是**有分数的场次**；`no_reply` 记 null 的场次不进分母，另给「记 0」对照。
2. 原声与降噪是**两批素材**，按 case_id 的 `_denoised` 后缀分，绝不合成一行。
3. 配对比较只用**两版都有分数**的场次；样本不足时要明说「不能据此判断」。

另外守「不跨家」：批次报告里每家一行，不出现跨家平均。
"""

import json

from agibot.workflows.scene_response_bench import complex_report as cr


def _write_judge(run_dir, sut, case_id, rating, skipped=None):
    d = run_dir / "003_judge" / sut
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{case_id}.json").write_text(json.dumps({
        "case_id": case_id, "rating": rating, "skipped_reason": skipped,
        "rubric": "complex_request", "rubric_version": "scene-16",
    }, ensure_ascii=False), encoding="utf-8")


def test_summarize_excludes_no_reply_from_mean_and_gives_zero_control():
    rows = [
        {"case_id": "a", "rating": 2},
        {"case_id": "b", "rating": 0},
        {"case_id": "c", "rating": None, "skipped_reason": "no_reply"},
        {"case_id": "d", "rating": None, "skipped_reason": "no_reply"},
    ]
    s = cr.summarize(rows)
    assert s["n"] == 4
    assert s["valid"] == 2
    assert s["no_reply"] == 2
    assert s["mean"] == 1.0          # (2 + 0) / 2
    assert s["mean_zero"] == 0.5     # (2 + 0) / 4
    assert s["dist"] == {"0": 1, "2": 1}


def test_zero_rating_is_a_score_not_silence():
    rows = [{"case_id": "a", "rating": 0}, {"case_id": "b", "rating": None,
                                             "skipped_reason": "no_reply"}]
    s = cr.summarize(rows)
    assert s["valid"] == 1 and s["no_reply"] == 1
    assert s["mean"] == 0.0


def test_split_audio_by_suffix():
    rows = {"x": {}, "x_denoised": {}, "y": {}, "y_denoised": {}}
    original, denoised = cr.split_audio(rows)
    assert len(original) == 2 and len(denoised) == 2


def test_paired_only_uses_both_scored():
    rows = {
        "a": {"rating": 1}, "a_denoised": {"rating": 2},
        "b": {"rating": 2}, "b_denoised": {"rating": 2},
        "c": {"rating": None, "skipped_reason": "no_reply"}, "c_denoised": {"rating": 1},
        "d": {"rating": 3}, "d_denoised": {"rating": None, "skipped_reason": "no_reply"},
    }
    p = cr.paired(rows)
    assert p["pairs"] == 2           # c/d 各有一边没分，不算配对
    assert p["better"] == 1 and p["same"] == 1 and p["worse"] == 0
    assert p["delta"] == 0.5         # (+1 + 0) / 2
    assert p["mean_original"] == 1.5 and p["mean_denoised"] == 2.0


def test_verdict_says_insufficient_when_few_pairs():
    block = {"paired": {"pairs": 3, "better": 2, "worse": 0, "same": 1, "delta": 0.6,
                        "mean_original": 1.0, "mean_denoised": 1.6},
             "original": {"no_reply": 10}, "denoised": {"no_reply": 5}}
    assert "样本不足" in cr.verdict(block)


def test_verdict_gain_and_neutral():
    gain = {"paired": {"pairs": 40, "better": 20, "worse": 4, "same": 16, "delta": 0.4,
                       "mean_original": 1.0, "mean_denoised": 1.4},
            "original": {"no_reply": 0}, "denoised": {"no_reply": 1}}
    assert "增益" in cr.verdict(gain)
    neutral = {"paired": {"pairs": 40, "better": 7, "worse": 9, "same": 24, "delta": -0.02,
                          "mean_original": 1.4, "mean_denoised": 1.38},
               "original": {"no_reply": 0}, "denoised": {"no_reply": 0}}
    assert "基本无影响" in cr.verdict(neutral)


def test_render_includes_audio_and_paired_sections_when_denoised_present(tmp_path):
    run = tmp_path / "run_a"
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": ["omni"], "task": "complex_request"}), encoding="utf-8")
    _write_judge(run, "omni", "x", 1)
    _write_judge(run, "omni", "x_denoised", 2)
    text = cr.render(run)
    assert "原声 vs 降噪" in text
    assert "配对比对" in text
    assert "| omni |" in text


def test_render_skips_audio_sections_without_denoised(tmp_path):
    run = tmp_path / "run_b"
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": ["omni"], "task": "complex_request"}), encoding="utf-8")
    _write_judge(run, "omni", "x", 1)
    text = cr.render(run)
    assert "不做原声/降噪比对" in text


def test_batch_report_has_no_cross_family_mean(tmp_path):
    batch = tmp_path / "batch"
    for tag, sut, ratings in (("a", "omni", [2, 2]), ("b", "doubao", [0, 0])):
        run = batch / f"run_{tag}"
        (run / "_run").mkdir(parents=True)
        (run / "_run" / "run_summary.json").write_text(json.dumps(
            {"suts": [sut], "task": "complex_request"}), encoding="utf-8")
        for index, rating in enumerate(ratings):
            _write_judge(run, sut, f"c{index}", rating)
    text = cr.render_batch(batch)
    # 每家一行；2.0 与 0.0 都在，但不出现把两家合成 1.0 的总分行
    assert "| omni |" in text and "| doubao |" in text
    assert "合计" not in text


def test_write_run_report_writes_md_and_json(tmp_path):
    run = tmp_path / "run_c"
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": ["gpt"], "task": "complex_request"}), encoding="utf-8")
    _write_judge(run, "gpt", "x", 1)
    md = cr.write_run_report(run)
    assert md.is_file()
    payload = json.loads((run / "_run" / "complex_report.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == cr.REPORT_VERSION
    assert "version" not in payload
    assert payload["suts"]["gpt"]["overall"]["valid"] == 1


def test_render_sections_keeps_batches_separate(tmp_path):
    sections = []
    for name, ratings in (("first", [2, 2]), ("last", [0, 0])):
        batch = tmp_path / name
        run = batch / f"run_{name}"
        (run / "_run").mkdir(parents=True)
        (run / "_run" / "run_summary.json").write_text(json.dumps(
            {"suts": ["omni"], "task": "complex_request"}), encoding="utf-8")
        for index, rating in enumerate(ratings):
            _write_judge(run, "omni", f"c{index}", rating)
        sections.append((name, batch))
    text = cr.render_sections(sections)
    assert "## 1. first" in text and "## 2. last" in text
    assert "不可跨段并排" in text


def _make_run(batch, tag, sut, ratings):
    run = batch / f"run_{tag}"
    (run / "_run").mkdir(parents=True, exist_ok=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": [sut], "task": "complex_request"}), encoding="utf-8")
    for index, rating in enumerate(ratings):
        _write_judge(run, sut, f"c{index}", rating)
    return run


def test_main_multiple_targets_writes_sectioned_report_to_common_parent(tmp_path):
    batch_a = tmp_path / "batch_a"
    batch_b = tmp_path / "batch_b"
    _make_run(batch_a, "a", "omni", [2])
    _make_run(batch_b, "b", "omni", [1])
    code = cr.main([str(batch_a), str(batch_b)])
    assert code == 0
    out = tmp_path / "_reports" / "COMPLEX_REPORT.md"
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "## 1. batch_a" in text and "## 2. batch_b" in text


def test_main_single_batch_uses_sectioned_format(tmp_path):
    batch = tmp_path / "batch_c"
    _make_run(batch, "c", "omni", [2])
    assert cr.main([str(batch)]) == 0
    text = (batch / "_reports" / "COMPLEX_REPORT.md").read_text(encoding="utf-8")
    # 单批也是分段形式（一段），不是另一种版式
    assert "## 1. batch_c" in text


def test_main_accepts_run_dir_as_section(tmp_path):
    batch = tmp_path / "batch_d"
    run = _make_run(batch, "d", "omni", [3])
    out = tmp_path / "x.md"
    assert cr.main([str(run), "--out", str(out), "--label", "只跑一家"]) == 0
    text = out.read_text(encoding="utf-8")
    assert "## 1. 只跑一家" in text and "| omni |" in text


def test_main_label_count_must_match_targets(tmp_path):
    batch = tmp_path / "batch_e"
    _make_run(batch, "e", "omni", [1])
    assert cr.main([str(batch), "--label", "a", "--label", "b"]) == 2


def test_batch_report_writes_a_same_source_json(tmp_path):
    batch = tmp_path / "batch_f"
    _make_run(batch, "f", "omni", [2, 1])
    md = cr.write_batch_report(batch)
    assert md == batch / "_reports" / "COMPLEX_REPORT.md"
    payload = json.loads((batch / "_reports" / "COMPLEX_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == cr.REPORT_VERSION
    assert payload["sections"][0]["blocks"][0]["overall"]["valid"] == 2


def test_main_single_run_writes_the_same_lowercase_report_as_the_pipeline(tmp_path):
    """命令行单个 run 与判分收尾是同一个产物：`_run/complex_report.{md,json}`，不另起大写文件。"""
    run = _make_run(tmp_path / "batch_g", "g", "omni", [3])
    assert cr.main([str(run)]) == 0
    names = {path.name for path in (run / "_run").iterdir()}
    assert {"complex_report.md", "complex_report.json"} <= names
    assert "COMPLEX_REPORT.md" not in names


def test_main_multiple_targets_under_output_root_require_out(tmp_path, monkeypatch, capsys):
    from agibot.workflows._shared import batch_report

    root = tmp_path / "output"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", root)
    batch_a, batch_b = root / "batch_a", root / "batch_b"
    _make_run(batch_a, "a", "omni", [2])
    _make_run(batch_b, "b", "omni", [1])
    assert cr.main([str(batch_a), str(batch_b)]) == 2
    assert "--out" in capsys.readouterr().err
    assert not (root / "_reports").exists()

    out = tmp_path / "merged.md"
    assert cr.main([str(batch_a), str(batch_b), "--out", str(out)]) == 0
    assert out.is_file() and out.with_suffix(".json").is_file()


# --- 报告顶部的论文口径表：按素材选列（单一素材 → Summary，配对素材 → raw → denoised） ---

def _paper_table(text):
    start = text.index("## 论文口径")
    return text[start:text.index("## ", start + 3)]


def test_paper_headline_single_material_is_summary_column_in_paper_order(tmp_path):
    batch = tmp_path / "ct"
    _make_run(batch, "m", "moss_live", [2, None])
    _make_run(batch, "o", "dashscope_omni", [1, 2])
    text = (cr.write_batch_report(batch)).read_text(encoding="utf-8")
    table = _paper_table(text)
    assert "`tab:order-revision-results`" in table
    assert "| System | Summary (0–3) |" in table
    assert table.index("| Qwen Omni | 1.50 |") < table.index("| MOSS | 2.00 |")
    assert text.index("## 论文口径") < text.index("\n## 1.")
    payload = json.loads((batch / "_reports" / "COMPLEX_REPORT.json").read_text(encoding="utf-8"))
    head = payload["paper_headline"][0]
    assert head["columns"] == ["System", "Summary (0–3)"]
    assert head["groups"][0]["rows"][0] == {"system": "Qwen Omni", "cells": ["1.50"]}


def test_paper_headline_paired_material_is_raw_to_denoised(tmp_path):
    run = tmp_path / "script" / "run_g"
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": ["gemini_live"], "task": "complex_request"}), encoding="utf-8")
    for case_id, rating in (("s1", 1), ("s1_denoised", 2), ("s2", 0), ("s2_denoised", 1)):
        _write_judge(run, "gemini_live", case_id, rating)
    md = cr.write_run_report(run)
    table = _paper_table(md.read_text(encoding="utf-8"))
    assert "`tab:speaker-results`" in table
    assert "| System | Service Request Tracking (0–3) |" in table
    assert "| Gemini Live | 0.50 → 1.50 (+1.00) |" in table
    assert "配对双有效 n / 平均 Δ：Gemini Live 2 / +1.00" in table
    payload = json.loads((run / "_run" / "complex_report.json").read_text(encoding="utf-8"))
    assert payload["paper_headline"]["groups"][0]["rows"][0]["cells"] == ["0.50 → 1.50 (+1.00)"]


def test_paper_headline_sections_each_follow_their_own_material(tmp_path):
    ct = tmp_path / "ct"
    _make_run(ct, "a", "doubao_duplex", [2])
    script = tmp_path / "script"
    run = script / "run_b"
    (run / "_run").mkdir(parents=True)
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"suts": ["doubao_duplex"], "task": "complex_request"}), encoding="utf-8")
    _write_judge(run, "doubao_duplex", "s1", 1)
    _write_judge(run, "doubao_duplex", "s1_denoised", 1)
    text = cr.render_sections([("前", ct), ("后", script)])
    top = text[text.index("## 论文口径"):text.index("\n## 1.")]
    assert top.count("### ") == 2
    assert "Summary (0–3)" in top and "Service Request Tracking (0–3)" in top
