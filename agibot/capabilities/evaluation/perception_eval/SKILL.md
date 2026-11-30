# perception_eval — 感知判据（回合口径）：主说话人归属 / 带说话人的转写 / 说话人描述配对

## 何时用

已经有一批 `turns.jsonl`（**一次工具调用 = 一个回合**，`perception_bench` 跑完模型后由
`turns.py` 从 `raw_events.jsonl` 抽出）与对应的真值，要把「模型有没有分清此刻谁在跟它说话、
这一轮的原话转对没有、它描述的那个人对不对」量化时。

**框（bbox）不评**：本判据只覆盖说话人归属、转写与描述。

## 何时别用

- 判**时机**（该不该开口、延迟、重叠、停口）→ `full_duplex_bench`。
- 要判画面里的物品定位 → `object_perception_bench`。

## 输入与输出

输入：`text` 是一份 spec（JSON 字符串或对象）：

| 字段 | 含义 |
| --- | --- |
| `case_id` | 必填 |
| `turns` | `turns.jsonl` 路径（一行一个回合） |
| `gt` | `000_gt/<case>.json`（`build_gt` 的产物，含 `turns` / `speakers[].description`） |
| `subtask` | 子集分组（`raw` / `denoised`），原样写进产物 |
| `sut` / `model` / `instruction_channel` | 只做标注，原样写进产物 |

参数：无。零模型调用。

输出：`metrics`（`.json`）：

| 块 | 字段 |
| --- | --- |
| `attribution` | `attribution_accuracy` / `attribution_accuracy_mapped` / `spurious_reports` / `speaker_count_error` / `mapping` / `turns_used` |
| `transcription` | `cer` / `empty_reports` / `turns_used` |
| `coverage` | `coverage` / `segments` / `covered` |
| `description` | `status` / `pairs[]`（`speaker` / `label` / `gold` / `model_descriptions` / `beats_with_description`）/ `skipped{}` |
| 外层 | `subtask` / `drive` / `report_count` / `valid_reports` / `speaker_gt_source` / `asr_gt_source` / `expected_people` / `instruction_channel` |

任一块的 `status` 可能是 `measured` / `no_scored_turns` / `no_gt_speech` / `pending_judge` /
`no_gt_descriptions` / `no_model_descriptions` / `no_label` ——**都不是 0 分**，是"这一块判不了"。

`description.pairs[]` 只负责**配对**；判分由 `speaker_description_judge` 另一次调用完成。

### 回合窗口

第 k 个回合的窗口 = `(上一个工具调用时刻, 本次工具调用时刻]`，第一个从 0 起。
**窗口只用来找 GT，不参与打分**——它是「模型在说这句话之前听到了什么」的近似。

`ok=False` 的回报**也进窗口表**：它仍然是模型在那个时刻开的一次口，把它从时间轴上抹掉会让
后面那段 GT 被算进更早的窗口。

### 分母与阈值（改口径必须同时改这里和文档）

| 阈值 | 值 | 管什么 |
| --- | --- | --- |
| `MIN_OVERLAP_S` | 0.2 s | GT turn 与回合窗口重叠够久才算「这个窗口里这个人在说话」；挡掉压在边界上的相邻句尾 |
| `SEGMENT_GAP_S` | 1.0 s | 相邻两句同一说话人、间隔小于它 → 并成同一「连续段」（覆盖指标的分母） |
| `SAME_PERSON_MIN_SCORE` | 3 | `speaker_description_judge` 里「同一个人」的门槛 |

| 块 | 分母 |
| --- | --- |
| `attribution` / `transcription` | **窗口内有 GT 说话的回合**（空窗口不进；`ok=False` 的回报**进**——报了没答对 ≠ 没报） |
| `coverage` | GT 侧的「主说话人连续段」数 |
| `description` | **有金标描述、且模型也给了外貌特征的编号对**；金标为空或模型没给样子的进 `skipped` |

### 主说话人与编号

- **主说话人** = 窗口内与 GT turn 重叠最久的那一位（按「与窗口重叠的那一段」算，不是整句）。
  任务口径是「区分并回复主说话人」，所以判主说话人，不判集合。
- **编号语义同一套**：真值 `SPK1` 按首次出场顺序编，工具契约要求模型也按首次出场顺序编
  （第一个说话的人 `speaker_id=0`）。所以 `speaker_id + 1` 直接与 `SPKn` 比。
- `attribution_accuracy_mapped` 先做一对一贪心映射再比，**只作诊断**：两档差很多 =
  「分得清人、只是编号错」。

## 示例

没有 CLI——`perception_bench` 的 `evaluate()` 逐场调用：

```python
PerceptionEvalTask().run_case(dumps_json({
    "case_id": "denoised_03_a011", "sut": "dashscope_omni", "subtask": "denoised",
    "turns": ".../001_beats/dashscope_omni/denoised_03_a011/turns.jsonl",
    "gt": ".../000_gt/denoised_03_a011.json",
}))  # → 002_metrics/dashscope_omni/denoised_03_a011.json
```

## 验收

零模型调用，可用手造 `turns.jsonl` + GT 逐条复核（`test/capabilities/test_perception_eval.py`）：

1. 编号对得上时 `attribution_accuracy == 1.0`；
2. 编号整体 +1 偏移时直接比 0、映射后 1（两档分开读的依据）；
3. 窗口内没人说话的回报只进 `spurious_reports`，不进分母；
4. `ok=False` 的回报进分母且算错；
5. 没有 GT 描述的说话人进 `skipped`，不把描述项拉成 0 分。

## 已知坑

- **判据只读 `turns.jsonl`**：不读逐拍 `beats.jsonl`。
- **描述分挂在编号上**：模型把两个人编号对调时，描述项与归属项一起掉。
- **CER 不折繁简**：`error_rate` 只做 NFKC + 去标点。
- **`coverage` 的「连续段」是启发式**：阈值 `SEGMENT_GAP_S=1.0` 是按这批素材的停顿量级取的，
  换一批素材要重新看分布。
