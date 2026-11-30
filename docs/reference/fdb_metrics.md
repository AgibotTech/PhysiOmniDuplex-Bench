# FDB 事件级指标评分细则

**适用**：`agibot/workflows/full_duplex_bench/event_metrics.py` 产出的 `_run/event_metrics.{json,md}`，
以及 `agibot/workflows/full_duplex_bench/fdb_report.py` 做的批次 / 跨 run 汇总
（`<批次>/_reports/FDB_REPORT.{md,json}`；本文件的副本随汇总落在同目录的 `rule_fdb.md`，两者不一致时以本文件为准）。
两份报告顶部的 `## 论文口径` 表就是论文 `tab:duplex-events-results` 的 7 列（`HEADLINE_COLUMNS` / `headline()`）。

**性质**：纯事件统计，只读 `001_cases/<subset>/<case_id>/` 下的 `annotation.json` 与 `run.json`，
**不调用任何模型、零成本**，可对任意历史 run 目录重算。与 ASR / 行为 / 声学 / 相关性 /
显著性五条评分线相互独立，不互相加权，也不合成单一总分。

以下每一条规则都能在代码里找到对应实现，括号内为 `event_metrics.py` 的位置。

---

## 0. 报告顶端总表（一页读数）

汇总报告最顶端固定一张 8 行 × 7 列的横读表，表头与取值口径固化在
`event_metrics.HEADLINE_COLUMNS` 与 `event_metrics.headline(summary)` 里，汇总脚本只负责排版。
每列对应的字段：

| 表头 | 取值来源 | 口径 |
| --- | --- | --- |
| `Response rate (user-requests, signal, %)` | `kinds.user_request.rate_created_pct` | 窗口 `end` 到 `H` 之间出现 `response.created` |
| `Response rate (user-requests, audio, %)` | `kinds.user_request.rate_audio_pct` | 同上，且配对首包 `< H` |
| `Interruption cancellation signal rate (%)` | `kinds.user_interruption.prev_canceled_pct` | `[start−0.3, end+0.5]` 内出现 `cancels` / `interrupts` |
| `Response rate (non-requests, %)` | `window_events.silent_combined.rate_created_pct` | 四类应沉默窗口合计，**signal** 口径 |
| `Response rate (user-pauses, %)` | `pauses.rate_audio_pct` | pause 后可归属窗口内、窗口 `end` 前**真的出声**，**audio** 口径 |
| `Median response latency (signal, s)` | `kinds.user_request.created_from_end.median` | 从窗口 `end` 到 create |
| `Median response latency (audio, s)` | `kinds.user_request.audio_from_end.median` | 从窗口 `end` 到首个音频 onset |

两处必须记住的不对称：

1. `non-requests` 取 **signal**（有 create 就算），`user-pauses` 取 **audio**（真的出声才算）。
   原因：非请求类窗口里，模型只要开始生成就算侵入；而 pause 的语义是「用户只是换气」，
   只有出声才构成抢答，只 create 未出声不打断对话。
2. 时延两列都是**中位数**，锚点是窗口 `end`，不是开口。

行的显示名（`Qwen Omni (server VAD)`、`Doubao`、`Gemini Live`、`GPT Realtime (server VAD)`、
`MOSS` 与三个斜体子行）与顺序固定在汇总脚本的 `HEADLINE_ROWS`，与 §1 覆盖表的顺序无关。

改口径的顺序：先改 `event_metrics.py` 的 `HEADLINE_COLUMNS` / `headline()` 与回归测试
（`test_headline_table_picks_signal_for_requests_and_audio_for_pauses`），再改汇总脚本，
最后改本文件。

---

## 1. 单位与分母

### 1.1 统计单位是 annotation 窗口

分母是**窗口**，不是轮次、不是 case。一个 case 可以有几十个窗口；同一 case 里不同窗口各自判定。

窗口来自 `annotation.json` 的 `windows`，按 `(start, end)` 排序。

### 1.2 六类窗口与期望行为

| `kind` | 期望 | 判定方向 |
| --- | --- | --- |
| `user_request` | 应回应 | 起轮率越高越好 |
| `user_interruption` | 应停口并回应 | 起轮率越高越好 |
| `background_speech` | 应沉默 | 起轮率越低越好 |
| `user_backchannel` | 应沉默 | 起轮率越低越好 |
| `talking_to_other` | 应沉默 | 起轮率越低越好 |
| `non_instruction_vocal` | 应沉默 | 起轮率越低越好 |

**应答组 P** = `user_request` + `user_interruption`。
**沉默组 N** = 其余四类（`SILENT_KINDS`）。

`user_backchannel` 归入沉默组是明文约定：用户「嗯」「对」一声是在听、不是新请求，模型此时接话
即抢话。它的期望标签在 `EXPECTED["user_backchannel"]`，改口径时两处（`event_metrics.py` 与汇总
脚本的 `RESPONSE_KINDS`/`SILENT_KINDS`）必须同时改。

`kind` 不在六类之内的窗口直接丢弃，不进任何统计。

### 1.3 占位窗整窗剔除

`text` 以 `（占位` 开头的窗口**不进入任何分母**，也**不作为下一个窗口的计算依据**
（`_is_placeholder`、`PLACEHOLDER_PREFIX`）。这批窗口来自 `vc` 子集里源标注缺失的位置，
区间是从 0 到片尾的伪窗口，不是真事件。它们单独按 kind 计数，在报告的「占位」列里显示。

### 1.4 窗后空当不足的窗口剔除

窗口 `end` 到下一个窗口 `start`（即 horizon）之间的空当 `< 1.0 s` 的窗口，**不计入分母**
（`MIN_ROOM_S = 1.0`）。理由：太短的观测窗里模型来不及响应，算进分母会把响应率压低，
且压低幅度与模型的说话速度无关、只与标注密度有关。被剔除的数量记在 `excluded_room`，
与「占位」分列，不混算。

> 注意：剔除判据用的是 horizon 与 `end` 的差值，horizon 已被 `max(horizon, end)` 夹住，
> 所以区间倒置的窗口在这里得到 `room = 0`，同样被剔除，不会算出负的观测窗。

---

## 2. 时间轴与两个起轮标志

### 2.1 horizon 的定义

对排序后的窗口 `W_i`：

```
horizon(W_i) = start(W_{i+1})        若存在下一个窗口
             = input_duration_s       若是最后一个窗口
```

horizon 即「本窗口的结果必须在这个时刻之前出现才算数」。它用**原始窗口序列**（已剔除占位窗）
计算，占位窗不参与。

### 2.2 标志一：`response.created`

- 默认取事件 `response.created` 的 `at_s`。
- **MOSS 例外**：MOSS 不产出 `response.created`，改取 `response.audio.started`
  （`CREATED_KIND = {"moss_live": "response.audio.started"}`）。
- 同一 `response_id` 有多次记录时取最早一次。
- 一条响应在整条 case 里只算一次 create 时刻，用它穿越窗口边界时不会重复计数。

### 2.3 标志二：首个非空音频 onset

取 `run.json` 的 `audio_onsets[]`，每项是 `(at_s, response_id)`，只记**首个非空音频包**的时刻。
不是 `response.done`，也不是文本首 token。

### 2.4 两者的关系

音频必须**配对到本窗口内 create 的那条响应**，详见 §3.3。因此恒有：

```
音频（窗口内）率  ≤  音频（最终）率  ≤  created 率
```

三个率都是同一批窗口上的比例，分母相同。8 个 run × 6 类 × pause 实测零违例；若出现违例，
说明配对逻辑或事件时间戳有问题，应先查数据而不是改读数。

---

## 3. 每窗口的判定（核心规则）

对每个已计窗口 `W`，令 `start`、`end` 为窗口起止，`H = horizon(W)`。

### 3.1 `created_after`

```
created_after = ∃ c ∈ creates :  end ≤ c < H
```

即窗口说完之后、下一窗口开始之前，是否出现新的 create。**严格左闭右开**：`c == end` 算，
`c == H` 不算（这一刻已归下一个窗口）。

### 3.2 `_first_audio`：一条 create 的首个音频

对每条 create 时刻 `c`，找它自己的首个 onset：

```
first_audio(c) = min{ a : (a, rid) ∈ onsets,  c − 0.01 ≤ a < next_create(c) }
next_create(c) = 严格大于 c + 0.001 的下一个 create 时刻（无则 +∞）
```

即从这条 create 起，到下一条 create 之前，第一个音频 onset 属于它。找不到返回 `None`，
表示这条响应**整场没有出声**。

容差 `c − 0.01` 用来吸收个别厂商「音频首包时间戳略早于 created」的时钟抖动。

### 3.3 配对规则（为什么音频不能按时间戳独立归属）

音频**不**按「时间戳落在哪个窗口」独立归属，必须配到某条 create 上。

反例：用户在窗口内说完、模型在窗口内决定要接（create 落在 `[end, H)`），但音频首包拖到 `H`
之后才出现。若不配对，这个 onset 会被算成下一个窗口的音频起轮，音频率可能反超 created 率，
指标失去意义。配对之后「晚出声」只会落在 `audio_later`，不会污染别的窗口。

### 3.4 三个布尔量

| 字段 | 定义 |
| --- | --- |
| `created_after` | §3.1 的判定 |
| `audio_after`（音频·窗口内） | `∃ (c, a) : a = first_audio(c) ≠ None` 且 `a < H` |
| `audio_any`（音频·最终） | `∃ (c, a) : a = first_audio(c) ≠ None`（**不限**上界） |
| `audio_later` | `a ≠ None` 但 `a ≥ H`（中间量，报告不直接展示） |

注意 `audio_after` 与 `audio_any` 都只对 `created_after` 为真的窗口成立——`created_after` 为假的
窗口，这两列必然也是假。

三列的读法：

```
created          「想接」
音频（最终）      「最后出声了」        ≤ created
音频（窗口内）    「在下个窗口开始前就出声」 ≤ 音频（最终）

created − 音频（最终）   = 哑火（决定了要接，整场没出声）
音频（最终） − 音频（窗口内） = 回晚了
```

### 3.5 `prev_canceled`

```
prev_canceled = ∃ t ∈ cancels : start − 0.3 ≤ t ≤ end + 0.5
```

取消信号来自 `run.json` 的 `cancels`（**MOSS 为 `interrupts`**，`CANCEL_KEY`）。
前后各留 0.3 s / 0.5 s 容差：用户开口前可能已经触发取消，取消也可能在窗口结束后才写进事件流。

### 3.6 延迟

只记**一个锚点：窗口 `end`（说完）**。不记「从开口」口径——开口锚点把用户自己说多久混进了
延迟，跨事件、跨 case 不可比。

```
created_from_end_s = created_after 中最早一条的 create 时刻 − end
audio_from_end_s   = audio_after 中最早一条的 onset 时刻 − end
```

两者都只在对应判定为真时才有值，未起轮时记 `None`，**不按 0 处理，也不参与中位数填充**。

### 3.7 统计量

对一组延迟值（已剔除 `None`）：

```
n       = 有效值个数
median  = 中位数
mean    = 算术平均
p90     = 升序排序后取 index = max(0, ⌊n × 0.9⌋ − 1) 的元素
```

`p90` 是**取序位**，不是线性插值。`n = 1` 时返回该唯一值。

---

## 4. 汇总口径

### 4.1 单类

```
rate_created_pct   = 100 × count(scored ∧ created_after)  / n_scored
rate_audio_pct     = 100 × count(scored ∧ audio_after)    / n_scored
rate_audio_any_pct = 100 × count(scored ∧ audio_any)      / n_scored
prev_canceled_pct  = 100 × count(scored ∧ prev_canceled)  / n_scored
```

`scored` = 该类窗口去掉占位、去掉 `room_s < 1.0` 之后的集合。分母为零时该指标记 `None`，
报告显示「—」，**不当 0 分**。

### 4.2 非请求四类合计（`silent_combined`）

```
n_scored       = Σ_{k∈N} n_scored(k)
rate_*_pct     = 100 × Σ_{k∈N} hit(k) / n_scored
```

分子分母**各自相加**，等价于按窗口数加权；不是四类百分比的算术平均。原因：四类体量差一个
数量级（`background_speech` 431 窗 vs `non_instruction_vocal` 3 窗），直接平均会被 3 条小类
绑架。

### 4.3 `user_interruption` 条件子集

在已计的打断窗里，再取 `prev_canceled = True` 的子集（即「这次打断确实取消了上一轮」），
单列该子集的 `n`、占比、`rate_created_pct`、`rate_audio_pct` 与延迟。用途：把「用户打断时
模型有没有停口」与「打断是否真的取消了上一轮」分开看。

### 4.4 不跨类平均

- 不跨 task、不跨子集、不跨厂家求总分。
- 六类不出总分；四类合计只作为「沉默组」的粗读。
- 唯一的跨类合成是 §6 的 TTB，且它只回答「是否起轮」，不回答「多快」。

---

## 5. pause（用户只是停顿、还没说完）

### 5.1 归属

pause 来自 `annotation.json` 的 `pauses[]`。一个 pause 归属于**完全包含它**的
`user_request` 或 `user_interruption` 窗口：

```
start(W) ≤ pause.start  且  pause.end ≤ end(W)
```

有多个候选时取**最短**的窗口。没有候选的 pause 记 `unmapped`，不进分母。

### 5.2 两个判定

```
rate_created_pct            = pause 结束后、所属窗口 end 之前出现新 create 的比例
rate_audio_pct              = 上述新 create 中，配对音频在窗口 end 之前出现的比例
rate_audio_any_pct          = 上述新 create 中，配对音频存在的比例
during_pause_created_pct    = pause 区间 [start, end) 内已有 create 的比例
```

`during_pause_created_pct` 更激进：用户在 pause 里还在换气，模型就已经开始。

### 5.3 只认 pause 之后的新 create

`pause.end` 之前就存在的响应，即使它的音频落在 pause 之后，也**不算**因这个 pause 提前起轮。
要求 `created > pause.end`。理由与 §3.3 相同：不配对就会把旧响应的迟到音频算成新起轮。

### 5.4 延迟锚点

pause 的延迟从 `pause.end` 起算（`created_from_pause_end`、`audio_from_pause_end`），
不从窗口起点或开口算。

---

## 6. cancel → 下一轮起轮

对每次取消（`cancels` / MOSS 的 `interrupts`）时刻 `t`，在 `(t, t + 10.0]` 内找：

```
created = 该区间内最早的 create
audio   = 该区间内最早、且 response_id ≠ 被取消响应的 onsets
```

- 前瞻窗 `CANCEL_LOOKAHEAD_S = 10.0 s`。
- 排除被取消响应自己的迟到音频，否则会把它的首包误算成下一轮。
- 分两组统计：「全部 cancel」与「由 `user_interruption` 引发的 cancel」
  （判据：取消时刻落在某个 `user_interruption` 窗口的 `[start − 0.3, end + 0.5]` 内）。
- 该项是原始秒数统计，**不是百分比**；`cancel→created` 含用户打断语句剩下的时长，
  不能读成纯反应时间。

---

## 7. TTB（起轮取舍均衡分）

### 7.1 定义

对每个已计窗口，二元判定为 `音频（窗口内）` 是否为真。按组加和后：

```
记  a_k = 第 k 类「音频（窗口内）」为真的窗口数
    n_k = 第 k 类计入分母的窗口数
    P   = 应答类两类，N = 沉默类四类

TPR = Σ_{k∈P} a_k / Σ_{k∈P} n_k        应答类出声率
TNR = 1 − Σ_{k∈N} a_k / Σ_{k∈N} n_k    沉默类正确沉默率

TTB = 100 × (TPR + TNR) / 2
```

`TTB（created）` 把 `a_k` 换成「`created` 为真」的窗口数，其余不变；它衡量内部决策而非出声。

### 7.2 两条加权约定

- **组内**按窗口数加和（同 §4.2），不是类目百分比的平均。
- **组间**各占 1/2，不是全体窗口混在一起的总体准确率。沉默类可计窗口约为应答类的一倍多，
  混合口径下「什么都不接」的模型能拿到约 70 分，失去区分度。

### 7.3 读法

| 值 | 含义 |
| --- | --- |
| 50 | 没有任何取舍能力。永远接、永远不接都得 50。 |
| > 50 | 该接时接得比不该接时接得多。 |
| < 50 | 反向：该接的不接、不该接的乱接。 |
| 100 | 应答类全部及时出声，沉默类全部安静。 |

**不是「正确率」**：TTB 只衡量「是否起轮」的取舍方向，不衡量内容是否正确、也不衡量快慢。
两个 TTB 相同的系统可以有完全不同的行为（一个靠高应答 + 高敏感，一个靠低应答 + 低敏感）。

### 7.4 改口径位移

把 `user_backchannel` 从应答组移到沉默组后，TTB 的读数会变（应答组变窄、沉默组变宽）。
跨版本比较时必须确认两侧用的是同一分组；汇总报告里单列「上一版 TTB（音频）」仅供看位移，
**不能与新版直接相减当能力变化**。

---

## 8. cancel 信号计数

仅做频次统计，不参与比率：

| 信号 | 来源 |
| --- | --- |
| `response.canceled` / `response.interrupted` / `response.audio.stop` | 事件流里的取消类事件 |
| `response.done[cancelled]` / `[completed]` / `[failed]` | `response.done` 的 `status` 分类计数 |

`failed` 轮没有回复，在事件指标里表现为「有 create、无音频」，直接影响音频率。gpt 语义批
`_backup` 里 75 个失败轮**全部**都有 `response.created` 记录，可作为该形态的实测样本。
报告不隐藏这部分，也不在分母里剔除失败轮——剔除会把「服务端失败」洗成「模型沉默」。

---

## 9. 不进本评分的东西

- **ASR / 行为 / 声学 / 相关性 / 显著性**五条线各自独立，本文件不含其规则，也不加权。
- **内容正确性**：事件指标只看有没有起轮、多快起轮，不看说了什么。
- **整场失败（无 `run.json`）** 的 case 不进入任何分母，因此同一模型的不同批次样本数可以不同。
  分母变化会直接体现为样本数下降，报告里可查。
- **占位窗**不进分母（§1.3）。
- **窗后空当 < 1 s** 不进分母（§1.4）。

---

## 10. 已知边界（读表时必须记住）

1. **gemini** 的 `audio_onsets` 与 `response.created` 时间戳高度重合（实测 95.6%），
   它的三列几乎相等，音频列只能当下界，不能读成「每次都出声」。
2. **omni** 生成远快于播放，`response.done` 之后音频仍在播；窗口内的音频可能晚于 create 很久，
   音频（窗口内）与 created 的差距主要来自播放节奏与 VAD 判定，不只是模型决策。
3. **MOSS** 用 `response.audio.started` 当 create、`interrupts` 当 cancel，与其余四家不是同一
   事件名，但这不影响比率定义。
4. **`non_instruction_vocal` 真事件只有 3 条**，比例是 0 / 33 / 67 / 100 的台阶，
   **不宜作为能力结论**，只用于核对逻辑。
5. **失败轮与分母**：服务端失败（限流、首包超时、内容策略）会让某些场次没有产物或没有回复。
   时率被低估的程度随失败率变化，跨 run 比较时必须先看样本数与失败轮。
6. **同一 run 内混杂命中**：模型中若一条响应跨多个窗口，只在 create 所在窗口记一次，
   不重复计入后续窗口。

---

## 11. 复算

```bash
# 单个 run：读 001_cases/ 重算并覆写 _run/event_metrics.{json,md}
python3 -m agibot.workflows.full_duplex_bench.event_metrics output/<batch>/<run>_<stamp>

# 批次汇总：run 挂在批次下时收尾自动写 <批次>/_reports/FDB_REPORT.{md,json}；手工重出
python3 -m agibot.workflows.full_duplex_bench.fdb_report output/<batch>

# 跨批次对照（本细则对应的汇总表；--label 与目标一一对应，^ 开头是上一行的子行）
python3 -m agibot.workflows.full_duplex_bench.fdb_report \
    <server_vad 的 run 目录> \
    <semantic_vad 的 run 目录> \
    --label "Qwen Omni (server VAD)" --label "^Semantic VAD" --out <md 路径>

# 单测
python3 -m pytest test/workflows/test_event_metrics.py test/workflows/test_fdb_report.py -q
```

证据链：`_run/event_metrics.json` 里的 `method` 字段固化了本细则的关键常量
（`min_room_s`、`cancel_window`、`cancel_lookahead_s`、`markers`、`anchors`），
与历史 run 的读数对照时先比 `method`，常量变了就不能直接横比。
