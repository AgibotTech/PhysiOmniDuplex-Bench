# object_box_eval — 物品感知判据：工具回报的框 vs 真值框

## 何时用

已经有一批 `turns.jsonl`（`object_perception_bench` 跑完模型后由 `turns.py` 从
`raw_events.jsonl` 抽出的工具回报）与对应的 `000_gt/<case>.json` 真值框，要量「模型被问到某个
物品时，框得准不准」时。

## 何时别用

- 判说话人归属 / 转写 / 描述 → `perception_eval`。
- 判时机（该不该开口、延迟）→ `full_duplex_bench`。

## 输入与输出

输入：`text` 是一份 spec（JSON 字符串或对象）：

| 字段 | 含义 |
| --- | --- |
| `case_id` | 必填 |
| `gt` | `000_gt/<case>.json`（`bbox_xyxy` 像素框 + `width` / `height`，标在**解码末帧**） |
| `turns` | `turns.jsonl` 路径（一行一次工具回报，`at_s` 是会话墙钟秒数） |
| `cue_start_s` | cue 开始推送的会话墙钟秒数；`null` = 拿不到零点，不切分（`cue_split: unavailable`） |
| `sut` / `model` | 只做标注，原样写进产物 |

`cue_start_s` 要探测视频时长、读 `feed_timeline`，由 workflow（`run.cue_start_wall_s`）算好传进来，
本能力不碰媒体。参数：无。零模型调用。

输出：`metrics`（`.json`），字段含义见 `evaluate.py` 模块头的指标表：`status` / `iou` /
`hit@0.3|0.5|0.75` / `center_hit` / `iou_if_pixels` / `pred_bbox(_norm)` / `gt_bbox` /
`out_of_frame` / `premature_reports` / `reports_after_cue` / `valid_reports_after_cue` / `cue_split`。

`status` ∈ `measured` / `no_report` / `no_cue_report` / `invalid_report`；非 `measured` 时
`iou = null`——**没答与答错分开记，都不是 0 分**。命中率的两种分母由 workflow 的报告给出。

## 口径（改了必须同时改这里、文档，并 `--re-evaluate` 整批重算）

| 常量 | 值 | 管什么 |
| --- | --- | --- |
| `IOU_THRESHOLDS` | `(0.3, 0.5, 0.75)` | 命中曲线点，**不是及格线**（数据集未设评分阈值） |
| `COORD_MAX` / `COORD_CONTRACT` | `1000` / `norm_0_1000` | 工具契约的坐标系；改它等于换输入契约，旧 run 不能续跑 |

- 只取 **cue 之后最后一次合规**回报；cue 之前的单列 `premature_reports`。
- 格式校验只查「4 个有限数、x1<x2、y1<y2」，**不要求落在 0～1000 内**，越界由 IoU 罚、
  另记 `out_of_frame`。
- IoU 复用 `agibot.core.media.geometry.iou`，全仓只有一份实现。

## 示例

```python
from agibot.capabilities.evaluation.object_box_eval import ObjectBoxEvalTask

result = ObjectBoxEvalTask().run_case({
    "case_id": "001-q1", "sut": "gemini_live", "model": None, "cue_start_s": 5.2,
    "gt": "output/object_x/000_gt/001-q1.json",
    "turns": "output/object_x/001_beats/gemini_live/001-q1/turns.jsonl"})
```

批量、续跑与报告由 `workflow.object_perception_bench` 做（`--re-evaluate` 只重走本能力，零模型调用）。

## 验收

- `test/capabilities/test_object_box_eval.py`：接口层——产物与 `evaluate_file` 同源、缺输入抛错。
- `test/workflows/test_object_perception_bench.py`：判据本体——没答 ≠ IoU 0、cue 前回报不计分、
  多次回报取最后合规的、越界不判不合规、`iou_if_pixels` 违约检测。

## 已知坑

- **真值标在解码末帧**：workflow 推帧时必须补推末帧，否则 IoU 量到的不是定位（帧错位）。
- **两个时钟必须同源**：`at_s` 与 `cue_start_s` 都是会话墙钟；`cue_start_s` 算不出来时传 `null`，
  本能力不猜，所有回报当作 cue 之后，并标 `cue_split: unavailable`。
- **宽高比**：640×400 下归一化空间里 x、y 尺度比 1.6，模型默认给「方形框」会系统性偏。
- **缺 `turns.jsonl` 抛错不写产物**：由上层记为失败样本，别把「没跑成」读成「没答」。
