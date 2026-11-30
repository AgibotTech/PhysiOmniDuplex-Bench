"""子命令的分发：清单声明形状，这里只负责把 `args` 接到已有的执行函数上。

**不改调用语义**（12 §WP-Y）：

- `kind=task`：走 `case_from_args` 那条老路（`skill_registry` 的 task 类）；
- 其余：走清单的 `invocation.legacy_handler`，并把 `discovery.cli.wrappers` 声明的横切层
  按声明顺序（外层在前）套上去。

执行函数本身在 `agibot/cli/legacy_main.py`（物品感知在它自己的包里）。
"""

import importlib

__all__ = ["run_task", "run_workflow", "apply_wrappers"]


def run_task(args):
    from agibot.cli import legacy_main

    return legacy_main._run_task_skill(args)


def run_workflow(args):
    from agibot.catalog.registry import load_catalog

    cap = load_catalog().get(args.capability)
    handler = _handler(cap)
    return apply_wrappers(handler, cap.discovery.cli.wrappers if cap.discovery.cli else ())(args)


def _handler(cap):
    target = cap.invocation.legacy_handler
    if not target:
        raise RuntimeError(f"{cap.name} 没有 invocation.legacy_handler，无法从 CLI 分发")
    module_name, _, attr = target.partition(":")
    module = importlib.import_module(module_name)
    return getattr(module, attr)


def apply_wrappers(handler, wrappers):
    """按清单声明套横切层。声明顺序是**外层在前**（与 `--help` 里的嵌套写法一致）。"""
    from agibot.cli import legacy_main

    for layer in reversed(list(wrappers or ())):
        kind = layer.get("kind")
        if kind == "rate_limits":
            handler = legacy_main._with_rate_limits(
                handler, run_dir_attr=layer.get("run_dir_attr"), command=layer.get("command"))
        elif kind == "verify_summary":
            handler = legacy_main._with_verify_summary(handler, layer.get("run_dir_attr"))
        else:
            raise RuntimeError(f"未知的 CLI 包装层 {kind!r}（见 cli/commands/dispatch.py）")
    return handler
