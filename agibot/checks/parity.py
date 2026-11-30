"""C5 parity：清单与旧 CLI 注册表对得上。

- task 且 `discovery.cli_name` 非空的能力集合 == 旧 `skill_registry.list_skills()`（31 个，M0）；
- M1 起，workflow 的 cli_name 集合 == `main.build_parser()` 的非 skill 子命令（减去内置 `pipeline`）。

这一项是"迁移没漏"的主证据：清单比注册表少一个 = 某个能力在改造里消失了；
多一个 = 某个能力被虚构出来了。
"""

import argparse

from . import register

BUILTIN_COMMANDS = {"catalog"}  # 内置命令，不是能力（02 §3.2）


@register("c5")
def check_parity(catalog, report, options):
    from agibot.runtime.skill_registry import list_skills

    milestone = options.get("milestone", "m0")
    report.checked = 2

    legacy = set(list_skills())
    declared = {cap.name for cap in catalog if cap.kind == "task" and cap.cli_name}
    for name in sorted(legacy - declared):
        report.add("c5", name, "旧注册表里有这个 skill，但清单里没有对应的 task 能力（或 cli_name 为空）")
    for name in sorted(declared - legacy):
        report.add("c5", name, "清单声明的 task CLI 名不在旧注册表里")

    subparsers = _subparsers()
    cli_commands = set(subparsers) - legacy - BUILTIN_COMMANDS
    workflow_cli = {cap.cli_name for cap in catalog if cap.kind == "workflow" and cap.cli_name}
    if milestone != "m0" or workflow_cli:
        for name in sorted(cli_commands - workflow_cli):
            report.add("c5", name, "手写 CLI 子命令没有对应的 workflow 清单")
        for name in sorted(workflow_cli - cli_commands):
            report.add("c5", name, "workflow 清单的 cli_name 在 CLI 里不存在")


def _subparsers():
    import agibot.cli.legacy_main as main

    parser = main.build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}
