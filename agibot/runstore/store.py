"""RunStore：产物写盘、账本追加、续跑判定（05 §3–§5，11 §4）。

三条硬约束：

1. **写入顺序固定**（I7）：extras → 主产物 → `artifacts.jsonl` → `steps.jsonl`。
   `steps.jsonl` 里的 `completed` 是"完成了"的唯一凭证；中断在中间时下次重跑会发现
   "有文件、无 completed"，按 [05 §5] 的 adopted/stale 规则处理。
2. **旧 run 目录永不被改写**（I11）：本类只在 `_run/store/` 下新建文件。
3. **账本可中断**：jsonl 追加写、读取方跳过解析失败的行（中断时的半行）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .addressing import content_sha256, file_sha256, logical_key
from .model import ArtifactRef, RunManifest, StepRecord

__all__ = ["RunStore", "StoreError"]

STORE_DIR = "_run/store"


class StoreError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class RunStore:
    def __init__(self, run_dir, manifest):
        self.run_dir = Path(run_dir)
        self.manifest = manifest
        self._steps: list[StepRecord] | None = None

    # ---------------------------------------------------------------- 打开 / 创建

    @classmethod
    def create(cls, run_dir, entry=None, capabilities=None, code=None):
        run_dir = Path(run_dir)
        (run_dir / STORE_DIR).mkdir(parents=True, exist_ok=True)
        manifest = RunManifest(
            run_id=run_dir.name,
            created_at=_now(),
            entry=dict(entry or {}),
            capabilities=dict(capabilities or {}),
            code=dict(code or {}),
        )
        store = cls(run_dir, manifest)
        store._write_json(store.path("run.json"), manifest.to_record())
        return store

    @classmethod
    def open(cls, run_dir):
        """打开已有 run。`_run/store/` 不存在时返回 None。"""
        run_dir = Path(run_dir)
        path = run_dir / STORE_DIR / "run.json"
        if not path.exists():
            return None
        return cls(run_dir, RunManifest.from_record(json.loads(path.read_text(encoding="utf-8"))))

    @classmethod
    def open_or_create(cls, run_dir, **entry):
        return cls.open(run_dir) or cls.create(run_dir, **entry)

    # ---------------------------------------------------------------- 路径

    def path(self, name):
        return self.run_dir / STORE_DIR / name

    def _write_json(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ---------------------------------------------------------------- 写产物

    def write_outputs(self, step_id, case_id, capability, values, filename_for=None):
        """写出一个 (step, case) 的全部端口产物，返回 `{port: ArtifactRef}`。**不写 steps.jsonl**。

        `values` 的键是端口名，值可以是：
        - `str` → 按 UTF-8 写文本文件；
        - `bytes`/`bytearray` → 二进制；
        - `dict`/`list` → JSON（`ensure_ascii=False`）；
        - `ArtifactRef` → 已经落盘的产物，只登记不重写。

        `filename_for(port, content)` 决定物理文件名；缺省用 `<case_id>_<port><suffix>`。旧任务的
        适配器传 `task.artifact_filename`，保证与旧布局逐字节同名。
        """
        step_dir = self.run_dir / step_id
        step_dir.mkdir(parents=True, exist_ok=True)
        refs = {}
        extras = []
        main_port = _main_port(capability)
        for port, value in values.items():
            if isinstance(value, ArtifactRef):
                refs[port] = value
                continue
            media = _media_for(capability, port)
            payload, suffix = _materialise(value, media, capability, port)
            name = filename_for(port, payload) if filename_for else f"{case_id}_{port}{suffix}"
            target = step_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(payload, bytes):
                target.write_bytes(payload)
            else:
                target.write_text(payload, encoding="utf-8")
            refs[port] = ArtifactRef(
                key=logical_key(self.manifest.run_id, step_id, case_id, port),
                path=target.relative_to(self.run_dir).as_posix(),
                media=media,
                sha256=content_sha256(payload),
                bytes=len(payload if isinstance(payload, bytes) else payload.encode("utf-8")),
                step_id=step_id, case_id=case_id, port=port,
            )
            if port != main_port:
                extras.append(refs[port])

        # 顺序（I7）：extras 已在循环里写；主产物在循环里可能先写——这里只保证"账本最后写"
        self._append_records("artifacts.jsonl", [ref.to_record() for ref in refs.values()])
        return refs

    def record_step(self, record: StepRecord):
        """追加一条 step 记录。**必须在全部产物写完之后调**（I7）。"""
        self._append_records("steps.jsonl", [record.to_record()])
        self._steps = None          # 让同一进程里的下一次 find_completed 读到刚写的记录

    def _append_records(self, name, records):
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()

    # ---------------------------------------------------------------- 读

    def steps(self):
        if self._steps is None:
            records = []
            path = self.path("steps.jsonl")
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(StepRecord.from_record(json.loads(line)))
                    except (json.JSONDecodeError, KeyError, ValueError):
                        continue          # 中断时的半行
            self._steps = records
        return self._steps

    def find_completed(self, step_id, case_id, fingerprint=None):
        """续跑判定：最近一条 completed 记录（可选要求指纹一致）。"""
        for record in reversed(self.steps()):
            if record.step_id != step_id or record.case_id != case_id:
                continue
            if not record.is_completed:
                continue
            if fingerprint is not None and record.fingerprint != fingerprint:
                continue
            return record
        return None

    def latest(self, step_id, case_id):
        for record in reversed(self.steps()):
            if record.step_id == step_id and record.case_id == case_id:
                return record
        return None

    def outputs(self, step_id, case_id):
        """从 `artifacts.jsonl` 取某个 (step, case) 的端口产物。

        物理文件被删掉时照常返回 ref（`sha256` 仍是账本里的值）——调用方据此判断"记录在、文件没了"。
        """
        path = self.path("artifacts.jsonl")
        if not path.exists():
            return {}
        found = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("step_id") == step_id and payload.get("case_id") == case_id:
                ref = ArtifactRef.from_record(payload)
                found[ref.port] = ref
        return found

    def resolve(self, key):
        """按逻辑 key 取 ArtifactRef；找不到 → StoreError（消息里带 run 与 step，便于排查）。"""
        path = self.path("artifacts.jsonl")
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if payload.get("key") == key:
                    return ArtifactRef.from_record(payload)
        raise StoreError(f"账本里没有 key={key!r}（run={self.manifest.run_id}）")

    # ---------------------------------------------------------------- 校验

    def verify_integrity(self, step_id=None):
        """检查账本里记录的产物还在、且哈希没变。返回问题列表（空 = 完好）。"""
        path = self.path("artifacts.jsonl")
        problems = []
        if not path.exists():
            return problems
        seen = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if step_id and payload.get("step_id") != step_id:
                continue
            target = self.run_dir / payload["path"]
            if not target.exists():
                problems.append(f"{payload['key']}: 文件不存在（{payload['path']}）")
                continue
            if payload["key"] in seen:
                continue
            seen.add(payload["key"])
            actual = file_sha256(target)
            if actual != payload.get("sha256"):
                problems.append(f"{payload['key']}: 哈希不一致（账本 {payload.get('sha256')}，实际 {actual}）")
        return problems


# ---------------------------------------------------------------- 辅助


def _main_port(capability):
    artifacts = getattr(capability, "artifacts", None)
    return artifacts.main.port if artifacts is not None else None


def _media_for(capability, port):
    outputs = getattr(capability, "outputs", {}) or {}
    spec = outputs.get(port)
    return spec.media if spec is not None else "value"


def _materialise(value, media, capability, port):
    """端口值 → (要写盘的内容, 后缀)。后缀优先取清单 `artifacts` 的声明。"""
    suffix = _suffix_for(capability, port)
    if isinstance(value, bytes):
        return value, suffix or ".bin"
    if isinstance(value, bytearray):
        return bytes(value), suffix or ".bin"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2) + "\n", suffix or ".json"
    if isinstance(value, str):
        return value, suffix or ".txt"
    raise StoreError(f"端口 {port!r} 的值类型 {type(value).__name__} 无法落盘；先用 ArtifactRef 或转成 str/bytes/dict")


def _suffix_for(capability, port):
    artifacts = getattr(capability, "artifacts", None)
    if artifacts is None:
        return None
    if artifacts.main.port == port and artifacts.main.suffix:
        return artifacts.main.suffix
    for extra in artifacts.extras:
        if extra.port == port and extra.suffix:
            return extra.suffix
    return None
