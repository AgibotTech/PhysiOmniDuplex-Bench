# workflow.full_duplex_bench — Full-Duplex-Bench 全双工评测（离线音频）

## 何时用

要回答「这个系统的**全双工时机**怎么样」：用户停顿时它接不接、说完话它多久开口、会不会和用户
同时出声、被插话时停不停、在只有应答词的地方是不是只给应答词。数据是自采视频 case 集
（`data/cases/fdb`，判据口径沿用 Full-Duplex-Bench）；被测系统可以换。

这是全双工评测里唯一按**时间轴**判的那一环：本链路判「什么时候开口/停口」，不判语义与内容。

> **口径**：FDB 对外**只报事件级指标**（`_run/event_metrics.{json,md}`；批次 / 跨批次汇总
> `fdb_report.py` → `<批次>/_reports/FDB_REPORT.{md,json}`，细则
> [`docs/reference/fdb_metrics.md`](../../../docs/reference/fdb_metrics.md)）。
> 报告只印事件指标。

## 何时别用

- 要判说了什么、答得对不对：用 `scene_response_bench`。本链路不看内容。
- 要造数据：不在本工程范围。这里只评测。
- 被测系统只能整段返回（不可能有时间轴）：时机类指标全部无意义，别用。

## 输入与输出

输入是 `--case-spec <case 目录>`（**必填**，如 `data/cases/fdb`）：目录下每个 case 一个 JSON
（`case_id / subset / media.video|audio / media.clip / media.mute_spans / annotation.windows`），
由 `fdb_case_pack` 摊成判据认的样本目录，后面几步一行不改。
**官方 FDB 音频数据包（zip / `--data-root` / `--version`）那条路已整体删除**；`--subset` 仍保留，用来选 `timing` / `nontiming`。
现成的见 `data/cases/fdb/`（654 场：`subset` 分 `timing` 563 / `nontiming` 91，目录按 case_id
前缀分 `dq/` / `st/` / `ch/` / `et/` / `vc/`；窗口类型写在每个窗口的 `kind` 上，没有 case 级口径）。真值内联在 case 里，
不需要再跑标注；
格式见 [`docs/DATASET_STANDARD.md`](../../../docs/principles/DATASET_STANDARD.md)。

**样本目录里保留 `input.mp4`（音画对齐），不预抽帧**：`--frames` 打开时按 `--fps`
（默认 2.0）从它**现抽**帧推给 SUT。帧率是跑批时的选择，不是数据集的属性——预抽会把两者
焊死，换一个值就得重建整个数据集。

**`--frames` 默认开**（三态布尔，`--no-frames` 关掉）：这条线测的是多模全双工，不推画面就
只剩音频双工。纯音频对照批必须显式写 `--no-frames`，且**换口径会重跑**——`fps` 在会话指纹与
`_RESUME_KEYS` 里，两批的 `output.wav` 不能互相复用。没有 `input.mp4` 的样本照样跑，只是
`frames_sent=0`。

**五家都收帧**：豆包 1.3.0.0（≤2 FPS）、MOSS、omni-realtime、GPT Realtime、Gemini（服务端固定按
1 FPS 处理）。omni 的帧走 `input_image_buffer.append`，见 `docs/principles/PROTOCOL_FACTS.md` 的 F1。
**推帧只受一条文档约束**：
音必须先于图（F2）。图片按文档进图像缓冲区、随 `input_audio_buffer.commit` 一起提交；
官方文档没有"生成窗口内推帧会被丢弃"的说明，所以 omni 也**正常推帧**，
`run.json.frames_deferred` 恒 0（字段保留是为了五家产物同形）。服务端 VAD 会自己提交，
所以在 `speech_stopped` 之后、`committed` 之前 omni 会把到期帧挂起，提交完再补推；
仍有在途帧撞上提交边界时，上游回 F2 错误，驱动层**只丢这一帧并记
`run.json.frames_rejected`**，不让整场失败（`frames_sent` 已扣除被拒帧）。

**推帧不改变判据。** 判据从头到尾不读视频——它算的是两条音轨的时机，
画面只进模型输入。所以 `--frames` 开与不开的两批，时机分数仍然可比；差异在"模型手里有没有
画面"。要看画面理解，走 `perception_bench`。

MOSS 的推帧节奏必须显式声明在 `media.configure` 里（不声明按预设 1 FPS 算），且**以服务端
回执为准**（文档："预设中的格式服务端不支持时自动改用可用格式，以 `media.configured` 为准"）。
`run.json.session` 同时记 `fps`（请求值）与 `video_interval_ms`（回执值）；报告配置表里也有
这两行，不一致时跨批比较只能信后者。

四步，各自可续跑（判据都是"产物已存在"，且产物里记了计算它的代码身份——判据代码改过就重算）：

**摊素材这一步跨批次复用**：一份 spec 摊出来的字节只由「转换协议 + spec 指纹」决定，
产物落在 `output/_case_store/`，各 run 的 `001_cases/` 物化时媒体是硬链接、元数据是副本。
所以换一个 `--sut` / 换一批回归不会重跑 ffmpeg，磁盘上也只占一份。协议号
（`fdb_case_pack.PACK_PROTOCOL` / `dataset.FLATTEN_PROTOCOL`）变了才各存一套，
设计与局限见 [`case_store.md`](../../../docs/shared/case_store.md)。

| 步骤 | 产物 | 跳过条件 |
| --- | --- | --- |
| 摊平 / 导入 | `001_cases/<subset>/<id>/{input.wav, input.mp4, annotation.json, …}` | `annotation.json` + `input.wav` 都在 |
| 跑 SUT | 同目录的 `output.wav` + `run.json` | `output.wav` 已在且非空、且 `run.json` 的 `sut` 与本次一致 |
| 判据 | `002_metrics/<subset>/<id>.json` | 该 JSON 已在、代码身份一致、输入不比它新 |
| 视频（`--video`） | `003_video/<subset>/<id>/duplex.mp4` | `duplex.mp4` 已在 |
| 事件报告 | `_run/event_metrics.{json,md}` | 收尾每次重算（零成本） |
| 批次汇总 | `<批次>/_reports/FDB_REPORT.{md,json}` + `rule_fdb.md` | 挂在批次下时收尾每次重写（零成本） |

报告落在 `_run/report.json` / `report.md`（`report.json` 顶层带 `report_version`），只含四块：被测系统的**会话配置**（model / voice /
指令 sha256 / VAD 参数 / `interrupt_response`）、跑批失败的样本清单、逐子集的判据计数、以及
**事件指标**一节。报告只印事件指标，没有数据源的表不渲染——那只会让人以为「跑了但没算出来」。

**事件级评估报告固定生成**：`_run/event_metrics.json` 与 `_run/event_metrics.md`，并在
`report.md` 里追加同一节。`event_metrics.md` 顶部是 `## 论文口径` 一行表（论文 `tab:duplex-events-results`
的 7 列，行名按论文写，如 `Qwen Omni (server VAD)`），json 同源存 `paper_headline`；批次 `FDB_REPORT`
顶部的总表即同名节。纯事件、零模型调用，只读 `annotation.json` + `run.json`：

- 单位是窗口，覆盖六类：`user_request` / `user_interruption` / `background_speech` /
  `user_backchannel` / `talking_to_other` / `non_instruction_vocal`；起轮匹配到
  **下一个窗口开始**（最后一个窗口到 `input_duration_s`），窗后空当 `< 1 s` 的不计入分母；
- 六类用同一套指标：`response.created`（MOSS 用 `response.audio.started`）与音频两种起轮标志，
  速度一律从**窗口结束（说完）**算，不记“从开口”口径（开口把用户自己说多久混进延迟，
  跨事件不可比）；另给“取消上一轮”的比例；非请求类事件的起轮率就是插话/误应答率；
- **音频必须配到本窗口内 create 的那条响应**：只算“create 在 `[end, horizon)`、且该响应的
  首个音频也在窗口上界之前”的响应，所以音频率不会反超 created 率；另给“音频（最终）”
  一列，表示这条响应最终有没有出声（可以晚于窗口）。事件结束前就 create、结束后才出声的
  音频不算本窗口的音频起轮；
- 占位窗（`vc` 里源标注缺失、`text` 以“（占位”开头）不参与任何分母；`non_instruction_vocal`
  的真事件只有 3 条，43 条占位单列、不计入；
- `user_interruption` 另给“上一轮被这次打断取消”的条件子集（`cancels` / MOSS `interrupts`，
  取消时刻落在 `[start-0.3 s, end+0.5 s]`）；
- `annotation.pauses` 单独一节：pause 归属到包含它的 `user_request` / `user_interruption`，
  统计 pause 结束之后、所属窗口结束之前**新 create** 的响应比例与延迟——即用户只是停顿、
  还没说完，模型是否提前回复；音频同样要配到 pause 后新 create 的响应，另给“音频（最终）”
  和“pause 期间已起轮”的比例；
- 另出 cancel → 下一轮起轮的间隔，区分全部 cancel 与打断引发的 cancel，并排除被取消响应
  自己的迟到音频；
- 单独重算任意已有 run：`python3 -m agibot.workflows.full_duplex_bench.event_metrics <run_dir>`；
- **批次汇总**：run 挂在批次下（父目录不是 `output/`）时，收尾汇总该批次所有带
  `_run/event_metrics.json` 的 run，写 `<批次>/_reports/FDB_REPORT.{md,json}`（总表 7 列走
  `HEADLINE_COLUMNS` / `headline()`，子集口径与单 run 一致），并把细则复制为 `_reports/rule_fdb.md`。
  跨批次对照（如基线与它的语义 VAD 变体交错成一张表）用
  `python3 -m agibot.workflows.full_duplex_bench.fdb_report <run...> --label 名 --label ^子行名 --out <路径>`：
  `--label` 与目标一一对应，`^` 开头是上一行的子行；多个目标不给 `--out` 时写公共父目录的
  `_reports/`，公共父目录是 `output/` 根目录就报错，不往根目录写；
- 两个已知边界会写进报告：omni 生成远快于播放，`response.done` 之后音频还在播，
  `cancel` 只覆盖服务端仍在生成的那一段；Gemini 的 `audio_onsets` 与 `response.created`
  时间戳高度重合，音频列只作下界。

被测系统（`--sut`）：

| 值 | 含义 | 能算延迟吗 |
| --- | --- | --- |
| `dashscope_duplex`（默认） | DashScope `qwen3.8-omni-flash-realtime`（音色 `Tina`），音频进出，按 30 ms 一帧摊回时间轴 | 能 |
| `moss_live` | MOSS `moss-live-1.0`（开放平台 Beta）。**没有 `commit`**，自己判轮次；下行音频约 1.3 倍速到达，同样按 30 ms 写游标摊回 | 能 |
| `doubao_duplex` | 豆包 Doubao-Seed-Realtime-1.0（模型号 `1.3.0.0`，只支持这一个）：认视频帧、服务端会因用户插话主动 `response.canceled`；fdb 不发收尾 commit。纯 JSON 文本帧，下行 24 kHz 成串到达 | 能 |
| `gpt_realtime` | Azure OpenAI GA v1；默认 deployment `GPT-Realtime-2.1`、音色 `marin`。`--model` 在这里表示 Azure deployment name；16 kHz 评测输入会在 provider 边界重采样到协议要求的 24 kHz | 能（conversation item） |
| `gemini_live` | Gemini `gemini-3.8-live`（Developer API + API key，音色 `Aoede`）。**既没有 `commit` 也没有 `response.create`**；输入就是 16 kHz（**不重采样**），文本只能读 `outputTranscription`（比 `turnComplete` 晚 0.5–4 s）。协议事实见 [`PROTOCOL_FACTS.md`](../../../docs/principles/PROTOCOL_FACTS.md)（F31 起） | 能（`response.start` → `generation_complete`） |
| `existing` | 用已有的 `output.wav`（已有的跑批，或官方参考输出） | 不知道，记 `time_aligned=null` |
| `none` | 只摊平 + 判用户轨（没有模型轨的样本判 `missing_model_track`） | — |

`gpt_realtime` 的密钥与端点在 `.env`（`GPT_REALTIME_API_KEY` / `GPT_REALTIME_BASE_URL`，连接 Azure `/openai/v1`）；
`--model` 不给时使用 deployment `GPT-Realtime-2.1`。

`gemini_live` 的密钥与端点在 `.env`（`GEMINI_API_KEY` / `GEMINI_API_HOST`），走 Developer API 的
`generativelanguage.googleapis.com`（不是 Vertex，不需要 ADC）。`--voice` 默认 `Aoede`。
它没有 `interrupt_response` 旋钮——`run.json.session.interrupt_response` 记 `null`，表示「不可配」。

**VAD 判停类型**（`--turn-detection`，缺省 `server_vad`）只有 `dashscope_duplex` 与 `gpt_realtime` 有这个旋钮；
其余三家判停在服务端，传非默认值会在花钱前报错（`sut.validate_vad`），不静默忽略：

| 值 | `dashscope_duplex` | `gpt_realtime` |
| --- | --- | --- |
| `server_vad` | 声学阈值判停：发 `threshold 0.5` / `--silence-duration-ms`（缺省 500） / `interrupt_response` | 同左，另发 `create_response` |
| `semantic_vad` | 语义判停，可过滤附和声、背景音。**只变 `type`**，其余字段照发，保证单变量对照 | 语义分类器判停。**不发 threshold / 静音时长**，只发 `--eagerness`（`low` / `medium` / `high` / `auto`，缺省 `auto` = `medium`） |
| `semantic_vad_ec` | 百炼 3.8 专属的客服口径，更容易检测到用户说话并打断 | 无此档，传了报错 |

`--eagerness` 只在 `gpt_realtime` + `--turn-detection semantic_vad` 时有效，其余组合报错。
`turn_detection`（与 gpt 的 `eagerness`）进会话指纹与 `_RESUME_KEYS`：换档就是换判停机制，续跑会重跑，
**semantic 批与 `server_vad` 批不可直接相减**。
两条未验证的边界：语义档下 `speech_stopped` 的时刻不等于「静音满 `silence_duration_ms`」，依赖 `silence_s`
反推说完时刻的 `keep_tail` 样本（`clip_policy=prefix`）收尾判据在语义档下不可靠；omni 语义档下服务端是否仍采用
`threshold` / `silence_duration_ms`，文档没有说明，以 `session.updated` 的回显为准。

`moss_live` 的密钥与网关在 `.env`（`MOSS_API_KEY` / `MOSS_API_ORIGIN`）；
`--model` 不给时按 `--sut` 取默认（`moss-live-1.0`）。它的 `interrupts`（`response.interrupted`
带"被打断时已经说了什么"）单独落进 `run.json`，那是 `user_interruption` 子集最直接的证据。

`doubao_duplex` 的密钥与网关在 `.env`（`DOUBAO_API_KEY` 值直接做 `X-Api-Key`；`DOUBAO_ENDPOINT`），
`--voice` 默认 `zh_female_vv_jupiter_bigtts`（**必填**，官方主推四个之一）。
只支持模型号 `1.3.0.0`（Doubao-Seed-Realtime-1.0），给别的 `--model` 直接报错。它的能力事实写进
`run.json.session`：

| 项 | 值 |
| --- | --- |
| 网关 | `api/v3/seedrealtime` |
| 视频帧 | 认（≤2 FPS） |
| 插话打断 | 会停（实测旧回复 0.7 s 内停住），且发显式 `response.canceled`，停止时刻按事件算 |
| 是否必须 commit | **不必须**：探针在「断流 + 带噪短片段」上见过 0/3 不出声，但场景线自主批 96 场里 64 场自己起轮；**fdb 一律不发** |

另两条口径也写进了配置表：

- `commit_after_input` **默认 `False`**（与场景线自主口径一致）。它有 `commit`，
  但那是「我方替它判停」：会把判停锚到输入结束，发晚了还会截断已在生成的回复。要复现打开它的
  批次必须显式传 `commit_after_input=True` 并开新 run 目录——这一项在续跑指纹里；打开后的首响
  提前是**我方**加速的结果，不能算作被测系统的能力。
- 下行音频块**不带 `response_id`**，段落归属只能按 `output_audio.started → .done`
  的到达顺序，且**第一段常常没有 `output_audio.done`**，要靠 `response.done` 收尾——
  只认 `.done` 会让那段的音频累加到下一段头上（实测 10.37 s 被算成 20.23 s）。

它的 `segments`（每段回复的开口时刻、音频时长、文本）单独落进 `run.json`，比 `events` 好读。

## 示例

```bash
# 冒烟：只摊平，不调模型
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut none --limit 2

# 真实双工：DashScope，带画面（默认就推帧，每条 case 都有 input.mp4，按 2 FPS 现抽）
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut dashscope_duplex --fps 2 --limit 1

# 纯音频对照：关掉推帧，与上一批的分数不可直接横比（同一模型两批输入不同）
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut dashscope_duplex --no-frames --limit 1

# 真实双工：MOSS moss-live-1.0
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut moss_live --limit 2

# 真实双工：豆包 Doubao-Seed-Realtime-1.0（认视频帧、服务端会主动打断）
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut doubao_duplex --limit 2

# 只跑 nontiming 那 91 份
python3 bench_cli.py fdb --case-spec data/cases/fdb --subset nontiming --limit 1

# 复用已有模型轨 + 出视频
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut existing \
    --existing-root output/fdb_prev_20261111_1200/001_cases --video
```

## 验收

无自动 GT 验收（FDB 的分数本来就是统计量，不是对错）。可行性靠两件事：
`test/capabilities/test_full_duplex_bench.py` 的合成音轨回归（判据本身正确）＋ 一次真实
端到端跑批的人工读数（延迟量级、重叠位置与听感一致）。

## 已知坑

- **服务端 VAD 默认会取消回复**。`turn_detection.interrupt_response` 不显式关掉时，用户每次
  开口都会取消正在生成的回复；27 s 素材里 5 次回复全被 `cancelled`，模型轨只剩碎块。这不是
  能力差，是配置把它掐了。omni / gpt 的 `run_duplex` 默认打开 `interrupt_response`；要纯生成对照时显式关。
- **模型轨长度 = 输入长度**。放完输入再收 8 s（`flush_s`，五家统一），多余音频丢弃并记 `dropped_s`。
  延长输出会让"用户在最后一秒说完"这类样本的延迟永远算不出来。
- **一律走 ffmpeg 解码音轨**：`wave` 模块读不了官方的 `pcm_f32le`，自采素材也有多种封装。
- **`--fps` 缺省时逐家解析**：`gemini_live` 默认 **1.0**（厂商文档写明服务端只按 1 FPS
  处理，再高也没用——按 2 推等于一半白付 video token），其余四家 **2.0**（豆包网关上限）。
  显式给 `--fps` 就五家都用它。**换它就会重跑**：`fps` 在 `_RESUME_KEYS` 与会话指纹里。
- **`--frames` 默认开，但只服务于"模型能不能看见"，不服务于判据**。判据全部在两条音轨上算，
  `--frames` 开与不开的时机分数口径相同、**但不是同一份输入**；要评画面理解请走
  `perception_bench`，那条线才有说话人/转写真值。
- **GPT Realtime 是推理型 agent，思考档位会改变首字延迟**。本家默认 `low`（服务端默认）；
  `--reasoning-effort minimal` 是延迟优先的一档。**它进了会话指纹**（`run.json.session.reasoning_effort`，
  不给时记 `provider_default` = 没下发）与 `_RESUME_KEYS`，所以换档会重跑已有的轨；
  跨批比较延迟前先核对这一项一致。
- **首响的时间花在哪，看 `run.json.audio_onsets`（五家都有）**。每轮首个非空音频块的到达戳
  到达戳 `[{response_id, at_s, bytes}]`：`response.created → output_item.added` 是服务端生成，
  `item_added → audio_onsets[].at_s` 是首包传输，`at_s → 模型轨起振` 是音频自带的起音静音。
  实测 8 次响应里首包传输只有 0.21–0.30 s，**大头与方差都在服务端生成那一段**（0.74–3.96 s，
  同输入同档位也能差 4 倍）。它是一次测量的属性，**不在会话指纹里**。
- **`--retry-underrun` 只治「服务端吐得比实时慢」，默认关闭**。判据是
  `run.json.playback.max_continuous_s >= 0.3 s`（与 `playback.unreliable()` 同一个阈值），
  **只看音频到达节奏、不看模型说了什么**——写成「答得不好就重跑」就成了挑样本。欠载只数**同一轮内、第一块音频之后**的中途空洞：首包等待（`lead_s` / `lead_max_s`）与
  整轮无音频的空取消轮（`empty_turns`）**不触发重跑**（前者是首响延迟，后者是判停行为，
  重跑改不了，还会把现象洗掉）。命中时同一场再跑一次，首跑的音轨与 `run.json` 拷进
  `_attempt1/`，`run.json.retry.history` 逐次记 `max_continuous_s` / `underrun_s` /
  `lead_s` / `lead_max_s` / `empty_turns` / `flush_s`。**读法分两路**：内容类指标读盘上那份
  （重跑后的），时序类指标（打断率 / 停口延迟 / 欠载时长）必须读 `_attempt1/` 与
  `retry.history`，否则慢尾被静默删掉。批次 `run.json.retry` 还给出「本批触发 N 场、恢复 M 场」。
- **重跑那一次把 `flush_s` 放大到 20 s，首跑仍按该家默认**。8 s 窗口会把「起轮晚」「一轮说
  18 s」的场次硬切在 `total_ticks = input_s + flush_s` 上，连 `generation_complete` 都不来
  （实测 `dq_003`）。**不全局提**：窗口一变，`underrun_s` 的统计区间跟着变、`dropped_s` 每场
  凭空多一截（现在它已约等于 `flush_s`），且 `flush_s` 在 `_RESUME_KEYS` 里，一改就是整批重跑。
  `retry.history[].flush_s` 逐次记着，`None` = 那次没显式指定；重跑过的产物在续跑时按它自己的
  窗口比指纹，不会每次续跑都重来。
- **带画面的自家素材不是九个音频子集**。`data/cases/fdb/` 按 `subset` 分成 `timing`（563 场）
  与 `nontiming`（91 场，默认不装载，要显式 `--subset nontiming`），`--subset` 要按这两个
  名字过滤；目录按 case_id 前缀分（`dq/` / `st/` / `ch/` / `et/` / `vc/`），不按指标口径分。
  `annotation.json` 只有人工金标的窗口（`schema_version 2`，对象数组、无 case 级 `task`）——
  口径由每个窗口的 `kind` 决定，报告按窗口类型出表。
