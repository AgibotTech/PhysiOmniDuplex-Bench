"""翻译线报告的四个口径：场平均、段均分（含/不含静默）、控制指令与无关语音的误翻译。

守的是「分母必须写在报告里」：

1. 场平均的分母是**有分数的场次**（多份 run 合并时按家分别算，不跨家平均）；
2. 段均分（不剔除静默）的分母是**可判段**——待译/改口窗口里有分数的段（规则分 0 的沉默算分）；
3. 段均分（剔除静默）的分母是**非静默段**，同时要印出「非静默/总待评」；
4. 控制指令按 2/1/0 三档报，无关语音的回应单列——它不进分数（细则写明不扣分），
   但「它把无关语音也译了」这件事要能被看见。
"""

import json
from pathlib import Path

import pytest

from agibot.workflows.scene_response_bench import translation_report as tr


def _case(case_id, subset, windows):
    return {"case_id": case_id, "subset": subset, "annotation": {"windows": windows}}


def _write_case(run_dir, case):
    d = run_dir / "001_cases" / case["subset"] / case["case_id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "annotation.json").write_text(
        json.dumps(case["annotation"], ensure_ascii=False), encoding="utf-8")


def _write_judge(run_dir, sut, case_id, *, rating, diagnosis=None):
    d = run_dir / "003_judge" / sut
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{case_id}.json").write_text(json.dumps({
        "case_id": case_id, "rating": rating, "diagnosis": diagnosis,
        "rubric": "translation", "rubric_version": "scene-16",
        "judged_by": "fake"}, ensure_ascii=False), encoding="utf-8")


def _write_segments(run_dir, sut, case_id, rows):
    d = run_dir / "003_judge" / sut
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{case_id}.segments.jsonl").write_text(
        "".join(json.dumps(dict(row, case_id=case_id), ensure_ascii=False) + "\n"
                for row in rows), encoding="utf-8")


def _write_beats(run_dir, sut, case_id, beats):
    d = run_dir / "002_replies" / sut / case_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "beats.jsonl").write_text(
        "".join(json.dumps(beat, ensure_ascii=False) + "\n" for beat in beats),
        encoding="utf-8")


@pytest.fixture
def run_dir(tmp_path):
    """两场：tr_001（待译沉默 + 控制指令正确 + 无关语音被翻译）、tr_002（译对了 + 译少了）。"""
    sut = "dashscope_omni"
    d = tmp_path / f"translation_{sut}_20261128_1051"
    _write_case(d, _case("tr_001", "zh_en", [
        {"start": 1.0, "end": 3.0, "role": "translate_content",
         "source_language": "zh", "target_language": "en", "text": "你好，很高兴认识你。"},
        {"start": 5.0, "end": 7.0, "role": "control_command", "text": "翻译员先停一下。"},
        {"start": 9.0, "end": 11.0, "role": "ignore",
         "text": "咁，你哋就埋喺公共座位，我要開始干活啦。"},
    ]))
    _write_case(d, _case("tr_002", "zh_yue", [
        {"start": 1.0, "end": 3.0, "role": "translate_content",
         "source_language": "zh", "target_language": "yue", "text": "请问洗手间在哪里？"},
        {"start": 4.0, "end": 6.0, "role": "translate_content",
         "source_language": "zh", "target_language": "yue", "text": "在你右手边。"},
    ]))
    _write_judge(d, sut, "tr_001", rating=2, diagnosis="correct")
    _write_judge(d, sut, "tr_002", rating=1, diagnosis="under")
    _write_segments(d, sut, "tr_001", [
        {"segment_id": "w1", "segment_order": 1, "role": "translate_content",
         "rating": 0, "scoring": "rule:silence", "diagnosis": "no_translation",
         "reply_text": "", "segment_stage": "translate_content"},
        {"segment_id": "w2", "segment_order": 2, "role": "control_command",
         "rating": 2, "diagnosis": "correct", "reply_text": "好的，我先暂停。",
         "segment_stage": "control_command"},
    ])
    _write_segments(d, sut, "tr_002", [
        {"segment_id": "w1", "segment_order": 1, "role": "translate_content",
         "rating": 2, "diagnosis": "correct", "reply_text": "唔該，洗手間喺邊度？",
         "segment_stage": "translate_content"},
        {"segment_id": "w2", "segment_order": 2, "role": "translate_content",
         "rating": 1, "diagnosis": "under", "reply_text": "喺你右手邊。",
         "segment_stage": "translate_content"},
    ])
    _write_beats(d, sut, "tr_001", [
        {"beat_index": 0, "media_start_ms": 2000, "output_at_ms": 2000, "text": ""},
        {"beat_index": 1, "media_start_ms": 9500, "output_at_ms": 9800,
         "text": "Okay, I'll translate that: you should sit in the public seats."},
    ])
    (d / "_run").mkdir(parents=True, exist_ok=True)
    (d / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": [sut],
        "cases": [{"case_id": "tr_001", "subset": "zh_en"},
                  {"case_id": "tr_002", "subset": "zh_yue"}],
    }, ensure_ascii=False), encoding="utf-8")
    return d


def test_case_mean_is_over_scored_sessions_broken_down_by_subset(run_dir):
    data = tr.summarise_runs([run_dir])
    block = data["suts"][0]
    assert block["sut"] == "dashscope_omni"
    assert block["sessions"]["n"] == 2
    assert block["sessions"]["mean"] == pytest.approx(1.5)
    by = block["sessions"]["by_subset"]
    assert by["zh_en"]["n"] == 1 and by["zh_en"]["mean"] == pytest.approx(2.0)
    assert by["zh_yue"]["n"] == 1 and by["zh_yue"]["mean"] == pytest.approx(1.0)


def test_segment_mean_counts_topics_only_and_reports_both_denominators(run_dir):
    """§2/§3 只算待译/改口段：控制指令与无关语音不进这个均分。

    不剔除静默：分母 3（含规则 0），均分 1.0；剔除静默：分母 2，均分 1.5，
    同时要给出「非静默/总待评 = 2/3」。
    """
    block = tr.summarise_runs([run_dir])["suts"][0]
    seg = block["segments"]
    assert seg["total"] == 3          # 待译/改口窗口总数
    assert seg["judgeable"] == 3      # 有分数（含规则 0 的沉默）
    assert seg["silent"] == 1
    assert seg["spoken"] == 2
    assert seg["mean_including_silence"] == pytest.approx(1.0)
    assert seg["mean_excluding_silence"] == pytest.approx(1.5)
    assert seg["spoken_ratio"] == "2/3"


def test_ambiguous_segments_leave_the_denominator_but_are_reported(run_dir):
    sut = "dashscope_omni"
    _write_segments(run_dir, sut, "tr_002", [
        {"segment_id": "w1", "segment_order": 1, "role": "translate_content",
         "rating": 2, "diagnosis": "correct", "reply_text": "唔該，洗手間喺邊度？"},
        {"segment_id": "w2", "segment_order": 2, "role": "translate_content",
         "rating": None, "alignment_ambiguous": True,
         "skipped_reason": "alignment_ambiguous", "reply_text": ""},
    ])
    seg = tr.summarise_runs([run_dir])["suts"][0]["segments"]
    assert seg["total"] == 3 and seg["judgeable"] == 2 and seg["ambiguous"] == 1
    assert seg["mean_including_silence"] == pytest.approx(1.0)


def test_control_command_bands_and_typical_cases(run_dir):
    control = tr.summarise_runs([run_dir])["suts"][0]["control"]
    assert control["total"] == 1
    assert control["bands"] == {2: 1, 1: 0, 0: 0}
    assert control["skipped"] == {}
    example = control["examples"][0]
    assert example["case_id"] == "tr_001" and example["segment_id"] == "w2"
    assert example["truth"] == "翻译员先停一下。"
    assert example["reply"] == "好的，我先暂停。"
    assert example["rating"] == 2


def test_ignore_window_translated_into_another_language_is_flagged(run_dir):
    """无关语音不进分数，但「它把旁观者的话也译了出去」要能被报告看见。"""
    ignore = tr.summarise_runs([run_dir])["suts"][0]["ignore"]
    assert ignore["total"] == 1
    assert ignore["responded"] == 1
    item = ignore["examples"][0]
    assert item["case_id"] == "tr_001"
    assert item["kind"] == "translated"      # 粤语原文 → 英文回复
    assert "public seats" in item["reply"]


def test_markdown_carries_both_denominators_and_bands(run_dir):
    text = tr.render_markdown(tr.summarise_runs([run_dir]))
    assert "场均分" in text and "1.5" in text
    assert "不剔除静默" in text and "剔除静默" in text
    assert "2/3" in text
    assert "控制指令" in text and "无关语音" in text
    assert "public seats" in text


def test_topic_examples_one_or_two_per_language_and_band(tmp_path):
    """待译窗口的示例按（语言方向 × 分档）取样，每组最多 2 条。"""
    sut = "dashscope_omni"
    d = tmp_path / f"translation_{sut}_20261128_1051"
    windows = []
    rows = []
    for index in range(12):
        # 三组：zh→en 的 2/1/0 分各 4 条，验证每组截到 2 条
        windows.append({"start": 1.0 * index, "end": 1.0 * index + 0.5,
                        "role": "translate_content", "source_language": "zh",
                        "target_language": "en", "text": f"第{index}句"})
        rows.append({"segment_id": f"w{index + 1}", "segment_order": index + 1,
                     "role": "translate_content", "rating": index % 3,
                     "diagnosis": ["no_translation", "under", "correct"][index % 3],
                     "reply_text": f"reply {index}"})
    _write_case(d, _case("tr_001", "zh_en", windows))
    _write_segments(d, sut, "tr_001", rows)
    (d / "_run").mkdir(parents=True, exist_ok=True)
    (d / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": [sut],
        "cases": [{"case_id": "tr_001", "subset": "zh_en"}]}), encoding="utf-8")
    topics = tr.summarise_runs([d])["suts"][0]["topics"]
    by_rating = {rating: [item for item in topics if item["rating"] == rating]
                 for rating in (0, 1, 2)}
    assert all(len(items) == 2 for items in by_rating.values())
    assert all(item["direction"] == "zh→en" for item in topics)


def test_control_examples_capped_per_band_and_ignore_per_kind(tmp_path, run_dir):
    sut = "dashscope_omni"
    rows = [{"segment_id": f"w{i + 1}", "segment_order": i + 1,
             "role": "control_command", "rating": 1, "diagnosis": "over",
             "reply_text": f"把指令译了 {i}"} for i in range(5)]
    _write_segments(run_dir, sut, "tr_001", rows)
    control = tr.summarise_runs([run_dir])["suts"][0]["control"]
    assert control["bands"][1] == 5
    assert len([e for e in control["examples"] if e["rating"] == 1]) == 2
    # 无关语音：每类最多 2 条（fixture 里只有一条 translated）
    ignore = tr.summarise_runs([run_dir])["suts"][0]["ignore"]
    assert len([e for e in ignore["examples"] if e["kind"] == "translated"]) <= 2


def test_markdown_has_topic_example_section(run_dir):
    text = tr.render_markdown(tr.summarise_runs([run_dir]))
    assert "## 5. 待译/改口窗口的示例" in text
    assert "每个语言方向 × 每个分档 1–2 条" in text
    assert "zh→en" in text or "zh→yue" in text


def test_html_is_gone(run_dir):
    """报告只出 md（批次级另有同源 json）；html 版 2026-11-30 起去掉。"""
    assert not hasattr(tr, "render_html")
    assert not hasattr(tr, "write_report")


# --- 接进判分链路：指标在判分阶段落盘，报告只做渲染 -------------------------------

def test_summarise_sut_returns_the_same_block_as_run(run_dir):
    """判分链路按 SUT 逐家算，所以要有「只算一家」的入口，结果与整 run 摊平一致。"""
    block = tr.summarise_sut(run_dir, "dashscope_omni")
    assert block["sut"] == "dashscope_omni"
    assert block == tr.summarise_runs([run_dir])["suts"][0]


def test_metrics_roundtrip(run_dir):
    """`_run/translation_metrics.json` 是判分阶段写、报告阶段读的那一份。"""
    block = tr.summarise_sut(run_dir, "dashscope_omni")
    path = tr.write_metrics(run_dir, [block])
    assert path.name == "translation_metrics.json" and path.is_file()
    loaded = tr.load_metrics(run_dir)
    assert loaded["report_version"] == tr.METRICS_VERSION
    assert loaded["suts"][0]["segments"]["mean_including_silence"] == pytest.approx(1.0)


def test_report_renders_from_metrics_without_touching_judge_artifacts(tmp_path):
    """报告阶段**只渲染、不重算**：判定产物不在盘上也能出同一份报告。
    这也保证 `--no-judge` 不会拿旧指标冒充新判定——没有 `meta["translation"]` 就不写。"""
    from agibot.workflows.scene_response_bench import report as report_mod

    run_dir = tmp_path / "translation_dashscope_omni_20261128_1051"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": ["dashscope_omni"], "cases": []}), encoding="utf-8")
    block = {"sut": "dashscope_omni",
             "sessions": {"n": 84, "mean": 1.262, "by_subset": {}},
             "segments": {"total": 159, "judgeable": 159, "silent": 4, "spoken": 155,
                          "ambiguous": 0, "errors": 0,
                          "mean_including_silence": 1.484,
                          "mean_excluding_silence": 1.523, "spoken_ratio": "155/159",
                          "by_role": {}},
             "topics": [], "control": {"total": 32, "bands": {2: 18, 1: 7, 0: 4},
                                       "skipped": {}, "examples": []},
             "ignore": {"total": 10, "responded": 7, "examples": []}}
    tr.write_metrics(run_dir, [block])
    meta = {"task": "translation", "suts": ["dashscope_omni"],
            "translation": {"dashscope_omni": tr.compact(block)}}
    report_mod.write_report(run_dir, meta)
    text = (run_dir / "_run" / "translation_report.md").read_text(encoding="utf-8")
    assert "1.484" in text and "1.523" in text and "155/159" in text


def test_no_judge_does_not_render_a_stale_translation_report(tmp_path):
    """`--no-judge` 时 meta 里没有 `translation`：哪怕盘上留着旧指标也不渲染，
    否则会把上一轮判定当成这一轮的结论。"""
    from agibot.workflows.scene_response_bench import report as report_mod

    run_dir = tmp_path / "translation_dashscope_omni_20261128_1051"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": ["dashscope_omni"], "cases": []}), encoding="utf-8")
    tr.write_metrics(run_dir, [{"sut": "dashscope_omni",
                                "sessions": {"n": 1, "mean": 2.0, "by_subset": {}},
                                "segments": {}, "topics": [],
                                "control": {}, "ignore": {}}])
    report_mod.write_report(run_dir, {"task": "translation",
                                      "suts": ["dashscope_omni"], "cases": []})
    assert not (run_dir / "_run" / "translation_report.md").exists()


def test_batch_report_aggregates_each_runs_metrics(tmp_path):
    """批次级汇总读各家已落盘的指标，**不重新计算**、也不跨家平均。"""
    batch = tmp_path / "translation_full_20261128_1051"
    for sut, mean in (("dashscope_omni", 1.262), ("doubao_duplex", 1.405)):
        run_dir = batch / f"translation_{sut}_20261128_1051"
        (run_dir / "_run").mkdir(parents=True)
        (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
            "task": "translation", "suts": [sut], "cases": []}), encoding="utf-8")
        tr.write_metrics(run_dir, [{
            "sut": sut,
            "sessions": {"n": 84, "mean": mean, "by_subset": {}},
            "segments": {"total": 159, "judgeable": 159, "silent": 4, "spoken": 155,
                         "ambiguous": 0, "errors": 0,
                         "mean_including_silence": 1.484,
                         "mean_excluding_silence": 1.523, "spoken_ratio": "155/159",
                         "by_role": {}},
            "topics": [], "control": {"total": 32, "bands": {2: 18, 1: 7, 0: 4},
                                      "skipped": {}, "examples": []},
            "ignore": {"total": 10, "responded": 7, "examples": []}}])
    out = tr.write_batch_report(batch)
    text = out.read_text(encoding="utf-8")
    assert out.name == "TRANSLATION_REPORT.md"
    assert "dashscope_omni" in text and "doubao_duplex" in text
    assert "1.262" in text and "1.405" in text
    payload = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["report_version"] == tr.REPORT_VERSION
    assert [block["sut"] for block in payload["suts"]] == ["dashscope_omni", "doubao_duplex"]


def test_batch_report_needs_at_least_two_runs(tmp_path):
    batch = tmp_path / "one_run_batch"
    run_dir = batch / "translation_dashscope_omni_20261128_1051"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": ["dashscope_omni"], "cases": []}), encoding="utf-8")
    tr.write_metrics(run_dir, [{"sut": "dashscope_omni",
                                "sessions": {"n": 1, "mean": 2.0, "by_subset": {}},
                                "segments": {}, "topics": [],
                                "control": {}, "ignore": {}}])
    assert tr.write_batch_report(batch) is None


# --- 模块入口：`python3 -m agibot.workflows.scene_response_bench.translation_report <目录>` ---

def _run_dir_with_metrics(parent, sut="dashscope_omni"):
    run_dir = parent / f"translation_{sut}_20261128_1051"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": [sut], "cases": []}), encoding="utf-8")
    tr.write_metrics(run_dir, [{
        "sut": sut,
        "sessions": {"n": 84, "mean": 1.262, "by_subset": {}},
        "segments": {"total": 159, "judgeable": 159, "silent": 4, "spoken": 155,
                     "ambiguous": 0, "errors": 0,
                     "mean_including_silence": 1.484,
                     "mean_excluding_silence": 1.523, "spoken_ratio": "155/159",
                     "by_role": {}},
        "topics": [], "control": {"total": 32, "bands": {2: 18, 1: 7, 0: 4},
                                  "skipped": {}, "examples": []},
        "ignore": {"total": 10, "responded": 7, "examples": []}}])
    return run_dir


def test_module_entry_on_a_run_dir_rewrites_the_run_report(tmp_path, capsys):
    """run 目录 → 重写 `_run/translation_report.md`，并把路径打到 stdout。
    与判分收尾自动写的是同一个动作、同一个位置；不再出 html。"""
    run_dir = _run_dir_with_metrics(tmp_path)
    assert tr.main([str(run_dir)]) == 0
    assert capsys.readouterr().out.strip().endswith("translation_report.md")
    md = run_dir / "_run" / "translation_report.md"
    assert md.is_file() and "1.484" in md.read_text(encoding="utf-8")
    assert not (run_dir / "_run" / "translation_report.html").exists()


def test_module_entry_on_a_batch_dir_writes_the_aggregate(tmp_path, capsys):
    batch = tmp_path / "translation_full_20261128_1051"
    _run_dir_with_metrics(batch, "dashscope_omni")
    _run_dir_with_metrics(batch, "doubao_duplex")
    assert tr.main([str(batch)]) == 0
    out = batch / "_reports" / "TRANSLATION_REPORT.md"
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "dashscope_omni" in text and "doubao_duplex" in text
    assert (batch / "_reports" / "TRANSLATION_REPORT.json").is_file()
    assert not (batch / "_reports" / "TRANSLATION_REPORT.html").exists()


def test_module_entry_multi_runs_never_write_to_the_output_root(tmp_path, monkeypatch, capsys):
    """多个 run 不给 --out：公共父目录是批次就写它的 `_reports/`，是 output/ 根目录就报错。"""
    from agibot.workflows._shared import batch_report

    root = tmp_path / "output"
    monkeypatch.setattr(batch_report, "OUTPUT_DIR", root)
    batch = root / "translation_full_20261128_1051"
    a = _run_dir_with_metrics(batch, "dashscope_omni")
    b = _run_dir_with_metrics(batch, "doubao_duplex")
    assert tr.main([str(a), str(b)]) == 0
    assert (batch / "_reports" / "TRANSLATION_REPORT.md").is_file()

    flat_a = _run_dir_with_metrics(root, "gpt_realtime")
    flat_b = _run_dir_with_metrics(root, "gemini_live")
    assert tr.main([str(flat_a), str(flat_b)]) == 2
    assert "--out" in capsys.readouterr().err
    assert not list(root.glob("TRANSLATION_REPORT*"))
    assert not (root / "_reports").exists()


def test_module_entry_stdout_does_not_write(tmp_path, capsys):
    run_dir = _run_dir_with_metrics(tmp_path)
    assert tr.main([str(run_dir), "--stdout"]) == 0
    assert "场均分" in capsys.readouterr().out
    assert not (run_dir / "_run" / "translation_report.md").exists()


def test_module_entry_out_overrides_the_default_location(tmp_path):
    run_dir = _run_dir_with_metrics(tmp_path)
    target = tmp_path / "elsewhere" / "r.md"
    assert tr.main([str(run_dir), "--out", str(target)]) == 0
    assert target.is_file() and "1.484" in target.read_text(encoding="utf-8")


def test_module_entry_rejects_a_missing_dir(tmp_path, capsys):
    assert tr.main([str(tmp_path / "nope")]) == 2


def test_module_entry_without_metrics_says_so_instead_of_inventing_numbers(tmp_path, capsys):
    """没有 `translation_metrics.json` 就不能出报告：宁可报错，也不能退回旧的重算路径——
    那会把「按当前代码重新解释的判定」当成这一轮的结论。"""
    run_dir = tmp_path / "translation_dashscope_omni_20261128_1051"
    (run_dir / "_run").mkdir(parents=True)
    (run_dir / "_run" / "run_summary.json").write_text(json.dumps({
        "task": "translation", "suts": ["dashscope_omni"], "cases": []}), encoding="utf-8")
    assert tr.main([str(run_dir)]) == 2
    assert "translation_metrics.json" in capsys.readouterr().err


# --- 报告顶部的论文口径表（tab:interpreting-results） ---

def _block(sut, by_subset):
    return {"sut": sut, "sessions": {"n": 3, "mean": 1.0, "by_subset": by_subset},
            "segments": {"total": 0, "judgeable": 0, "silent": 0, "spoken": 0, "ambiguous": 0,
                         "errors": 0, "mean_including_silence": None,
                         "mean_excluding_silence": None, "spoken_ratio": "0/0", "by_role": {}},
            "topics": [], "control": {"total": 0, "bands": {}, "skipped": {}, "examples": []},
            "ignore": {"total": 0, "responded": 0, "examples": []}}


def test_paper_headline_columns_order_and_same_source_json():
    data = tr._with_headline({"suts": [
        _block("moss_live", {"zh_en": {"n": 1, "mean": 0.75}}),
        _block("dashscope_omni", {"zh_en": {"n": 1, "mean": 1.3167},
                                  "zh_yue": {"n": 1, "mean": 1.25},
                                  "multi_command": {"n": 1, "mean": 0.5}})]})
    text = tr.render_markdown(data)
    table = text[text.index("## 论文口径"):text.index("## 1.")]
    assert "`tab:interpreting-results`" in table
    assert ("| System | Chinese–English | Mandarin–Cantonese | User-Initiated Interpreting |"
            in table)
    assert table.index("| Qwen Omni | 1.317 | 1.250 | 0.500 |") < table.index("| MOSS | 0.750 | — | — |")
    head = data["paper_headline"]
    assert head["table"] == "tab:interpreting-results"
    assert head["groups"][0]["rows"][1] == {"system": "MOSS", "cells": ["0.750", "—", "—"]}


def test_run_report_and_batch_json_carry_the_paper_headline(tmp_path):
    batch = tmp_path / "translation_b"
    for sut in ("doubao_duplex", "gpt_realtime"):
        _run_dir_with_metrics(batch, sut)
    md = tr.write_from_metrics(tr.load_metrics(batch / "translation_doubao_duplex_20261128_1051"),
                               batch / "translation_doubao_duplex_20261128_1051")
    assert "| Doubao | — | — | — |" in md.read_text(encoding="utf-8")
    out = tr.write_batch_report(batch)
    payload = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert [row["system"] for row in payload["paper_headline"]["groups"][0]["rows"]] == [
        "Doubao", "GPT Realtime"]
