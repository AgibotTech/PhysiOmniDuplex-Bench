"""C7 网络效应：清单声明的 `network` 必须与代码真实 import 对上（11 §5 I4）。

这是"`needs_model=False` 名不副实"（F11，10 个任务）的机械解药：

- 能力包内（entrypoint 所在包的同包模块）的 import 闭包里出现某家 provider 模块 ⇔
  `effects.network` 含对应网络（映射见 `NETWORK_IMPORTS`）；
- `runtime.auto_wires_client = true` 的能力由 `BaseTask` 按能力配置的 `provider` 建客户端：
  不写或写 `dashscope` 记 `dashscope`，写 `gpt_oss` 记 `gpt_oss`；
- `runtime.uses_model = true` ⇒ `network` 非空。

只跟踪包内一层相对 import（`from .x import …`），不递归跟到别的包——跨包的真实网络使用由那个
包自己的能力负责声明。声明了网络却没有 import 也算错（死声明），因为它会让智能体误判成本。
"""

import ast
from pathlib import Path

from . import register

#: 网络名 → 可以证明它的模块前缀（M8 删壳后只剩新路径）
NETWORK_IMPORTS = {
    "agibot.providers.dashscope": "dashscope",
    "agibot.providers.omni": "dashscope",
    "agibot.providers.moss": "moss",
    "agibot.providers.doubao": "doubao",
    "agibot.providers.gpt_realtime": "azure_openai",
    "agibot.providers.gemini": "google_gemini",
    "agibot.providers.gpt_oss": "gpt_oss",
}


@register("c7")
def check_effects(catalog, report, options):
    report.checked = 0
    by_name = {cap.name: cap for cap in catalog}
    for cap in catalog:
        report.checked += 1
        used = _networks_used(cap)
        if cap.runtime.auto_wires_client:
            # 基类构造时按配置的 provider 自己建客户端（runtime/task.py → create_chat_client），
            # 包内不必 import provider 模块
            used.add(_auto_wired_network(cap))
        if cap.compose is not None:
            # workflow/agent 的网络来自它组合的能力：声明必须等于所用能力的网络并集 ∪ 自身 import
            for target in cap.compose.uses:
                other = by_name.get(target)
                if other is not None:
                    used |= set(other.effects.network)
        declared = set(cap.effects.network)
        if not cap.effects.external_process:
            for network in sorted(used - declared):
                report.add("c7", cap.name, f"代码 import 了 {network} 相关的模块，但 effects.network 没有声明")
        unresolved = [name for name in (cap.compose.uses if cap.compose else ()) if name not in by_name]
        for network in sorted(declared - used):
            if cap.effects.external_process:
                # 走外部进程的能力不 import HTTP client，网络声明以清单为准，不报死声明
                continue
            if unresolved:
                # 组合里引用了尚未登记的能力，网络可能来自它们——此时无法判定死声明（M1 阶段常见）
                report.add("c7", cap.name,
                           f"compose.uses 里的 {unresolved} 尚未登记，无法核对 effects.network 是否死声明",
                           severity="warning")
                continue
            report.add("c7", cap.name, f"effects.network 声明了 {network}，但代码里找不到对应 import（死声明）")
        if cap.runtime.uses_model and not declared:
            report.add("c7", cap.name, "runtime.uses_model=true，但 effects.network 为空")
        if not declared and cap.cost.billable:
            report.add("c7", cap.name, "effects.network 为空，但 cost.billable=true")
        if cap.compose is not None and cap.compose.uses and cap.runtime.uses_model != bool(declared):
            report.add("c7", cap.name, f"runtime.uses_model={cap.runtime.uses_model} 与 network 非空={bool(declared)} 不一致")


def _auto_wired_network(cap):
    """`auto_wires_client` 的能力实际连哪个网络：取能力配置的 `provider`（缺省 dashscope）。"""
    from agibot.catalog.config import load_config

    try:
        provider = (load_config(cap) or {}).get("provider")
    except Exception:  # noqa: BLE001 - 配置读不到时按缺省口径判，C8 会另报配置问题
        provider = None
    return provider or "dashscope"


def _networks_used(cap):
    used = set()
    for module_path in _package_modules(cap):
        try:
            tree = ast.parse(module_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            names = _imported_names(node)
            for name in names:
                for prefix, network in NETWORK_IMPORTS.items():
                    if name == prefix or name.startswith(prefix + "."):
                        used.add(network)
    return used


def _imported_names(node):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.level:            # 相对 import：包内模块，不算网络
            return []
        base = node.module or ""
        return [base] + [f"{base}.{alias.name}" for alias in node.names]
    return []


def _package_modules(cap):
    """entrypoint 所在包目录下的全部 .py（形态 B 的清单目录没有 .py，用 entrypoint 的模块定位）。"""
    module_name = cap.entrypoint.partition(":")[0]
    directory = _module_directory(module_name)
    if directory is None:
        return []
    files = sorted(directory.glob("*.py"))
    if (directory / "__init__.py").exists() and directory.name != "__init__":
        # 包目录：只取这一层的 .py（不递归子包——子包若是独立能力，由它自己声明）
        return files
    return files


def _module_directory(module_name):
    """entrypoint 模块 → 它所在的包目录。

    清单的 `entrypoint` 写的是新路径（M8 删壳后旧路径已不存在）。
    """
    parts = module_name.split(".")
    for base in _roots():
        found = _locate(base, parts)
        if found is not None:
            return found
    return None


def _locate(base, parts):
    package_dir = base.joinpath(*parts)
    if (package_dir / "__init__.py").exists():
        return package_dir
    file_path = base.joinpath(*parts).with_suffix(".py")
    if file_path.exists():
        return file_path.parent
    return None


def _roots():
    from agibot.checks.entrypoint import _code_root

    return [Path(_code_root())]
