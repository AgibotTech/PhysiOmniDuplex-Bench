"""C9 CLI：清单 `params[*].cli` / `discovery.cli` 重建出的 argparse 与真实子命令逐项相等。

M1 的清单只在 `discovery.cli.extra_args` 里机械抄了一份 argparse 动作；M1 人工编辑时**不许**
顺手改这份抄件——它就是"清单与 CLI 一致"的证据。C9 的比对口径（11 §2.3）：

    flag / dest / type / default / choices / action / nargs / required / help / metavar

`type` 与 `action` 在清单里用短名（"str"/"int"/"float"；"store_true"/"append"…），与 argparse 的
类名对应。argparse 自动加的 `-h/--help` 与共享的 `--name/--start-time/--batch` 不比对（后者由
`discovery.cli.run_args` 表达）。
"""

import argparse

from . import register

#: `add_run_arguments` 统一追加的运行参数：它们不是能力自己的形状，不该要求
#: 每份清单各声明一遍。`batch` 2026-11-22 加入（此前只有 bench_cli 实现它）。
SHARED_RUN_ARGS = {"name", "start_time", "batch", "help"}

ACTION_NAMES = {
    "StoreAction": None,
    "_StoreAction": None,
    "BooleanOptionalAction": "boolean_optional",
    "StoreTrueAction": "store_true",
    "StoreFalseAction": "store_false",
    "StoreConstAction": "store_const",
    "AppendAction": "append",
    "CountAction": "count",
    "ExtendAction": "extend",
}


@register("c9")
def check_cli(catalog, report, options):
    import agibot.cli.legacy_main as main

    parser = main.build_parser()
    subparsers = next((action for action in parser._actions
                       if isinstance(action, argparse._SubParsersAction)), None)
    if subparsers is None:
        report.add("c9", "-", "main.build_parser() 没有子命令")
        return
    choices = subparsers.choices

    report.checked = 0
    for cap in catalog:
        if not cap.cli_name:
            continue
        report.checked += 1
        child = choices.get(cap.cli_name)
        if child is None:
            report.add("c9", cap.name, f"CLI 里没有子命令 {cap.cli_name!r}")
            continue
        declared = _declared_actions(cap)
        actual = [_describe(action) for action in child._actions if action.dest not in SHARED_RUN_ARGS]
        _compare(cap, declared, actual, report)
        _check_legacy_handler_signature(cap, report)
        _check_handler_call_keywords(cap, report)


def workflow_actions(cli_name):
    """返回某 CLI 子命令的真实 argparse 动作（去掉共享运行参数与 help），供 bootstrap 抄件用。"""
    import agibot.cli.legacy_main as main

    parser = main.build_parser()
    subparsers = next((action for action in parser._actions
                       if isinstance(action, argparse._SubParsersAction)), None)
    child = subparsers.choices.get(cli_name) if subparsers else None
    if child is None:
        return []
    return [_describe(action) for action in child._actions if action.dest not in SHARED_RUN_ARGS]


def _declared_actions(cap):
    actions = []
    for name in cap.param_names:
        cli = cap.params[name].cli
        if cli:
            actions.append(dict(cli))
    for entry in (cap.discovery.cli.extra_args if cap.discovery.cli else ()):
        actions.append(dict(entry))
    return actions


#: 动作名的两种写法：清单里既有 `store_true` 也有 `_StoreTrueAction`（历史抄件就是这么抄的）。
#: 比对前统一成不带下划线的小写形式，否则同一个动作会被判成"不一致"。
_ACTION_SPELLINGS = {
    "_storetrueaction": "store_true", "_storefalseaction": "store_false",
    "_storeconstaction": "store_const", "_appendaction": "append",
    "_countaction": "count", "_extendaction": "extend",
    "_storeaction": "store", "_store": "store",
    "booleanoptionalaction": "boolean_optional",
}

#: `BooleanOptionalAction` 会为每个 `--x` 自动生成 `--no-x`。清单里只写 `--x`，argparse 那边
#: 是两份，比之前要把清单这份展开——否则同一件事会被判成「flags 不一致」。
_NEGATED = "boolean_optional"


def _expand_flags(flags, action):
    if action != _NEGATED:
        return list(flags)
    expanded = []
    for flag in flags:
        expanded.append(flag)
        if flag.startswith("--") and not flag.startswith("--no-"):
            negation = f"--no-{flag[2:]}"
            if negation not in flags:
                expanded.append(negation)
    return expanded


def _normalise_action(value):
    if value is None:
        return None
    return _ACTION_SPELLINGS.get(str(value).lower(), str(value).lower())


def _canonical(entry):
    """把清单条目与 argparse 描述统一成同一形状再比。"""
    action = _normalise_action(entry.get("action"))
    payload = {
        "flags": _expand_flags(list(entry.get("flags") or []), action),
        "dest": entry.get("dest"),
        "type": entry.get("type"),
        "default": entry.get("default"),
        "choices": list(entry["choices"]) if entry.get("choices") else None,
        "action": action,
        "nargs": entry.get("nargs"),
        "required": bool(entry.get("required", False)),
        "help": entry.get("help"),
        "metavar": entry.get("metavar"),
    }
    if payload["default"] is False:
        payload["default"] = False  # 保留 False；只为可读性
    return payload


def _describe(action):
    return _canonical({
        "flags": list(action.option_strings) or [action.dest],
        "dest": action.dest,
        "type": _type_name(getattr(action, "type", None)),
        "default": _plain(getattr(action, "default", None)),
        "choices": list(action.choices) if getattr(action, "choices", None) else None,
        "action": ACTION_NAMES.get(type(action).__name__, type(action).__name__),
        "nargs": getattr(action, "nargs", None),
        "required": getattr(action, "required", False),
        "help": getattr(action, "help", None),
        "metavar": getattr(action, "metavar", None),
    })


def _type_name(value):
    if value is None:
        return None
    return {str: "str", int: "int", float: "float"}.get(value, getattr(value, "__name__", str(value)))


def _plain(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return list(value)
    return str(value)


def _compare(cap, declared, actual, report):
    by_dest = {entry["dest"]: entry for entry in actual}
    for entry in declared:
        dest = entry["dest"]
        real = by_dest.pop(dest, None)
        if real is None:
            report.add("c9", cap.name, f"清单声明了 CLI 参数 {dest!r}，但 argparse 里没有")
            continue
        left, right = _canonical(entry), real
        for key in left:
            if left[key] != right[key]:
                report.add("c9", cap.name, f"参数 {dest!r} 的 {key} 不一致：清单 {left[key]!r} vs argparse {right[key]!r}")
    for dest in sorted(by_dest):
        report.add("c9", cap.name, f"argparse 有参数 {dest!r}，但清单没有声明")


def _check_legacy_handler_signature(cap, report):
    """`invocation.legacy_handler` 必须是一个**只吃 `args` 一个位置参数**的可调用对象。

    **为什么需要这一项**：清单里的 legacy_handler 可能被写成模块顶部的 import 别名、指向
    workflow 的 `run(scenario, run_dir, sessions=1, …)` —— 名字存在、C4 能解析、C9 的 argparse
    比对也全绿，但 CLI 一跑就是 `TypeError: run() missing 1 required positional argument`。
    真正的 handler `_run_xxx(args)` 一直存在，只是没人指过来。

    C4 只查 entrypoint 能否加载、C9 只比 argparse；**没有任何一项核对手写 handler 的形状**。
    这一项补的就是那个空档：一个名字指错，跑批前就该红，而不是等有人真的敲命令。
    """
    import inspect

    target = cap.invocation.legacy_handler
    if not target:
        return
    try:
        from agibot.cli.commands.dispatch import _handler

        handler = _handler(cap)
    except Exception as exc:  # noqa: BLE001 - 加载失败由 C4/其它项报，这里只补形状
        report.add("c9", cap.name, f"legacy_handler 加载失败：{type(exc).__name__}: {exc}")
        return
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return
    positional = [
        parameter
        for parameter in signature.parameters.values()
        if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
        and parameter.default is parameter.empty
    ]
    if len(positional) != 1:
        names = [parameter.name for parameter in positional]
        report.add(
            "c9",
            cap.name,
            "legacy_handler {!r} 必须只吃一个位置参数（args），实际要求 {}".format(
                target, names or "零个位置参数"
            ),
        )


def _check_handler_call_keywords(cap, report):
    """handler 传给 workflow 入口的关键字，必须都还是它签名里的形参。

    上一项只核对 handler **自己**的形状（吃一个 `args`），核不出它往下传了什么。
    2026-11-22 实测踩到：`perception_bench` 的框评测退役时删掉了 `run_workflow` 的 `box_gt`
    形参，handler 里那一行还在传——argparse、C4、C6、C9 前两项全绿，`bench_cli.py perceive`
    一敲就 `TypeError: got an unexpected keyword argument`。`evidence.verifies` 也出现过
    一次（挂着一个不存在的能力名），都是「删了声明、忘了引用方」。

    **比对用「对象身份，否则规范化后的 (模块, 限定名)」**：fdb 的清单 entrypoint 是
    `…run:run`，而 handler 里 import 的是包门面再导出的 `run_workflow`——同一个对象，按身份
    就命中。感知那条的 entrypoint 写的是 `…perception_bench.__init__:run_workflow`，
    `import_module` 把它当成**另一个模块**再执行一次，对象身份必然不等；按「去掉 `.__init__`
    的模块名 + 限定名」比才准。
    """
    import ast
    import inspect
    from pathlib import Path

    from agibot.catalog.registry import resolve

    target = cap.invocation.legacy_handler
    if not target:
        return
    try:
        from agibot.cli.commands.dispatch import _handler

        handler = _handler(cap)
        entrypoint = resolve(cap)
        path = inspect.getsourcefile(handler)
    except Exception:  # noqa: BLE001 - 加载失败由 C4 报，这里不重复
        return
    if not path or not callable(entrypoint):
        return
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return
    function = next((node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef) and node.name == handler.__name__), None)
    if function is None:
        return

    aliases = {}
    for node in ast.walk(function):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    signature = inspect.signature(entrypoint)
    accepted = set(signature.parameters)
    has_open = any(parameter.kind is inspect.Parameter.VAR_KEYWORD
                   for parameter in signature.parameters.values())

    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if not isinstance(callee, ast.Name) or callee.id not in aliases:
            continue
        dotted = aliases[callee.id]
        try:
            module_name, _, attr = dotted.rpartition(".")
            imported = getattr(__import__(module_name, fromlist=[attr]), attr)
        except Exception:  # noqa: BLE001 - 解析不了就不是我们能核的调用
            continue
        if imported is not entrypoint and _callable_identity(imported) != _callable_identity(entrypoint):
            continue
        if has_open:
            return
        passed = {keyword.arg for keyword in node.keywords if keyword.arg}
        where = f"{_callable_identity(entrypoint)[0]}.{_callable_identity(entrypoint)[1]}()"
        for name in sorted(passed - accepted):
            report.add("c9", cap.name,
                       f"legacy_handler 把 {name!r} 传给 {where}，但那个函数已经没有这个形参"
                       f"（改函数签名时漏改调用方）")
        for name, parameter in signature.parameters.items():
            if (parameter.default is inspect.Parameter.empty
                    and parameter.kind is not inspect.Parameter.VAR_KEYWORD
                    and name not in passed):
                report.add("c9", cap.name,
                           f"legacy_handler 没有把必填形参 {name!r} 传给 {where}")
        return


def _callable_identity(func):
    """`(模块, 限定名)`，把 `pkg.__init__` 归一成 `pkg`。

    清单里 `…pkg.__init__:f` 与 `…pkg:f` 指的是同一个函数，但 `importlib` 会把前者当成
    另一个模块再执行一次，两次导入得到的函数对象**不是**同一个。
    """
    module = getattr(func, "__module__", "") or ""
    if module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    return module, getattr(func, "__qualname__", getattr(func, "__name__", ""))
