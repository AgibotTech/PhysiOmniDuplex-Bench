"""判「模型对这个说话人的描述，与金标描述是不是同一个人」，一次调用判一对。

**为什么必须用模型判**。描述是自由文本，同一张脸可以写成「戴黑框眼镜的长发年轻女性」，
也可以写成「穿毛衣戴眼镜的女士」。字符重叠、关键词命中这类确定性指标在这两句话上会给出
不同的分数，而它们说的是同一个人。用词换一个说法就掉分，那量的是措辞不是识别能力。

三条纪律：

1. **一次判一对，`temperature=0`**。同一输入两次跑出两个分数就说明这条判据不稳；
   产物里记 `rubric_version` 与 `judged_by`，跨批只做同一 judge 下的横比。
2. **解析不出就报 null，不猜**。与 `scene_response_judge` 同一条：猜一个中位数比没有分数
   危险得多。
3. **判「是不是同一个人」，不判「描述好不好」**。金标描述本身可能不全（正式批 37 个角色
   甚至没有描述）——那种对根本不该送到这里来，由 `perception_eval.description_pairs`
   提前剔掉。裁判手里的 `gold` 一定是非空的。

`model_descriptions` 是模型**在整场里为同一个标签**给过的全部说法。整批一起送进去，
裁判顺带判「前后是否一致」——同一个人在三拍里被写成三个完全不同的样子，本身就是
「没认出这个人」的证据。
"""

import json
import re

from agibot.core.io_utils import dumps_json
from agibot.core.json_extract import extract_json_objects
from agibot.core.prompt_registry import render_prompt
from agibot.runtime.task import BaseTask, TaskResult

#: 判据版本。**改任何一条评分锚点都要 +1**，否则两批分数不可比。
RUBRIC_VERSION = "speaker-desc-1"

#: 「同一个人」的门槛：`same_person` 就是 `score >= 3`。写死在这里，报告与测试都引用它，
#: 不让两处各判一次。
SAME_PERSON_MIN_SCORE = 3

PROMPT_NAME = "description_judge"


class SpeakerDescriptionJudgeError(ValueError):
    """判定结果不合法，或输入缺必要条件。"""


class SpeakerDescriptionJudgeTask(BaseTask):
    """**不注册成 skill**：吃的是「一对描述」，单独跑 CLI 没有意义。"""

    config_name = "speaker_description_judge"
    main_suffix = ".json"

    def run_case(self, case):
        """`case` 是 JSON 字符串或对象。

        | 字段 | 用途 |
        | --- | --- |
        | `case_id` | 产物命名与报告对账 |
        | `speaker` | GT 说话人编号（`SPK1` 这类），原样带进产物 |
        | `gold` | 金标描述，**必填且非空** |
        | `model_descriptions` | 模型为这个说话人给过的全部描述（≥1 条） |
        """
        spec = json.loads(case) if isinstance(case, str) else dict(case or {})
        gold = str(spec.get("gold") or "").strip()
        descriptions = [str(item).strip() for item in spec.get("model_descriptions") or ()
                        if str(item).strip()]
        if not gold:
            raise SpeakerDescriptionJudgeError("gold 为空：没有金标描述的对不该送进裁判")
        if not descriptions:
            raise SpeakerDescriptionJudgeError("model_descriptions 为空：模型没给描述，不是判错")

        base = {
            "case_id": spec.get("case_id") or "case",
            "speaker": spec.get("speaker"),
            "label": spec.get("label"),
            "rubric_version": RUBRIC_VERSION,
            "gold": gold,
            "model_descriptions": descriptions,
        }
        prompt = render_prompt(
            PROMPT_NAME,
            gold=gold,
            descriptions="\n".join(f"- {item}" for item in descriptions),
            count=len(descriptions),
        )
        response = self.client.chat_completions(
            model=self.model, temperature=0,
            messages=[{"role": "user", "content": prompt}])
        raw = (response["choices"][0]["message"]["content"] or "").strip()
        try:
            parsed = _parse_verdict(raw)
        except SpeakerDescriptionJudgeError as error:
            # 解析失败也落盘：那条原始输出是唯一能查「为什么没分」的证据
            return TaskResult(dumps_json(dict(
                base, score=None, same_person=None, missing=[], contradicted=[],
                analysis="", skipped_reason=f"unparsable: {error}",
                judged_by=self.model, raw=raw[:2000])), ".json")
        return TaskResult(dumps_json(dict(
            base,
            score=parsed["score"],
            same_person=parsed["score"] >= SAME_PERSON_MIN_SCORE,
            missing=parsed["missing"],
            contradicted=parsed["contradicted"],
            consistent=parsed["consistent"],
            analysis=parsed["analysis"],
            skipped_reason=None,
            judged_by=self.model,
            raw=raw[:2000],
        )), ".json")


def _parse_verdict(content):
    """抽分数与理由。先认 `Analysis: … / 我给它 N 分`，再退到 JSON。

    与 `scene_response_judge._parse_rating` 同一个宽容度，但多收 `missing` / `contradicted` /
    `consistent` 三个字段——它们只在 JSON 那条路上给，纯文本回答时留空。
    """
    match = re.search(r"Analysis:\s*(.*?)\s*我给它\s*(\d{1,2})\s*分", content, re.DOTALL)
    if match:
        return _validated(int(match.group(2)), match.group(1), [], [], None)
    for fragment in extract_json_objects(content):
        try:
            item = json.loads(fragment)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("score") is None:
            continue
        missing = [str(value).strip() for value in item.get("missing") or () if str(value).strip()]
        contradicted = [str(value).strip() for value in item.get("contradicted") or ()
                        if str(value).strip()]
        consistent = item.get("consistent")
        return _validated(int(item["score"]), str(item.get("analysis") or ""),
                          missing, contradicted,
                          None if consistent is None else bool(consistent))
    raise SpeakerDescriptionJudgeError(f"输出里找不到分数：{content[:200]}")


def _validated(score, analysis, missing, contradicted, consistent):
    if not 0 <= score <= 5:
        raise SpeakerDescriptionJudgeError(f"分数 {score} 越界（只接受 0–5）")
    return {"score": score, "analysis": (analysis or "").strip(), "missing": missing,
            "contradicted": contradicted, "consistent": consistent}


__all__ = ["RUBRIC_VERSION", "SAME_PERSON_MIN_SCORE", "SpeakerDescriptionJudgeTask",
           "SpeakerDescriptionJudgeError"]
