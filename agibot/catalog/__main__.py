"""`python3 -m agibot.catalog <list|show|export> [--check]`

只读注册表。一致性检查（C1–C16）在 `python3 -m agibot.checks`。
"""

import argparse
import json
import sys

from .export import (CATALOG_JSON_PATH, DEFAULT_SKILLS_DIR, DOCS_DIR, TOOLS_JSON_PATH,
                     check_generated, render_skills, to_tool_specs, write_all)
from .model import KINDS, ROLES
from .registry import CatalogError, load_catalog, resolve


def _cmd_list(args):
    catalog = load_catalog()
    caps = catalog.search(text=args.text, tags=args.tag, kind=args.kind, role=args.role, domain=args.domain)
    for cap in caps:
        print(cap.describe())
    if catalog.errors:
        print(f"\n扫描期错误 {len(catalog.errors)} 条（`python3 -m agibot.catalog show` 不显示，用 checks）", file=sys.stderr)
    return 0


def _cmd_show(args):
    catalog = load_catalog()
    try:
        cap = catalog.get(args.name)
    except CatalogError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.resolve:
        try:
            target = resolve(cap)
        except CatalogError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(json.dumps({"name": cap.name, "entrypoint": cap.entrypoint, "resolved": repr(target)}, ensure_ascii=False))
        return 0
    print(json.dumps(cap.to_dict(), ensure_ascii=False, indent=2))
    dependents = catalog.dependents(cap.name)
    if dependents:
        print(f"\n被以下能力使用：{', '.join(dependents)}", file=sys.stderr)
    return 0


def _cmd_export(args):
    catalog = load_catalog()
    if catalog.errors:
        for line in catalog.errors:
            print(line, file=sys.stderr)
        print(f"有 {len(catalog.errors)} 份清单不合法，拒绝导出", file=sys.stderr)
        return 1
    if args.skills is not None:
        known = set(catalog.names())
        invalid = [name for name in args.skill if name not in known]
        if invalid:
            for name in invalid:
                print(f"未知能力：{name}", file=sys.stderr)
            return 2
        if args.check:
            print("--check 只比对 docs/data 生成物；投影没有可比的快照，要刷新就直接重跑",
                  file=sys.stderr)
            return 1
        try:
            written_skills = render_skills(catalog, args.skills, names=args.skill or None)
        except ValueError as error:          # 叶名撞名：说清楚撞了谁，别让调用方去翻源码
            print(error, file=sys.stderr)
            return 2
        for path in written_skills:
            print(f"已投影: {path}")
        return 0
    if args.check:
        problems = check_generated(catalog, catalog_json=args.catalog_json,
                                   tools_json=args.tools_json, docs_dir=args.docs_dir)
        for line in problems:
            print(line)
        if problems:
            return 1
        print(f"生成物一致（{len(catalog)} 个能力）")
        return 0
    written = write_all(catalog, catalog_json=args.catalog_json,
                        tools_json=args.tools_json, docs_dir=args.docs_dir)
    for path in written:
        print(f"已写出: {path}")
    print(f"共 {len(catalog)} 个能力")
    return 0


def _cmd_tools(args):
    catalog = load_catalog()
    names = args.name or None
    print(json.dumps({"generated_by": "agibot.catalog.export", "tools": to_tool_specs(catalog, names)},
                     ensure_ascii=False, indent=2))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="python3 -m agibot.catalog", description="能力注册表（只读）")
    sub = parser.add_subparsers(dest="command", required=True)

    listing = sub.add_parser("list", help="列出能力（一行一个）")
    listing.add_argument("--kind", choices=KINDS)
    listing.add_argument("--role", choices=ROLES)
    listing.add_argument("--domain")
    listing.add_argument("--tag", action="append", default=[], help="按标签过滤，可重复")
    listing.add_argument("--text", default=None, help="按名字/标题/摘要/标签子串过滤")
    listing.set_defaults(run=_cmd_list)

    show = sub.add_parser("show", help="打印一份清单（规范化 JSON）")
    show.add_argument("name")
    show.add_argument("--resolve", action="store_true", help="只验证 entrypoint 能加载并打印解析到的对象")
    show.set_defaults(run=_cmd_show)

    export = sub.add_parser("export", help="写生成物（--check 只比对；--skills 投影 Agent Skills）")
    export.add_argument("--check", action="store_true")
    export.add_argument("--catalog-json", default=str(CATALOG_JSON_PATH))
    export.add_argument("--tools-json", default=str(TOOLS_JSON_PATH))
    export.add_argument("--docs-dir", default=str(DOCS_DIR))
    export.add_argument("--skills", nargs="?", const=DEFAULT_SKILLS_DIR, default=None, metavar="DIR",
                        help="另把能力投影成 Agent Skills 格式到 DIR（省略 DIR 时用 .claude/skills）")
    export.add_argument("--skill", action="append", default=[], metavar="NAME",
                        help="只投影这些能力，可重复；默认全部（叶名撞名时报错，需显式挑选）")
    export.set_defaults(run=_cmd_export)

    tools = sub.add_parser("tools", help="打印 OpenAI function-calling 格式的 tools（stdout）")
    tools.add_argument("name", nargs="*")
    tools.set_defaults(run=_cmd_tools)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
