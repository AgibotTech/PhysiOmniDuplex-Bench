"""配置加载（08 §2/§4，M5 起）。

配置按**属主**分四类放在 `data/configs/<类>/<名>.json`：

- `capabilities/`：恰好属于一个 task 能力，文件名就是能力名（`translate.json`）；
- `shared/`：被 ≥2 个 task 共用（`text_processing.json`）；
- `workflows/`：只属于一条 workflow（`full_duplex_bench.json`）；
- `agents/`：只属于智能体运行时（`retrieval.json`）。

名字在四类之间唯一，所以调用方只写名字：`load_config("translate")`。

M5 之前的旧文件名（`translation_config.json`）**不再支持**（2026-11-10 用户决定）：仓库内已无
调用方，留着这层转发只会让"配置读不到"与"配置读到了旧的那份"两种情形都无声无息。
`data/` 下若再出现 `*_config.json` 这类旧名文件，C8 会报（见 `agibot/checks/data.py`）。
"""

import json
from pathlib import Path

from agibot.core.paths import DATA_DIR

__all__ = [
    "CONFIG_ROOT",
    "CONFIG_KINDS",
    "ConfigConflictError",
    "config_path",
    "load_config",
    "load_config_ref",
    "load_task_config",
]

CONFIG_ROOT = DATA_DIR / "configs"
CONFIG_KINDS = ("capabilities", "shared", "workflows", "agents")


class ConfigConflictError(RuntimeError):
    """同一配置名在多处出现，或提示词新旧位置并存。"""


def _candidates(name):
    return [CONFIG_ROOT / kind / f"{name}.json" for kind in CONFIG_KINDS
            if (CONFIG_ROOT / kind / f"{name}.json").exists()]


def config_path(name):
    """`name` → `data/configs/<类>/<name>.json` 的绝对路径。找不到或不唯一都抛错。"""
    matches = _candidates(name)
    if not matches:
        raise FileNotFoundError(f"未找到配置 {name!r}（在 {CONFIG_ROOT} 的 {'/'.join(CONFIG_KINDS)} 下）")
    if len(matches) > 1:
        raise ConfigConflictError(f"配置名 {name!r} 在多个类别下重复：{[str(p) for p in matches]}")
    return matches[0]


def load_config(name):
    """按名字加载配置（M5 起的标准入口）。"""
    with config_path(name).open(encoding="utf-8") as handle:
        return json.load(handle)


def load_config_ref(ref):
    """配置引用的两种写法统一读：`"scene_response_judge"`（配置名）或 `"agents/scriptwriter.json"`（相对 `data/`）。

    给"一张表里列一批要读的配置"的场景用（`rate_limit_scope`）：那张表既列配置，也列智能体角色规格，
    后者不是配置、不归 `data/configs/` 管。
    """
    return load_task_config(ref) if ref.endswith(".json") else load_config(ref)


def load_task_config(filename):
    """从 `data/` 下按相对路径加载 JSON（`pipelines/x.json`、`taxonomies/x.json`…）。

    配置不再走这里：M5 起的配置按名字经 `load_config(name)` 读。
    """
    config_path_ = DATA_DIR / filename
    if not config_path_.exists():
        raise FileNotFoundError(f"未找到任务配置文件: {config_path_}")
    with config_path_.open(encoding="utf-8") as handle:
        return json.load(handle)
