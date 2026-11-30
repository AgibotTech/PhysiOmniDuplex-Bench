"""Run Store 的公开面（05 §3–§5，11 §4）。

    store = RunStore.create(run_dir, entry={"capability": "workflow.x", "params": {...}})
    refs  = store.write_outputs(step_id, case_id, cap, {"text": "…"})   # 端口 → ArtifactRef
    store.record_step(StepRecord(...))                                  # 完成后才写
    store.find_completed(step_id, case_id, fingerprint)                 # 续跑判定

寻址是"逻辑 key 为主、sha256 为属性"：key 可读、可拼、可调试；sha256 负责完整性校验与
"上游变没变"。物理路径沿用旧布局（`<NNN>_<step>/<artifact_filename>`），只有账本落在
`_run/store/`——存量 run 与看板、报告层都不受影响（I11）。
"""

from .addressing import content_sha256, logical_key
from .fingerprint import canonical_json, compute as compute_fingerprint
from .model import ArtifactRef, RunManifest, StepRecord
from .store import RunStore, StoreError

__all__ = [
    "ArtifactRef",
    "RunManifest",
    "RunStore",
    "StepRecord",
    "StoreError",
    "canonical_json",
    "compute_fingerprint",
    "content_sha256",
    "logical_key",
]
