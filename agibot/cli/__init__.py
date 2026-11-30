"""CLI 层：parser 由能力清单生成，处理器仍是 `legacy_main` 里的函数（WP-Y）。

```python
from agibot.cli import main          # `python3 bench_cli.py` 走的同一个 parser
```

- `parser.py`：只读清单建 argparse；
- `commands/`：分发（`run_task` / `run_workflow`）与内置 `catalog` 子命令；
- `legacy_main.py`：各 workflow 的 `_run_*` 处理器与 task 单跑处理器。

`legacy` 指**来源**（这些函数从上游的入口模块整体搬来），不是"即将删除"。
"""

from .legacy_main import main

__all__ = ["main", "build_parser"]


def build_parser():
    from .parser import build_parser as _generated

    return _generated()
