"""Full-Duplex-Bench 评测：把自采视频 case 集跑成一份分项报告。

    摊平（case → 样本目录） → 跑被测系统（→ 与输入同时间轴的 output.wav） → 逐样本判据 → 汇总

入口是 `--case-spec`（如 `data/cases/fdb`）。
被测系统可换（`--sut`）：DashScope omni-realtime、豆包、MOSS、Azure GPT-Realtime、
数据集里已有的模型轨、或只摊平不跑。判据在
`agibot/capabilities/evaluation/duplex_event_eval`（零模型调用、纯事件判定）。
"""

from agibot.workflows.full_duplex_bench.run import (
    cases_dir,
    evaluate,
    import_cases,
    load_metrics,
    metrics_dir,
    render_videos,
    run as run_workflow,
    run_sut,
    video_dir,
)

__all__ = [
    "cases_dir", "evaluate", "import_cases", "load_metrics", "metrics_dir",
    "render_videos", "run_sut", "run_workflow", "video_dir",
]
