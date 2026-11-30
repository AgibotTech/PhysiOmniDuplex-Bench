<!-- 由 `python3 -m agibot.catalog export` 生成，请勿手改 -->

# 依赖图

只画 `compose.uses`（能力之间的直接依赖）。反向索引回答"改动这个能力会牵动谁"。

```mermaid
graph LR
    workflow_full_duplex_bench["workflow.full_duplex_bench"] --> duplex_video["duplex_video"]
    workflow_full_duplex_bench["workflow.full_duplex_bench"] --> fdb_case_pack["fdb_case_pack"]
    workflow_full_duplex_bench["workflow.full_duplex_bench"] --> duplex_event_eval["duplex_event_eval"]
    workflow_object_perception_bench["workflow.object_perception_bench"] --> fdb_case_pack["fdb_case_pack"]
    workflow_object_perception_bench["workflow.object_perception_bench"] --> object_box_eval["object_box_eval"]
    workflow_perception_bench["workflow.perception_bench"] --> fdb_case_pack["fdb_case_pack"]
    workflow_perception_bench["workflow.perception_bench"] --> perception_eval["perception_eval"]
    workflow_perception_bench["workflow.perception_bench"] --> speaker_description_judge["speaker_description_judge"]
    workflow_scene_response_bench["workflow.scene_response_bench"] --> fdb_case_pack["fdb_case_pack"]
    workflow_scene_response_bench["workflow.scene_response_bench"] --> scene_response_judge["scene_response_judge"]
    workflow_scene_response_bench["workflow.scene_response_bench"] --> preset_branch_gate["preset_branch_gate"]
```

## 反向索引

| 能力 | 被谁使用 |
|---|---|
| `duplex_event_eval` | `workflow.full_duplex_bench` |
| `duplex_video` | `workflow.full_duplex_bench` |
| `fdb_case_pack` | `workflow.full_duplex_bench`, `workflow.object_perception_bench`, `workflow.perception_bench`, `workflow.scene_response_bench` |
| `object_box_eval` | `workflow.object_perception_bench` |
| `perception_eval` | `workflow.perception_bench` |
| `preset_branch_gate` | `workflow.scene_response_bench` |
| `scene_response_judge` | `workflow.scene_response_bench` |
| `speaker_description_judge` | `workflow.perception_bench` |
