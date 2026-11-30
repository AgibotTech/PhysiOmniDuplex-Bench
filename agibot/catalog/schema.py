"""清单的校验与读写：`capability.schema.json`（声明式子集）+ `model.Capability`（结构约束）。

两层校验的分工见 `model` 模块 docstring 与 `data/schemas/capability.schema.json` 的 `$comment`。
`validate_manifest` 先跑 schema 再跑模型，两边的错误合并成一份列表返回，调用方（`scan`）
一次报全。
"""

from __future__ import annotations

import json
from pathlib import Path

from agibot.core.paths import DATA_DIR
from agibot.core.schema import validate as validate_against

from .model import MANIFEST_FILENAME, Capability, ManifestError

__all__ = [
    "SCHEMA_PATH",
    "FORBIDDEN_KEYWORDS",
    "load_schema",
    "validate_manifest",
    "load_manifest_file",
    "find_forbidden_keywords",
    "dumps_manifest",
]

SCHEMA_PATH = DATA_DIR / "schemas" / "capability.schema.json"

# 校验器（common/agent/schema.py）会静默跳过这些关键字，写进 schema 等于没写（11 §1）
FORBIDDEN_KEYWORDS = ("$ref", "oneOf", "anyOf", "allOf", "not", "if", "then", "else", "dependencies", "patternProperties")


def load_schema(path=None):
    return json.loads(Path(path or SCHEMA_PATH).read_text(encoding="utf-8"))


def find_forbidden_keywords(schema, path="$"):
    """递归找出 schema 里用了校验器不支持的关键字。返回 `[(json path, keyword), ...]`。"""
    found = []
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key in FORBIDDEN_KEYWORDS:
                found.append((path, key))
            found.extend(find_forbidden_keywords(value, f"{path}.{key}"))
    elif isinstance(schema, list):
        for index, item in enumerate(schema):
            found.extend(find_forbidden_keywords(item, f"{path}[{index}]"))
    return found


def validate_manifest(raw, where="", schema=None):
    """校验一份清单 dict。返回错误列表（空 = 通过）。不抛异常，便于一次报全。

    **模型层优先**：`Capability.from_dict` 对它能解析的每个字段都做了 schema 同款或更严的检查，
    两层的消息会大面积重复（一份坏清单能报出 4 条同义错误）。所以有模型错误时只报模型的；
    模型全过、schema 仍有意见时（schema 里有而模型没覆盖的约束）才报 schema 的。
    schema 始终作为独立的第二道门存在，供外部校验与 `test_model.py` 使用。
    """
    schema = schema if schema is not None else load_schema()
    try:
        Capability.from_dict(raw, path=where)
    except ManifestError as exc:
        return list(exc.errors)
    return list(validate_against(raw, schema))


def load_manifest_file(path, schema=None):
    """读并校验一个 `capability.json`。返回 `(Capability, errors)`；文件/JSON 级错误也进 errors。

    不抛异常：`scan` 要把一个根目录下的全部问题一次收集完。
    """
    path = Path(path)
    where = str(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return None, [f"{where}: 读不到文件（{exc}）"]
    except json.JSONDecodeError as exc:
        return None, [f"{where}: JSON 解析失败（{exc.msg}，第 {exc.lineno} 行）"]
    errors = validate_manifest(raw, where=where, schema=schema)
    if errors:
        return None, errors
    return Capability.from_dict(raw, path=str(path.parent)), []


def dumps_manifest(cap):
    """清单的规范化 JSON 文本（2 空格缩进、UTF-8、末尾换行）。export 写盘用。"""
    return json.dumps(cap.to_dict(), ensure_ascii=False, indent=2) + "\n"


def manifest_path(directory):
    return Path(directory) / MANIFEST_FILENAME
