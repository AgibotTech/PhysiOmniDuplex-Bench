"""C12 uses：program workflow 代码里实际用到的能力 ⊆ `compose.uses`（04 §4，06 §5 代表迁移二）。

"关系可解释可维护"的机械保证：workflow 包里 AST 扫出来的能力引用，必须都在清单的 `compose.uses` 里；
`uses` 里的每个名字也必须真实存在。只读代码、不 import（检查零成本）。

能力引用的两种来源：

1. **import 了能力的入口类**：按 entrypoint 的 `module:attr` 精确匹配；
2. **import 了能力的代码包/模块**（不是入口类）：落到该包下的能力。一个包暴露多个能力时
   无法确定是哪一个——任一被 `uses` 声明即可。

只扫 workflow **自己的包**（entrypoint 所在目录的 `.py`，不递归进子目录——子目录若是别的 workflow 的
清单目录，由它自己负责）。`compose.shared` 里的共享件模块不算能力引用：它们是 workflow 之间借用的代码，
单独由 `shared` 字段声明并核对存在。

agent 的 `uses` == `data/agents/<role>.json` 的 `tools`（WP-X 落地 agent 清单后生效；现在仓库里没有 agent）。
"""

import ast
import importlib.util
from pathlib import Path

from . import register

_CAPABILITY_ROOT = "agibot.capabilities."


@register("c12")
def check_uses(catalog, report, options):
    by_name = {cap.name: cap for cap in catalog}
    entry_index, package_index = _indexes(catalog)
    report.checked = 0
    for cap in catalog:
        if cap.kind == "agent":
            report.checked += 1
            _check_agent(cap, by_name, report)
            continue
        if cap.kind != "workflow" or cap.compose is None:
            continue
        report.checked += 1
        for name in cap.compose.uses:
            if name not in by_name:
                report.add("c12", cap.name, f"compose.uses 里的 {name!r} 不是已登记的能力")
        for module in cap.compose.shared:
            if importlib.util.find_spec(module) is None:
                report.add("c12", cap.name, f"compose.shared 里的模块 {module!r} 不存在")
        used, ambiguous = _scan(cap, entry_index, package_index)
        declared = set(cap.compose.uses)
        for name in sorted(used - declared):
            report.add("c12", cap.name, f"代码里用到了能力 {name!r}，但 compose.uses 没有声明")
        for package, candidates in sorted(ambiguous.items()):
            if not (candidates & declared):
                report.add("c12", cap.name, f"代码 import 了 {package}（含能力 {sorted(candidates)}），"
                                            f"但 compose.uses 一个都没声明")


def _check_agent(cap, by_name, report):
    """agent 的 uses == `data/agents/<role>.json` 的 tools（加 `tool.` 前缀）。两份名单不许各写一份。"""
    import json

    from agibot.core.paths import DATA_DIR

    ref = cap.refs.agent_spec
    if not ref:
        report.add("c12", cap.name, "agent 清单必须声明 refs.agent_spec")
        return
    path = DATA_DIR / ref
    if not path.exists():
        report.add("c12", cap.name, f"refs.agent_spec 指向的 {path.name} 不存在")
        return
    tools = json.loads(path.read_text(encoding="utf-8")).get("tools") or []
    declared = set(cap.compose.uses if cap.compose else ())
    expected = {f"tool.{name}" for name in tools}
    for name in sorted(expected - declared):
        report.add("c12", cap.name, f"{path.name} 的白名单有 {name!r}，但清单 compose.uses 没有")
    for name in sorted(declared - expected):
        report.add("c12", cap.name, f"清单 compose.uses 声明了 {name!r}，但 {path.name} 的白名单没有")
    for name in sorted(declared):
        if name not in by_name:
            report.add("c12", cap.name, f"compose.uses 里的 {name!r} 不是已登记的能力")


def _indexes(catalog):
    """`module:attr` → 能力名；代码包 → {能力名}。"""
    entries, packages = {}, {}
    for cap in catalog:
        if cap.kind != "task":
            continue
        module, _, attr = cap.entrypoint.partition(":")
        entries[f"{module}:{attr}"] = cap.name
        package = _package_of(module)
        packages.setdefault(package, set()).add(cap.name)
    return entries, packages


def _package_of(module):
    """`agibot.capabilities.<domain>.<pkg>.<mod>` → `agibot.capabilities.<domain>.<pkg>`。"""
    return ".".join(module.split(".")[:4])


def _scan(cap, entry_index, package_index):
    used, ambiguous = set(), {}
    for path in _workflow_files(cap):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(_CAPABILITY_ROOT):
                for alias in node.names:
                    exact = entry_index.get(f"{node.module}:{alias.name}")
                    if exact:
                        used.add(exact)
                        continue
                    _record_package(node.module, alias.name, package_index, used, ambiguous)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(_CAPABILITY_ROOT):
                        _record_package(alias.name, None, package_index, used, ambiguous)
    return used, ambiguous


def _record_package(module, name, package_index, used, ambiguous):
    """import 了能力包里的非入口名字（辅助函数、模块）：唯一能力就记它，形态 B 记为待定。"""
    package = _package_of(module if name is None else f"{module}.{name}")
    candidates = package_index.get(package) or package_index.get(_package_of(module))
    if not candidates:
        return
    if len(candidates) == 1:
        used.update(candidates)
    else:
        ambiguous.setdefault(_package_of(module), set()).update(candidates)


def _workflow_files(cap):
    """workflow 的代码范围：entrypoint **函数实际定义所在的模块** + 它同包内经相对/绝对 import 拉进来的兄弟模块。

    不能简单取"entrypoint 所在包的全部 `.py`"：一个包可能有 24 个模块，整包扫会把包里其它
    模块用到的能力都算到 entrypoint 头上（实测误报 7 条）。所以先解析出 entrypoint 函数定义在
    哪个文件，再沿 import 闭包展开到同包兄弟。
    """
    module_name, _, attr = cap.entrypoint.partition(":")
    origin = _defining_file(module_name, attr)
    if origin is None:
        return []
    package_dir = origin.parent
    seen, queue = set(), [origin]
    while queue:
        path = queue.pop()
        if path in seen or not path.exists():
            continue
        seen.add(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                # 只借常量（`DEFAULT_STEPS`）或私有辅助（`_attach_meter`、`_sample`）不算用到那个兄弟
                # 模块的能力：只借抽样与计量工具、不调用该能力本身时，不算用到它。
                if all(_is_borrowed_helper(alias.name) for alias in node.names):
                    continue
                sibling = _sibling_file(node.module, package_dir)
                if sibling is not None:
                    queue.append(sibling)
    return sorted(seen)


def _is_borrowed_helper(name):
    return name.startswith("_") or name.isupper()


def _defining_file(module_name, attr):
    """`pkg:func` → func 真正定义所在的 `.py`（包 `__init__` 里多是再导出）。只用 AST，不 import。"""
    spec = importlib.util.find_spec(module_name)
    if spec is None or spec.origin is None:
        return None
    origin = Path(spec.origin)
    if origin.name != "__init__.py" or not attr:
        return origin
    tree = ast.parse(origin.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == attr:
            return origin
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if (alias.asname or alias.name) == attr:
                    target = importlib.util.find_spec(node.module)
                    if target is not None and target.origin:
                        return Path(target.origin)
    return origin


def _sibling_file(module, package_dir):
    """绝对 import 的模块若落在同一个 workflow 包目录里，返回它的文件；否则 None。"""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return None
    if spec is None or spec.origin is None:
        return None
    path = Path(spec.origin)
    return path if path.parent == package_dir else None
