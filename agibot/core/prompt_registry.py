"""提示词按名字查找（M5 起按属主分目录，08 §4）。

`render_prompt("translation")` 的名字不变，位置由 `prompt_path` 在下列目录里唯一查找：

- `prompts/capabilities/<能力名>/<名>.txt`（恰好一个 task 用）
- `prompts/shared/<名>.txt`（≥2 个 task 用）
- `prompts/scripts/<名>.txt`（只被 `scripts/` 下的脚本用）
- 名字里带 `/` 的按相对路径取：`agents/scriptwriter` → `prompts/agents/scriptwriter.txt`

旧的平铺位置 `prompts/<名>.txt` 若与新位置**同时存在**直接报错（同配置，见 `config_loader`）：有人照旧文档改了
平铺那份，静默读新文件等于吞掉修改。只有平铺那份（还没搬）时照常读。
"""

from agibot.core.config_loader import ConfigConflictError
from agibot.core.paths import DATA_DIR

__all__ = ["PROMPTS_DIR", "PROMPT_KINDS", "prompt_path", "load_prompt", "render_prompt"]

PROMPTS_DIR = DATA_DIR / "prompts"
PROMPT_KINDS = ("capabilities", "shared", "scripts")


def _owned_candidates(name):
    found = sorted((PROMPTS_DIR / "capabilities").glob(f"*/{name}.txt"))
    found += [PROMPTS_DIR / kind / f"{name}.txt" for kind in PROMPT_KINDS[1:]
              if (PROMPTS_DIR / kind / f"{name}.txt").exists()]
    return found


def prompt_path(name):
    """名字 → 模板文件路径。**不检查存在性**（取哈希的一方要自己决定「文件没了」怎么办）：
    哪儿都找不到时返回旧的平铺路径，由调用方的存在性检查报出来。"""
    if "/" in name:
        return PROMPTS_DIR / f"{name}.txt"
    flat = PROMPTS_DIR / f"{name}.txt"
    owned = _owned_candidates(name)
    if len(owned) > 1:
        raise ConfigConflictError(f"提示词名 {name!r} 在多个属主目录下重复：{[str(p) for p in owned]}")
    if owned and flat.exists():
        raise ConfigConflictError(
            f"提示词 {name!r} 新旧两处同时存在：{flat}（旧）与 {owned[0]}（新）。"
            f"旧文件不会再被读取——把其中的改动合进新文件后删掉旧文件")
    return owned[0] if owned else flat


def load_prompt(name):
    """加载 prompt 模板原文。"""
    path = prompt_path(name)
    if not path.exists():
        raise FileNotFoundError(f"未找到 prompt 模板: {path}")
    return path.read_text(encoding="utf-8")


def render_prompt(name, **kwargs):
    """加载 prompt 模板并用 kwargs 填充 str.format 占位符。"""
    return load_prompt(name).format(**kwargs)
