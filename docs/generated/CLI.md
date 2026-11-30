<!-- 由 `python3 -m agibot.catalog export` 生成，请勿手改 -->

# CLI 对照表

共 6 个能力暴露 CLI 子命令。`python3 bench_cli.py <子命令> --help` 的参数由清单 `params[*].cli` 定义（M4 起由清单生成）。

| CLI 子命令 | 能力 | 所在模块 |
|---|---|---|
| `duplex_event_eval` | `duplex_event_eval` | `agibot.capabilities.evaluation.duplex_event_eval.evaluate` |
| `duplex_video` | `duplex_video` | `agibot.capabilities.simulation.duplex_video.render` |
| `full_duplex_bench` | `workflow.full_duplex_bench` | `agibot.workflows.full_duplex_bench.run` |
| `object_perception_bench` | `workflow.object_perception_bench` | `agibot.workflows.object_perception_bench.__init__` |
| `perception_bench` | `workflow.perception_bench` | `agibot.workflows.perception_bench.__init__` |
| `scene_response_bench` | `workflow.scene_response_bench` | `agibot.workflows.scene_response_bench.__init__` |
