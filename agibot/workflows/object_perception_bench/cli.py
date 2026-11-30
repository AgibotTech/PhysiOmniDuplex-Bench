"""`bench_cli.py object` 的分发入口。

放在包内而不是 `agibot/cli/legacy_main.py`：那是共享文件，别的线的 handler 都在里面，
为一条新线去改它，就得在「有 6 个跑批进程正在运行」的情况下动一个被它们 import 过的模块。
清单的 `invocation.legacy_handler` 可以指向任何 `module:attr`，所以新线自己带 handler。

handler 只吃一个 `args`；传给 `run_workflow` 的关键字**必须与它的签名一一对应**（C6 核对
清单↔签名，但查不出「分发层漏传」——所以这里每个 dest 都显式 `getattr`）。
"""

from agibot.runstore.layout import new_start_time, resolve_run_dir


def run_object_perception_bench(args):
    """物品感知评测（`agibot/workflows/object_perception_bench`）。"""
    from agibot.runtime.accounting import accounting_context
    from agibot.workflows.object_perception_bench import run_workflow

    run_name = args.name or "object_perception"
    start_time = args.start_time or new_start_time()
    run_dir = resolve_run_dir(run_name, start_time, batch=getattr(args, "batch", None))

    with accounting_context(run_dir, command="object_perception_bench") as ctx:
        run_workflow(
            case_spec=getattr(args, "case_spec", None) or "data/cases/object_perception",
            run_dir=run_dir,
            sut=getattr(args, "sut_kind", "dashscope_omni"),
            model=getattr(args, "model", None),
            instructions=getattr(args, "instructions", None),
            chunk_ms=getattr(args, "chunk_ms", 20),
            # **不能写 `or 2.0`**：`None` 是「按该家默认」（gemini 1.0、其余 2.0）
            fps=getattr(args, "fps", None),
            limit=getattr(args, "limit", None),
            re_evaluate=getattr(args, "re_evaluate", False),
            case_ids=getattr(args, "case_ids", None),
            ctx=ctx,
        )
    print(f"已生成: {run_dir}")
