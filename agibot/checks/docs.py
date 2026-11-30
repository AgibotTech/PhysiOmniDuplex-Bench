"""C13 文档：生成物与清单一致、SKILL.md 小节齐全（04 §4）。

生成物比对复用 `export.check_generated`；SKILL.md 只查小节齐全与标题一致，不查内容
（内容质量靠 M1 的评审抽查，R15）。
"""

import re

from . import register

REQUIRED_SECTIONS = ("何时用", "何时别用", "输入与输出", "示例", "验收", "已知坑")


@register("c13")
def check_docs(catalog, report, options):
    from pathlib import Path

    from agibot.catalog.export import check_generated

    report.checked = len(catalog) + 3
    targets = {key: options[key] for key in ("catalog_json", "tools_json", "docs_dir") if key in options}
    for problem in check_generated(catalog, **targets):
        report.add("c13", "生成物", problem)

    for cap in catalog:
        directory = Path(cap.path)
        path = directory / "SKILL.md"
        if not path.is_file():
            continue  # C3 已报
        text = path.read_text(encoding="utf-8")
        first = next((line for line in text.splitlines() if line.startswith("# ")), "")
        if not first.startswith(f"# {cap.name} — "):
            report.add("c13", cap.name, f"SKILL.md 第一行标题应为 `# {cap.name} — <title>`，实际 {first!r}")
        missing = [name for name in REQUIRED_SECTIONS if not re.search(rf"^##\s+{re.escape(name)}\s*$", text, re.M)]
        if missing:
            report.add("c13", cap.name, f"SKILL.md 缺少小节 {missing}（03 §6）")
