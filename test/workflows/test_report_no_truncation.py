"""报告 md 的表格单元格不因长度截断：样例与逐场理由全文照印（2026-11-30 起）。

名单类的折叠（物品报告场次清单、FDB 失败清单前 20 条）与列表项里的引文截断不在此列，保持原样。
"""

import importlib

scene_report = importlib.import_module("agibot.workflows.scene_response_bench.report")
proactive_report = importlib.import_module("agibot.workflows.scene_response_bench.proactive_report")
social_norm_report = importlib.import_module("agibot.workflows.scene_response_bench.social_norm_report")

LONG = "系统复述了来访者姓名但漏了配送单位，" * 30


def test_table_cells_keep_full_text_on_one_line_with_pipes_escaped():
    raw = LONG + "\n第二行 | 带竖线"
    for flatten in (scene_report._one_line, proactive_report._one_line, social_norm_report._one_line):
        out = flatten(raw)
        assert "…" not in out
        assert "\n" not in out
        assert out.startswith(LONG.strip()[:40])
        assert out.endswith("第二行 \\| 带竖线")
        assert len(out) > 500
