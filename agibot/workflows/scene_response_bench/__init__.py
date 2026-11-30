"""场景回复评测（skill: scene_response_bench）。"""

from agibot.workflows._shared.realtime_session.stream import DEFAULT_CHUNK_MS
from agibot.workflows.scene_response_bench.run import (
    DEFAULT_BEAT_MS,
    DEFAULT_FPS,
    PROFILES,
    TASKS,
    import_cases,
    judge,
    run,
)
from agibot.workflows.scene_response_bench.report import summarise, write_report

__all__ = ["DEFAULT_BEAT_MS", "DEFAULT_CHUNK_MS", "DEFAULT_FPS", "PROFILES", "TASKS",
           "import_cases", "judge", "run", "summarise", "write_report"]


def run_workflow(*, case_spec=None, run_dir, task="proactive_service", sut="dashscope_omni",
                 model=None, instructions=None, beat_ms=None, chunk_ms=DEFAULT_CHUNK_MS,
                 fps=None, window="per_beat", cue_mode="none", cue=None,
                 limit=None, re_evaluate=False, no_judge=False, regression_set=None,
                 ctx=None,
                 gate=None, gate_model=None, segment_settle=None, max_rounds=None,
                 summary_cue=None, exclude_ids=None,
                 retry_transient=0, retry_backoff_s=None):
    """CLI 入口：跑完整条链路并落报告。

    `sut="none"` 是合法跑法：只摊素材、不跑模型、不打分——用来先检查标注与素材对不对，
    零模型调用。

    `regression_set` 给了就只跑那批固定 case（见 `agibot/core/regression_set.py`）：
    改了 prompt / 驱动逻辑之后，先在这批上看效果，不必跑全量。

    `cue_mode="audio"` 是模式 2：素材放完再投一段邀请语音（主动服务 / 社会公约为「现在轮到你了」，
    复杂任务为「总结下整个会话中，每个用户的诉求」）。**它会把 `window`
    强制成 `autonomous`**（`run.CUE_WINDOW`，理由见那里的注释）——`end_only` 那条我方
    `commit` 会截断生成中的回复。传进来的原值记在 `meta.window_requested`。

    **多片段 session 的四个旋钮**（`gate` / `segment_settle` / `max_rounds` / `summary_cue`）
    传 `None` 就用任务剖面的默认值；它们只影响 `sequence.json` 那一类 case。
    """
    resolved, meta = run(case_spec=case_spec, run_dir=run_dir, task=task, sut=sut,
                         model=model, instructions=instructions, beat_ms=beat_ms,
                         chunk_ms=chunk_ms, fps=fps, window=window,
                         cue_mode=cue_mode, cue=cue, limit=limit,
                         re_evaluate=re_evaluate, no_judge=no_judge,
                         regression_set=regression_set, ctx=ctx,
                         gate=gate, gate_model=gate_model, segment_settle=segment_settle,
                         max_rounds=max_rounds, summary_cue=summary_cue,
                         exclude_ids=exclude_ids,
                         retry_transient=retry_transient, retry_backoff_s=retry_backoff_s)
    # 报告由 `run()` 在判分之后直接写（同一条链路），这里不再重复生成。
    return resolved, meta
