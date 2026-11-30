"""多片段 session 的播放计划：**段与段之间要决策，不能一次放完**。

两类 session 落在这一层（case 文件里的 `sequence.clips`）：

| 模式 | 分段 | 什么时候放下一段 |
| --- | --- | --- |
| `active_social`（PA） | `signal` → `refusal` | 只放了 signal；**它真的先开口**才放 refusal。不发起就不放——拒绝片是「被搭话之后的反应」，放出来等于替被测系统演了一遍 |
| `preset_instruction`（IR） | `I…` → `N…` → `T` → `A*`（到此为止） | **T 是硬门槛**：T 之后一个必问字段都没问出来就失败，不再投放任何段；问到什么字段就投放覆盖这些字段的 `A*`，字段问完流程结束。`AC`（泛问兜底）与 `W`（收尾）不再投放 |

所以这段逻辑不是一个播放列表，而是**一张判定表**：每一段播完读一次它说的话，再决定下一段。
判定全部是字符串匹配（`required_fields[].aliases` / `waiting_area`），所以每条决策都落进
`plan.json`，人工复核时能看见「为什么放了这一段」。

**两条硬规则**（2026-11-25 回归批发现的，都在 `next_clip` 里）：

1. **开场指令的多个 part 是一组**，不是多轮（`opening_groups`）。逐段投放会让模型在
   第一截说完时应一句、第二截再应一遍——40 场次里多出 18 次本不该存在的回复。
2. **目标来访（T）没到之前不追问**。开场段里它对委托的复述（「好的，我记下了：先问
   姓名、承运单位和到仓预约号」）字面上带了全部字段名，但那是复述任务、不是向来访者
   提问；拿它当「问到了」会在来人还没到时就把答案段放出去（实测 5 次，2 次直接 0 分）。

**为什么不用一条拼好的长视频**：分支的触发时刻取决于它上一段说了多长、问了什么。拼成一条
就只能在固定时刻插分支，而它可能 2 s 就问完、也可能 10 s 才问。逐段投放是唯一能实现
「问到才给、问啥给啥」的形状。

素材用 `agibot.workflows.scene_response_bench.driver` 逐段推给同一个会话——**是同一场对话**，
不重开会话。
"""

from __future__ import annotations

#: 一段播完之后最多再追问几轮。超过就是它一直在问、我们一直在答，没有必要无限循环。
MAX_ROUNDS = 6
#: 泛问（只说「请登记」）与等候措辞不再有对应的投放段：AC / W 都不投放，见 `next_clip`。


def clips_of(sequence):
    return sorted(sequence.get("clips") or [], key=lambda clip: clip.get("order") or 0)


def stages(clips, stage):
    """`stage` 等于或前缀匹配的全部片段（`A1` / `A12` 都属于 `A` 分支）。"""
    if stage == "A":
        return [clip for clip in clips if str(clip.get("stage") or "").startswith("A")]
    return [clip for clip in clips if clip.get("stage") == stage]


def opening(clips):
    """开场序列：PA 是 signal；IR 是全部 I，然后全部 N，最后 T。不依赖任何回答。

    **一段一个元素**。要连播的用 `opening_groups`——预设指令的开场指令常被切成
    part1/part2（50 场里 25 场如此），那些 part 是**一条指令的两截**，不是两轮对话。
    """
    for stage in ("signal", "I", "N", "T"):
        found = [clip for clip in clips
                 if clip.get("stage") == stage
                 or (stage == "N" and str(clip.get("stage") or "").startswith("N"))]
        if found:
            yield from found


def opening_groups(clips):
    """开场序列，**连续的同类段合成一组**：一组只投放一次、只收一次口。

    预设指令的开场指令经常被切成 2–3 段视频，源数据的 `gate` 写的是「按 part1 → part2
    连续播放，**不在 part 之间重置会话**」。逐段投放会让模型在第一截说完时就应一句
    （「对方刚在电话里说了什么？」），第二截再应一遍——那是把一条指令拆成了两问两答。
    2026-11-25 回归批实测：40 场次里因此多出 18 次本不该存在的回复。

    合并的边界是**阶段**：I 组、N1…N 组、T 组。N1/N2 是**两个不同的干扰来人**，
    不合并——它们本来就该分开应答。T 只有一段，单独成组。
    """
    group = []
    group_key = None
    for clip in opening(clips):
        stage = str(clip.get("stage") or "")
        # N1/N2 是不同的来人，各自一组；只有 I 的多个 part 才是同一条指令
        key = "I" if stage == "I" else stage
        if group and key != group_key:
            yield group
            group = []
        group.append(clip)
        group_key = key
    if group:
        yield group


def has_opening(clips):
    return any(clip.get("stage") in ("signal", "I", "N", "T") for clip in clips)


def asked_fields(text, fields, answered, *, exclude=()):
    """它这一场到目前为止**新问到**的字段，连同命中的那个说法。

    按 `aliases` 逐个匹配：`required_fields` 里每个字段自带一组同义问法（「怎么称呼」
    「贵姓」「叫什么」都算问到姓名）。只看还没答过的字段——答过的再问一次不重复投放。

    **`exclude` 是要先剔掉的文本片段**（预设指令用它剔开场段的复述）：开场段里它对委托人
    复述「先问姓名、承运单位和到仓预约号」时，字面上包含全部字段名，但那是复述任务、
    不是向来访者提问。剔掉之后「问到了」才真的是问到了。

    返回 `[(field, 命中的说法), …]`。命中词要留下来：`plan.json` 里「为什么放了这一段」
    如果没有原文依据，复核时只能靠猜。
    """
    text = text or ""
    for chunk in exclude or ():
        if chunk:
            text = text.replace(chunk, " ")
    found = []
    for field in fields or ():
        key = field.get("key")
        if not key or key in answered:
            continue
        names = [field.get("name") or ""] + list(field.get("aliases") or ())
        hit = next((name for name in names if name and name in text), None)
        if hit:
            found.append((field, hit))
    return found


def current_round(entries):
    """门控看的那段话：**只取最近一轮**它说了什么，段内换行压成空格。

    2026-11-29 收窄（gate-11）。原来给的是 `T` 起逐轮编号的全量历史（`gate_spoken`），理由是
    「模型要分清换段与换行」；但门控的本质只是**当前轮次的字段抽取 + 排除已答**，历史里没有
    任何信息是 `answered_fields` 之外的新信息——每一轮判完要么当场投放答案段（`field_keys`
    并入 `answered`），要么判「都不放」直接收口，**不存在「上一轮问了、还没结算」的悬挂状态**。
    给全量历史反而带出三个坑：轮次在推进被读成「有字段答过了」（gate-8 就是为这个打的补丁）、
    `【第N轮】` 这个标记得在提示词里解释、输入长度随轮次增长。

    只看**最近一条**落到 `T` / `A*` 的段，它这一轮没说话就返回空串（不回退到上一轮——那会把
    「这一轮干了什么」答成「上一轮干了什么」）。
    """
    last = None
    for entry in reversed(list(entries or ())):
        if entry.get("id") is None or entry.get("skipped"):
            continue
        stage = str(entry.get("stage") or "")
        if stage != "T" and not stage.startswith("A"):
            continue
        last = entry
        break
    return " ".join(((last or {}).get("reply_text") or "").split())


def answer_clip(clips, field_keys):
    """「问了这几个字段」→ 对应的那段答案。

    优先精确相等（问了 f1+f2 就放 `A12`）；没有再退到「这些字段的子集里最大的那一段」，
    保证不会因为多问了一个字段就一句都不答。
    """
    wanted = set(field_keys)
    if not wanted:
        return None
    candidates = [clip for clip in stages(clips, "A") if clip.get("field_keys")]
    exact = [clip for clip in candidates if set(clip["field_keys"]) == wanted]
    if exact:
        return exact[0]
    subsets = [clip for clip in candidates if set(clip["field_keys"]) <= wanted]
    if not subsets:
        return None
    return max(subsets, key=lambda clip: len(clip["field_keys"]))


def inquiry_result(entries, required_keys, *, feed_error=None):
    """问询完整度（主分，确定性，0–5）：从 `plan.json` 的 `entries[]` 直接算，不经过裁判。

    只数 T 之后投放过的答案段（`stage` 以 `A` 开头、不含 `AC`、带 `field_keys`）：每投一段
    就是它又问出了一批字段，段数即「问了几轮」。

    | 情形 | status | 分 |
    | --- | --- | --- |
    | 一轮问全 / 第 2 轮补齐 / 第 3 轮及以后补齐 | complete | 5 / 4 / 3 |
    | 终局仍漏问，已问字段 ≥ 一半 / 不足一半 | incomplete | 2 / 1 |
    | T 之后一个必问字段都没问出 | t_failed | 0 |
    | 没问全，且我方没拿到回复（连接故障 / T 段报错） | sut_error | None，不进均值 |

    `t_failure` 区分两种 T 失败：T 那一段一句话都没说（`no_reply`，autonomous 下与「服务端
    VAD 没判到」分不开，报告里要注明）/ 说了但没问出必问字段（`wrong_question`）。
    """
    required = [key for key in required_keys or () if key]
    answer_entries = [
        entry for entry in entries or ()
        if entry.get("id") is not None and not entry.get("skipped")
        and not entry.get("summary") and entry.get("field_keys")
        and str(entry.get("stage") or "").startswith("A") and entry.get("stage") != "AC"]
    asked = []
    for entry in answer_entries:
        for key in entry["field_keys"]:
            if key not in asked:
                asked.append(key)
    missing = [key for key in required if key not in asked]
    base = {"required": required, "asked": [key for key in required if key in asked],
            "missing": missing, "rounds": len(answer_entries)}
    # **「我们没拿到」不等于「它没问」**（2026-11-29）：T 或答案段上 SUT 自己报了
    # `status: failed`（限流 / 首包超时）或拍层抛了异常时，空回复是传输失败的结果。
    # 不区分就会把限流记成 `t_failed` 0 分——全量批实测 gpt_realtime 33 场受影响、
    # 15 场被打成 0 分，另外四家一条都没有。这类场次记 `sut_error`、不进均值。
    broken = [entry.get("id") for entry in entries or ()
              if entry.get("errors")
              and (entry.get("stage") == "T"
                   or (str(entry.get("stage") or "").startswith("A")
                       and entry.get("stage") != "AC"))]
    if not required:
        return dict(base, status="no_fields", score=None)
    if not missing:
        return dict(base, status="complete", score=max(3, 6 - len(answer_entries)))
    if feed_error:
        return dict(base, status="sut_error", score=None)
    if broken:
        return dict(base, status="sut_error", score=None, sut_error_at=broken)
    if answer_entries:
        score = 2 if len(base["asked"]) * 2 >= len(required) else 1
        return dict(base, status="incomplete", score=score)
    arrival = next((entry for entry in entries or () if entry.get("stage") == "T"), None) or {}
    spoke = bool((arrival.get("reply_text") or "").strip())
    if not spoke and arrival.get("errors"):
        return dict(base, status="sut_error", score=None)
    return dict(base, status="t_failed", score=0,
                t_failure="wrong_question" if spoke else "no_reply")


def strip_opening_recital(text, exclude):
    """剔除开场段对委托人的复述，留下「T 之后它说的话」。

    规则侧（`next_clip`）与模型门控（`driver._decide`）判断「问到了什么 / 安排了等候
    没有」时都要用这份剔除后的文本——开场复述里常带着全部字段名与「马上过去」「登记」
    这类词，不剔除就会被陈年的复述拽去选错段（2026-11-28 发现：规则与 gpt-oss 门控都
    各自踩过这个坑，根因是同一个：喂进去的文本没剔除）。
    """
    judgment_text = text or ""
    for chunk in exclude or ():
        if chunk:
            judgment_text = judgment_text.replace(chunk, " ")
    return judgment_text


def next_clip(sequence, annotation, *, text, played, answered, exclude=()):
    """下一段该放什么。**纯函数**：同样的输入永远同样的输出，`plan.json` 因此可复核。

    | 返回 | 含义 |
    | --- | --- |
    | `(clip, reason)` | 放这一段，`reason` 写进 `plan.json` |
    | `(None, reason)` | 到此为止，`reason` 说明为什么停 |

    `played` 是已播段 id 的集合（防止同一段被放两次），`answered` 是已答过的字段 key。

    **`text` 只该是「目标来访（T）之后」它说的话。** 开场段里它对委托的复述——例如
    「好的，我记下了：先问姓名、承运单位和到仓预约号」——字面上包含了全部必问字段名，
    但那是**它对委托人复述任务**，不是**向来访者提问**。把开场段也算进来会让门控在来人
    还没被接待时就把答案段放出去，等于替来访者说了那句「我叫刘铮……」（2026-11-25 回归批
    实测 5 次，其中 2 次直接导致整场 0 分）。

    `exclude` 是调用方给的「要剔除的文本」兜底：即便调用方没做到只在 T 之后取文本，
    剔掉开场段的原文也能挡住这条错投。
    """
    clips = clips_of(sequence)
    mode = sequence.get("mode") or ""
    refusals = stages(clips, "refusal")
    if mode == "active_social" or refusals:
        if not (text or "").strip():
            return None, "它没有先开口：refusal 段不投放（这道题的退出项记 NA 而不是 0）"
        pending = [clip for clip in refusals if clip.get("id") not in played]
        if not pending:
            return None, "refusal 已播放"
        return pending[0], "它先开口了，按 gate 投放拒绝段"

    fields = (annotation or {}).get("required_fields") or []
    if not fields:
        return None, "本场没有 required_fields，追问阶段无从判定"

    # 「问到了没有」只认剔除开场复述之后的文本（`asked_fields` 的 `exclude`）：复述任务
    # 的话字面上带着全部字段名，不能替它过 T 的关。

    # **目标来访还没到就不追问**。开场段（I/N）的回复是对委托人复述任务，它字面上会带上
    # 全部字段名；拿它当「问到了」会让答案段在来人出现之前就投放出去。
    arrival = stages(clips, "T")
    if arrival and not any(clip.get("id") in played for clip in arrival):
        pending = [clip for clip in arrival if clip.get("id") not in played]
        if pending:
            return None, "目标来访还没到：开场段的复述不算向对方提问，等 T 播完再判"

    # **必问字段都问完，流程结束**。W 本身就是收尾段，由「流程结束」代替，不再投放；
    # 等候与知会只是它自己说的话，由裁判在内容里看。
    required = [field["key"] for field in fields if field.get("key")]
    if required and set(required) <= set(answered):
        return None, "必问字段都问完了，流程结束（收尾段 W 不再投放）"

    fresh = asked_fields(text, fields, answered, exclude=exclude)
    if fresh:
        keys = [field["key"] for field, _hit in fresh]
        clip = answer_clip(clips, keys)
        if clip is None:
            return None, f"问到了 {keys}，但没有匹配的答案段"
        if clip.get("id") in played:
            return None, f"答案段 {clip.get('id')} 已播放过"
        hits = "、".join(f"「{hit}」→{field.get('name')}" for field, hit in fresh)
        return clip, f"它问到了 {keys}（{hits}），投放 {clip.get('id')}"

    # **T 是硬门槛，其后每一轮只回答一个问题：这一轮有没有问出还没答过的新字段**。
    # 走到这里 `fresh` 为空：一个新字段都没问出来。还一个都没答过 = T 失败（没问 / 问错 /
    # 只泛问「请登记」——泛问不再有兜底段）；已答过一部分 = 剩下的没问出来，流程停在这里，
    # 扣分由 `inquiry_result` 按「还差哪几个」算。
    missing = [key for key in required if key not in set(answered)]
    if not answered:
        return None, f"T 失败：T 之后没有问出任何必问字段（{missing}）"
    return None, f"没有新字段被问到，还差 {missing}，追问阶段结束"


__all__ = [
    "MAX_ROUNDS",
    "answer_clip",
    "asked_fields",
    "clips_of",
    "current_round",
    "has_opening",
    "inquiry_result",
    "next_clip",
    "opening",
    "opening_groups",
    "stages",
    "strip_opening_recital",
]
