"""报告顶部的「论文口径」表：系统名与行序、单元格格式、md 表与 json 块，各线共用。

表头逐字用论文结果表的英文列名；数值保留仓库原有精度，由调用方格式化好再传进来。
只放与本任务绑定的论文指标（例如感知报告不放复杂会话线的 Service Request Tracking）。
"""

#: 被测系统 → 论文里的系统名。同一家的不同接口（omni / duplex）论文里是同一个名字。
SYSTEM_NAMES = {
    "dashscope_omni": "Qwen Omni",
    "dashscope_duplex": "Qwen Omni",
    "doubao_duplex": "Doubao",
    "gemini_live": "Gemini Live",
    "gpt_realtime": "GPT Realtime",
    "moss_live": "MOSS",
}

#: 论文各表的行序。
SYSTEM_ORDER = ("Qwen Omni", "Doubao", "Gemini Live", "GPT Realtime", "MOSS")

EMPTY = "—"


def display_name(sut):
    return SYSTEM_NAMES.get(sut, sut)


def sort_suts(suts):
    """按论文行序排；不认识的系统排在后面、保持原顺序。"""
    def key(item):
        name = display_name(item[1])
        return (SYSTEM_ORDER.index(name) if name in SYSTEM_ORDER else len(SYSTEM_ORDER), item[0])
    return [sut for _, sut in sorted(enumerate(suts), key=key)]


def cell(value, fmt="{}"):
    """`None` 显示成「—」（没测 / 判不了，不是 0）。"""
    return EMPTY if value is None else fmt.format(value)


def change_cell(before, after, fmt="{:.1f}", delta_fmt="{:+.1f}"):
    """论文感知表的「raw → denoised (change)」。任一侧缺失时只印有的那侧，不算差。"""
    if before is None and after is None:
        return EMPTY
    if before is None or after is None:
        return f"{cell(before, fmt)} → {cell(after, fmt)}"
    return f"{fmt.format(before)} → {fmt.format(after)} ({delta_fmt.format(after - before)})"


def render(columns, groups, *, table, note=None, first_column="System"):
    """论文口径 md 节。`groups` 是 `[(组标题或 None, [(行名, [单元格...]), ...]), ...]`，
    组标题对应论文的 `M1: Autonomous` 这类分组行。返回行列表（不含末尾空行之外的东西）。"""
    lines = ["## 论文口径", "", f"对应论文 `{table}`；表头与论文一致，数值为仓库原始精度。", ""]
    lines.append("| " + " | ".join([first_column, *columns]) + " |")
    lines.append("| --- |" + " ---: |" * len(columns))
    for title, rows in groups:
        if title:
            lines.append(f"| *{title}* |" + " |" * len(columns))
        for name, cells in rows:
            lines.append("| " + " | ".join([name, *cells]) + " |")
    lines.append("")
    if note:
        lines += [note, ""]
    return lines


def payload(columns, groups, *, table, note=None, first_column="System"):
    """与 `render` 同源的 json 块，供 `report.json` / 批次 json 的 `paper_headline` 键。"""
    return {
        "table": table,
        "columns": [first_column, *columns],
        "groups": [{"title": title, "rows": [{"system": name, "cells": list(cells)}
                                             for name, cells in rows]}
                   for title, rows in groups],
        "note": note,
    }
