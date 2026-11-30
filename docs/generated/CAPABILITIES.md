<!-- 由 `python3 -m agibot.catalog export` 生成，请勿手改 -->

# 能力总表

共 12 个能力。总览见 `README.md`；一行一项，详细契约在各自的 `capability.json` 与 `SKILL.md`。

## evaluation

| 能力 | kind | role | 一句话 | CLI | 成本 | 网络 | 验收方 |
|---|---|---|---|---|---|---|---|
| `duplex_event_eval` | task | execute | 按事件窗口判 FDB 的起轮与沉默 | `duplex_event_eval` | cheap | — | — |
| `object_box_eval` | task | verify | 物品感知判据：工具回报的框 vs 真值框（IoU / 中心命中 / 三档命中） | — | cheap | — | — |
| `perception_eval` | task | verify | 感知判据：说话人识别 / 带说话人的转写 / 说话人描述配对 | — | standard | — | — |
| `scene_response_judge` | task | execute | 给「模型自己决定说的那句话」按细则打分（0–3 / 0–5） | — | standard | gpt_oss | — |
| `speaker_description_judge` | task | execute | 判「模型给的说话人描述」与金标是不是同一个人 | — | standard | gpt_oss | — |

## simulation

| 能力 | kind | role | 一句话 | CLI | 成本 | 网络 | 验收方 |
|---|---|---|---|---|---|---|---|
| `duplex_video` | task | execute | 把双工评测的两条音轨渲染成 mp4（波形 + 事件色块） | `duplex_video` | cheap | — | — |
| `fdb_case_pack` | task | support | 把一段音轨/视频摊成 Full-Duplex-Bench 判据认的样本目录 | — | standard | — | — |
| `preset_branch_gate` | task | execute | 预设指令服务的分支决策（该放哪一段） | — | standard | gpt_oss | — |

## workflow

| 能力 | kind | role | 一句话 | CLI | 成本 | 网络 | 验收方 |
|---|---|---|---|---|---|---|---|
| `workflow.full_duplex_bench` | workflow | execute | Full-Duplex-Bench 全双工评测（离线音频） | `full_duplex_bench` | expensive | dashscope/moss/doubao/azure_openai/google_gemini | — |
| `workflow.object_perception_bench` | workflow | execute | 物品感知评测：听完问句，用工具报出物品的 0～1000 归一化框 | `object_perception_bench` | expensive | dashscope/doubao/moss/azure_openai/google_gemini | — |
| `workflow.perception_bench` | workflow | execute | 感知能力评测：说话人归属 / 带说话人的转写 / 说话人描述 | `perception_bench` | expensive | dashscope/doubao/moss/azure_openai/google_gemini/gpt_oss | — |
| `workflow.scene_response_bench` | workflow | execute | 场景回复评测：主动服务/社会公约/复杂会话/预设指令/翻译 | `scene_response_bench` | expensive | dashscope/doubao/moss/azure_openai/google_gemini/gpt_oss | — |
