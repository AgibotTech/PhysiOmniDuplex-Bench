"""`python3 -m agibot.checks [--only c1,c4] [--milestone m1] [--format text|json]`"""

import argparse
import json
import sys

from agibot.catalog.registry import load_catalog

from . import CHECKS, run_checks


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m agibot.checks", description="能力清单一致性检查 C1–C16")
    parser.add_argument("--only", default=None, help="逗号分隔的检查 id，如 c1,c4")
    parser.add_argument("--milestone", default="m0", choices=("m0", "m1", "m2", "m3", "m4"),
                        help="里程碑门禁：m1 起禁止 legacy-bootstrap 残留、要求 workflow 清单齐全")
    parser.add_argument("--format", default="text", choices=("text", "json"))
    args = parser.parse_args(argv)

    only = [item.strip().lower() for item in args.only.split(",")] if args.only else None
    catalog = load_catalog()
    report = run_checks(catalog, only=only, milestone=args.milestone)

    if args.format == "json":
        print(json.dumps({
            "ok": report.ok,
            "checked": report.checked,
            "available": sorted(CHECKS),
            "findings": [finding.__dict__ for finding in report.findings],
        }, ensure_ascii=False, indent=2))
    else:
        for line in report.lines():
            print(line)
        print(f"\n检查 {report.checked} 项：{len(report.errors)} error，{len(report.warnings)} warning")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
