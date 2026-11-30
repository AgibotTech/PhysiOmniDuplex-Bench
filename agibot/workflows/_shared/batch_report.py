"""批次级报告的统一落点：`<批次>/_reports/<LINE>_REPORT.{md,json}`。

run 目录的父目录不是 `output/` 时，就认为它挂在批次下（`--batch`）。各评测线在 run 报告写完后
调 `batch_dir_of` 判断，再用 `write_batch_report` 落盘；命令行重出时用 `default_out_dir`
找默认位置，**不往 `output/` 根目录写**。
"""

from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.core.paths import OUTPUT_DIR

REPORTS_DIRNAME = "_reports"


def is_output_root(path):
    return Path(path).resolve() == Path(OUTPUT_DIR).resolve()


def batch_dir_of(run_dir):
    """run 挂在批次目录下时返回批次目录；直接挂在 `output/` 下返回 None。"""
    parent = Path(run_dir).resolve().parent
    return None if is_output_root(parent) else parent


def report_paths(batch_dir, line, variant=None):
    """`(md, json)` 两个路径。`variant` 给同一条线的变体（如 `m2` → `PROACTIVE_REPORT_m2`）。"""
    stem = f"{line}_REPORT" + (f"_{variant}" if variant else "")
    base = Path(batch_dir) / REPORTS_DIRNAME / stem
    return base.with_suffix(".md"), base.with_suffix(".json")


def write_batch_report(batch_dir, line, markdown, payload, *, report_version, variant=None):
    """写 md 与同源 json（顶层带 `report_version`），返回 md 路径。"""
    md, js = report_paths(batch_dir, line, variant)
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(markdown, encoding="utf-8")
    js.write_text(dumps_json({**payload, "report_version": report_version}), encoding="utf-8")
    return md


def default_out_dir(targets):
    """命令行没给 `--out` 时的落点目录：多个目标取最深公共父目录，再进它的 `_reports/`。

    公共父目录是 `output/` 根目录（或更上层）时返回 None，调用方应报错要求显式 `--out`——
    跨批次的汇总没有天然归属，写到根目录只会越堆越多。
    """
    parts = [Path(item).resolve().parts for item in targets]
    common = []
    for group in zip(*parts):
        if len(set(group)) != 1:
            break
        common.append(group[0])
    parent = Path(*common) if common else None
    output_root = Path(OUTPUT_DIR).resolve()
    if parent is None or parent == output_root or parent in output_root.parents:
        return None
    return parent / REPORTS_DIRNAME
