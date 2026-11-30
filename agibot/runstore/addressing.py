"""寻址：逻辑 key 与内容哈希（05 §3）。"""

import hashlib
from pathlib import Path

__all__ = ["logical_key", "content_sha256", "file_sha256"]


def logical_key(run_id, step_id, case_id, port, sub=None):
    """`<run_id>/<step_id>/<case_id>/<port>[/<sub>]`。

    纯字符串拼接，不碰磁盘——调用方可以只凭这些标识就拼出 key 去查账本。任何一段为空都
    直接报错：拼出一个 `a//b` 的 key 只会在别处以"查不到"的形式暴露。
    """
    parts = [run_id, step_id, case_id, port]
    if any(not str(part) for part in parts):
        raise ValueError(f"key 的每一段都不能为空：{parts!r}")
    if sub:
        parts.append(str(sub))
    return "/".join(parts)


def content_sha256(payload):
    """bytes/str 的内容哈希。str 按 UTF-8 编码——与 `common.io_utils.content_hash` 同口径的
    必要性：同一段文本在账本里必须只有一个哈希，否则续跑判定会永远"不一致"。"""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()
