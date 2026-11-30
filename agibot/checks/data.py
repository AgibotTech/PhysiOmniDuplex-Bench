"""C8 数据引用：`refs` 与代码里的字面量配置/prompt 名一致（11 §5 I4）。

`load_config("…")` / `load_task_config("…")` / `render_prompt("…")` 里的字符串是隐式契约
（F21/F22/R4）。本项把它们从 AST 里挖出来，要求：

- `refs.config` 指向的文件存在（相对 `data/`）；
- 包内源码里每个 `load_config("名")` 字面量都是 refs.config ∪ refs.shared 里某份配置的名字（文件名去掉
  `.json`）；`load_task_config("x")` 字面量同理按文件名比；
- task 的 `refs.shared` 不得指向 `configs/workflows/`（R9：task 层不依赖编排层配置）；
- **M5 起**：旧位置 `data/<旧名>_config.json` 不得重新出现（有人照旧文档改了旧文件，加载器不会读它，
  见 `agibot/core/config_loader.py`）；
- 每个 `render_prompt("y")` / `load_prompt("y")` 字面量都在 `refs.prompts` 里；
- `refs.prompts` 里的每个名字都能经 `prompt_path` 找到（M5 起按属主分目录），`data/prompts/` 顶层不再有平铺的 `.txt`。

`refs.shared` 是可选字段：只读地借用别的能力的配置（某个 workflow 的配置被另一能力在模块顶层读，R9）。
"""

import ast
import re
from pathlib import Path

from agibot.core.paths import DATA_DIR

from . import register

from agibot.checks.effects import _package_modules


#: M5 搬走的非配置数据（分类表 / 词表）：旧位置 → 新位置（相对 data/）
_MOVED_DATA = {
    "persona_pool.json": "registry/persona_pool.json",
}


@register("c8")
def check_data(catalog, report, options):
    report.checked = 0
    for cap in catalog:
        report.checked += 1
        _check_files(cap, report)
        _check_literals(cap, report)
    _check_legacy_copies(report)


#: M5 之前的配置文件名形如 `data/<x>_config.json`；M5 起全部在 `data/configs/<类>/` 下。
#: 旧名转发已于 2026-11-10 删除，所以这里出现的任何一份都是"改了不会被读到"的哑弹。
_LEGACY_CONFIG_NAME = re.compile(r"^[a-z0-9_]+_config\.json$")


def _check_legacy_copies(report):
    for old, new in _MOVED_DATA.items():
        if (DATA_DIR / old).exists():
            report.add("c8", f"data/{old}", f"M5 已搬到 data/{new}，旧位置又出现了文件；把改动合过去后删掉这份")
    for stale in sorted((DATA_DIR / "prompts").glob("*.txt")):
        report.add("c8", f"data/prompts/{stale.name}",
                   "提示词不再平铺在 data/prompts/ 顶层：按属主放进 capabilities/<能力名>/、shared/ 或 scripts/")

    for stale in sorted(DATA_DIR.glob("*_config.json")):
        if _LEGACY_CONFIG_NAME.match(stale.name):
            report.add("c8", f"data/{stale.name}",
                       "旧配置位置又出现了文件；加载器只读 data/configs/<类>/<名>.json，把改动合过去后删掉这份")


def _check_files(cap, report):
    config = cap.refs.config
    if config:
        if not (DATA_DIR / config).exists():
            report.add("c8", cap.name, f"refs.config 指向的文件不存在：data/{config}")
    shared = getattr(cap.refs, "shared", ()) or ()
    for path in shared:
        if not (DATA_DIR / path).exists():
            if str(path).startswith("cases/") and not (DATA_DIR / "cases").is_dir():
                # case 集随 Hugging Face 数据集单独分发：只克隆了代码时整个 `data/cases/` 都不在，
                # 与 C15 / C16 一样记 warning，不当成清单写错。
                report.add("c8", cap.name,
                           f"refs.shared 指向的 case 集不在盘上：data/{path}（先按 README 下载数据）",
                           severity="warning")
                continue
            report.add("c8", cap.name, f"refs.shared 指向的文件不存在：data/{path}")
        if cap.kind == "task" and path.startswith("configs/workflows/"):
            # R9：task 是可复用的执行单元，读编排层的配置就把它钉死在那条 workflow 上了
            report.add("c8", cap.name, f"task 不得读 workflow 的配置：{path}（需要的取值改为参数传入或放进自己的配置）")
    from agibot.core.prompt_registry import prompt_path

    for name in cap.refs.prompts:
        try:
            exists = prompt_path(name).exists()
        except Exception as error:  # noqa: BLE001 - 重名/新旧并存也要报出来
            report.add("c8", cap.name, f"refs.prompts 里的 {name!r}：{error}")
            continue
        if not exists:
            report.add("c8", cap.name, f"refs.prompts 里的 {name!r} 在 data/prompts/ 下不存在")
    for path in cap.refs.schemas:
        if not Path(path).exists():
            report.add("c8", cap.name, f"refs.schemas 里的 {path} 不存在")


def _check_literals(cap, report):
    declared = set()
    if cap.refs.config:
        declared.add(Path(cap.refs.config).name)
    declared.update(Path(path).name for path in (getattr(cap.refs, "shared", ()) or ()))
    declared.update(Path(path).name for path in cap.refs.schemas)
    prompts = set(cap.refs.prompts)

    declared_names = {Path(name).stem for name in declared}

    for module_path in _package_modules(cap):
        try:
            tree = ast.parse(module_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for name in _literal_calls(tree, "load_config"):
            if name not in declared_names:
                report.add("c8", cap.name,
                           f"{module_path.name} 里 load_config({name!r}) 未在 refs.config/refs.shared 中声明")
        for config_name in _literal_calls(tree, "load_task_config"):
            if config_name.startswith("pipelines/"):
                continue  # pipeline 配置由 workflow 自己管
            if config_name not in declared:
                report.add("c8", cap.name,
                           f"{module_path.name} 里 load_task_config({config_name!r}) 未在 refs.config/refs.shared 中声明")
        for prompt_name in _literal_calls(tree, "render_prompt") + _literal_calls(tree, "load_prompt"):
            if prompt_name not in prompts:
                report.add("c8", cap.name,
                           f"{module_path.name} 里 render_prompt/load_prompt({prompt_name!r}) 未在 refs.prompts 中声明")


def _literal_calls(tree, func_name):
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", None)
        if name != func_name:
            continue
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            found.append(node.args[0].value)
    return found
