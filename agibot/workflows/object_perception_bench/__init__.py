"""物品感知评测（skill: object_perception_bench）。"""

from agibot.workflows._shared.realtime_session.stream import DEFAULT_CHUNK_MS
from agibot.workflows.object_perception_bench.report import write_report
from agibot.workflows.object_perception_bench.run import (
    DEFAULT_FPS,
    SUTS,
    build_gt,
    evaluate,
    run,
    run_sut,
)

__all__ = ["DEFAULT_CHUNK_MS", "DEFAULT_FPS", "SUTS", "build_gt", "evaluate", "run",
           "run_sut", "run_workflow", "write_report"]


def run_workflow(*, case_spec, run_dir, sut="dashscope_omni", model=None, instructions=None,
                 chunk_ms=DEFAULT_CHUNK_MS, fps=None, limit=None, re_evaluate=False, ctx=None,
                 case_ids=None):
    """CLI 入口：跑完整条链路。报告由 `run()` 在判定之后直接写（同一条链路）。"""
    resolved, meta = run(run_dir=run_dir, case_spec=case_spec, sut=sut, model=model,
                         instructions=instructions, chunk_ms=chunk_ms, fps=fps, limit=limit,
                         re_evaluate=re_evaluate, ctx=ctx, case_ids=case_ids)
    return resolved, meta
