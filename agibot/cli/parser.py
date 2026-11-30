"""CLI parser 由能力清单生成（WP-Y）。

**唯一事实源是 `capability.json`**：这里只读 `discovery.cli`（`help` / `order` / `groups` /
`wrappers` / `run_args` / `extra_args`）建 argparse。子命令的排列位次也来自清单（`order`）——
它是 UI 决定、与能力名排序无关，按名字排会让 `--help` 列表整体重排，而那份文本是人工反复看的东西。

两类子命令：

- **能力子命令**：清单里 `discovery.cli_name` 非空的 9 个，`run=` 指到
  `commands.dispatch`，由它按 `kind` 分发（task 走 `case_from_args`，workflow 走
  `invocation.legacy_handler` + 清单声明的包装层）；
- **内置子命令**：`catalog`（注册表查询）。它不描述任何一个能力，参数写在 `commands/` 里；
  塞进清单反而要为一个不存在的能力虚构一份出来。

上游还有第三个内置子命令 `serve`（起看板 / 报告查看器等本地 HTTP 服务）。**本工程不带它**：
那四个服务实现在 `agibot/apps/` 与 `agibot/reporting/` 里，属于别的评测线，没有随这次导出
切出来。

新增一个 CLI 子命令 = 写一份清单，不需要动这里。
"""

import argparse
from functools import partial

from agibot.catalog.registry import load_catalog

from .argtypes import ARGTYPES
from .commands import catalog as catalog_commands
from .commands.dispatch import run_task, run_workflow

__all__ = ["build_parser", "CATALOG_ORDER"]

DESCRIPTION = "评测工程的能力与 workflow 入口"

# 内置子命令的位次：`catalog` 排在全部能力子命令之后。
CATALOG_ORDER = 1000


def build_parser(catalog=None):
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    entries = [(order, name, partial(_add_capability_command, cli_name=name, kind=kind, cap=cap))
               for order, name, kind, cap in _command_specs(catalog)]
    entries.append((CATALOG_ORDER, "catalog", catalog_commands.add_command))
    for _, _, add in sorted(entries, key=lambda item: (item[0], item[1])):
        add(subparsers)
    return parser


def _command_specs(catalog):
    """`[(order, cli_name, kind, cap)]`。缺 `order` 的清单排最后——只会发生在刚写的清单上
    （`scripts/migration/enrich_cli_specs.py` 还没跑），而不是让整个列表重排。"""
    catalog = catalog if catalog is not None else load_catalog()
    items = []
    for cap in catalog:
        if not cap.cli_name or cap.discovery.cli is None:
            continue
        order = cap.discovery.cli.order
        items.append((order if order is not None else 10_000, cap.cli_name, cap.kind, cap))
    return items


def _add_capability_command(subparsers, cli_name, *, kind, cap):
    spec = cap.discovery.cli
    child = subparsers.add_parser(cli_name, help=spec.help)

    # 互斥组成员要先挂上去：argparse 的 `_actions` 顺序就是 usage 行里的顺序，所以按清单
    # 声明顺序边解析边挂，不能先全加进子命令再往组里搬
    grouped = {}
    for group in spec.groups:
        holder = child.add_mutually_exclusive_group(required=bool(group.get("required", False)))
        for dest in group.get("dest") or []:
            grouped[dest] = holder

    for entry in _actions(cap):
        target = grouped.get(entry.get("dest")) or child
        _add_argument(target, entry)

    if spec.run_args:
        from agibot.runstore.layout import add_run_arguments

        add_run_arguments(child)

    runner = run_task if kind == "task" else run_workflow
    child.set_defaults(run=runner, capability=cap.name, skill=cap.name)


def _actions(cap):
    """按声明顺序展开 CLI 动作：先 `params[*].cli`（与形参一一对应），再 `extra_args`（纯 CLI）。"""
    entries = []
    for name in cap.param_names:
        cli = cap.params[name].cli
        if cli:
            entries.append(dict(cli))
    entries.extend(dict(item) for item in cap.discovery.cli.extra_args)
    return entries


def _add_argument(container, entry):
    kwargs = {}
    for key in ("help", "metavar", "choices", "default"):
        if entry.get(key) is not None:
            kwargs[key] = list(entry[key]) if key == "choices" else entry[key]
        elif key == "default" and "default" in entry and entry.get("action"):
            # **动作类参数的 `default: null` 要真的传下去**。`store_true` 的 argparse 默认是
            # `False`，把它当成「没声明」丢掉，`None` 与「不传」就分不开了——而这里正需要三态：
            # 不传 = None（用该家默认）、`--x` = True。C9 会逐字段核对清单与 argparse。
            kwargs["default"] = None
    if entry.get("required"):
        kwargs["required"] = True

    action = entry.get("action")
    if action:
        # store_true/append 这类的构造器不接受 type/choices/nargs（nargs 由动作自己定），
        # 传了会 TypeError；清单里这些字段本来就是 null，跳过它们才是准确的还原
        kwargs["action"] = _action_name(action)
    else:
        type_name = entry.get("type")
        if type_name is not None:
            if type_name not in ARGTYPES:
                raise ValueError(
                    f"CLI 参数 {entry.get('dest')!r} 的类型 {type_name!r} 未登记（见 cli/argtypes.py）")
            kwargs["type"] = ARGTYPES[type_name]
        if entry.get("nargs") is not None:
            kwargs["nargs"] = entry["nargs"]

    return container.add_argument(*entry["flags"], dest=entry.get("dest"), **kwargs)


_ACTION_ALIASES = {
    "_StoreTrueAction": "store_true", "store_true": "store_true",
    "_StoreFalseAction": "store_false", "store_false": "store_false",
    "_AppendAction": "append", "append": "append",
    "_CountAction": "count", "count": "count",
    "_ExtendAction": "extend", "extend": "extend",
    # 三态布尔：不传取 `default`（可写 `true`），`--x` / `--no-x` 分别覆盖。
    # `argparse` 的字符串注册表里没有这个名字，只能给类本身（见 `_action_name`）。
    "boolean_optional": argparse.BooleanOptionalAction,
    "BooleanOptionalAction": argparse.BooleanOptionalAction,
}


def _action_name(action):
    name = _ACTION_ALIASES.get(action)
    if name is None:
        raise ValueError(f"CLI 动作 {action!r} 未登记（见 cli/parser.py:_ACTION_ALIASES）")
    return name
