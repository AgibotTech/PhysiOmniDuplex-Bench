# 批次时间轴浏览器（`tools/batch_timeline`）

把一批评测产物按**统一的媒体时间轴**摆在一条页面上：输入视频 / 输入音频、被测系统的输出音频、
运行时真值窗口、模型在窗口里的回应位置、用户与模型语音段、模型词级转写、行为标签，以及无法安全对齐的
记录事件。页面只读，只消费一层版本化的 View Model，不直接读底层产物。

```bash
python3 tools/batch_timeline/server.py                    # http://127.0.0.1:8767/
python3 tools/batch_timeline/server.py --port 8791        # 端口被占时换一个
python3 tools/batch_timeline/server.py --output-root /path/to/output
python3 tools/batch_timeline/server.py --no-proxy         # 不生成 H.264 视频代理
```

- 需要 **Python 3.8+**，不需要第三方包。
- 视频先直放；浏览器解不了源编码（例如某些 Linux 上的 HEVC）时才转 H.264 代理，转码需要
  **ffmpeg / ffprobe 在 PATH 上**（缺失时只是画面放不了，其余泳道与音频照常）。
- 只监听 `127.0.0.1`，只有 `GET` / `HEAD`，写方法一律 405。

---

## 1. 为什么要有中间层

页面**永远不直接读** `001_cases/` / `002_metrics/` 里的 JSON。所有底层产物先经
`model.py` 的 adapter 收敛成一份稳定协议（`schema_version: "1.0"`），页面只认这份协议。

这样做的直接收益：

| 变化 | 不加中间层 | 有中间层 |
| --- | --- | --- |
| 产物字段改名、换单位 | 页面逻辑跟着改 | 只改 adapter，页面零改动 |
| 新增一代旧产物形状 | 页面要兼容多代 | adapter 内部兼容，输出同一形状 |
| 接入新的评测线 | 页面重写一半 | 新增一个 adapter |
| `raw_events.t_s` 是会话墙钟 | 容易被误画到媒体轴 | 强制进 `unaligned_items` |

协议版本不匹配时页面直接报错（`不支持的视图协议 …`），而不是静默画出错位的时间轴。

---

## 2. 契约

### 2.1 三层

```
底层产物（多代 JSON / JSONL / 媒体）
        │  model.py      ← FDB adapter：字段探测、区间校验、降级 warning
        ▼
View Model（schema_version=1.0，页面唯一输入）
        │  bundle.py     ← 发现批次、解析选择、路径 containment
        ▼
server.py（只读 HTTP） →  index.html（无 CDN、无 npm）
```

### 2.2 View Model 顶层字段

| 字段 | 含义 |
| --- | --- |
| `schema_version` | 协议版本，当前 `"1.0"` |
| `adapter` | `{id, version, supported}`，说明这份数据由谁、按哪版规则转出 |
| `selection` | `batch_id / run_id / subset_id / case_id` |
| `clock_domains` | 主时钟 `media_s` 与其他已声明时钟域；`aligned_to_primary` 标明能否上主时间轴 |
| `duration` | `timeline_s`、输入 / 视频 / 输出各自时长、`media_end_s`（媒体真正结束的时刻）、`events_s`（最后一条模型事件）、`policy`（当前 `max_trusted_media_s`） |
| `media` | `input_video` / `input_audio` / `output_audio`：可用性、endpoint、时长、codec；视频另有 `proxy_state` |
| `lanes` | 泳道数组，每条带 `id / kind / title / clock_domain / items` |
| `unaligned_items` | 无法证明与媒体轴对齐的事件（**不进主时间轴**） |
| `warnings` | 结构化降级提示 `{code, severity, message, source_ref, details}` |
| `provenance` | 每个来源文件的存在性、mtime、size、解析状态 |
| `summary` | SUT / model / `time_aligned` / tail / degradations |

item 统一为
`{id, start_s, end_s, point, kind, label, status, search_text, source_ref, details}`。

时间口径一律是**秒**（`*_s`）。毫秒出现在底层（beats 的 `media_ms`）时由 adapter 换算，
不会漏到页面上。

`media.input_video.proxy_state` 是**给页面的加载态**，取值 `not_needed`（源已是 H.264）/
`ready`（代理可用）/ `pending`（正在后台转码）/ `failed` / `disabled`（`--no-proxy`）。
页面**先直放源文件**：macOS / Windows 的 Chrome 与 Safari 都能硬解 HEVC，直放是即时的。
只有视频 `error` 事件表明浏览器解不了该编码时，页面才去 `/api/proxy?warm=1` 触发后台转码，
并在 `pending` 期间先不挂视频 `src`（只放 `input.wav`），转好后接回当前播放位置。
服务端不会凭 `codec != h264` 就无脑转码——那会在能硬解的机器上白烧十几秒 CPU。

### 2.3 warning code

`json.missing` / `json.invalid` / `source.partial` / `annotation.window_kind_count_mismatch` /
`annotation.metrics_conflict` / `timeline.invalid_interval` / `media.missing_input` /
`media.missing_output` / `media.alignment_unknown` / `media.not_aligned` /
`media.duration_mismatch` / `clock.unmapped` / `events.beyond_media`。

`events.beyond_media` 不是错误：快传系统的服务端事件会落到素材结束之后（`fdb190_20261123`
实测 doubao 164/190、gpt 34/190、moss 10/181、omni 0/190），时间轴按 `max_trusted_media_s`
跟着延长到事件末尾，媒体结束处单独画一条竖线，免得「事件比音轨长」被误读成音轨丢了一段。

降级原则：单个可选 JSON 坏了不使整场 500；非法区间不静默修正，而是丢弃并告警；
未知字段不阻断解析。**页面看到的每一条泳道都能回指到 `source_ref`。**

---

## 3. 支持矩阵

| 产物形状 | 识别依据 | 状态 |
| --- | --- | --- |
| `001_cases/` + `002_metrics/`（且无下列专用目录） | 目录结构 | **支持**（`full_duplex_bench` v1） |
| `001_beats/` 或 `000_gt/` | 目录结构 | **支持**（`perception_bench` v1） |
| `002_replies/` | 目录结构 | 列出，`scene_response_bench` 未支持 |
| 只有 `_run/report.json` | `meta` 的键组合 | 弱证据：`replies`/`judge`/`rubrics` → 场景线，`gt`/`boxes`/`tools_kind` → 感知线（这种弱证据没有 `000_gt`/`001_beats` 目录可读，仍标未支持），含 `full_duplex` → 全双工（仅在 `001_cases/` 存在时算支持） |

run 类型**优先看目录形状，不只看目录名**，且**专用目录先判**：感知线与全双工都会摊
`001_cases/` + `002_metrics/`，但感知线的 `002_metrics/<sut>/<case>.json` 比 `001_cases` 多一层
SUT 目录、子集名对不上，只靠这两个目录会把感知评测整场当成 FDB。所以 `002_replies`、
`001_beats`、`000_gt` 任一存在即判该线，再看通用目录；都认不出时才读 `_run/report.json` 的
`meta` 键组合。判断依据会写进 catalog 的 `evidence`，页面「识别依据」一栏直接显示，误判时不用猜。

批次发现兼容两种布局：`output/<batch>/<run>`，以及历史遗留的 `output/<run>`（归入合成批次
`__unbatched__`）。这些目录被跳过：`archive`、`_case_store`、`_case_store_history`、
`_case_briefs`、`_event_labels`、`_review_proxy`、`_batch_timeline_proxy`。

---

## 4. FDB adapter 读什么

| 来源 | 用途 | 兼容策略 |
| --- | --- | --- |
| `001_cases/<subset>/<case>/annotation.json` | 真值窗口 | `windows` / `window` / `timestamps` / `timestamp`；缺 `window_kinds` 时按数量回退 |
| `002_metrics/<subset>/<case>.json` | 用户 / 模型语音段、`window_detail`、degradations | annotation 缺失时回退到 metrics 快照并告警 |
| `transcript.json` | 模型词级转写 | `begin_time/end_time` 或 `start/end`，`chunks` 或 `words` |
| `behavior_label.json` | 行为标签 | 缺失时回退 metrics 里已搬运的 behavior |
| `run.json` | SUT、tail、`time_aligned`、记录事件 | `time_aligned` 为 `null` 时按「未声明」处理，**不假设为 true**；事件取 `at_s`（媒体轴），没有 `at_s` 的老批次退回 `clock.unmapped` |
| `input.mp4` / `input.wav` / `output.wav` | 媒体 | 缺哪个降级哪个，缺输入媒体才报 error |

泳道：真值窗口、**回应位置**、用户语音、模型语音、**模型事件**、模型词级转写、行为标签。

**回应位置**紧贴真值窗口放，每个窗口只放一个记号，回答「模型接没接、隔多久接」——
窗口区间本身已经在真值窗口泳道上，重画一遍只是重复。记号按 `window_detail` 的优先级取：

| 记号 | 含义 |
| --- | --- |
| `窗内 +x.xxs` | 窗口内第一次新开口，相对窗口起点 |
| `窗后 +x.xxs` | 窗口结束后、下一窗口前的第一次开口，相对窗口终点 |
| `迟到 +x.xxs` | 前缀截断片尾：开口落在设计空当之外，不丢也不算及时 |
| `续说` | 窗口开始时模型正在说上一段，窗内没有重开 |
| `未开口`（空心） | 整窗没开口，记号落在窗口末尾＝这个窗口的判决时刻 |

**不判对错**：同样是「窗内开口」，停顿里是抢话、该反馈的静默里是做对了——按窗口类型读
是报告层的事。原始量全部留在 item 的 `details` 里。

**模型事件泳道**读 `run.json.events`（doubao / gpt / omni 用 `type`，moss 用 `action`），
只画**轮级生命周期**，每条事件的 `at_s` 与输出音轨同零点（`clock.t0`），可以直接落在媒体轴上。

| 标签 | 角色 | 来源事件 |
| --- | --- | --- |
| 起轮 | `turn_start` | `response.created` |
| 开声 | `audio_start` | `response.output_audio.started` / `response.audio.started` |
| 答复起 | `answer_start` | `response.output_item.added`，**只收 `item.phase == "final_answer"`** |
| 文字完 | `text_done` | `response.output_text.done` / `response.audio_transcript.done` / `output.transcript.done` |
| 音频完 | `audio_done` | `response.output_audio.done` / `response.audio.done` |
| 取消 | `cancel` | `response.canceled` / `response.audio.stop` / `response.interrupted`，以及 `response.done` 的 `status` 为 `cancelled` |
| 轮完 | `turn_end` | `response.ended` / `response.done` |

- **取消优先于事件名**：GPT / omni 的 `response.done` 既可能是正常完成也可能是被打断，
  先看 `data.response.status`，再看事件名——只看事件名会把一半的打断画成「轮完」。
- **GPT 的起轮不等于开始答复**：`response.created` 含思考时间（首个音频转写增量距它中位
  +2.1 s），真正开口的是 `final_answer` 条目（中位 +0.25 s）。同一轮先发的 `commentary`
  条目不出声，不收；omni 发的同名事件不带 `phase`、与 `response.created` 同刻，收了只会重复。
- `*delta*` 流式增量**不进轨道**（一轮成百上千条会糊成实心条，文字内容已有词级转写泳道）。
- 相距 ≤ `EVENT_GROUP_S`（0.04 s）的事件并成一个记号。后缀 **`×n`** = 同一刻同一种事件发了
  n 次；**`+n`** = 同一刻还有 n 条**不同**事件（全部明细在 item 的 `details.events` 里）。
- 一个轮级事件都没有的 case（例如 moss 只收到 `input.*`）泳道就是空的——那是「这一 case
  没起轮」，不是解析失败。

时长策略 `max_trusted_media_s`：取可信来源（媒体时长 + 各泳道最后一项）的最大值，
因此「输出比输入长」「annotation 只覆盖开头」不会把后面的内容截掉；输入与输出时长差距
超过 0.25 s 时给 `media.duration_mismatch`，但仍按较长者画全。

---

## 4.1 感知线（`perception_bench`）adapter 读什么

| 来源 | 用途 | 兼容策略 |
| --- | --- | --- |
| `000_gt/<case_id>.json` | 真值说话人轮次 | 读 `turns[]`（`start`/`end`/`kind`/`speaker`/`text`）；这是跑批时固化的那一份（`docs/ARTIFACTS.md` §四），不读 `001_cases/.../annotation.json`——后者是场景叙述标注，字段形状不同，也不保证与 `000_gt` 同序 |
| `001_beats/<sut>/<case_id>/turns.jsonl` | 模型每次 `report_current_speaker` 的位置标记 | 每行一个 `point` item；`ok=False` 标「汇报失败」，`cancelled=True` 另加「（被打断）」 |
| `001_beats/<sut>/<case_id>/beats.jsonl` | 模型说了什么 | `text` 非空的拍按自己的 `media_start_ms`/`media_end_ms` 落点；空拍跳过 |
| `002_metrics/<sut>/<case_id>.json` | 说话人识别 / 覆盖率 / 外观描述 / CER 等逐场指标 | 原样整理进 `summary.perception`，不进时间轴（都是标量，不是时间点） |
| `002_metrics/<sut>/<case_id>.description.json`（可选） | 外观描述的裁判判分，比主 metrics 里 `description.status: "pending_judge"` 更终态 | 存在就把 `judged[]` 并入 `summary.perception.description.judged` |
| `input.mp4` / `input.wav` | 媒体 | 与 FDB 一致；**没有 `output.wav`**——这条线的模型回复是文本 + 工具调用，没有单独落盘的输出音轨，`media.missing_output` 对这条线恒定触发，不是缺陷 |

泳道：**真值说话人轮次**、**模型说话人汇报**、**模型说话**。

**模型说话人汇报**的位置标记直接用 `turns.jsonl.at_s`：`speaker_id` 是会话内 0-based
相对编号（第一个开口的人是 0），`+1` 后按 `002_metrics` 里 `attribution.mapping` 映射到
真值的 `SPKn`（映射规则见 `agibot/capabilities/evaluation/perception_eval/evaluate.py`），
能映射就显示 `S2→SPK1` 这种双重标签，不能就只显示 `S2`。

**`turns.jsonl.at_s` 的时钟是结构推断，不是像 FDB 那样逐场实测过的**：它来自
`raw_events.t_s`（会话墙钟秒数，见 `docs/RAW_EVENTS.md`），驱动代码里 session 连接成功
立刻打点、紧接着就按媒体轴节奏喂音频/帧，中间没有人为延迟，量级上应该与 FDB 已验证的
下行延迟（+19~412 ms）相当——但没有做过 `21_event_audio_alignment.md` 那种逐场对照。
所以这条线每一场只要有 `turns.jsonl`，都会带一条 `perception.speaker_report_clock_approx`
warning：仍然画在主轴上（否则这条泳道没有意义），但**不要据此读毫秒级时序**。

「模型说话」泳道改读 `beats.jsonl` 而不是 `replies.json`：`beats.jsonl` 的
`media_start_ms`/`media_end_ms` 是拍切片本身的素材区间，不需要上面那层时钟假设；
`replies.json` 的窗口同样来自会话墙钟，且只留痕不参与指标，这条线没必要再引入一层
不确定性。

没有 `000_gt/<case_id>.json` 时整场仍然可读（真值泳道为空，带 `json.missing` 告警）；
没有 `001_beats/<sut>/<case_id>/` 或 `002_metrics/<sut>/<case_id>.json` 时同样降级，
不会整场报错。

---

## 5. 只读边界

- 服务端**只读** `output/`。唯一允许写入的是视频代理缓存 `output/_batch_timeline_proxy/`
  （`--proxy-dir` 可改；`--no-proxy` 完全关闭）。
- 代理按 `sha256(resolved_path|mtime_ns|size)` 取 key，同一源文件只转一次；先写 `.part.mp4`
  再原子 replace，并发的同一 key 加锁。转码在**后台线程**里跑（不是请求线程），最多两个并发，
  避免快速翻 case 时挤满 CPU。
- 所有 ID 校验为单路径段，resolve 后验证仍在 `output/` 根内，拒绝 `..`、URL 编码穿越与符号链接逃逸。
- 媒体只映射三个固定 role（`input_video` / `input_audio` / `output_audio`），不接受任意文件名。

---

## 6. API

| 路由 | 返回 |
| --- | --- |
| `GET /api/catalog` | 批次 → run 层级、adapter 支持状态、case/subset 计数 |
| `GET /api/cases?batch=&run=` | subset → case 轻量状态（有哪些文件、metrics status） |
| `GET /api/case?batch=&run=&subset=&case=` | 完整 View Model |
| `GET /api/proxy?batch=&run=&subset=&case=[&warm=1]` | 视频代理状态 `{state}`；带 `warm=1` 才开始后台转码，页面据此轮询 |
| `GET\|HEAD /media/<batch>/<run>/<subset>/<case>/<role>` | 原始媒体，支持单段 Range |
| `GET\|HEAD /proxy/<...>/input_video` | H.264 代理 |

Range：完整 `200`；单段 `206` 且 `Content-Range` 精确；`99-`（越界）、`7-4`（反向）、
`x-y`、`0-1,3-4`（多段）、`-0` 一律 `416`。所有 API / HTML 响应带 `Cache-Control: no-store`。

---

## 7. 页面

单文件 `index.html`，内联 CSS / JS，无 CDN、无 npm，支持手机宽度与明暗主题。

- 级联选择 batch → run → subset → case，case 可筛；告警按严重级着色列出（error 用状态红）。
- 输入视频（缺则降级为输入音频）+ **独立的 `output.wav` 播放器**（输出轨是单独文件，
  不走视频音轨）。输入原声一律走 `input.wav`，视频音轨静音——视频的 HEVC 代理要转十几秒，
  音频不陪它等；两者内容同源，不会因此丢信息。
- 输入 / 输出各有**音量倍数滑杆**（0–3×）。增益走 WebAudio，只在第一次拖动时才建图
  （建图需要用户手势，提前建会导致声音静默丢失）；不拖滑杆时走元素自身音量，行为不变。
- 统一播放 / 暂停 / seek / 倍速；视频优先做 master，其次输入音频，再次输出音频；
  `requestAnimationFrame` 驱动播放头，漂移超过 100 ms 校正；一条先结束时另一条仍可走到
  `timeline_s`。
- 多泳道时间轴：item 搜索显隐、点击 seek、悬停 tooltip、当前时刻命中项、详情 / provenance 面板、
  表格视图（可访问性备选）。**模型事件**与**回应位置**两条泳道都是**时刻**而不是区间，因此画成
  竖线：`point`，6 px 宽、44 px 高，泳道 62 px——比泳道矮一截，免得被读成一段区间。角色为
  「取消」的竖线用状态红，「未开口」的记号空心淡显。
  **每条记号旁常显文字标签**（起轮 / 窗后 +1.30s …），标签在泳道内分四行排，右端放不下
  就改挂左侧，再放不下才隐藏（竖线本身仍可点、可悬停，tooltip 与表格视图兜底）。标签是
  `aria-hidden` 的纯展示元素，无障碍节点只有那条带 `aria-label` 的竖线，Tab 顺序不会一个事件
  出现两次。媒体结束处画一条虚线并标注时刻，事件越过它时时间轴照常延长（见 §2.3
  `events.beyond_media`）。
- hash 深链接保存 `batch/run/subset/case/t/zoom/item`。
- 泳道配色经 dataviz 校验器验证（明暗两套，CVD 相邻对 ΔE 9.1 / 8.4）；浅色模式下 aqua /
  yellow / magenta 低于 3:1，因此泳道一律常显标签并提供表格视图（relief 规则）。

---

## 8. 加一条评测线

1. 在 `model.py` 加 `build_<line>_case(...)`，输出**同样的顶层字段**；不要动 `SCHEMA_VERSION`，
   除非协议本身不兼容（那时新版本号 + 页面并行支持一段）。
2. 在 `bundle.py` 的 `_run_kind` 里加识别证据，返回 `(adapter_id, supported, evidence)`。
3. 在 `bundle.case_bundle` 里分派。
4. 页面不需要改：泳道由 `lanes` 驱动，颜色按 `kind` 取，未知 `kind` 回退到中性色。

破坏性变更的纪律：只增字段不改语义；改语义就升 `SCHEMA_VERSION`，并在同一次提交里更新
页面接受列表与本节。

---

## 9. 测试

```bash
python -m pytest -q test/tools/test_batch_timeline_model.py test/tools/test_batch_timeline_server.py
```

模型测试覆盖版本化输出、多代产物形状、坏 JSON、非法区间、kind 数量不符、annotation/metrics
冲突、缺媒体、对齐未知 / 未对齐、annotation→metrics 回退、发现 / legacy / unsupported /
reserved、穿越与符号链接逃逸；感知线 adapter 另覆盖真值轮次、说话人汇报（成功/失败/被打断
三种状态与 `SPKn` 映射）、模型说话跳过空拍、缺 `000_gt`/`001_beats`/`002_metrics` 的降级路径、
外观描述裁判产物并入 summary。

服务测试覆盖 catalog/cases/case API 与 `no-store`、媒体 GET/HEAD 与各种 Range、
非法范围 416、固定 role 与穿越防护、写方法 405、请求前后 fixture 树内容不变，以及
`index.html` 的静态契约（无外链、有独立输出音频、消费 lanes/items 而不读底层字段）；
感知线 run 的 catalog/cases/case 端到端也有一条覆盖。
