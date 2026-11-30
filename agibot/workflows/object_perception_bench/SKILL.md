# workflow.object_perception_bench — 物品感知评测：语音问「某物品在哪」，模型调工具报 0～1000 归一化框，算 IoU

## 何时用

要回答「**模型看完一段画面、听到一句问话之后，指得出那个物品在哪吗**」时：

- 输入是一段第一视角视频（5 秒，无音轨）加**尾部 cue**——问句的 TTS 语音，如「帮我找一下雨伞」
  「你看到遥控器了么」；
- 输出是模型调一次工具 `report_object_bbox`，给出目标在**它最后看到的那一帧**里的位置框，
  坐标是 **0～1000 归一化**（不是像素，见「坐标契约」一节）；
- 评的是定位本身：换算成像素后与人工标注框的 IoU。

数据集 `data/cases/object_perception/`：**100 条**（`<片段号>-q1/-q2`，57 段视频，每段最多服务两条
query），`schema_version 1` / `version 1.0.0`，来源 `agibotworld-benchmark-100`
（`~/Downloads/agibotworld-benchmark-100`，标注来源 `manual_visual_bbox`）。素材在
`media/object_perception/{videos,cues}/`，登记在 `media/MANIFEST.*`。

## 何时别用

- 要判**时机**（该不该开口、延迟、重叠、停口）→ `full_duplex_bench`。
- 要判**说话人归属 / 转写 / 人物描述** → `perception_bench`。
- 要判「它自己决定说的那句话该不该说」→ `scene_response_bench`。
- 想让模型**用嘴回答**位置（「在左边」）而不是报坐标——这条线只评工具回报的框，不读它说了什么。

## 驱动口径

**视频与 cue 接成一条会话**，`window="autonomous"`：我方不发 `commit`、不发 `response.create`、
不插 `[系统节拍]`，轮次由服务端 VAD 判定——与场景线模式 2 同一套起轮机制。

| 项 | 做法 |
| --- | --- |
| 音频 | 视频时长的**严格静音** + 尾部 cue（24 kHz → 16 kHz，经 `decode_pcm16`）。视频无音轨，静音是还原「麦克风开着但没人说话」 |
| 画面 | 按 fps 抽样的帧（与另三条线同一个 `extract_frames`）+ **解码末帧**（见下） |
| 指令 | 会话开始给**一次**：人设 + 任务 + 坐标约定（0～1000 归一化）+ 画面分辨率（背景信息，**不用于换算**）+ 工具契约；五家同一份，`instruction_channel = session_tools` |
| 工具 | 一个 `report_object_bbox`（`data/taxonomies/object_perception_tools.json`）：`bbox_xyxy = [x1,y1,x2,y2]`，**0～1000 归一化**，原点左上 |
| 收尾 | 素材 + cue 放完后按真实节奏推静音 `settle_with_silence`，让服务端 VAD 判停最后一句 |

**不给任何答案线索**：`query` 文本只在报告里出现，**不进会话指令**（有测试守着：指令里不得出现数据集
的任何目标物品名）；模型唯一的信息来源是 cue 语音与画面。

### 坐标契约：0～1000 归一化

**工具描述与指令两处都写明**「0～1000，与画面尺寸无关，不要填像素」。理由：

- 五家对坐标的先验各不相同：豆包的框按千分制给（`[195, 242, 703, 797]`，按
  `x·0.64 / y·0.40` 换算后 IoU 从 0.005 升到 0.612），gemini 也有一部分按千分制给
  （`[820, 132, 997, 236]`，x = 997 > 640）。与其让每家各说各话、判据再逐家猜，
  不如把尺子钉死成一把。
- **IoU 与尺度无关**，所以这条约定不改变任何一家的定位能力，只改「我们怎么读它」。
- **代价**：像素约定自带越界检测器（豆包 10/10 超出 640，一眼看出没按约定），归一化之后
  同样的违约只是「左上角一个很小的框」，完全合规。所以每条 measured 额外记一份
  `iou_if_pixels`（把原始数值当像素读的 IoU，纯算术），run 级汇总里
  `pixel_contract_suspect` 报警——**这是违约唯一的检测器**。
- **宽高比失真**：640×400 归一化后 x、y 尺度比 1.6，画面里的正方形在归一化空间里是长条。
  模型若默认给「方形框」会系统性偏；分层看结果时要记得这一点。

判据侧 `object_box_eval.norm_to_pixels` 换算（`x·width/1000`、`y·height/1000`）后才与像素真值算 IoU；
换算后仍可能越界，仍由 IoU 罚、越界量记 `out_of_frame`——纪律不变。

### 为什么要追加「解码末帧」

真值框是标在视频**解码末帧**上的（入库时已核：57/57 段「顺序解码的最后一帧」与源 PNG 逐像素一致，
`frame_index == 总帧数 − 1`）。而按 fps 抽样的**最后一张通常不是那一帧**——实测 57/57 段都不是
（fps=2：灰度差中位 8.8、最大 35.9；fps=1：中位 11.9、最大 49.6）。镜头或夹爪在动的题目，
帧错位会让 IoU 量到的是「画面变了多少」而不是定位。

所以帧列表 = 抽样帧 + 末帧：末帧是追加的最后一张，到期时刻是抽样序列的下一个节拍（视频 5 s、fps 2
时恰为 t=5.0 s，视频刚放完），**先于 cue 的第一块音频推出**（有测试用桩会话核对了推送顺序与时机）。
**只追加、不改 `stream._frames_due`**：那是共享层，另三条线在用。`session.last_frame_pushed = true`
进指纹，续跑不会混用。

## 输入与输出

输入：`case_spec`（case 集目录），默认 `data/cases/object_perception`。

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `sut` | `dashscope_omni` | 被测系统；`both` = omni+豆包，`all` = 五家串行，`none` 只出真值 |
| `model` | 按 SUT 取默认 | 被测模型 id |
| `instructions` | 内置指令 | 覆写会话指令（五家必须用同一份） |
| `chunk_ms` | 20 | 音频分块 |
| `fps` | 按家（gemini 1.0，其余 2.0） | 抽样帧率；**末帧总是被追加** |
| `limit` / `case_ids` | 无 | 只跑前 N 场 / 只跑指定 case（`--case-id` 可重复） |
| `re_evaluate` | false | 重算已有指标（零模型调用） |

输出目录：

```
output/object_<ts>/
  000_gt/<case_id>.json                          真值（bbox / 帧尺寸 / query / object_name）
  001_beats/<sut>/<case_id>/
      turns.jsonl          回报：一次工具调用一行（at_s / ok / bbox_xyxy / error / cancelled）
      replies.json         模型每次出声的时间窗（留痕，不进指标）
      beats.jsonl / feed_timeline.csv / raw_events.jsonl / session_summary.json / run.json
  002_metrics/<sut>/<case_id>.json               IoU / 命中 / 状态
  _run/{run_summary.json, report.md, report.json}   report.json 带 report_version（object-report-2）与 paper_headline
<批次>/_reports/OBJECT_REPORT.{md,json}            挂在批次下时自动刷新（object-batch-2）
```

run 报告与批次报告顶部都有 `## 论文口径`：论文 `tab:object-results` 的 `Valid boxes` / `Hit rate (%)` /
`Mean IoU`，系统名与行序按论文，数值为仓库原始精度（`measured_cases` / `hit@0.5_all` / `mean_iou_answered`）。

## 跑批逻辑

每一步「产物已在就跳过」：

| 步 | 函数 | 产物 | 跳过条件 | 花不花钱 |
| --- | --- | --- | --- | --- |
| 0 真值 | `build_gt` | `000_gt/<case>.json` | 文件存在 | 否 |
| 1 跑模型 | `run_sut` | `001_beats/<sut>/<case>/turns.jsonl` | 文件存在且会话指纹未变 | **是** |
| 2 判据 | `evaluate` | `002_metrics/<sut>/<case>.json` | 文件存在且未 `--re-evaluate` | 否 |
| 3 报告 | `write_report` | `_run/report.{md,json}` | 每次都重写 | 否 |

- **`sut=none` 是合法跑法**（只出真值）：不产生 `001_beats/`，报告写「空表不是 0 分」。
- **报告接在判定链路上**：`run()` 在 `evaluate` 全部跑完后直接写
  `_run/report.{md,json}`（与场景线 / 全双工同一约定），CLI 外层 `run_workflow` 不重复生成。
  `--re-evaluate` 与中断续跑走的是 `run()`，报告跟着指标一起刷新，不用记得另跑一次。
- **批次级并排报告**：run 目录挂在批次目录下（`--batch`）时，`write_report()`
  顺手刷新 `<批次>/_reports/OBJECT_REPORT.{md,json}`（`report.write_batch_report`，落点走
  `_shared/batch_report`；json 与 md 同源，每个 run × 被测系统一条）：性能总表、
  按目标大小分层、跨家一致性（全员命中 / 全员未中 / 各家独中）、逐家诊断（`no_report` /
  改口 / 契约违约场次）。**不跨 SUT 平均**；只有 ≥2 个 run 时才写，单 run 或 run 直接挂在
  `output/` 下不写。
- **中途断掉的场次不算完成**：`write_beats(final=False)` 只写 `session_summary.json` 且 `complete: false`，
  不落 `turns.jsonl`——下一轮整场重跑。
- **续跑比对会话指纹**：`model` / `instructions_sha256` / `instruction_channel` / `chunk_ms` / `fps` /
  `frame_max_width` / `frame_size` / `last_frame_pushed` / `invitation_mode` / `drive` / `tools`
  任一变就重跑那一场。**换 SUT 或改提示词要开新 run 目录**（CLAUDE.md 约定）。
- **不走 `fdb_case_pack`**：它要求素材有音轨（`pack.py:704`），57 段视频全无。本线自己按 case 造输入，
  只复用其中的 `extract_frames`。

## 指标怎么算（判据能力 `object_box_eval`，纯函数，零模型调用）

逐 case 判据在 `agibot/capabilities/evaluation/object_box_eval/`（2026-11-30 从本目录 `evaluate.py`
抽出，与另外三条线一样放在 `capabilities/evaluation/` 下，判据本体未改）。本 workflow 的 Step 2
只负责算 `cue_start_s`、组 spec、调 `ObjectBoxEvalTask` 并落盘。

**取哪一次回报**：只看 **cue 开始之后**到达的回报；cue 之前的回报单列为 `premature_reports`，
**不计分也不当成错**（那是「没等问句就先猜」，与「答错位置」是两种要修的地方）。cue 之后有多次回报
时取**最后一次合规的**（模型改口以最终说法为准），次数记在 `reports_after_cue`。

**cue 起点怎么定**：从 `feed_timeline.csv` 里取第一行 `media_ms` 超过视频时长的 `audio` 行的 `t_s`
（会话墙钟）。不直接用「视频时长」，因为墙钟与素材时刻并不相等（桩会话实测恒定偏移 0.6 s，真实
会话里投喂落后到过 1.5 s）。表与 `raw_events.t_s` 同源（`feed_timeline_origin == "session"`）才切，
否则 `cue_split = "unavailable"`——**不猜**，所有回报都按「cue 之后」处理并在报告里警示。

| 键 | 含义 | 分母 |
| --- | --- | --- |
| `status` | `measured` / `no_report` / `no_cue_report` / `invalid_report` | — |
| `iou` | 最终合规回报的框（换算成像素后）与真值的 IoU；**非 `measured` 时是 `null`，不是 0** | — |
| `hit@0.3 / 0.5 / 0.75` | `iou >= 阈值` | 全部 case（`_all`）与已作答（`_answered`）**两个都给** |
| `center_hit` | 预测框中心落在真值框内 | 全部 case |
| `out_of_frame` | 换算成像素后超出画面的像素量 | — |
| `pred_bbox_norm` | 模型回报的原始数值（0～1000），便于人工核对 | — |
| `iou_if_pixels` | **诊断**：把原始数值当像素读会得多少 IoU（违约检测器） | — |
| `premature_reports` / `reports_after_cue` | cue 前的抢答数 / cue 后的回报数 | — |

**没答与答错分开**：没调工具是 instruction following，答了个偏的框才是定位。把前者记成 IoU=0 会把两件事
混成一个数。`invalid_report` 是「调了工具但 `bbox_xyxy` 不是 4 个有限数 / 不满足 x1<x2 且 y1<y2」；
**框出 0～1000 或画面外不算不合规**——那是坐标系或定位错误，该被 IoU 罚，量记在 `out_of_frame`。

**阈值不是及格线**：数据集 README 明说「未增加模型评分阈值」。0.3 / 0.5 / 0.75 只是曲线上的三个点。

### 口径常量都在代码里，不在报告里

| 常量 | 位置 | 值 | 改它的后果 |
| --- | --- | --- | --- |
| `IOU_THRESHOLDS` | `object_box_eval/evaluate.py` | `(0.3, 0.5, 0.75)` | 已落盘 `002_metrics` 与新报告对不上，要 `--re-evaluate` 整批重算 |
| `COORD_MAX` | `object_box_eval/evaluate.py` | `1000.0` | 等于换坐标契约：工具 schema + 提示词 + 判据三处同改，已有 run 目录不能续跑 |
| `COORD_CONTRACT` | `object_box_eval/evaluate.py`（`run.py` import 同一个对象） | `"norm_0_1000"` | 同上；它进 `_RESUME_KEYS`，改了就整批 `restaled` |
| `SIZE_BANDS` | `report.py` | `<1% / 1–10% / ≥10%` | 分层表的档位变；上界写 `1.01` 是为了满幅框（面积比 1.0）不掉档 |
| `PIXEL_SUSPECT_MARGIN` / `_SHARE` | `report.py` | `0.2` / `0.2` | 违约检测器的灵敏度 |
| `SETTLE_ROUNDS` / `_WAIT_S` | `run.py` | `12` / `1.0` | 收尾预算；**只在「我们等多久」一侧，不改判据** |

统计方式也是钉死的，不是随手写的：

- **中位数用 `statistics.median`**（偶数样本取中间两个的平均）。用 `sorted[i][n//2]` 会系统性偏高，
  n=12 时能差出 0.02–0.03，足以让两家看起来换了名次。有测试守着。
- **IoU 只有一份实现**：本线 `iou_xyxy` 委托给 `agibot.core.media.geometry.iou`（`perception_eval`
  用的同一份）。两份实现会在退化框、边界相接这些角落悄悄分叉，而 0.5 的判定对它敏感。
- **两个分母各自算**：`_all` 的分母是全部 case（没答 = 没找到），`_answered` 只数已作答。有测试
  用「2 答 1 没答」的三条 case 同时核对两条路径与分层表。

### 读表顺序

1. **回报率与合规率**——它们是读后面所有数字的前提；回报不合规时，IoU 量的是「有没有按格式答」。
2. **按目标大小分层读**：框面积占画面的比例中位 4.0%（P10 1.0%、P90 23%），小（<1%）10 条 /
   中（1–10%）64 条 / 大（≥10%）26 条。整体平移 8 px：中位 IoU 仍有 0.74，但 7% 的 case 已掉到 0.5
   以下；平移 16 px 时 42% 掉到 0.5 以下。小目标的定位偏差会被大目标稀释，不分层就看不见。
3. **命中率看两个分母**：全部 case 里没答等于没找到；已作答里只看定位本身。
4. **不跨 SUT 求总分**：每家一张表，并排看，不平均。

## 示例

```bash
# 只出真值，零模型调用
python3 bench_cli.py object --sut none --limit 2

# 单场冒烟（先确认工具真的被调用、turns.jsonl 有内容、cue_split 是 feed_timeline）
python3 bench_cli.py object --sut dashscope_omni --case-id 001-q1 --name object_smoke

# 小样
python3 bench_cli.py object --sut both --limit 20 --name object20

# 判据改了重算（零模型调用）
python3 bench_cli.py object --sut both --re-evaluate --name object_full --start-time 20261127_1010
```

## 验收

1. **真值覆盖**：`000_gt/` 100 份，`bbox_xyxy` 全部在 640×400 内且不退化（C15 的 `_check_object` 守着）；
2. **零模型跑通**：`--sut none` 不产生 `001_beats/`，报告写「空表不是 0 分」；
3. **工具真的走了**：`run.json.session.tools == ["report_object_bbox"]`，且 `turns.jsonl` 的行数 ≥ 1
   的场次占大多数——**占比很低说明是工具没走通，不是模型定位差**；
4. **末帧是最后一张**：`session_summary.json.frames_sent == frames_sampled + 1`，`feed_timeline.csv` 里末帧
   的 `frame` 行 `t_s` 早于第一行 `media_ms > 视频时长` 的 `audio` 行；
5. **cue 切分生效**：`metrics.cue_split == "feed_timeline"`，报告里没有「无法切成 cue 前/后」的警示；
6. **抢答可见**：`premature_reports` 非零的场次要抽查——模型在问句之前就报框，说明它在没听到问题时
   也会猜，这是独立的发现。

## 已知坑

- **工具 schema 只能用五家都接受的关键字**（`type` / `description` / `required` / `properties` /
  `items`）。Gemini 的 `function_declarations`、MOSS、豆包对其它关键字（`minItems` / `maxItems` /
  `minimum` / `additionalProperties`）各有态度，写进去有的家会**静默丢工具**，而「工具没了」与「模型没调」
  在产物里长得一模一样。`len == 4`、`x1 < x2` 这些约束只写在 description 里，由判据回读时校验。
  有测试守着。
- **各家对坐标先验不同，所以契约钉死成 0～1000**：详见上文「坐标契约」。豆包的框按千分制给，
  gemini 也有一部分按千分制给；归一化之后违约不会越界、看不出来了，只能靠 `iou_if_pixels`
  与 `pixel_contract_suspect` 报警——
  **报告里出现那条 ⚠ 就别把这一家与别家并列**。
- **同一段视频的两条 query 共用一份画面**，但各自是一次独立会话（独立的 `turns.jsonl`）。不要把它们当成
  一个会话里的两轮。
- **cue 是 TTS，不是真人**：回听校验 64 条逐字一致，其余是口语变体（了么/了吗、看下/看一下）或
  ASR 听错字，无语义错误。真人发音的鲁棒性这条线没测。
- **`query` 文本不进会话指令**：想做「带文本提示」的对照必须单独开 `--instructions`，不要改默认模板。
- **五家均已有全量跑批**；新增批次仍要按 CLAUDE.md 先确认四项。
- **摊素材走 ffmpeg 现抽**：`<run>/_work/` 里是每场的抽样帧与末帧，随 run 目录留着便于复核；
  `--re-evaluate` 不读它们。
