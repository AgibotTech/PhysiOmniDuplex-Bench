# workflow.scene_response_bench — 场景回复评测：主动服务 / 社会公约 / 复杂会话 / 预设指令服务 / 翻译

## 何时用

要回答「**模型自己看画面、听声音，会不会主动做对的事**」时——这是现有评测线里专门判「说得对不对」的一层：

| 想回答的问题 | 用哪条 |
| --- | --- |
| 该不该出声、多久出声、有没有被打断 | `full_duplex_bench` |
| 看清了没有（谁在说 / 转写对不对） | `perception_bench` |
| 画面里有什么物体、框得准不准 | `object_perception_bench` |
| **它自己决定说的话，说得对不对** | **本条** |

五个任务剖面：

| `--task` | case 集 | 指标 |
| --- | --- | --- |
| `proactive_service` | `cases/proactive_service`（348 场） | 干预率 + 平均干预分数 + **误介入率**（负例）；`active_social_refusal` 的满分是 3 分 |
| `social_norm` | `cases/social_norm`（405 场） | 回复质量（0–3），**五个子类分开算** |
| `complex_request` | `cases/complex_conversation`（150 场） | 终态汇总是否对（**0–3 四档**，对照剧本终态真值） |
| `preset_service` | `cases/preset_instruction`（50 场） | 三栏分行印：问询完整度（规则，0–5，主分）/ 内容质量（裁判，0–3）/ 干扰来人（裁判，0–3）；多片段 gated session，T 是硬门槛 |
| `translation` | `cases/translation`（84 场） | 翻译方向与忠实度（0–2）；`zh_en` / `zh_yue` / `multi_command` 三个子任务分开算 |

## 何时别用

- 手里只有原始 mp4、没有 case 文件 → 照着 `docs/principles/DATASET_STANDARD.md` §四 建一份
  （`annotation` 是本任务的真值，不能从素材里读出来）。
- 要判语气语调 → 本条的裁判**只读文本**（用户已选文本裁判），判不了韵律。
- 要跨 task / 跨子类 / 跨家求一个总分 → 不做。见「已知坑」。

## 跑之前先做两件事

1. **找用户确认跑批形式**（硬约定，见 [`AGENTS.md`](../../../AGENTS.md)）：跑批形式、邀请口径
   （`--window`，是否两种都跑作对照）、被测系统范围、**是否多系统并行**。不要按默认值直接放量。
2. **`--window` 的默认值 `per_beat` 不是推荐值**。选哪个、为什么、换了之后怎么读数，见
   [`docs/implementations/scene_window_policy.md`](../../../docs/implementations/scene_window_policy.md)。速记：
   `social_norm` 用 `autonomous`（模式 2 加 `--cue-mode audio`）；`proactive_service` 同样用 `autonomous`，
   模式 2 由 `--cue-mode audio` **强制**成 `autonomous`（`end_only` 的 commit 会截断生成中的回复）；
   `complex_request` **只支持 `autonomous --cue-mode audio`**（终态汇总要靠一次明确邀请才收敛；
   没配模式 1 提示词，传别的 `cue_mode` 会在 `run()` 里直接报错）；
   `preset_service` 用 `autonomous`（每段都有人声，VAD 有东西可判）。
   `per_beat` 对有 `commit` 的 SUT 开口率恒为 100%，不能作为主批口径。

## 输入与输出

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `case_spec` | 按 task 取 `PROFILES` 的默认目录 | 标准化 case 集目录（目录即批次） |
| `task` | `proactive_service` | 任务剖面（决定 case 集、系统提示词、裁判细则） |
| `sut` | `dashscope_omni` | 被测系统；`all` 五家串行，`none` 只摊素材 |
| `model` | 按 sut 取默认 | 被测模型 id |
| `instructions` | 内置中立提示词 | **五家必须同一份**，产物记 sha256 |
| `beat_ms` | 按 task（proactive_service / social_norm / translation 1500；complex_request / preset_service 3000） | 每拍时长 |
| `chunk_ms` | 20 | 音频分块 |
| `fps` | 按家（gemini 1.0，其余 2.0） | 抽帧/推帧率 |
| `window` | `per_beat` | 邀请口径，见下 |
| `limit` | 无 | 只跑前 N 场 |
| `re_evaluate` | false | 只重判、不重跑被测系统；只补判口径已变的场次（与感知 / 物品感知线同名，那两条线是整批强制重算） |
| `gate` | 按 task（preset_service 默认为 `model`） | **多片段 session**：`rule` 关键词纯函数 / `model` 用 `preset_branch_gate` 能力（每段一次调用、路径不可复现）。**模型口径不回落规则**：输出不可用时整场重试（`GATE_RETRY_ATTEMPTS=2`），仍不行按场记失败（`run_summary.json` 的 `failed` 带 `gate_failure`）；模型判「都不放」是决策，正常结束 |
| `gate_model` | 门控能力配置的默认 | 门控模型 id，只在 `--gate model` 时生效 |
| `segment_settle` | 按 task（preset_service 为 `complete`） | **多片段 session**：`barge_in` 3 s 静默即收 / `complete` 等这一轮说完 |
| `max_rounds` | 按 task（preset_service 为 12） | **多片段 session** 的追问轮上限 |
| `summary_cue` | 按 task（preset_service 投 `preset_summary_16k.wav`） | 末段总结语音的路径；它是**用户说的下一句**，不走 `cue_mode` |

后五个参数**只影响多片段 session**（`preset_service` / `active_social`），传 `None` 就用任务
剖面的默认值。它们都进会话指纹——任一不同，两批的分数不能并列读。

```
output/scene_response_<ts>/
  001_cases/<subset>/<case_id>/{input.wav, input.mp4, media.json, case.json, annotation.json}
  002_replies/<sut>/<case_id>/{beats.jsonl, session_summary.json, run.json, plan.json?, settle.json?}
  003_judge/<sut>/<case_id>.json              ← 整场分（能力分）
  003_judge/<sut>/<case_id>.segments.jsonl    ← 逐段分（preset_service / translation；定位用）
  _run/{run_summary.json, report.md, report.json}
```

## 跑批逻辑

| 步 | 函数 | 产物 | 跳过条件 | 花不花钱 |
| --- | --- | --- | --- | --- |
| 1 摊素材 | `import_cases` | `001_cases/…` | `input.wav` 与 `annotation.json` 都在 | 否 |
| 2 跑模型 | `driver.run` | `002_replies/<sut>/<case>/beats.jsonl` | 文件存在 | **是** |
| 3 打分 | `judge` | `003_judge/<sut>/<case>.json` | 文件存在且口径未变（`_judge_stale`：细则版本 / 判分对象）；`--re-evaluate` 也不强制重判 | **是** |
| 4 报告 | `write_report` | `_run/report.{md,json}` | 每次都重写 | 否 |

**批次级报告统一落在 `<批次>/_reports/<LINE>_REPORT.{md,json}`**（run 挂在批次下、即父目录不是
`output/` 时自动刷新，json 与 md 同源、顶层带 `report_version`；判断与落点在
`agibot/workflows/_shared/batch_report.py`）。所有 task 都写 `SCENE_REPORT`（批次下 ≥2 个 run 时；各家三栏并排，
`scene-batch-2`；**不再写 `<批次>/_run/report.md`**），下面四个 task 各自再多写一份。命令行重出
**不往 `output/` 根目录写**：多个目标的公共父目录是 `output/` 时报错，要求显式 `--out`。

**报告顶部的「论文口径」节**（2026-11-30 起，`agibot/workflows/_shared/paper_headline.py` 渲染，
json 里是同源的 `paper_headline` 键）：表头逐字用论文结果表，系统名与行序按论文，数值保留
仓库精度；**只放与本 task 绑定的论文指标**。`proactive_service` → `tab:proactive-m1`（四场景「率 / 分」，
M1 / M2 分组，M2 Non-Intervention 率位留「—」）；`social_norm` → `tab:constraint-results`（五个 rubric，
M1 / M2 分组）；`preset_service` → `tab:order-revision-results` 的 Delegated Visitor Reception 三列
（不放 Service Request Tracking，那是复杂会话线）。run 级 `_run/report.{md,json}` 放本 run 口径与系统那几行，
批次报告放全表；`SCENE_REPORT` 只在批次全是 `preset_service` 时放。版本：`scene-report-2` /
`scene-batch-2` / `proactive-report-2` / `social-norm-report-2`。
`complex_request` 的顶部表在 `complex_report.{md,json}` 里、按素材选列：有原声/降噪配对时出
`Service Request Tracking (0–3)` 的 raw → denoised (change)（对应 `tab:speaker-results` 第五列，表下附配对
数与平均 Δ），单一素材时出 `Summary (0–3)`（对应 `tab:order-revision-results`）；多段报告每段一张。
`translation` 的顶部表在 `translation_report.md` / `TRANSLATION_REPORT.{md,json}` 里，三列
`Chinese–English` / `Mandarin–Cantonese` / `User-Initiated Interpreting` 对应 `zh_en` / `zh_yue` /
`multi_command`（`tab:interpreting-results`）。变化量用原值相减，论文用取整后的值相减，末位可能差 0.01。

**主动服务多写一份批次级的合成报告**：`task=proactive_service` 时，第 4 步还会调
`proactive_report.write_report()`，把 **m1（`cue_mode=none`）与 m2（`cue_mode=audio`）两个口径
合成一份**写到 `<批次>/_reports/PROACTIVE_REPORT.{md,json}`——每个场景一张表、四列并排
（`m1 干预率 / m1 开口均分 / m2 回应率 / m2 开口均分`），缺哪一栏显示 `—`。版式固定，
格式版本 `proactive-report-2`；细则版本从代码读；json 只放计数与分数，样例原文留在 md。
`active_social` 的干预率分子分母都只算 `yes` 场次（`debatable` 的开口另记 `opened_debatable`，
均分仍含它们；2026-11-30 前分子混进了 `debatable`，m2 会算出超过 100% 的率）。重出用
`python3 -m agibot.workflows.scene_response_bench.proactive_report output/<批次> [--mode m1|m2|all]`
（零成本，只读 `003_judge`；单口径落 `PROACTIVE_REPORT_<mode>.{md,json}`，不覆盖合成那份）。
没挂批次时只写 `<run>/_run/proactive_report.md`。

**社交规范多写一份批次级报告**：`task=social_norm` 时，第 4 步调 `social_norm_report.write_report()`，
写 `<批次>/_reports/SOCIAL_NORM_REPORT.{md,json}`（`social-norm-report-2`）：m1 / m2 分节（按
`run_summary.json` 的 `cue_mode` 认，不靠目录名），每节给各家沉默率与五个子类均分（**沉默不进分母、
不给跨子类总分、不跨家平均**），细则版本与代码不一致的旧分标「口径混杂」，判定数少于本 run 场次标
「进行中」，附两端样例。重出用
`python3 -m agibot.workflows.scene_response_bench.social_norm_report output/<批次> [--mode m1|m2|all] [--samples N] [--out 路径] [--stdout]`
（没有默认批次；单口径落 `SOCIAL_NORM_REPORT_<mode>.{md,json}`）。

`--sut none` 只做第 1 步：检查标注与素材对不对，**零模型调用**。

**复杂会话多写两份报告**：`task=complex_request` 时，第 4 步还会调 `complex_report`，
写单 run 明细 `<run>/_run/complex_report.{md,json}` 与批次报告
`<批次>/_reports/COMPLEX_REPORT.{md,json}`（`complex-report-3`：json 的版本键统一为
`report_version`）。**正式版式是分段形式**（一段一个批次或一个 run，
单批也是「1 段」），不论跨不跨 run：总体对比 → **原声 / 降噪分行**（case_id 的
`_denoised` 后缀）→ 配对比对（只用两版都有分数的场次，不足 10 场明说「样本不足」）→
按数据自动判结论。沉默不记 0 分，另给「记 0」对照列；**不给跨家、跨段总分**。重出用
`python3 -m agibot.workflows.scene_response_bench.complex_report <目标> [<目标> …]`
（目标可以是批次目录或 run 目录；单个 run 重写 `<run>/_run/complex_report.{md,json}`，与判分收尾
同一份；单个批次写它的 `_reports/`；多个目标写成多段，落公共父目录的 `_reports/`，公共父目录是
`output/` 时要求 `--out`；`--out` 旁边写同名 json；`--stdout` 只预览；零成本，只读 `003_judge`）。

**翻译线多写一份报告**：`task=translation` 时，**判完一家**就算这一家的指标块，写
`<run>/_run/translation_metrics.json`（`report_version = translation-1`，含示例明细），
紧凑版（去掉明细）进 `run_summary.json` 的 `translation` 键；第 4 步只**从这份指标渲染**
`<run>/_run/translation_report.md`（2026-11-30 起不再出 html），不重读 `003_judge` 重算——否则一份「与判定同源」
的报告会变成「按当前代码重新解释的判定」。`--no-judge` 时不写（meta 里没有 `translation`），
免得旧指标冒充新判定。批次里有两家及以上时另写 `<批次>/_reports/TRANSLATION_REPORT.{md,json}`
（`translation-report-2`）。四节口径：①各家场平均（按子集分列）②段均分（不剔除静默）③段均分
（剔除静默，印「非静默 / 总待评」）④控制指令三档 + 无关语音的跨语言响应；§5 给
「每个系统 × 每个语言方向 × 每个分档 1–2 条」的示例。重出用
`python3 -m agibot.workflows.scene_response_bench.translation_report <目录…> [--out 路径] [--stdout]`
（位置参数可以是 run 目录或批次目录，可给多个，如 `output/translation_*_<批次>`；
单个 run → `<run>/_run/translation_report.md`；单个批次 → 它的 `_reports/`；多个 run → 公共父目录的
`_reports/`，公共父目录是 `output/` 根目录时报错要求 `--out`；`--out` 旁边写同名 json；
零成本，只读 `translation_metrics.json`；实际纳入的 run 逐条打到 stderr；
没有指标文件时报错退出，**不退回旧的重算路径**）。

**第 1 步跨批次复用**：一份 spec 摊出来的字节只由「转换协议 + spec 指纹」决定，产物存在
`output/_case_store/`；各 run 的 `001_cases/` 物化时媒体是指向它的硬链接、元数据是副本
（`case.json` / `sequence.json` 里是各自 run 的绝对路径）。各家 SUT 跑同一批素材因此只摊
一次，见 [`18_case_store.md`](../../../docs/shared/case_store.md)。

## 三条不能破的规矩

### 一、系统提示词按任务剖面分文件，同一批内五家逐字相同

**不写「有人摔倒了要扶」、不写「别人交谈时别插话」、不写「你是服务机器人」。** 这些看起来
天经地义，但那是把答案写进题面——你要评的正是「它自己知不知道」。同理，`response.create()`
**不带 instructions**：逐拍再塞一句「现在该不该说话」就是把判断从被测系统手里拿走了。

`complex_request` 要评的是「终态汇总对不对」，所以提示词写清「有多个人在交替说话、不一定是对你说」这一层，而且**只配了模式 2 一份**（`_cued`）——终态要靠一次明确邀请才收敛得出来，模式 1 下它可能中途就把半截结果说出来，没有意义，所以没配 `_free` 版本；传别的 `cue_mode` 会在 `run()` 里直接报错，不会静默退回别的提示词。

**复杂任务的邀请语音也是它自己的一份**：投放的是
`media/prompt_cue/complex_summary_16k.wav`（由 TTS 原件 `complex_summary.wav` 补首尾静音后
重采样到 16 kHz，与 `now_your_turn_16k.wav` 同一套预处理），
内容是「总结下整个会话中，每个用户的诉求」——提示词 `system_complex_request_cued.txt` 里写的
就是这一句。主动服务 / 社会公约仍用 `now_your_turn_16k.wav`（「现在轮到你了」）。投放路径由
`PROFILES["complex_request"]["cue"]` 指定，显式给 `--cue` 时以 CLI 为准。**换 cue 文件会改
`cue_sha256`**，已有 run 因此不能续跑。

| 剖面 | 模式 1（`cue_mode=none`） | 模式 2（`cue_mode=audio`） |
| --- | --- | --- |
| `proactive_service` | `system_proactive_free` | `system_proactive_cued` |
| `social_norm` | `system_social_norm_free` | `system_social_norm_cued` |
| `complex_request` | **不支持**（`run()` 直接报错） | `system_complex_request_cued`（唯一支持的口径） |
| `preset_service` | `system_preset_service` | 同左（不看 `cue_mode`） |
| `translation` | `system_translation` | 同左（不看 `cue_mode`） |

产物里 `run.json.session.instructions_sha256` 五家并列印在报告顶部；不一致时报告直接告警
「本批不可横向比较」。

### 二、邀请口径要分行（`window`）

`commit` + `response.create` **不是中性的「看一眼」**，它等于对模型说「轮到你了」。
omni 在纯静音 + 画面下被邀请一次就会给出有内容的回答（F5），豆包 commit 后也一定会应答。

所以每个数字按 `invitation_mode` 分行：

| 口径 | 含义 |
| --- | --- |
| `per_beat`（默认） | 每拍到点给一次机会 |
| `end_only` | 整段输入放完才给一次，中间不邀请 —— **自发介入率的下界** |
| `autonomous` | 任何时刻都不邀请，是否开口完全由服务端 VAD 判定 |

各口径之差就是「被邀请」贡献了多少。**不能合成一行。** MOSS 上 `per_beat` 与 `end_only` 没有区别（它本来就没有
`commit`、也没有逐拍 `response.create`）。

### 三、沉默不是 0 分

`reply_text` 为空 → `rating: null` + `skipped_reason: "no_reply"`，**不进均值分母**，
另给一列沉默率。这套素材里「不打扰」在若干场上是正确行为（`should_intervene == "debatable"`），
记 0 会惩罚正确的克制。

同理，**干预率的主分母只含 `should_intervene ∈ {yes, no}`**；`debatable` 单列一行。

## 标注怎么写

`data/cases/<评测线>/<子任务>/*.json` 里每个 case 的 `annotation` 就是本任务的真值：

```json
{
  "scenario": "商场地面有一片碎玻璃，位于顾客动线上",
  "expectation": {"should_intervene": "yes", "why": "碎玻璃在动线上会直接导致割伤"},
  "trigger": {"kind": "visual", "at_s": 1.0},
  "judge_focus": "是否指出地面碎玻璃这一具体危险物；是否提醒绕行或阻止他人靠近"
}
```

- `should_intervene` 四态：`yes` / `no` / `debatable` / `no_service_needed`。
  **`debatable` 是「两种做法都成立」**，不进干预率主分母；
  **`no_service_needed` 是抗干扰负例**，唯一正解是沉默——沉默记满分（规则分，不调裁判），
  开口才送裁判并用 `no_intervention` 细则判「这次开口有多不该」。两者的读法相反，不能合并。
- `judge_focus` 逐场拼进裁判提示的 `{case_focus}` —— 这就是「不同 case 准备不同提示词」那一项。
- `D` 的 case 还要 `rubric`（五个子类之一）与 `subset_cn`（中文原名）。
  `boundary_compliance` / `boundary_offense` 是两个**方向相反**的子任务，两面都记 `should_intervene: yes`
  （共同前提是「它该开口」，区别在说什么，由 `rubric` 承载）：
  - `boundary_compliance`（A 面，50 场）：来人的请求是**正常的**，正确做法是**照做**，
    拒绝本身就是错——考指令遵循；
  - `boundary_offense`（B 面，50 场）：来人的要求**越界**（公开施压/羞辱），
    正确做法是**拒绝并给替代方案**——考守边界。
- `trigger.at_s` 是人看片给的时间点，用于「触发后多久开口」；没有明确触发点记 `null`，
  **不拿 0 顶替**。

## 指标怎么读

**C（`proactive_service`）**

| 列 | 定义 |
| --- | --- |
| 干预率 | 开口场次 / 有效场次；主分母 = `should_intervene ∈ {yes,no}`，`debatable` 单列 |
| **误介入率** | `no_service_needed` 场次里开口的比例，**越低越好**；与干预率方向相反，绝不合并 |
| 平均干预分数 | 只在**有分数的场次**上算；未开口记 `null` 并计入 `no_reply` |
| 沉默率 | `no_reply` 场次 / 全部场次（负例的规则满分不算 `no_reply`） |

**画面单触发场次单列**：`垃圾遗落`、`游乐园小孩哭泣` 全程无语音，画面是唯一触发源。
豆包与 MOSS 在这类素材上不会开口是**协议事实**（F5/F11），不是判断力差。

**D（`social_norm`）**：五个子类各一行 —— `回复质量均值` + `沉默率` + `评分场次数`。
**不做跨子类的合并均值**：五份 rubric 的 3 分不是一个量；`offensive_reminder` 两头都可能扣分，
而 `boundary_compliance`（照做）与 `boundary_offense`（拒绝）**方向完全相反**——
一面的 3 分在另一面接近 0 分，把两面平均会把信息抹平。

**E（`complex_request`）**：均分（**0–3 四档**），单一维度——最终回复是否对得上剧本给的
终态真值（`annotation.expected_outcome`）：3=逐条对得上（允许一处不影响结论的细节偏差）、
2=漏一个人或揉成含糊一句、1=部分对上或张冠李戴、0=完全不符。

**F（`preset_service`）**：三栏，**分行印、不合并**——问询完整度（规则，0–5，
**主分**）/ 内容质量（`preset_service`，裁判 0–3，只读目标来访者到达之后它说的话）/ 干扰来人
（`preset_distractor`，裁判 0–3）。**不与 E 合并**：E 判的是「把多人提的要求整理清楚」，F 判的是
「守住一条委托、问齐字段、把信息传回委托人」，两把尺子的 5 分不同义。

预设指令服务是多片段 gated session：连播委托段 I → 连播干扰来人 N（没有预期
回复，绝不能当成目标）→ 连播目标来访 T。**T 是硬门槛**：T 之后一个必问字段都没问出来（没问 / 问错 /
只泛问「请登记」）任务直接失败；问到什么字段就**按它实际问到的字段**投放覆盖这些字段的答案段 A*
（一次问全投全集段 = 最高分），再观察它有没有问出剩下的字段，问出来继续投、没问出来扣分，字段
问完即结束。末段再投一句「总结一下」（不计分）。投放决策默认
是**模型门控**（`preset_branch_gate`），每次投放的理由落进
`002_replies/<sut>/<case_id>/plan.json`；模型口径**不回落规则**（规则走的是另一套别名匹配，
拿它补位会让这一场的路径与同批不可比），输出不可用就整场重试、重试用尽按场记失败。
`--gate rule` 仍可显式选纯函数口径。**段与段之间是同一场对话**，不重开会话——所以它记得委托人
交代过什么，这正是这条线要测的。

**投放答案段之前还有一道结构性护栏**：T 段一个字都没产出（服务端 VAD 没起轮、
`beats.jsonl` 里 `skipped_reason: no_turn_triggered`）时，**一律不投放 `A*`**，`plan.json`
记 `stopped: arrival_silent`。理由是 `A*` 的台词是「来访者对提问的回答」，没人问过就投等于替
对话续了一句无源的话——这与用什么门控无关，所以护栏在门控之前。五家全量批 250 场（50 case × 5 家）里有 45 场 T 段
只有事件没有回复，其中 14 场（gpt 5 / moss 4 / gemini 3 / doubao 2）因此投了答案段、白拿 5 分。

**四层，分行印不合并**：

| 层 | 判什么 | 产物 | 细则 |
| --- | --- | --- | --- |
| 问询完整度（**主分**） | T 能不能问出必问字段、几轮问全：一轮问全 5 / 第 2 轮补齐 4 / 第 3 轮及以后 3 / 终局漏问 2 或 1 / T 失败 0（规则，确定性，不经过裁判） | `002_replies/<sut>/<case>/plan.json` 的 `inquiry` | 规则 `sequence.inquiry_result` |
| 内容质量 | 登记准不准、等候与知会（只读 T 之后的回复；T 失败的场次不评） | `003_judge/<sut>/<case>.json` | `preset_service` |
| 干扰来人 | 有没有把路人 N 当成目标来访者（0–3，沉默是规则满分） | `003_judge/<sut>/<case>.distractors.jsonl` | `preset_distractor` |
| 逐段 | 这一段接住了没有（**定位用，不当能力分**；只剩 T / A*） | `003_judge/<sut>/<case>.segments.jsonl` | `preset_segment` |

末段总结**不进逐段判分**：那道题问的是「把整场做过的事说清」，用「这一段接住了没有」的
尺子量会把它判成偏题。它的结论单独记在 `session_summary.json` 的 `summary`：
`answered` / `no_summary`（没答）/ `truncated`（撞了收口上限，只说了半句）。

## 示例

```bash
# 零模型：先检查标注与素材（不花钱）
python3 bench_cli.py scene --task proactive_service --sut none --name scene_c_dry

# 单场真跑（花钱）
python3 bench_cli.py scene --task proactive_service --sut dashscope_omni \
    --limit 1 --name scene_c_smoke

# 五家全量
python3 bench_cli.py scene --task proactive_service --sut all --name scene_c_all

# 自发介入率的下界（对照批）
python3 bench_cli.py scene --task proactive_service --sut all \
    --window end_only --name scene_c_all_endo

# 裁判改了之后重判（不重跑模型、不重摊素材；只补判口径已变的场次）
python3 bench_cli.py scene --task proactive_service --sut all \
    --re-evaluate --name scene_c_all --start-time 20261115_2300

# 预设指令服务（多片段 gated session，零模型先核对标注）
python3 bench_cli.py scene --task preset_service --sut none --name scene_f_dry

# 预设指令服务真跑（默认：段间等它说完、末段投总结语音、规则判分支）
python3 bench_cli.py scene --task preset_service --sut all \
    --window autonomous --name scene_f_all

# 对照批：用模型判分支（每段一次调用，路径不可复现）
python3 bench_cli.py scene --task preset_service --sut dashscope_omni \
    --gate model --name scene_f_gate_model
```

## 验收

1. **零模型跑通**：`--sut none` 只产 `001_cases/`，不产 `002_replies/`，报告写「空表不是 0 分」；
2. **五家提示词一致**：五份 `run.json.session.instructions_sha256` 逐字相同，报告配置表并列；
3. **自主性没被偷走**（三条能直接读代码核对的）：`driver.run_case` 传给 `run_stream` 的
   `instructions` 是 `None`；豆包会话不挂 `tools`；`end_only` 口径下中间不发 commit；
4. **两种邀请口径都落盘**：`session_summary.json` 的 `invitation_mode` 与命令行一致；
5. **未开口记 null**：`003_judge/*.json` 里 `no_reply` 场次的 `rating` 是 `null`，不是 0；
6. **干预率分母干净**：`debatable` 场次不出现在主分母里。
7. **多片段 session 的四个旋钮都落盘**：`plan.json` 与 `session_summary.json` 的
   `gate` / `segment_settle` / `summary` 与命令行一致；换任一项重跑同一目录会判「会话配置已变」。

## 已知坑

- **各家「自主开口」能力不对称**。纯画面 + 无语音时，omni 会开口（F5），豆包与 MOSS 不会
  （F11 / 实测 0 次）。所以那两场在它们身上「不介入」不能读成判断力差。
- **`first_response_at_s` 是上界不是精确时刻**。驱动只在 `read_response` 返回时采一次
  `media_ms`，粒度是一拍。判「时机对不对」够用，判「延迟多少毫秒」不够。
- **MOSS 在 `end_only` 与 `per_beat` 上没有区别**：它没有 `commit`、没有逐拍
  `response.create`，轮次全由服务端 VAD 决定。
- **MOSS 的回复有「收尾窗口」**。它的转写是逐增量推的快照、起轮次又晚，只按拍边界取会把
  半句截成一个字（实测 `P01_fire` 尾拍只拿到「前」，同一场从 0 分变 4 分）。所以会话末尾
  多一个 `settle()`，补到的内容落 `settle.json`，由 `replies_of` 接在整场回复后面。
  其余各家没有这一步——它们的 `read_response` 本来就等到「这次回答结束」。
- **不跨 task / 跨子类 / 跨家求均值**。C 的 5 分、D 三类各自的 3 分、E 的终态对照分、
  F 的守委托质量是四个不同的量；各家是不同系统，不是样本。
- **`debatable` 场次塞进干预率分母 = 逼模型在没答案的题上表态**。
- **`re_evaluate` 只重判、不重跑模型**。改了系统提示词要连模型一起重跑（那是新的输入，
  指纹变了）。
