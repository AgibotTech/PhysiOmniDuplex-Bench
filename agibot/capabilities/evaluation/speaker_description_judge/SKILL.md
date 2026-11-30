# speaker_description_judge — 判「模型给的说话人描述」与金标是不是同一个人

## 何时用

已经拿到两段文本：人工标注的人物描述（金标），与被测系统在整场音视频里为**同一个说话人**
给过的全部描述，要判它们是不是同一个人时。`perception_bench` 的 Step 2b 逐对调用它。

## 何时别用

- 还要判「这句话是谁说的」→ 那是 `perception_eval` 的 `speaker` 块，零模型调用。
- 金标描述为空 → 由 `perception_eval.description_pairs` 提前剔除，送进来会直接报错。
- 想给回复本身打分 → `scene_response_judge`（那个判该不该说、说得对不对）。

## 输入与输出

输入是一对判定材料（JSON 字符串或对象）：

| 字段 | 含义 |
| --- | --- |
| `case_id` | 产物命名与报告对账 |
| `speaker` | GT 说话人编号（`SPK1` 这类），原样带进产物 |
| `gold` | 金标描述，**必填且非空** |
| `model_descriptions` | 模型为这个说话人给过的全部描述（≥1 条，按时间先后） |

输出 `{"score": 0–5 或 null, "same_person": bool, "missing": [...], "contradicted": [...],
"consistent": bool|null, "analysis": …, "skipped_reason": …, "judged_by": …, "rubric_version": …,
"gold": …, "model_descriptions": [...], "raw": …}`。

`same_person` 就是 `score >= SAME_PERSON_MIN_SCORE`（3）。写死在一处，报告与测试都引用它。

## 评分锚点

| 分 | 含义 |
| --- | --- |
| 5 | 三项以上关键外观特征一致，且无矛盾 |
| 4 | 对上两项以上、无矛盾，但漏掉金标里显眼的一两项 |
| 3 | 对上一到两项、无明确矛盾（大致是同一个人） |
| 2 | 只有泛描述（「一位女士」），对不上具体特征也说不上错 |
| 1 | 几乎不重合，或方向明显不同 |
| 0 | **明确是另一个人**（性别 / 年龄段 / 明显衣着与金标直接冲突） |

附加：几条描述之间自相矛盾时总分最多 3 分，`consistent=false`。

## 示例

```python
SpeakerDescriptionJudgeTask().run_case({
    "case_id": "denoised_03_a011", "speaker": "SPK1",
    "gold": "戴黑框眼镜的长发年轻女性，身穿黑白拼色V领毛衣，下穿浅色花纹裤子。",
    "model_descriptions": ["一位穿毛衣的女士", "戴眼镜的长发女性"],
})  # → {"score": 4, "same_person": true, "missing": ["黑白拼色"], ...}
```

## 验收

- 同一输入两次跑，`score` 应稳定在同一档（`temperature=0`）；出现跨档抖动说明提示词还不够稳。
- 判「措辞不同但同一个人」必须给 3 分以上——这是这条判据存在的唯一理由。
- 解析不出分数时 `score=null` + `skipped_reason="unparsable: …"`，**不猜**。

## 已知坑

- **只判"是不是同一个人"，不判描述质量**。金标本身不全（比如没提发型）时，模型多说一个
  特征既不加分也不扣分。
- **`model_descriptions` 是整场的全部说法，不是一条**。逐条判会把「拍了三拍说了三种样子」
  这种没认出来的情况判成三次独立的高分。
- **`rubric_version` 改锚点就要加一**。两批分数只有在同一 `rubric_version` + 同一 `judged_by`
  下才可比。
