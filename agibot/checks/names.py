"""C1 命名：名字唯一、前缀与 kind 对应、叶名 = 目录名、CLI 名唯一、工具函数名不撞。"""

import re

from agibot.catalog.model import KIND_PREFIXES

from . import register

_CLI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


@register("c1")
def check_names(catalog, report, options):
    report.checked = 0
    seen_cli = {}
    seen_tool = {}
    for cap in catalog:
        report.checked += 1
        where = cap.path or cap.name

        # 前缀与 kind 对应（11 §2.1）
        expected_prefix = KIND_PREFIXES[cap.kind]
        if expected_prefix:
            if cap.name_prefix != expected_prefix.rstrip("."):
                report.add("c1", cap.name, f"kind={cap.kind} 的名字必须以 {expected_prefix!r} 开头")
        elif cap.name_prefix:
            report.add("c1", cap.name, f"kind={cap.kind} 的名字不应带前缀，实际前缀 {cap.name_prefix!r}")

        # 叶名 = 目录名（I3）；形态 B 时能力目录是包目录下的子目录
        leaf = cap.leaf_name
        directory_name = _basename(where)
        if directory_name == leaf:
            pass
        elif directory_name == cap.leaf_name.replace("-", "_"):
            pass
        else:
            report.add("c1", cap.name, f"能力目录叶名 {directory_name!r} 与能力名叶 {leaf!r} 不一致（11 §5 I3）；"
                                          f"若目录是代码包，能力应放在 <包>/<叶名>/ 子目录")

        # CLI 名唯一且形式合法
        if cap.cli_name:
            if not _CLI_RE.match(cap.cli_name):
                report.add("c1", cap.name, f"CLI 名 {cap.cli_name!r} 不合法（^[A-Za-z][A-Za-z0-9_]*$）")
            previous = seen_cli.get(cap.cli_name)
            if previous and previous != cap.name:
                report.add("c1", cap.name, f"CLI 名 {cap.cli_name!r} 与 {previous} 重复")
            seen_cli[cap.cli_name] = cap.name

        # 工具函数名唯一（F30：映射后不能撞）
        previous_tool = seen_tool.get(cap.tool_name)
        if previous_tool and previous_tool != cap.name:
            report.add("c1", cap.name, f"工具函数名 {cap.tool_name!r} 与 {previous_tool} 撞名")
        seen_tool[cap.tool_name] = cap.name

        # 页面导航项（kind=page 的 discovery.nav）：key 全局唯一，父项必须是另一条已声明的 key
        _check_nav(cap, catalog, report)


def _check_nav(cap, catalog, report):
    """`discovery.nav` 的 key 全局唯一、`parent` 必须指向另一条声明过的 key。

    导航由清单派生（`apps/dashboard/selection.py:_nav_pages`），所以拼错 key 的症状是"某个入口
    静默不显示"或"父项永远不高亮"——两步之外的地方，肉眼很难发现。
    """
    keys = {}
    for other in catalog:
        for item in other.discovery.nav:
            keys.setdefault(item["key"], []).append(other.name)
    for item in cap.discovery.nav:
        owners = keys.get(item["key"], ())
        if len(owners) > 1:
            report.add("c1", cap.name, f"导航 key {item['key']!r} 与 {list(owners)} 重复")
        parent = item.get("parent")
        if parent and parent not in keys:
            report.add("c1", cap.name, f"导航项 {item['key']!r} 的 parent {parent!r} 没有任何页面声明")


def _basename(path):
    from pathlib import Path

    return Path(path).name
