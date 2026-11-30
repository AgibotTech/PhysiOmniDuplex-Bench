"""CLI 处理器：从 `agibot_dataforge/agibot/cli/legacy_main.py` 裁剪而来。

**为什么裁剪**：上游那份在模块顶部 import 了 20 多条 workflow，带过来等于把整个仓库拖来。本工程只保留：

- 三个 workflow 的 `_run_*`（全双工时机 / 感知 / 场景回复；物品感知的处理器在它自己的包里）；
- task 单跑那条路（`_run_task_skill`）——`duplex_video`、`duplex_event_eval` 靠它。

`parser` 仍由能力清单生成（`agibot/cli/parser.py`），**唯一事实源是 `capability.json`**，
所以这里只剩"处理器"。裁剪后 `capability.json` 里 `discovery.examples` 写的
`python3 bench_cli.py <子命令>` 才真的跑得起来。

**与上游的差异**：上游 `_run_*` 会从 `agibot.core.concurrency` 取限速器并把 `rate_limits`
塞进会话配置；本工程没有那条线（`configs/workflows/*.json` 的 `rate_limits` 是空对象），
所以省掉了这一段。
"""

import argparse

from agibot.runstore.layout import new_start_time, resolve_run_dir, step_dir_path
from agibot.runtime.skill_registry import get_skill, load_registered_skills

__all__ = ["main", "build_parser"]

#: 导入即注册全部 task 能力。C5 拿 `skill_registry.list_skills()` 与清单比对，
#: 少了这一步它会报「清单声明的 task CLI 名不在旧注册表里」。
load_registered_skills()


def build_parser():
    from agibot.cli.parser import build_parser as _generated

    return _generated()


def _run_task_skill(args):
    """单个 task 跑一次：`skill_registry` 里的类 → `case_from_args` → `run_case` → 落盘。"""
    skill = get_skill(args.skill)
    task_instance = skill.task_class()
    case, run_kwargs = skill.task_class.case_from_args(args)

    run_name = args.name or args.skill
    start_time = args.start_time or new_start_time()
    run_dir = resolve_run_dir(run_name, start_time, batch=getattr(args, "batch", None))
    step_dir = step_dir_path(run_dir, 1, args.skill)

    result = task_instance.run_case(**run_kwargs)
    output_path = task_instance.save_result(result, step_dir, case)
    print(f"已生成: {output_path}")


def _run_full_duplex_bench_workflow(args):
    from agibot.runtime.accounting import accounting_context
    from agibot.workflows.full_duplex_bench import run_workflow

    run_name = args.name or "full_duplex_bench"
    start_time = args.start_time or new_start_time()
    run_dir = resolve_run_dir(run_name, start_time, batch=getattr(args, "batch", None))

    with accounting_context(run_dir, command="full_duplex_bench") as ctx:
        run_workflow(
            run_dir=run_dir,
            subsets=args.subsets,
            limit=args.limit,
            sut_kind=args.sut_kind,
            model=args.model,
            voice=args.voice,
            existing_root=args.existing_root,
            video=args.video,
            case_spec=getattr(args, "case_spec", None),
            # **按 dest 读**：清单里 `--frames` 的 dest 就是 `frames`；写成 `args.no_frames`
            # 永远拿到默认值，整批会静默变成纯音频（上游踩过同类坑）。
            # 默认是**开**（三态布尔，`--no-frames` 关掉）：这条线测的是多模全双工。
            frames=getattr(args, "frames", True),
            fps=getattr(args, "fps", 2.0),
            instructions=getattr(args, "instructions", None),
            # 会话旋钮：不给就是 None，`run_sut` 按各家默认值补。用 `getattr` 是因为
            # `bench_cli.py` 那条入口不一定声明全部开关。
            tick_ms=getattr(args, "tick_ms", None),
            chunk_ms=getattr(args, "chunk_ms", None),
            flush_s=getattr(args, "flush_s", None),
            silence_duration_ms=getattr(args, "silence_duration_ms", None),
            interrupt_response=getattr(args, "interrupt_response", None),
            reasoning_effort=getattr(args, "reasoning_effort", None),
            # VAD 判停类型与 GPT 的 eagerness：同样要在这里逐个 dest 读，漏了 CLI 就静默按 server_vad 跑。
            turn_detection=getattr(args, "turn_detection", None),
            eagerness=getattr(args, "eagerness", None),
            # 欠载重跑的次数。**必须在这里显式列出**：handler 是逐个 dest 读的，
            # 清单里加了参数、这里漏一行，CLI 就静默按关闭跑（本参数第一次就是这么漏的）。
            retry_underrun=getattr(args, "retry_underrun", 0),
            ctx=ctx,
        )
    print(f"已生成: {run_dir}")


def _run_perception_bench_workflow(args):
    """感知能力评测（`agibot/workflows/perception_bench`）。"""
    from agibot.runtime.accounting import accounting_context
    from agibot.workflows.perception_bench import run_workflow as run_perception_bench

    run_name = args.name or "perception"
    start_time = args.start_time or new_start_time()
    run_dir = resolve_run_dir(run_name, start_time, batch=getattr(args, "batch", None))

    with accounting_context(run_dir, command="perception_bench") as ctx:
        run_perception_bench(
            cases_root=getattr(args, "cases_root", None),
            case_spec=getattr(args, "case_spec", None),
            case_ids=getattr(args, "case_ids", None),
            run_dir=run_dir,
            sut=getattr(args, "sut_kind", "dashscope_omni"),
            model=args.model,
            instructions=args.instructions,
            beat_ms=args.beat_ms,
            chunk_ms=args.chunk_ms,
            # **不能写 `or 2.0`**：`None` 是「按该家默认」（gemini 1.0、其余 2.0），
            # 在这一层补默认会把逐家解析整个废掉，而且 C6 与签名测试都查不出来。
            fps=getattr(args, "fps", None),
            limit=args.limit,
            describe_speakers=getattr(args, "describe_speakers", True),
            re_evaluate=getattr(args, "re_evaluate", False),
            # 服务端 VAD 的打断取消（omni / gpt 可配）。默认开：目标口径要测打断。
            interrupt_response=getattr(args, "interrupt_response", True),
            ctx=ctx,
        )
    print(f"已生成: {run_dir}")


def _run_scene_response_bench_workflow(args):
    """场景回复评测（`agibot/workflows/scene_response_bench`）。"""
    from agibot.runtime.accounting import accounting_context
    from agibot.workflows.scene_response_bench import run_workflow as run_scene_response

    run_name = args.name or f"scene_response_{getattr(args, 'task', 'proactive_service')}"
    start_time = args.start_time or new_start_time()
    run_dir = resolve_run_dir(run_name, start_time, batch=getattr(args, "batch", None))

    with accounting_context(run_dir, command="scene_response_bench") as ctx:
        run_scene_response(
            case_spec=getattr(args, "case_spec", None),
            run_dir=run_dir,
            task=getattr(args, "task", "proactive_service"),
            sut=getattr(args, "sut", "dashscope_omni"),
            model=getattr(args, "model", None),
            instructions=getattr(args, "instructions", None),
            # `beat_ms` 的默认值按 task 定，所以清单里是 null；这里也传 None，由 workflow 决定
            beat_ms=getattr(args, "beat_ms", None),
            chunk_ms=getattr(args, "chunk_ms", 20),
            # **不能写 `or 2.0`**：`None` 是「按该家默认」（gemini 1.0、其余 2.0），
            # 在这一层补默认会把逐家解析整个废掉，而且 C6 与签名测试都查不出来。
            fps=getattr(args, "fps", None),
            window=getattr(args, "window", "per_beat"),
            # 问询口径（模式 2）：素材放完再投一段语音。**它会把 window 强制成 autonomous**。
            cue_mode=getattr(args, "cue_mode", "none") or "none",
            cue=getattr(args, "cue", None),
            limit=getattr(args, "limit", None),
            re_evaluate=getattr(args, "re_evaluate", False),
            # 两阶段跑批的第一阶段：只跑回复、不判分。**handler 是逐个 dest 读的**，
            # 清单里加了参数这里漏一行，CLI 会解析成功却静默按默认（判分照跑）——本仓库
            # 已经因为同一类漏传踩过三次（--retry-underrun / --exclude-ids / fps `or 2.0`）。
            no_judge=getattr(args, "no_judge", False),
            # **`--regression-set` 之前漏传过**：清单与 `run_workflow` 都有这个形参，
            # 但这一层没往上传，开关静默无效。C6 只核对清单↔签名，查不出「分发层漏传」。
            regression_set=getattr(args, "regression_set", None),
            # 多片段 session 的四个旋钮。`None` = 用任务剖面的默认值——**不在这里填默认**，
            # 默认值属于任务剖面（`run.PROFILES`），填在这层会让「哪来的默认」变成两处。
            gate=getattr(args, "gate", None),
            gate_model=getattr(args, "gate_model", None),
            segment_settle=getattr(args, "segment_settle", None),
            max_rounds=getattr(args, "max_rounds", None),
            summary_cue=getattr(args, "summary_cue", None),
            # 坏素材 / 旧版 case 的显式排除。**这一层漏传就静默全跑**，而且会以
            # 「打包失败」的形式表现，看起来像数据坏了而不是开关没接上。
            exclude_ids=getattr(args, "exclude_ids", None),
            # 瞬态失败当场重试（配额/限流、断连）。**同一条漏传的坑**：清单里有、这里漏，
            # 跑批会静默按 0 次重试跑，成片失败却被当成"这家就是这样"。
            retry_transient=getattr(args, "retry_transient", 0) or 0,
            retry_backoff_s=getattr(args, "retry_backoff_s", None),
            ctx=ctx,
        )
    print(f"已生成: {run_dir}")


def main():
    """返回退出码。各 `run` 函数返回 `None`，`SystemExit(None)` 等于 0，不必逐个改。"""
    parser = build_parser()
    args = parser.parse_args()
    return args.run(args)


if __name__ == '__main__':
    raise SystemExit(main())
