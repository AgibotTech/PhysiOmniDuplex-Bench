"""配置加载：清单 `refs.config` → 旧 `data/` 路径的回退（08 §4，M5 之前用）。

`load_config(cap)` 的探测顺序：

1. 清单 `refs.config`（相对 `data/`）——当前形态（`configs/capabilities/translate.json`）；
2. 目标位置 `configs/capabilities/<name>.json`（M5 归位后的形态，提前支持）；
3. 都没有 → 抛 `ConfigError`，消息里带清单声明的 refs，避免"某个任务只在跑的时候 404"。

旧 `common.load_task_config(filename)` 保留为薄壳并转发到这里（M3 之后由 finder 处理）。
"""

from __future__ import annotations

import json
from pathlib import Path

from agibot.core.paths import DATA_DIR

__all__ = ["ConfigError", "load_config", "resolve_config_path"]


class ConfigError(FileNotFoundError):
    pass


def resolve_config_path(cap):
    """返回配置文件的绝对路径；找不到抛 `ConfigError`。"""
    candidates = []
    if cap.refs.config:
        candidates.append(DATA_DIR / cap.refs.config)
    candidates.append(DATA_DIR / "configs" / "capabilities" / f"{cap.name}.json")
    for path in candidates:
        if path.exists():
            return path
    raise ConfigError(f"{cap.name}: 找不到配置。已尝试 {[str(path) for path in candidates]}")


def load_config(cap):
    path = resolve_config_path(cap)
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{cap.name}: 配置 {path} 不是合法 JSON（{exc}）") from exc
