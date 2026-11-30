# preset_branch_gate — 预设指令服务的分支决策

## 何时用

跑多片段 gated session（预设指令服务）时，要决定**下一步放哪一段视频**。每一段代表「对方又
说了什么」，放哪一段取决于被测系统刚才问了什么、安排了什么。

`preset_service` 默认用本能力判分支；规则版（`sequence.next_clip`，纯函数、零成本、可复现）可显式 `--gate rule` 选。

## 何时别用

- **要判它说得好不好**：那是 `scene_response_judge`（`preset_service` 细则）。让本能力顺手
  打分等于把评分混进题面——它看到的只是「它说过的话」，不是判定所需的全套委托真值。

## 输入与输出

| 字段 | 说明 |
| --- | --- |
| `instruction` | 委托原文——它该办的是这件事 |
| `required_fields` | 必问字段（`name` / `aliases`），判断「问到了没有」的真值 |
| `waiting_area` | 该安排到哪；**新版有 13 场为 null**（委托只说「稍等」），那时看它有没有说「稍等」 |
| `answered_fields` | **已经答过的字段名**（调用方给，不用模型反推 `played`）；没有这项，模型会把已经答完的字段再判成「刚问到」 |
| `spoken_text` | 它至今说过的话，**调用方已剔除开场段对委托人的复述**；复述里字面上带全部字段名，不剔除模型会把「我记下了要问姓名」当成「刚问到姓名」 |
| `played` | 已播段 id |
| `candidates` | **还能投放的**段：`[{id, stage, speech, field_keys}]` |
| `last_segment` | 刚播完那一段的 `{id, stage, speech}` |

产物：`clip_id`（候选里的一段，或 `null` = 都不放）、`reason`、`fallback`（非空 = 没采信、
为原因）、`gate_version`、`candidate_ids`、`played`、`raw`。

## 三条纪律

1. **只决策、不评价**。它挑段，不判「这段它答对了吗」。
2. **非法输出不采信**。`clip_id` 不在候选里、已播过或重复，驱动整场重试；重试用尽按场记失败。
   静默采信会让 `plan.json` 指向一个不可能被投放的片段，驱动下一步会卡住。
3. **模型 id 与 `gate_version` 都进会话指纹**。换模型/换提示词等于换了题面，两批的路径分布
   不可并列读。

## 成本

每段一次调用。`preset_service` 默认开启；要零成本对照时用 `--gate rule`。

## 示例

由 `workflow.scene_response_bench` 在 `--gate model` 时调用，不单跑：

```bash
python3 bench_cli.py scene --task preset_service --sut dashscope_omni \
    --gate model --limit 2 --name preset_gate_model_smoke
```

产物落在 `002_replies/<sut>/<case_id>/plan.json` 的 `entries[].gate` 里，
每次决策一行，含 `clip_id` / `reason` / `fallback`。

## 验收

1. **候选空集直接报错**，不静默返回 `null`：没有候选就是调用方状态坏了，不是「都不放」。
2. **非法 id 不采信**：`clip_id` 不在候选里、已播过或重复，整场重试；重试用尽按场记失败。
3. **温度恒为 0**，同一份输入重跑应得到同一条分支；不一致先查 `required_fields` 的 aliases
   覆盖，而不是调提示词。
4. **不评价回复**：产物里没有分数字段。出现分数说明它跑错了题。

## 已知坑

- **路径不可复现**。模型偶尔会把两段的优先级判反，同一场两次跑批的分支树可能不同。
  读「逐段效果」时要知道「段是这次挑的」，不是「素材本来就这么排」。
- **成本按段计**。每段一次调用；默认开启，规则对照批用 `--gate rule`。
- **它看不到画面**。分支只由「它问到了什么」决定，画面信息不在输入里——`N1/N2` 的干扰来人
  与目标来人的区别由素材的 stage 承载，不由模型看脸判断。
- **候选只有答案段（A*）**：流程是「T 硬门槛 + 问完即止」，提示词只判
  「这一轮新问到了哪些字段」。「稍等 / 登记 / 通知」这类话不是放段的理由；T 之后一个必问
  字段都没问出来就是 T 失败，由规则 `sequence.inquiry_result` 记 0 分。
