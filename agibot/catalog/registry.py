"""能力注册表：读清单、建索引，不执行任何能力代码（I1）。

对外只有这几件事：`scan()` 扫磁盘建 `Catalog`，`load_catalog()` 取进程内缓存的那一份，
`resolve()` 把清单的 `entrypoint` 变成类/函数对象（仍然**不实例化**——实例化会建 client、
发计费探针，见 01_baseline F9）。

一致性检查在 `agibot/checks/`（它能反射 argparse、旧注册表，天然依赖几乎所有层）；
本模块只负责"读得进来、查得到"。
"""

import importlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from agibot.core.paths import ROOT_DIR

from .model import MANIFEST_FILENAME
from .schema import load_manifest_file, load_schema

__all__ = [
    "SCAN_ROOTS",
    "Catalog",
    "CatalogError",
    "scan",
    "load_catalog",
    "resolve",
]

# 相对仓库根。顺序即 `names()` 的次级排序。
SCAN_ROOTS = (
    "agibot/capabilities",
    "agibot/workflows",
    "agibot/agents/tools",
    "agibot/agents/roles",
    "agibot/reporting/adapters",
    "agibot/apps",
)


class CatalogError(LookupError):
    """查不到能力、entrypoint 加载失败等。"""


@dataclass(frozen=True)
class Catalog:
    """一份扫描结果。`items` 按名字排序；`errors` 是扫描期问题（不合法清单不算进 items）。"""

    items: tuple = ()
    errors: tuple = field(default=())

    # ---- 查询

    def __post_init__(self):
        index = {cap.name: cap for cap in self.items}
        object.__setattr__(self, "_by_name", index)
        object.__setattr__(self, "_by_cli", {cap.cli_name: cap for cap in self.items if cap.cli_name})
        object.__setattr__(self, "_by_tool", {cap.tool_name: cap for cap in self.items})

    def __len__(self):
        return len(self.items)

    def __contains__(self, name):
        return name in self._by_name

    def __iter__(self):
        return iter(self.items)

    def names(self, kind=None, role=None, domain=None):
        return [cap.name for cap in self.items if _match(cap, kind, role, domain)]

    def get(self, name):
        cap = self._by_name.get(name)
        if cap is None:
            raise CatalogError(f"未登记的能力：{name}；最相近的：{self._suggest(name)}")
        return cap

    def find_cli(self, cli_name):
        """按 CLI 子命令名查能力；查不到返回 None（`pipeline` 这类内置子命令不是能力）。"""
        return self._by_cli.get(cli_name)

    def find_tool(self, tool_name):
        return self._by_tool.get(tool_name)

    def search(self, text=None, tags=(), kind=None, role=None, domain=None):
        text = (text or "").lower()
        result = []
        for cap in self.items:
            if not _match(cap, kind, role, domain):
                continue
            if tags and not set(tags) <= set(cap.discovery.tags):
                continue
            if text and not (
                text in cap.name.lower()
                or text in cap.title.lower()
                or text in cap.summary.lower()
                or any(text in tag.lower() for tag in cap.discovery.tags)
            ):
                continue
            result.append(cap)
        return result

    def dependents(self, name):
        """哪些能力把它列进了 `compose.uses`（直接依赖，不含传递）。"""
        return sorted(
            cap.name for cap in self.items
            if cap.compose is not None and name in cap.compose.uses
        )

    def tool_specs(self, names=None):
        """OpenAI function-calling 格式的 tools 列表（`export.to_tool_specs` 的实现，见 §5）。"""
        from .export import to_tool_specs

        return to_tool_specs(self, names)

    def by_name(self):
        return dict(self._by_name)

    def _suggest(self, name, limit=3):
        import difflib

        return difflib.get_close_matches(name, list(self._by_name), n=limit) or []


def _match(cap, kind=None, role=None, domain=None):
    return ((kind is None or cap.kind == kind)
            and (role is None or cap.role == role)
            and (domain is None or cap.domain == domain))


def _manifest_files(root: Path):
    if not root.is_dir():
        return
    for path in sorted(root.rglob(MANIFEST_FILENAME)):
        if "__pycache__" in path.parts:
            continue
        # 只收能力目录层级内的清单：跳过 `_shared/`、`_legacy/` 这类约定目录
        if any(part.startswith("_") for part in path.relative_to(root).parts[:-1]):
            continue
        yield path


def scan(roots=SCAN_ROOTS, base=None):
    """遍历 `roots` 下全部 `capability.json`，构造 `Catalog`。**不 import 任何 entrypoint。**

    单个清单不合法不会中断扫描：错误收进 `Catalog.errors`，该清单不进 `items`。
    重名也是扫描期错误（两个都保留在 items 里会让 `get` 的结果取决于顺序）。
    """
    base = Path(base or ROOT_DIR)
    schema = load_schema()
    items = []
    errors = []
    seen = {}
    for root_name in roots:
        for path in _manifest_files(base / root_name):
            cap, problems = load_manifest_file(path, schema=schema)
            if problems:
                errors.extend(problems)
                continue
            where = path.relative_to(base)
            previous = seen.get(cap.name)
            if previous is not None:
                errors.append(f"{where}: 能力名 {cap.name!r} 与 {previous} 重复（能力名必须全局唯一，11 §5 I2）")
                continue
            seen[cap.name] = where
            items.append(cap)
    items.sort(key=lambda cap: cap.name)
    return Catalog(items=tuple(items), errors=tuple(errors))


@lru_cache(maxsize=1)
def load_catalog():
    """进程内缓存的扫描结果。测试里要重扫用 `load_catalog.cache_clear()`。"""
    return scan()


def resolve(cap):
    """加载清单指向的类/函数。返回对象本身，**不实例化**。"""
    module_name, _, attr = cap.entrypoint.partition(":")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - 报错信息要带上清单里的原文
        raise CatalogError(f"{cap.name}: 无法导入 {module_name}（{type(exc).__name__}: {exc}）") from exc
    try:
        return getattr(module, attr)
    except AttributeError as exc:
        raise CatalogError(f"{cap.name}: {module_name} 没有 {attr!r}（entrypoint={cap.entrypoint}）") from exc
