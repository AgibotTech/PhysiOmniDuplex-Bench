"""Run Store 的数据结构（11 §4 的可执行版本）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["ArtifactRef", "StepRecord", "RunManifest", "STEP_STATUSES"]

STEP_STATUSES = (
    "completed", "failed", "skipped_dry_run", "skipped_when",
    "stale_skipped", "adopted", "running",
)


@dataclass(frozen=True)
class ArtifactRef:
    """一个产物在账本里的形态。能力之间传递的永远是它，不是裸字符串或 bytes。

    `key` 是逻辑 key（`<run_id>/<step_id>/<case_id>/<port>[/<sub>]`），`path` 是相对 run 目录的
    物理路径，`sha256` 是内容哈希（空文件的哈希也照常记，`None` 只用于"还没写"）。
    """

    key: str
    path: str
    media: str
    sha256: str | None = None
    bytes: int | None = None
    step_id: str = ""
    case_id: str = ""
    port: str = ""

    @property
    def absolute(self):
        return Path(self.path)

    def to_record(self):
        payload = {
            "key": self.key, "path": self.path, "sha256": self.sha256,
            "media": self.media, "bytes": self.bytes,
            "step_id": self.step_id, "case_id": self.case_id, "port": self.port,
        }
        return payload

    @classmethod
    def from_record(cls, payload):
        return cls(
            key=payload["key"], path=payload["path"], media=payload.get("media", "value"),
            sha256=payload.get("sha256"), bytes=payload.get("bytes"),
            step_id=payload.get("step_id", ""), case_id=payload.get("case_id", ""),
            port=payload.get("port", ""),
        )


@dataclass(frozen=True)
class StepRecord:
    """`steps.jsonl` 的一行。`completed` 记录是"这个 (step, case) 完成了"的唯一凭证（I7）。"""

    step_id: str
    case_id: str
    capability: str
    status: str
    fingerprint: str | None = None
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)
    started_at: str | None = None
    ended_at: str | None = None
    error: str | None = None

    def __post_init__(self):
        if self.status not in STEP_STATUSES:
            raise ValueError(f"未知状态 {self.status!r}，允许：{STEP_STATUSES}")

    def to_record(self):
        return {
            "step_id": self.step_id, "case_id": self.case_id, "capability": self.capability,
            "status": self.status, "fingerprint": self.fingerprint,
            "inputs": dict(self.inputs), "outputs": dict(self.outputs),
            "started_at": self.started_at, "ended_at": self.ended_at, "error": self.error,
        }

    @classmethod
    def from_record(cls, payload):
        return cls(
            step_id=payload["step_id"], case_id=payload.get("case_id", ""),
            capability=payload.get("capability", ""), status=payload["status"],
            fingerprint=payload.get("fingerprint"), inputs=dict(payload.get("inputs") or {}),
            outputs=dict(payload.get("outputs") or {}),
            started_at=payload.get("started_at"), ended_at=payload.get("ended_at"),
            error=payload.get("error"),
        )

    @property
    def is_completed(self):
        return self.status == "completed"


@dataclass(frozen=True)
class RunManifest:
    """`run.json`：这次运行是哪一份代码、用哪些参数、锁定了哪些能力版本。"""

    run_id: str
    created_at: str
    entry: dict = field(default_factory=dict)
    capabilities: dict = field(default_factory=dict)
    code: dict = field(default_factory=dict)
    schema_version: str = "1"

    def to_record(self):
        return {
            "schema_version": self.schema_version, "run_id": self.run_id,
            "created_at": self.created_at, "entry": dict(self.entry),
            "capabilities": dict(self.capabilities), "code": dict(self.code),
        }

    @classmethod
    def from_record(cls, payload):
        return cls(
            run_id=payload["run_id"], created_at=payload.get("created_at", ""),
            entry=dict(payload.get("entry") or {}),
            capabilities=dict(payload.get("capabilities") or {}),
            code=dict(payload.get("code") or {}),
            schema_version=payload.get("schema_version", "1"),
        )
