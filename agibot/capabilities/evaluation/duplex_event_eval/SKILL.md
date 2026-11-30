# duplex_event_eval — 按事件窗口判 FDB 的起轮与沉默

## 何时用

有一个样本目录（`annotation.json` + `run.json`），要回答「该回应的时候它接没接、接得多快；
该沉默的时候它开口了没有」。这是 FDB 的**唯一评分口径**，判的是事件而不是音频内容。

## 何时别用

- 要判说了什么、答得对不对：用 `scene_response_judge`。
- 样本没有 `run.json`（整场没跑成）：判不了，本能力直接抛错，不写空产物。

## 输入与输出

端口：`case_dir`。无参数。

输入两份文件：

| 文件 | 提供什么 |
| --- | --- |
| `annotation.json` | `windows[]`（`kind/start/end/text`）与 `pauses[]` |
| `run.json` | `events[]`（`response.created` / `response.done` / 取消类）、`audio_onsets[]`、`input_duration_s`、`sut` |

输出一份 JSON：

```
{case_id, case_dir, sut, input_duration_s, status: "ok",
 windows: [{kind, window: [start, end], room_s,
            created_after, audio_after, audio_any, audio_later,
            created_from_end_s, audio_from_end_s, prev_canceled}],
 pauses:  [{start, end, mapped, window_kind, window,
            created, audio, audio_any, during,
            created_from_end_s, audio_from_end_s}],
 placeholders: {kind: 数量}}
```

字段口径：

- `created_after`：窗口 `end` 到下一个窗口 `start`（最后一个窗口到 `input_duration_s`）之间出现
  `response.created`（MOSS 为 `response.audio.started`）。
- `audio_after`：该响应的首个音频 onset 也落在同一区间；`audio_any`：不限上界，最终出过声。
- `prev_canceled`：窗口起点前 0.3 s 到终点后 0.5 s 内有 `cancels`（MOSS 为 `interrupts`）。
- 延迟一律从窗口 `end` 起算；音频只配到本窗口内 create 的那条响应，所以
  `audio_after ≤ audio_any ≤ created_after`。
- `room_s < 1.0` 的窗口上层不计入分母；占位窗（`text` 以「（占位」开头）单独计数。

## 示例

```bash
python3 bench_cli.py duplex_event_eval --case-dir output/fdb_x/001_cases/timing/st_001
```

批量与汇总由 `workflow.full_duplex_bench` 做：跑批收尾写 `_run/event_metrics.{json,md}`，
挂批次时另写 `<批次>/_reports/FDB_REPORT.{md,json}`；跨批次汇总用
`python3 -m agibot.workflows.full_duplex_bench.fdb_report`。

## 验收

`test/capabilities/test_duplex_event_eval.py`：合成事件流上的配对规则（窗口前 create 的响应不算）、
迟出声只进 `audio_any`、pause 归属与「只 create 不出声」的区分。

## 已知坑

- **MOSS 的事件名不同**：`response.audio.started` 当 create、`interrupts` 当 cancel。
- **Gemini** 的 `audio_onsets` 与 `response.created` 时间戳高度重合，音频列只作下界。
- **不要按音频时间戳独立归属**：那会让「窗口内决定、窗口后才出声」算成别的窗口的起轮，
  音频率会反超 signal 率。
- **整场失败不写产物**：缺 `run.json` 时抛错，由上层记为失败样本，别把「没跑成」读成「全程沉默」。
