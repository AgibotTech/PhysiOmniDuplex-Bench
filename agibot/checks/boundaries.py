"""C14 workflow 边界：workflow 之间只经 `workflows/_shared/` 共享代码（02 §1.3）。

`agibot/workflows/<a>/` 里 import `agibot/workflows/<b>/…`（a ≠ b，且 b 不是 `_shared`）就是
横向依赖：两条 workflow 从此绑在一起，其中一条改名/改签名会打断另一条，而清单里的
`compose.uses` / `compose.shared` 都表达不出这层关系——`uses` 只装能力名，`shared` 只装共享件。

被 ≥2 条 workflow 复用的编排件挪到 `agibot/workflows/_shared/<topic>/`，在那里声明依赖即可。

只扫 `agibot/workflows/` 下的 `.py`；`agibot/capabilities/` 的同类约束另有 `api.py` 通道
（11 §5 I5 的"他人 api"格子），不在这里重复。
"""

import ast
from pathlib import Path

from . import register

_SHARED = "_shared"


@register("c14")
def check_workflow_boundaries(catalog, report, options):
    root = _workflows_root(catalog)
    report.checked = 0
    if root is None or not root.is_dir():
        return
    for package in sorted(path for path in root.iterdir() if path.is_dir()):
        if package.name.startswith("_") or package.name == "__pycache__":
            continue
        for path in sorted(package.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            report.checked += 1
            for other in sorted(_foreign_workflows(path, package.name)):
                report.add("c14", package.name,
                           f"{path.relative_to(root).as_posix()} import 了另一条 workflow 的 `agibot.workflows.{other}`；"
                           f"共用代码挪到 agibot/workflows/_shared/")


def _workflows_root(catalog):
    """从任一条 workflow 清单的目录反推 `agibot/workflows/`（测试里的临时树也适用）。"""
    for cap in catalog:
        if cap.kind != "workflow":
            continue
        path = Path(cap.path).resolve()
        parts = path.parts
        for index in range(len(parts) - 2, -1, -1):
            if parts[index] == "agibot" and parts[index + 1] == "workflows":
                return Path(*parts[: index + 2])
    return None


def _foreign_workflows(path, own_package):
    """文件里 import 的、属于别的 workflow 包的模块名（去重）。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    found = set()
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules = [node.module]
        elif isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        for module in modules:
            parts = module.split(".")
            if len(parts) < 3 or parts[0] != "agibot" or parts[1] != "workflows":
                continue
            if parts[2] in (own_package, _SHARED):
                continue
            found.add(parts[2])
    return found
