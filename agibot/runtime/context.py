"""`RunContext`：一次运行内的记账状态（05 §1、06 §4）。

workflow 用 `step(ctx, ...)` 给每一步记账：进入时往 `ctx.ledger` 记一条 running，退出时改成
completed / failed；`ctx.store` 在时再往 `_run/store/steps.jsonl` 追加一条。记账是旁路，
不改变执行与续跑逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["RunContext", "StepScope", "step"]


@dataclass
class RunContext:
    store: object = None
    run_dir: Path | None = None
    ledger: list = field(default_factory=list)        # 本运行内已记账的 (step, case)

    @classmethod
    def for_run(cls, store, run_dir=None, **kwargs):
        return cls(store=store, run_dir=Path(run_dir) if run_dir else (Path(store.run_dir) if store else None), **kwargs)

    def step(self, step_id, capability, case_id=""):
        return StepScope(self, step_id, capability, case_id)

    def close(self):
        """收尾。记账没有需要回收的资源；保留这个入口，`accounting_context` 退出时调用。"""


def step(ctx, step_id, capability, case_id=""):
    """`ctx.step()` 的可空版：CLI 之外直接调 workflow 时不传 ctx，记账是旁路（06 §4）。

    workflow 自己的代码（汇总报告这类不是能力调用的步骤）把 `capability` 传成
    workflow 自己的名字，账本据此区分"调了哪个能力"与"workflow 自己的代码"。
    """
    import contextlib

    if ctx is None:
        return contextlib.nullcontext()
    return ctx.step(step_id, capability, case_id)


class StepScope:
    """program workflow 的记账 wrapper（06 §4）。

    **不改变原有执行与续跑逻辑**：进入时往 `ctx.ledger` 记一条 running，退出时改成 completed/failed；
    `ctx.store` 在时再往 `steps.jsonl` 追加一条（I7：产物已由 workflow 自己写完，账本最后写）。
    异常原样上抛。续跑仍由 workflow 自己的 `find_existing_artifact` 判——这里只记账。
    """

    def __init__(self, ctx, step_id, capability, case_id=""):
        self.ctx = ctx
        self.step_id = step_id
        self.capability = capability
        self.case_id = case_id
        self.outputs = {}
        self.started_at = None

    def __enter__(self):
        from datetime import datetime

        self.started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.ctx.ledger.append({"step_id": self.step_id, "capability": self.capability,
                                "case_id": self.case_id, "status": "running"})
        return self

    def __exit__(self, exc_type, exc, tb):
        status = "failed" if exc_type else "completed"
        for entry in reversed(self.ctx.ledger):
            if entry.get("step_id") == self.step_id and entry.get("case_id") == self.case_id \
                    and entry.get("status") == "running":
                entry["status"] = status
                entry["outputs"] = dict(self.outputs)
                break
        if self.ctx.store is not None:
            self._record(status, exc_type, exc)
        return False

    def _record(self, status, exc_type, exc):
        from datetime import datetime

        from agibot.runstore.model import StepRecord

        try:
            self.ctx.store.record_step(StepRecord(
                step_id=self.step_id, case_id=self.case_id or "-", capability=self.capability,
                status=status, outputs=dict(self.outputs), started_at=self.started_at,
                ended_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                error=f"{exc_type.__name__}: {exc}" if exc_type else None,
            ))
        except Exception as error:  # noqa: BLE001 - 账本是旁证，写不进去不能改变 workflow 的结果
            import sys

            print(f"[ctx.step] 记账失败（不影响执行）：{error}", file=sys.stderr)

    def record_output(self, port, path):
        """登记一条产出（路径相对 run 目录）。"""
        self.outputs[port] = str(path)
