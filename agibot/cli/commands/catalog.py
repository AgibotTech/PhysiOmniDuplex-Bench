"""内置子命令 `catalog`：命令行的能力注册表入口（不是能力，不计入子命令基线）。

`python3 bench_cli.py catalog list|show|check|export`。它与 `python3 -m agibot.catalog` 共用同一份
实现——后者是给不经 CLI 的场景（脚本、CI）用的入口，两条路的输出必须一致，所以这里
只做参数转接，不重写逻辑。
"""

__all__ = ["add_command"]

HELP = "能力注册表：列出/查看/检查/导出（内置命令，不是能力）"


def add_command(subparsers):
    import argparse

    from agibot.catalog import __main__ as catalog_main

    child = subparsers.add_parser("catalog", help=HELP)
    sub = child.add_subparsers(dest="catalog_command", required=True)

    listing = sub.add_parser("list", help="列出能力（一行一个）")
    listing.add_argument("--kind", choices=("task", "tool", "workflow", "agent", "adapter", "page"))
    listing.add_argument("--role", choices=("execute", "verify", "support"))
    listing.add_argument("--domain")
    listing.add_argument("--tag", action="append", default=[], help="按标签过滤，可重复")
    listing.add_argument("--text", default=None, help="按名字/标题/摘要/标签子串过滤")
    listing.set_defaults(catalog_run=catalog_main._cmd_list)

    show = sub.add_parser("show", help="打印一份清单（规范化 JSON）")
    show.add_argument("name")
    show.add_argument("--resolve", action="store_true", help="只验证 entrypoint 能加载并打印解析到的对象")
    show.set_defaults(catalog_run=catalog_main._cmd_show)

    export = sub.add_parser("export", help="写生成物（--check 只比对；--skills 投影 Agent Skills）")
    export.add_argument("--check", action="store_true")
    export.add_argument("--skills", nargs="?", const=catalog_main.DEFAULT_SKILLS_DIR, default=None,
                        metavar="DIR",
                        help="另把能力投影成 Agent Skills 格式到 DIR（省略 DIR 时用 .claude/skills）")
    export.add_argument("--skill", action="append", default=[], metavar="NAME",
                        help="只投影这些能力，可重复；默认全部（叶名撞名时报错，需显式挑选）")
    export.set_defaults(catalog_run=catalog_main._cmd_export)

    check = sub.add_parser("check", help="跑一致性检查 C1–C16")
    check.add_argument("--only", default=None, help="逗号分隔的检查 id，如 c1,c4")
    check.add_argument("--milestone", default="m4", choices=("m0", "m1", "m2", "m3", "m4"))
    check.set_defaults(catalog_run=_cmd_check)

    child.set_defaults(run=_run)


def _run(args):
    return args.catalog_run(args)


def _cmd_check(args):
    from agibot.checks import run_checks
    from agibot.checks.__main__ import main as checks_main

    if args.only or args.milestone != "m4":
        from agibot.catalog.registry import load_catalog

        only = [item.strip().lower() for item in args.only.split(",")] if args.only else None
        report = run_checks(load_catalog(), only=only, milestone=args.milestone)
        for line in report.lines():
            print(line)
        print(f"\n检查 {report.checked} 项：{len(report.errors)} error，{len(report.warnings)} warning")
        return 0 if report.ok else 1
    return checks_main([])
