"""评测工程的唯一 CLI 入口。

四条评测线用短名：`fdb` / `perceive` / `scene` / `object`（长名 `full_duplex_bench` 等同样可用）；
单跑能力 `duplex_video` / `duplex_event_eval` 与注册表查询 `catalog` 用原名。

**参数不在这里定义**。子命令的 argparse 从各自的 `capability.json` 生成（`agibot.cli.parser`），
这里只把四条线的子命令名换成短名，分发走 `agibot.cli.commands.dispatch`。加一个参数只改清单，
`--help` 自动跟上，清单驱动的检查（C6 / C9）核对的也是同一份 parser。

数据是标准化 case 集（一个 case 一个 JSON，目录即批次，见 docs/principles/DATASET_STANDARD.md）：

    python3 bench_cli.py fdb      --case-spec data/cases/fdb --sut dashscope_duplex
    python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut all
    python3 bench_cli.py scene    --task proactive_service --sut all
    python3 bench_cli.py catalog  list
"""

import argparse
import sys

#: 短名 → 清单里的 `cli_name`。顺序即 `--help` 里的顺序。
ALIASES = (
    ("fdb", "full_duplex_bench"),
    ("perceive", "perception_bench"),
    ("scene", "scene_response_bench"),
    ("object", "object_perception_bench"),
)
#: 不改名、但同样列进 `--help` 的子命令（排在四条线之后）。
EXTRA_VISIBLE = ("duplex_video", "duplex_event_eval", "catalog")


def _subcommands(parser):
    return next(action for action in parser._actions
                if isinstance(action, argparse._SubParsersAction))


def build_parser():
    """清单生成的 parser，把四条线的长名换成短名，并在 `--help` 里补列单跑能力与 `catalog`。

    改名只动 `_name_parser_map`（真正的分发表）与 `_choices_actions`（`--help` 列表），
    不重建子 parser——重建会丢掉 `set_defaults(run=…, capability=…)`，那正是分发所依赖的。
    长名照样可用（`bench_cli.py full_duplex_bench`），两者指向同一个 parser。
    """
    from agibot.cli.parser import build_parser as build_manifest_parser

    parser = build_manifest_parser()
    parser.prog = "bench_cli"
    parser.description = "评测工程入口：四条评测线（短名）、单跑能力与 catalog"
    sub = _subcommands(parser)
    mapping = dict(ALIASES)

    for alias, name in ALIASES:
        child = sub._name_parser_map.get(name)
        if child is None:
            raise RuntimeError(f"清单里没有 {name!r} 这个 workflow，{alias} 无法注册")
        child.prog = f"bench_cli {alias}"
        sub._name_parser_map[alias] = child

    kept = []
    for action in sub._choices_actions:
        alias = next((short for short, name in ALIASES if name == action.dest), None)
        if alias is not None:
            # `--help` 里显示的是 `metavar`（`_ChoicesPseudoAction` 用它做左列）
            action.dest = alias
            action.metavar = alias
        elif action.dest not in EXTRA_VISIBLE:
            continue
        kept.append(action)
    order = [alias for alias, _ in ALIASES] + list(EXTRA_VISIBLE)
    kept.sort(key=lambda action: order.index(action.dest))
    sub._choices_actions = kept
    sub.metavar = "{" + ",".join(order) + "}"
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
