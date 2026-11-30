"""清单里 `type` 字段能引用的非内建 argparse 类型。

清单只能写字符串（JSON 没有函数），所以自定义类型必须是**登记过的名字**：
`capability.json` 写 `"_parse_shard"`，`parser.py` 按这张表换成函数。新增一个自定义类型
= 在这里加一行 + 在清单里写这个名字；C9 比对的是名字本身，写错会立刻报出来。
"""

import argparse

__all__ = ["ARGTYPES", "_parse_shard"]


def _parse_shard(value):
    """`--shard i/n`。分片只过滤会话、不扰动随机流，所以各分片产物集合天然不相交。"""
    try:
        index, total = value.split("/", 1)
        return int(index), int(total)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--shard 的格式是 i/n（如 0/4），收到 {value!r}")


ARGTYPES = {
    "str": str,
    "int": int,
    "float": float,
    "_parse_shard": _parse_shard,
}
