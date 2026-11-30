"""`_shared/paper_headline`：报告顶部论文口径表的公共格式。"""

from agibot.workflows._shared import paper_headline as ph


def test_names_and_paper_row_order():
    suts = ["moss_live", "gpt_realtime", "dashscope_omni", "gemini_live", "doubao_duplex", "x"]
    assert [ph.display_name(s) for s in ph.sort_suts(suts)] == [
        "Qwen Omni", "Doubao", "Gemini Live", "GPT Realtime", "MOSS", "x"]


def test_change_cell_matches_paper_and_handles_missing():
    assert ph.change_cell(75.4, 74.8) == "75.4 → 74.8 (-0.6)"
    assert ph.change_cell(0.92, 1.33, "{:.2f}", "{:+.2f}") == "0.92 → 1.33 (+0.41)"
    assert ph.change_cell(None, 1.0) == "— → 1.0"
    assert ph.change_cell(None, None) == "—"
    assert ph.cell(None) == "—" and ph.cell(3, "{}%") == "3%"


def test_render_and_payload_are_same_source():
    groups = [("M1: Autonomous", [("Qwen Omni", ["25% / 1.77", "50% / —"])]),
              (None, [("MOSS", ["34% / 2.05", "42% / —"])])]
    lines = ph.render(["A", "B"], groups, table="tab:x", note="n")
    assert lines[0] == "## 论文口径"
    assert "| System | A | B |" in lines
    assert "| *M1: Autonomous* | | |" in lines
    assert "| Qwen Omni | 25% / 1.77 | 50% / — |" in lines
    data = ph.payload(["A", "B"], groups, table="tab:x", note="n")
    assert data["columns"] == ["System", "A", "B"]
    assert data["groups"][0]["rows"][0] == {"system": "Qwen Omni", "cells": ["25% / 1.77", "50% / —"]}
