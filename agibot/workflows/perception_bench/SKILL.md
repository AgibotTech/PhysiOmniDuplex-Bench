# workflow.perception_bench — 感知能力评测：主说话人归属 / 带说话人的转写 / 说话人描述

## 何时用

已经有一批**规整好的样本**（`fdb_case_pack` 产出的 `<subset>/<case_id>/{input.wav, input.mp4,
annotation.json, media.json}`），要以**自由会话**方式评被测模型的三项多模对话基础能力时：

- **主说话人归属**：它分得清此刻是谁在跟它说话吗，编号前后一致吗；
- **带说话人的转写**：这一轮主说话人说的原话它转对了吗；
- **说话人描述**：它说得出画面里那个人最显著的样子吗，与人工标注是不是同一个人。

数据集 `data/cases/multimodal_perception/`：**260 条**，schema_version 2，按 case_id 前缀分
`raw`（原声，130）/ `denoised`（目标人声降噪，130）——同一条素材的两个音轨变体，同名同真值，
用于成对比较降噪对感知指标的影响。真值只有一层：人工金标（`annotation.speakers` +
`annotation.turns`），随 case 内联。

## 何时别用

- 要判**时机**（该不该开口、延迟、重叠、停口）→ `full_duplex_bench`。
- 要判画面里的物品定位 → `object_perception_bench`。
- 要判「它自己决定说的那句话该不该说」→ `scene_response_bench`。
- 素材还没规整（只有原始 mp4 + 剧本）→ 先 `fdb_case_pack`。

**框（bbox）不评**：本链路只判说话人归属、转写与描述。

## 驱动口径（自由会话）

**不逐拍邀请**：`stream.run_stream(window="autonomous")`——我方不发 `commit`、不发
`response.create`、不插 `[系统节拍]`。轮次由服务端 VAD 判定，模型自己决定何时说、说多久。

| 项 | 做法 |
| --- | --- |
| 指令 | 会话开始给**一次**（`session.update` / `session.create`），五家用同一份 `perception_free_conversation.txt`；`instruction_channel = session_tools` |
| 聚焦选人 | 指令里写明「只在前排左右两人里选、同一时间只聚焦一人、另一人单独冲你说约 0.1 秒后切换、两人都没说保持上一位、都说谁先说、同时开口保持上一位」。**这是模型侧指令，判据侧不改**（`main_speaker` 仍是「窗口内冲机器人说话的三类 kind 里最后一个开口的人」） |
| 工具 | 一个 `report_current_speaker`（`data/taxonomies/perception_tools.json` 的 `current_speaker`）：`speaker_id`（相对编号，第一个说话的人 0）/ `appearance`（最显著外貌，≤20 字）/ `utterance`（这一轮原话）/ `addressed_to`（对谁说的：`camera` / `other_person`） |
| 回报方式 | 模型是**旁观者**：不参与对话、不产生语音，**只返回工具调用**；每次有人说完一句就报一次 |
| 回填 | 收到调用后回 `{"ok": true}`，**不发 `response.create`**——多发一次会让同一次发言算成两个回合 |
| 打断 | `interrupt_response=True`（omni / gpt 可配；豆包与 MOSS 是服务端自身行为）：omni / gpt 在 `speech_started` 且正在生成时补发 `response.cancel`。**只记录**进 `run.json.session.interrupts`，不评分 |
| 收尾 | 素材放完后按真实节奏推静音 `settle_with_silence`，让服务端 VAD 判停最后一句 |

五家的报文形态**不一样**，写错了不会报错、只会永远不调用：

| SUT | `tools` 形状 | `tool_choice` |
| --- | --- | --- |
| `dashscope_omni` | `tools[].function.{name,description,parameters}`（**多一层 `function`**） | **没有**，只能写进 instructions |
| `gpt_realtime` | 顶层 `tools[]`（OpenAI 形） | `"auto"` |
| `doubao_duplex` | `session.tools` | 没有 |
| `moss_live` | `session.tools` | 没有 |
| `gemini_live` | `tools[].function_declarations[]` | 没有 |

## 输入与输出

输入：`case_spec`（case 集目录）或 `cases_root`（已摊好的样本根目录），二选一。

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `sut` | `dashscope_omni` | 被测系统；`both` = omni+豆包，`all` = 五家串行，`none` 只出真值 |
| `model` | 按 SUT 取默认 | 被测模型 id |
| `instructions` | 内置自由会话指令 | 覆写会话指令（五家必须用同一份） |
| `beat_ms` | 3000 | **内部收集窗口**的长度，只决定 `beats.jsonl` 的切片粒度（调试留痕） |
| `chunk_ms` | 20 | 音频分块 |
| `fps` | 按家（gemini 1.0，其余 2.0） | 抽帧/推帧率 |
| `limit` | 无 | 只跑前 N 场 |
| `describe_speakers` | true | 是否跑描述判分（`--no-describe` 关） |
| `interrupt_response` | true | 服务端 VAD 的打断取消（`--no-interrupt` 关，仅对照用） |
| `re_evaluate` | false | 重算已有指标（不跑 SUT；描述判分会重调裁判，`describe_speakers=false` 关掉） |

输出目录：

```
output/perception_<ts>/
  000_gt/<case_id>.json                          说话人 + 转写真值（从 case 的 annotation 转形状）
  001_beats/<sut>/<case_id>/
      turns.jsonl          回合：一次工具调用一行（at_s / speaker_id / appearance / utterance / addressed_to / ok）
      replies.json         模型每次出声的时间窗（留痕，不进指标）
      beats.jsonl          内部收集窗口（调试留痕，判据不读）
      raw_events.jsonl     协议层原始事件（按到达时刻）
      session_summary.json / run.json
  002_metrics/<sut>/<case_id>.json               归属 / 转写 / 覆盖 / 描述配对
  002_metrics/<sut>/<case_id>.description.json   描述判分（speaker_description_judge）
  _run/run_summary.json                          本次跑批的元数据
  _run/report.md                                 论文口径（顶部）+ 指标口径 + 状态表 + 覆盖实例 + 结果表 + 附录
  _run/report.json                               同上数据的结构化形态（带 report_version、paper_headline）
  _run/rule_speaker.md                           评分细则全文（文字 + 公式两个口径，与报告同源）
<批次>/_reports/PERCEPTION_REPORT.{md,json}      挂在批次下时自动刷新：各 run × 被测系统按子集并排（perception-batch-2）
<批次>/_reports/rule_speaker.md                  细则副本（与 _run/rule_speaker.md 逐字节一致；不写 output/ 根目录）
```

run 报告与批次报告顶部都有 `## 论文口径`：论文 `tab:speaker-results` 的前三列 `Mapped speaker accuracy (%)` /
`Addressee accuracy (%)` / `CER (%)`，每格「raw → denoised (change)」，系统名与行序按论文，聚合与结果表同口径
（`_aggregate`）；第五列 Service Request Tracking 属于复杂会话线，不放这里。没有 raw / denoised 场次时不出这一节。

## 跑批逻辑

每一步「产物已在就跳过」：

| 步 | 函数 | 产物 | 跳过条件 | 花不花钱 |
| --- | --- | --- | --- | --- |
| 0 真值 | `build_gt` | `000_gt/<case>.json` | 文件存在 | 否 |
| 1 跑模型 | `run_sut` | `001_beats/<sut>/<case>/turns.jsonl` | 文件存在且会话指纹未变 | **是** |
| 2 判据 | `evaluate` | `002_metrics/<sut>/<case>.json` | 文件存在且未 `--re-evaluate` | 否 |
| 2b 描述判分 | `describe` | `002_metrics/<sut>/<case>.description.json` | 同上 / `--no-describe` / 没有可判的对 | **是**（每对一次） |
| 3 报告 | `write_report` | `_run/report.{md,json}` + `_run/rule_speaker.md`；挂批次时另刷新 `<批次>/_reports/PERCEPTION_REPORT.{md,json}` 与 `rule_speaker.md` | 每次都重写 | 否 |

- **批次级并排报告**：run 目录的父目录不是 `output/`（给了 `--batch`）时，`write_report()` 顺手调
  `report.write_batch_report`：读批次下各 run 的 `_run/report.json`，按子集（`raw` / `denoised` …）
  分表、各 run × 被测系统一行，**不跨子集、不跨家平均**；run × 被测系统不足 2 组时不写。

- **`sut=none` 是合法跑法**（只出真值）：不产生 `001_beats/`，报告写「空表不是 0 分」。
- **中途断掉的场次不算完成**：`write_beats(final=False)` 只写 `session_summary.json` 且
  `complete: false`，**不落 `beats.jsonl`/`turns.jsonl`**——下一轮整场重跑。
- **续跑比对会话指纹**：`model` / `instructions_sha256` / `instruction_channel` /
  `invitation_mode` / `interrupt_response` / `drive` / `beat_ms` / `chunk_ms` / `fps` 任一变
  就重跑那一场。`--name` 要连 `--start-time` 一起给才能定向到已有 run 目录。

### 一、为什么按回合而不是按拍

自由会话下模型自己决定何时说完，我方不按 `beat_ms` 收口，所以「拍」只是内部收集窗口。
有评测含义的单元是它**每次回报时报出的那条工具调用**。`turns.py` 从 `raw_events.jsonl`
的到达时刻抽出回合（`extract_reports`），五家的 `done` 事件形状不同（omni / gpt / MOSS 单个
调用、豆包 `items[]`、Gemini 由 provider 合成同一事件名的 `functionCall`），抽取分两个分支；**认不出的一律保留为 `ok=False`**，不猜。

### 二、时序纪律（与其它评测线共用）

1. **音必须先于图**：上游对「本次 commit 内的第一张图之前没有音频」直接报错。
2. **帧按名义素材时刻正常推**：官方文档只说图片进图像缓冲区、随 `input_audio_buffer.commit`
   提交，没有「生成窗口内丢帧」的说明；不排队补推，`frames_deferred` 恒 0。
3. **一场的产物是原子的**：中途失败整场重跑，不逐拍续跑。

## 指标怎么算（`perception_eval`，回合口径）

回合窗口 = `(上一个工具调用, 这次工具调用]`，第一个从 0 起。**窗口只用来找 GT，不参与打分。**

**本表是速查；口径的权威定义在 `metrics_doc.DEFINITIONS`**（每项含文字口径与公式口径、
分母分子、不进分母的情形）。`_run/report.md` 的口径段与 `_run/rule_speaker.md` 都由它渲染，
两处不会各说各话；改口径改那一处。

对外主指标只有三项：**`attribution_accuracy_mapped` / `addressed_accuracy` / `cer`**，
其余作诊断。

| 指标 | 定义 | 分母 |
| --- | --- | --- |
| `attribution_accuracy` | `speaker_id + 1 == GT 主说话人编号` 的比例（**编号语义同一套**） | 有 GT 说话的回合 |
| `attribution_accuracy_mapped` | 先按共现做一对一映射再比（诊断「分得清人、编号错」） | 同上 |
| `addressed_accuracy` | 模型 `addressed_to` 是否等于主说话人 GT turn 的 `facing`（camera / other_person）；只数主说话人报对的回合 | 报对主说话人且有 GT facing 的回合 |
| `addressed_accuracy_all` | 同上，但不要求报对主说话人（诊断） | 有 GT facing 的回合 |
| `cer` | 逐回合 `utterance` vs 窗口内 GT 文本（按 `start` 拼）拼接后的 CER | 有 GT 说话的回合 |
| `coverage` | GT「主说话人连续段」里有 ≥1 次回报的比例 | GT 连续段数 |
| `spurious_reports` | 窗口内没人说话的回报条数（**不算错，单列**） | — |
| `speaker_count_error` | 模型出现过的编号数 − GT 说话人数 | — |
| `description` | `appearance` 按编号聚合 → `speaker_description_judge` | 有金标描述且模型报过的那几对 |

- **主说话人**：窗口内与 GT turn 重叠最久的那一位（按「与窗口重叠的那一段」算，不是整句）。
  任务口径是「区分并回复主说话人」，不是判集合。
- **对谁说的（聚焦）**：`addressed` 拿模型 `addressed_to` 与主说话人 GT turn 的 `facing` 比，
  评估「对镜头说 / 对旁边人说」的分辨能力。主指标只数**主说话人报对了**的回合；
  `addressed_accuracy_all` 不要求报对人，作诊断。`000_gt.turns` 现在带 `facing`。
- **编号直接可比**：真值 `SPK1/SPK2` 按首次出场顺序编，工具契约要求模型也按首次出场顺序编。
- 每块带 `status`（`measured` / `no_scored_turns` / `no_gt_speech` / `no_gt_descriptions` /
  `no_model_descriptions` / `pending_judge`）——**都不是 0 分**。
- **37 个说话人没有人工描述**：这些对不进描述分母，归属指标照常算。
- **`addressed_to` 只记录、不判分**：它写进 `turns.jsonl`，可与真值 `facing` 对照；
  归属 / CER / 覆盖仍按主说话人算。
- **合规回报要求四项齐全**：`speaker_id` / `appearance` / `utterance` / `addressed_to`
  缺任一或枚举越界，都记 `ok=False` 并进归属分母算错。

### 读表顺序

1. **合规回报率**（`valid_reports / report_count`）——它是读下面所有数字的前提：回报不合规时，
   归属与 CER 量的是「它有没有按格式答」。
2. **`raw` / `denoised` 分表读，不跨子集平均**。
3. **归属先看直接比，再看映射后**：两者差很多 = 分得清人但编号错。
4. **描述跨 `rubric_version` / `judged_by` 不可比**。

## 示例

```bash
# 只出真值，零模型调用
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut none --limit 2

# 单场冒烟（先确认工具真的被调用、turns.jsonl 有内容）
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception \
    --sut dashscope_omni --case-id denoised_03_a011 --name perc_smoke

# 小样
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception \
    --sut both --limit 20 --name perc20

# 只关心归属，跳过描述判分
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception \
    --sut dashscope_omni --no-describe --name perc_nodep

# 判据改了重算
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception \
    --sut both --re-evaluate --name perc_full --start-time 20261124_1010
```

## 验收

1. **真值覆盖**：260 份 `000_gt/` 全部 `speaker_gt_source == "inline:human_gold"`、
   `expected_people` 等于该场 turns 里实际开口的人数；
2. **零模型跑通**：`--sut none` 不产生 `001_beats/`，报告写「空表不是 0 分」；
3. **工具真的走了**：`run.json.session.tools == ["report_current_speaker"]`，且
   `turns.jsonl` 的行数 == `run.json` 里记的回合数；
4. **一次发言一个回合**：`replies.json` 的窗口数不应显著多于 `turns.jsonl` 的行数；
5. **回填不续答**：`raw_events.jsonl` 里每个 `function_call_arguments.done` 之后不应出现
   由回填引发的第二个 `response.created`；
6. **打断留痕**：`run.json.session.interrupts[]` 与 `raw_events.jsonl` 的
   `response.canceled` / `response.interrupted` 对得上。

## 已知坑

- **两家 tools 形态不同**：omni 要包一层 `function`、没有 `tool_choice`；gpt 顶层
  `tools` + `tool_choice`。写错了不报错、只是永远不调用。
- **豆包在 autonomous 下需要单独的 FC 分支**（`_read_passive`）：漏了会收不到工具调用；
  回填后**不要**再 `cancel`，它正在说的话要留着。
- **MOSS 没有客户端 cancel**：打断只能靠服务端 `response.interrupted` 观测，我方发不出
  `response.cancel`。
- **描述分挂在编号上**：模型把两个人编号对调时，描述项与归属项会一起掉。
- **CER 不折繁简**：简体真值对繁体输出会逐字记错，读 CER 前先看这批有多少繁体输出。
- **判据只读 `turns.jsonl`**：不读逐拍 `beats.jsonl`，所以逐拍产物不能重算。
- **摊素材走跨批次仓库**：`001_cases/` 里的媒体可能是硬链接，**不要就地改写**。
- **不预抽帧**：帧率是跑批参数，换 fps 就是换一份输入。
