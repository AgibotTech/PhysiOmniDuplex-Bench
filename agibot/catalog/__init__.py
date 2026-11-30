"""`agibot.catalog` 的公开面。

上游用法只有两类，都在这里：

    catalog = load_catalog()                 # 进程内缓存的一份扫描结果
    cap = catalog.get("translate")           # 或 catalog.find_cli("translate")
    cls = resolve(cap)                       # 类/函数对象，不实例化

以及 `export` 的投影函数（`write_all` / `check_generated` / `to_tool_specs`）。

一致性检查不在这里，在 `agibot/checks/`——它要反射 argparse 与旧注册表，依赖几乎所有层。
"""

from .model import (
    MANIFEST_FILENAME,
    Capability,
    Compose,
    Cost,
    Discovery,
    Effects,
    Evidence,
    Invocation,
    Lifecycle,
    ManifestError,
    Port,
    Param,
    Refs,
    RuntimeSpec,
)
from .registry import SCAN_ROOTS, Catalog, CatalogError, load_catalog, resolve, scan
from .schema import dumps_manifest, load_manifest_file, validate_manifest

__all__ = [
    "MANIFEST_FILENAME",
    "SCAN_ROOTS",
    "Capability",
    "Catalog",
    "CatalogError",
    "Compose",
    "Cost",
    "Discovery",
    "Effects",
    "Evidence",
    "Invocation",
    "Lifecycle",
    "ManifestError",
    "Port",
    "Param",
    "Refs",
    "RuntimeSpec",
    "dumps_manifest",
    "load_catalog",
    "load_manifest_file",
    "resolve",
    "scan",
    "validate_manifest",
]
