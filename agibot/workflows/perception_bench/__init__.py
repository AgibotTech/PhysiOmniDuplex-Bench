"""感知能力评测（skill: perception_bench）。"""

from agibot.workflows.perception_bench.run import (
    DEFAULT_FPS,
    SUTS,
    build_gt,
    describe,
    evaluate,
    run,
    run_sut,
)
from agibot.workflows.perception_bench.report import write_report
from agibot.workflows._shared.realtime_session.stream import DEFAULT_BEAT_MS, DEFAULT_CHUNK_MS

__all__ = ["DEFAULT_BEAT_MS", "DEFAULT_CHUNK_MS", "DEFAULT_FPS", "SUTS", "build_gt",
           "describe", "evaluate", "run", "run_sut", "write_report"]


def run_workflow(*, cases_root=None, run_dir, sut="dashscope_omni", model=None, instructions=None,
                 beat_ms=DEFAULT_BEAT_MS, chunk_ms=DEFAULT_CHUNK_MS, fps=None,
                 limit=None, describe_speakers=True, re_evaluate=False, ctx=None,
                 interrupt_response=True, case_spec=None, case_ids=None):
    """CLI 入口：跑完整条链路并落报告。

    `case_spec`（标准化 case 集目录）与 `cases_root`（已摊好的样本目录）二选一。
    """
    resolved, meta = run(cases_root=cases_root, run_dir=run_dir, sut=sut, model=model,
                         instructions=instructions, beat_ms=beat_ms, chunk_ms=chunk_ms,
                         fps=fps, limit=limit, describe_speakers=describe_speakers,
                         re_evaluate=re_evaluate, ctx=ctx,
                         interrupt_response=interrupt_response,
                         case_spec=case_spec, case_ids=case_ids)
    write_report(resolved, meta)
    return resolved, meta
