"""给 program workflow 套一个记账用的 `RunContext`，并把 `steps.jsonl` 落在运行目录下（M7）。

`RunContext.for_run(store)` 需要先有 `RunStore`；`RunStore.open_or_create(run_dir)` 会建
`<run_dir>/_run/store/` 并写一份 manifest。这一步与 workflow 自己的产物互不影响——账本是旁路
（`StepScope` 的设计约束），所以即使记账抛错也不该改变跑批结果，这里只在建 store 失败时降级为
"不记账但照常跑"。

    with accounting_context(run_dir) as ctx:
        run_workflow(..., ctx=ctx)
"""

import contextlib

__all__ = ["accounting_context"]


@contextlib.contextmanager
def accounting_context(run_dir, *, command=None):
    """产出 `RunContext`（`store` 已接好）。建不了 store 时产出 None。"""
    from agibot.runstore import RunStore
    from agibot.runtime.context import RunContext

    try:
        store = RunStore.open_or_create(run_dir, entry={"command": command} if command else None)
    except Exception as error:  # noqa: BLE001 - 记账建不起来不影响跑批（I7 的旁路约定）
        import sys

        print(f"[accounting] run store 建不起来，本次不记账：{error}", file=sys.stderr)
        yield None
        return
    ctx = RunContext.for_run(store)
    try:
        yield ctx
    finally:
        ctx.close()
