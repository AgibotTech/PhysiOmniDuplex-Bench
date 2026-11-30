"""工程级配置：密钥与端点 URL 统一从工程根的 `.env` 读。

**读哪个文件**：工程根有 `.env` 就只读 `.env`；没有就读 `.env.example`（入库的脱敏镜像：
密钥为空，非公开地址是 `<...>` 占位符，公开的官方端点保留原值）。两者不合并——`.env` 是完整的一份，不是对 example 的增量。

**优先级**：系统环境变量 > 文件。CI 或一次性对照可以用 `FOO=… python3 …` 临时覆盖，
不用改文件。显式传 `path=` 时只读那个文件、不看系统环境变量（测试用，避免被宿主环境污染）。

**空值与占位符等于没配**：`KEY=`、缺这一行、以及 `<...>` 形式的占位符（`.env.example`
里非公开地址用它脱敏）三者同义。必填项用 `require()`，缺了当场报错并指出该去哪个
文件填——不回落到代码里的默认 URL，代码里也不放默认 URL。

格式只支持最常见的子集：`KEY=VALUE`，`#` 开头为注释，可选 `export ` 前缀，值两侧的成对
单/双引号会被去掉。不做变量展开。
"""

import os
from functools import lru_cache
from pathlib import Path

from agibot.core.paths import ROOT_DIR

ENV_PATH = ROOT_DIR / ".env"
EXAMPLE_PATH = ROOT_DIR / ".env.example"


def env_file():
    """当前生效的配置文件：有 `.env` 用 `.env`，否则 `.env.example`。"""
    return ENV_PATH if ENV_PATH.is_file() else EXAMPLE_PATH


def parse_env(path):
    """`KEY=VALUE` 文件 → dict。文件不存在抛 `FileNotFoundError`。"""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"未找到配置文件: {path}（复制 .env.example 为 .env 并填写密钥）")
    values = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


@lru_cache(maxsize=None)
def _cached(path_str, mtime_ns):
    return parse_env(path_str)


def _file_values(path):
    path = Path(path)
    stamp = path.stat().st_mtime_ns if path.is_file() else 0
    return _cached(str(path), stamp)


def is_placeholder(value):
    """`<...>` 形式的占位符：`.env.example` 用它代替非公开地址，读到时视同未配置。"""
    value = (value or "").strip()
    return len(value) >= 2 and value.startswith("<") and value.endswith(">")


def _usable(value):
    value = (value or "").strip()
    return "" if is_placeholder(value) else value


def get(name, default=None, *, path=None):
    """读一项配置；没配（缺行、空值或占位符）返回 `default`。"""
    if path is None:
        value = _usable(os.environ.get(name))
        if value:
            return value
    value = _usable(_file_values(path or env_file()).get(name))
    return value or default


def require(name, what, *, path=None):
    """读一项必填配置；没配就报错并说清楚是什么、去哪个文件填。"""
    value = get(name, path=path)
    if not value:
        source = Path(path) if path else env_file()
        raise ValueError(f"缺少配置 {name}（{what}）：请在 {source} 中填写")
    return value


__all__ = ["ENV_PATH", "EXAMPLE_PATH", "env_file", "get", "is_placeholder", "parse_env", "require"]
