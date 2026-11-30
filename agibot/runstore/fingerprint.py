"""续跑指纹（05 §5，D8）。

    fingerprint = sha256(canonical_json({
        capability, version, params, inputs(端口 → sha256 或字面值), config
    }))

**不含代码哈希**：`loaded_code_hash()` 是进程快照，同一份代码会算出两种值（01_baseline F26），
而且改一行注释就会让全部产物"过期"、触发重新计费。代码身份仍记进 `run.json`（审计用）。

`config` 用**生效值**（实例真正拿到的 dict），不是配置文件哈希：多条 pipeline 会用覆盖配置
构造实例（F17），文件哈希反映不了真实生效值。
"""

import hashlib
import json

__all__ = ["canonical_json", "compute"]


def canonical_json(payload):
    """稳定序列化：键排序、无多余空白、float 用 repr 保证往返。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def compute(capability, version, params=None, inputs=None, config=None):
    """算指纹。`inputs` 的值应是端口 → `ArtifactRef.sha256` 或字面值（RunStore 负责归一化）。"""
    payload = {
        "capability": capability,
        "version": version,
        "params": _normalise(params or {}),
        "inputs": _normalise(inputs or {}),
        "config": _normalise(config or {}),
    }
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _normalise(value):
    if isinstance(value, dict):
        return {str(key): _normalise(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_normalise(item) for item in value]
    if hasattr(value, "sha256"):          # ArtifactRef
        return value.sha256
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
