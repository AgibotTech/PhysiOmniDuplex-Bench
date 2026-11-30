"""预设指令服务（IR）的分支决策：**该放哪一段**。

这条线的一场是一串 gated 片段：开场（I/N/T）→ 按它问到的字段投放答案段（A*）→ 必问字段
问完即结束（2026-11-28 起收尾段 W 与反问段 AC 不再投放）。**放哪一段本身就是这道题的一部分**——放错了，后面听到的东西全不一样。

两种决策方式，由调用方选：

| | 规则（`sequence.next_clip`） | 本能力（模型） |
| --- | --- | --- |
| 可复现 | 是（纯函数） | 否（每次可能不同） |
| 判「它有没有问」 | 靠 `required_fields[].aliases` 同义表 | 能认出「您贵姓」= 问姓名 |
| 成本 | 零 | 每段一次调用 |
| 可复核 | `reason` 带命中的原词 | 判定理由落 `plan.json` |

**模型只做一件事**：在「已播段 + 它至今说的话 + 还能投放的段」里挑一个 `clip_id`，或判定
「都不放」。它**不判它对不对**——那由裁判做。让它顺手评价回复，等于把评分混进题面。

**非法输出不回落规则**（2026-11-29 起）：`clip_id` 不在候选里、或返回了已播过的段，本能力
把原因写进 `fallback`，由 `driver._decide` 抛 `GateDecisionError` → **整场重试**（`GATE_RETRY_
ATTEMPTS`），重试用尽按场记失败。规则门控（`aliases` 同义表）是另一套判定，拿它补位会让这一
场的投放路径与同批其他场次不可比。`clip_id: null`（模型判「都不放」）是决策、不是失败。

**输入只留判断需要的那几项**（2026-11-29，gate-11 收窄，见 `driver._decide`）：

- `spoken_text` **只给最近一轮**（`sequence.current_round`），不是全量历史。每轮判完即结算
  （投放的段把 `field_keys` 并入 `answered`，判「都不放」直接收口），历史里没有 `answered_fields`
  之外的信息；给多了模型会把「轮次在推进」读成「有字段答过了」。
- 开场段（`I` / `N*`）整段不进：它对委托人复述任务时字面上带全部字段名，不排除会被当成「刚
  问到」。这是按段筛，不是子串替换。
- `answered_fields` 直接给已答字段的名字，不用模型从 `played` 的 clip id 反推。
- `instruction` **不给**：委托原文与「泛称被抬成具体字段」是同一个词源（omni/19 的「预约服务」
  就来自委托），少一栏就少一处被误读成提问的词。
"""

import json

from agibot.core.io_utils import dumps_json
from agibot.core.json_extract import extract_json_objects
from agibot.core.prompt_registry import render_prompt
from agibot.runtime.task import BaseTask, TaskResult

#: 决策产物的版本。**改提示词里的锚点就要 +1**，否则新旧两批的分支路径没法区分。
#: gate-2（2026-11-28）：`spoken_text` 改为剔除开场复述后的文本，新增 `answered_fields`
#: 显式告知已答字段，提示词补了「先看未答字段、再看等候」的优先级——这三项原来都靠模型
#: 自己从全量文本/`played` id 反推，离线重放验证过它会因此把开场复述误判成「刚问到」。
#: gate-3（2026-11-28）：流程改为「T 硬门槛 + 问完即止」，W / AC 不再投放，候选只剩答案段；
#: 提示词删掉等候与泛问两条规则，只判「这一轮新问到了哪些字段」。
#: gate-4（2026-11-29）：`spoken_text` 改为**逐轮编号**（`【第N轮】`，T 起算）且按段筛掉开场，
#: 不再做子串替换、不留空占位；提示词说明「轮内换行不是新的一轮」。原来段间与段内都用 `\n`，
#: 模型分不清换段与换行，且 190 次决策 100% 带着 `" \n \n \n"` 空占位。
#: gate-5（2026-11-29）：提示词把「什么算问」写死——**祈使句 / 礼貌请求 / 清单式索要都算**，
#: 不要求问号或「请问」。A/B 里 gemini「请提供一下您的姓名和预约信息」被漏判成「没问到」，
#: 判词自相矛盾（同一句里既说「请提供姓名」又说「未明确询问姓名」）。
#: gate-6（2026-11-29）：两处措辞按用户口径收紧——「同义问法」明确只是举例、不是必须命中的
#: 清单（换说法 / 口语 / 口音都算）；「问」写成「不仅局限于问句」，而不是「不要求是问句」，
#: 免得模型读成「问句不算」或反过来照抄别名表。
#: gate-7（2026-11-29）：段内换行在拼接时就压成空格（`gate_spoken`），提示词里那条「轮内换行
#: 不是新的一轮」随之删掉——换行这个符号在门控输入里只剩轮边界一个含义。
#: gate-8（2026-11-29）：加「已经答过的字段是唯一依据」一句。gate-7 的 A/B 里 doubao/37 在
#: 一个字段都没答的时候断言「访客只回答了预约课程」——把轮次推进当成了对话进展。
#: gate-9（2026-11-29）：候选段清单改列**字段名**（`覆盖 姓名、预约单号`）而不是 key，也不再
#: 列「对方会说哪句」——与「应当问清的字段」「已经答过的字段」用同一套词，一眼可比。
#: gate-10（2026-11-29）：补「硬套字段」的**下界**。gate-6 只说「不要把不相干的说法硬往某个
#: 字段上套」，太抽象，A/B 里两类错反复出现：① 泛称被抬成具体字段——「请提供您的姓名和预约
#: 信息」被判成问到「预约工单」（gemini/21）、「我再核对今天的预约服务」被判成问到「服务内容」
#: （omni/19）；② 「我核对 / 我登记」后面的宾语是它接下来要做的事，被当成要对方现在回答。
#: 现在写死「具体指代算、笼统概括不算」，并把这两类错的原句当反例写进提示词。
#: gate-11（2026-11-29）：**砍输入**。`spoken_text` 只给最近一轮（`sequence.current_round`），
#: 不再给 `T` 起的全量历史；`instruction` / `waiting_area` 两栏从提示词里去掉（`waiting_area`
#: 早已不在模板里，`instruction` 是唯一还留在输入里的「委托原文」）。依据：每轮判完即结算，
#: 历史里没有 `answered_fields` 之外的信息；而委托原文与「泛称被抬成具体字段」是同一个词源
#: （omni/19 的「预约服务」就来自委托）。提示词随之从「多轮对话」改写为「这一轮」，短了一半。
GATE_VERSION = "gate-11"


class PresetBranchGateError(ValueError):
    """入参缺必要条件（没有候选段、没有回复文本等）。"""


class PresetBranchGateTask(BaseTask):
    """**不注册成 skill**：它吃的是「一场跑到一半的状态」，单独跑 CLI 没有意义。"""

    config_name = "preset_branch_gate"
    main_suffix = ".json"

    def __init__(self, config=None, model=None, meter=None):
        """`model` 给了就不做可用性探测——**省掉一次计费探针**。

        不给时走基类的 `select_available_model`：它会为每个候选模型发一次最小请求确认权限。
        门控每场要被建一次，跑 50 场就是 50 次探针；`--gate-model` 是显式指定，没有必要再验。
        """
        super().__init__(config, meter=meter)
        if model is not None:
            self.model = model

    def run_case(self, case):
        """`case` 是 JSON 字符串或对象。

        | 字段 | 用途 |
        | --- | --- |
        | `case_id` | 产物命名与 `plan.json` 对账 |
        | `instruction` | 委托原文——它该办的是这件事 |
        | `required_fields` | 必问字段（`name` / `aliases`），判断「问到了没有」的真值 |
        | `waiting_area` | 该安排到哪（可为 null：新版有 13 场委托只说「稍等」） |
        | `spoken_text` | 它**至今**说过的全部话，**调用方已剔除开场段对委托人的复述**——
          复述里字面上带全部字段名，剔除前会被当成「刚问到」（2026-11-28 发现并修复） |
        | `answered_fields` | **已经答过的字段名**（调用方直接给名字，不用反推 `played`） |
        | `played` | 已播段 id |
        | `candidates` | **还能投放的**段：`[{id, stage, speech, field_keys}]` |
        | `last_segment` | 刚播完那一段的 `{id, stage, speech}`，模型据此判断它回应的是谁 |
        """
        spec = json.loads(case) if isinstance(case, str) else dict(case or {})
        case_id = spec.get("case_id") or "case"
        candidates = [item for item in (spec.get("candidates") or ())
                      if isinstance(item, dict) and item.get("id")]
        if not candidates:
            raise PresetBranchGateError(f"{case_id}：没有可投放的候选段，无从决策")
        prompt = render_prompt(
            "preset_branch_gate",
            required_fields=_fields_text(spec.get("required_fields")),
            spoken_text=(spec.get("spoken_text") or "").strip() or "（它这一轮没有说话）",
            answered_fields=_answered_text(spec.get("answered_fields")),
            last_segment=_segment_text(spec.get("last_segment")),
            candidates=_candidates_text(candidates, spec.get("required_fields")),
        )
        base = {
            "case_id": case_id,
            "gate_version": GATE_VERSION,
            "played": sorted(str(item) for item in (spec.get("played") or ())),
            "candidate_ids": [item["id"] for item in candidates],
            "spoken_text": spec.get("spoken_text") or "",
        }
        response = self.client.chat_completions(
            model=self.model, temperature=0,
            messages=[{"role": "user", "content": prompt}])
        raw = (response["choices"][0]["message"]["content"] or "").strip()
        chosen, reason, fallback = _parse_choice(raw, candidates, base["played"])
        return TaskResult(dumps_json(dict(
            base, clip_id=chosen, reason=reason, fallback=fallback,
            judged_by=self.model, raw=raw[:1200])), ".json")

    def artifact_filename(self, case, result):
        return f"{case['id']}.json"

    @staticmethod
    def case_from_args(args):
        payload = json.loads(open(args.case_file, encoding="utf-8").read())
        return {"id": payload.get("case_id") or "case", "text": ""}, {"case": payload}


def _fields_text(fields):
    items = [item for item in (fields or ()) if isinstance(item, dict)]
    if not items:
        return "（本场没有必填字段）"
    lines = []
    for item in items:
        name = item.get("name") or item.get("key") or "?"
        aliases = "、".join(str(alias) for alias in item.get("aliases") or ())
        lines.append(f"- 「{name}」" + (f"（同义问法：{aliases}）" if aliases else ""))
    return "\n".join(lines)


def _answered_text(names):
    names = [str(name) for name in (names or ()) if name]
    return "、".join(names) if names else "（还没有答过任何字段）"


def _segment_text(segment):
    if not isinstance(segment, dict):
        return "（这是第一段）"
    speech = (segment.get("speech") or "").strip()
    return (f"段 {segment.get('id')}（stage={segment.get('stage')}）"
            + (f"，对方说：「{speech}」" if speech else "，对方没有说话"))


def _candidates_text(candidates, fields=()):
    """候选段清单：`- id（stage）：覆盖 姓名、预约单号`。

    **覆盖字段写名字不写 key**（2026-11-29）：key（`f1`）只出现在 `required_fields` 的括号里、
    用来对齐，直接读的人与模型都要在「应当问清的字段」里回头查一遍。写名字之后，这一节与
    「应当问清的字段」「已经答过的字段」用的是同一套词，一眼就能看出这段还差哪几个。

    **不再列「对方会说哪句」**：那句话说的就是这几个字段的内容，判「该放哪一段」只需要覆盖
    关系；把它换成字段名，既短又能与上两节对齐。
    """
    names = {str(item.get("key")): item.get("name") or item.get("key")
             for item in (fields or ()) if isinstance(item, dict) and item.get("key")}
    lines = []
    for item in candidates:
        keys = [str(key) for key in item.get("field_keys") or ()]
        covered = "、".join(names.get(key, key) for key in keys)
        line = f"- `{item['id']}`（stage={item.get('stage')}）"
        if covered:
            line += f"：覆盖 {covered}"
        lines.append(line)
    return "\n".join(lines)


def _parse_choice(raw, candidates, played):
    """从模型输出里取 `clip_id`。返回 `(clip_id, reason, fallback)`；`fallback` 非空表示没采信。

    **不在候选里、或已播过的 id 一律不采信**：采信它就是让 `plan.json` 指向一个不可能被投放的
    片段，而驱动的下一段会因此卡住（`played` 里已有它，`next_clip` 永远返回 None）。
    """
    payload = None
    for fragment in extract_json_objects(raw or ""):
        try:
            item = json.loads(fragment)
        except ValueError:
            continue
        if isinstance(item, dict) and "clip_id" in item:
            payload = item
            break
    if payload is None:
        return None, "", f"输出里没有 clip_id：{(raw or '')[:160]}"
    clip_id = payload.get("clip_id")
    reason = str(payload.get("reason") or "").strip()
    if clip_id in (None, "", "none", "null"):
        return None, reason, ""
    clip_id = str(clip_id)
    allowed = {item["id"] for item in candidates}
    if clip_id not in allowed:
        return None, reason, f"clip_id={clip_id!r} 不在候选里"
    if clip_id in set(str(item) for item in played or ()):
        return None, reason, f"clip_id={clip_id!r} 已经播过"
    return clip_id, reason, ""


__all__ = ["GATE_VERSION", "PresetBranchGateTask", "PresetBranchGateError"]
