# 场景回复评测 · 操作手册

> 链路实现与各剖面提示词以 `agibot/workflows/scene_response_bench/SKILL.md` 与
> `capability.json` 为准；通用流程见 [`common.md`](common.md)。

## 入口

```bash
python3 bench_cli.py scene --task social_norm --sut all --window autonomous
```

## 任务剖面

| `--task` | case 目录 | 主批口径 |
| --- | --- | --- |
| `proactive_service` | `data/cases/proactive_service` | 模式 1 `autonomous`（事实基线）+ 模式 2（`--cue-mode audio`，主批） |
| `social_norm` | `data/cases/social_norm` | `autonomous`（模式 1）+ `--cue-mode audio`（模式 2） |
| `complex_request` | `data/cases/complex_conversation` | 模式 2（`--cue-mode audio`，window 强制 `autonomous`） |
| `preset_service` | `data/cases/preset_instruction` | `autonomous` |
| `translation` | `data/cases/translation` | `autonomous` |

**`--window` 的代码默认值是 `per_beat`，默认值不等于推荐值。** 正式批不要照抄默认值。

## 邀请口径怎么选（`--window`）

**评测目标是「各系统实际会话的能力」，不是「靠请求方式把分数抬上去」。** 按这个前提，
`autonomous` 是唯一不抬高效果的口径：它不发 `commit` / `response.create`，是否开口完全由服务端
VAD 判定。但只有 D（社会公约）与 F（预设指令服务）可以直接把它当主批；C（主动服务）在纯
`autonomous` 下会退化成测 VAD（素材只有纯视觉触发，没有语音可判）。

**模式 2（`--cue-mode audio`）对所有剖面一律强制 `autonomous`**（`run.CUE_WINDOW`）：
`end_only` 那条我方 `commit` 落在模型自己起轮之后 0.12–0.61 s，落进生成中间、截断回复。
这条与「哪个任务用哪个主批口径」是两层事，不冲突。

| 任务 | 主批口径 | 对照批 | 依据 |
| --- | --- | --- | --- |
| C `proactive_service` | 模式 1 `autonomous`（事实基线）+ 模式 2 `autonomous --cue-mode audio`（主批） | `end_only` / `per_beat` | 纯视觉触发，模式 1 下 VAD 无语音可判；模式 2 由 cue 邀请，测条件正确率 |
| D `social_norm` | `autonomous`（模式 1）+ `autonomous` + cue（模式 2） | `per_beat` | 语音触发；两种模式测两个不同的量，必须分行读 |
| E `complex_request` | 模式 2 `autonomous --cue-mode audio` | `end_only` / `per_beat` | 早期 `end_only` 结论作对照；不是「`autonomous` 会破坏门控」——多段 session 在 `autonomous` 下照常推进 5–8 段 |
| F `preset_service` | `autonomous` | `end_only`（未评估） | 每一段都有人声（委托 / 干扰来人 / 目标来访 / 答案 / 收尾），服务端 VAD 有东西可判 |
| `translation` | `autonomous` | — | 不看 `cue_mode`（提示词 `system_translation`） |

**为什么 F 也是 `autonomous`**：它的每一段都有人声，服务端 VAD 有东西可判——与 D 相同。
`end_only` 那条我方 `commit` 在主动服务上实测有害（迟到、截断生成中的回复），F 每段都有人声，
被截的概率只会更高。

**给建议，不要替用户决定**：这是 CLAUDE.md 四项确认里的第 2 项，矩阵只用来把选项摊开。

## 换口径之后怎么读数

1. **沉默不是 0 分，也不是缺失。** 模式 1 下沉默是该次跑批的结果（`rating: null` +
   `skipped_reason: no_reply`，不进均值分母），报告里「平均分」要与「开口数 / 总场次」并列，
   否则会把沉默读成缺席。**唯一例外是 `no_service_needed` 负例**：沉默记满分（规则分，不调裁判）。
2. **平均分不跨口径可比。** `per_beat` 的数是「被追问 N 次之后说什么」，`autonomous` 的数是
   「自己起轮时说一句」，是两个量；报告顶部要写明。
3. **纯视觉触发的沉默要分两类**：「该说却没说」与「正确做法是沉默」（负例）不能混在一层，
   混了会把判断力差读成正确克制。
4. **模式 1 与模式 2 不可比。** 两个不同的量，且用**不同的系统提示词**
   （`system_proactive_{free,cued}` / `system_social_norm_{free,cued}`，见
   `SKILL.md` 的剖面表）；做「模式 2 比模式 1 提升 X 分」这种陈述是错的。
5. **模式 2 没有时机指标**：首字时延、抢话/错过、时机误差全部作废——开口时刻恒在 cue 之后。
6. **满分不一样，绝不合并求均值**：`proactive_service` / `proactive_service_cued` /
   `no_intervention` / `active_social_refusal` / `no_intervention_cued` 都是 3 分制，但方向不同
   （`active_social_refusal` 说得越少越好）。看到 `active_social_refusal` 均值 2.8 不是「不及格」。
7. **`no_intervention` 在模式 2 下换细则**（`run.CUE_RUBRIC_SWAP` → `no_intervention_cued`）：
   沉默不再是正确克制（我方明确问了），记 `no_reply` 而不是规则满分，按「不必要开口率」读。
8. **cue 的边界是「话音结束」，不是 cue 起点**（`cue-3`）：取 `cue 总长 − 0.95 s`
   （`CUE_TAIL_SILENCE_S`），不靠能量检测。cue 播放期间吐出的文本是在回答现场，不可能是在
   回应邀请，进 `cue_window.pre_cue_text`、不计分。`cue_window_version` 不一致的判定会被
   `--re-evaluate` 重判。
9. **判分对象看产物的 `judge_scope` 与 `judged_object`**：`whole` 与 `turn` 不可比，不是靠
   `rubric_version` 区分；`whole` 内部按细则取不同对象（正例判第一次响应 / cue 后全部响应，
   拒绝段判最后一次，负例判整场并以最差一次为准）。引用某个具体场次的分数时必须说明用的是哪个。

**已知缺口**：没有视觉触发通道（C 想测「看见危险主动预警」，四家在 `autonomous` 下都测不到）；
D 与 C 的全量 `autonomous` 从未跑过，现有结论只来自回归集。

## 关键参数

| 参数 | 说明 |
| --- | --- |
| `--task` | 见上表（默认 `proactive_service`） |
| `--window` | `per_beat` / `end_only` / `autonomous` |
| `--cue-mode` | 模式 2（语音问询）：`audio` |
| `--cue` | cue 音频路径（默认 `media/prompt_cue/now_your_turn_16k.wav`） |
| `--regression-set` | 只跑固定回归集 |
| `--re-evaluate` | 只重判，不重跑 SUT（只补判口径已变的场次；旧名 `--re-judge` 已删） |
| `--no-judge` | 只跑 SUT，不判分 |
| `--exclude-ids` | 排除坏素材 |
| `--gate` / `--gate-model` | 预设指令的分支门控；默认 `model`（预设指令线），`--gate rule` 是零成本对照 |
| `--segment-settle` / `--max-rounds` / `--summary-cue` | 预设指令的段间收口与末段总结 |

## 零成本核对

```bash
python3 bench_cli.py scene --task <task> --sut none --limit 2
```

## 产物

```
001_cases/<subset>/<case_id>/
002_replies/<sut>/<case_id>/{run.json,beats.jsonl,cue_window.json,session_summary.json,settle.json,raw_events.jsonl}
003_judge/<sut>/<case_id>.json
003_judge/<sut>/<case_id>.segments.jsonl      # 预设指令逐段
003_judge/<sut>/<case_id>.distractors.jsonl  # 预设指令干扰来人
_run/report.{md,json}
<批次>/_reports/SCENE_REPORT.{md,json}       # 挂在批次下且 ≥2 个 run 时自动刷新（所有 task）
<批次>/_reports/{PROACTIVE,SOCIAL_NORM,COMPLEX,TRANSLATION}_REPORT.{md,json}   # 对应 task 自动刷新
```

报告重出（零成本，只读已有判定）：`python3 -m agibot.workflows.scene_response_bench.<proactive_report|social_norm_report|complex_report|translation_report> ...`；
多目标的公共父目录是 `output/` 根目录时必须给 `--out`，不往根目录写。

## 注意

- 沉默是 `rating: null`，不是 0 分（唯一例外是 `no_intervention` 负例）。
- 模式 1（无 cue）与模式 2（有 cue）用了不同提示词与分母，不能直接比。
- 换 SUT 或改提示词要开新 run 目录。
