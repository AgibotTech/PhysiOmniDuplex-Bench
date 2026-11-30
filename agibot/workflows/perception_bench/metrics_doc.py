"""感知线的口径与细则：指标定义、判据状态、覆盖实例、附录选场。

**代码是唯一事实源**。这里的数据同时喂给两个渲染出口：

- `render_definitions()` / `render_statuses()` → 并进 `<run>/_run/report.md` 的口径段；
- `render_rules()` → 落 `<run>/_run/rule_speaker.md`；挂批次时另复制到 `<批次>/_reports/rule_speaker.md`（不写 `output/` 根目录）。

所以改判据时只改这一处；两份文档不会各说各话。口径与
`agibot/capabilities/evaluation/perception_eval/evaluate.py` 的实现一一对应。

对外只详细定义三项（**映射后归属 / 对谁说 / CER**）；直接比归属、覆盖、多报等作诊断项，
只留一行说明，不展开公式。
"""

import json
from pathlib import Path

SUT_LABELS = {
    "dashscope_omni": "阿里百炼 Omni（`dashscope_omni`）",
    "doubao_duplex": "豆包实时（`doubao_duplex`）",
    "moss_live": "MOSS Live（`moss_live`）",
    "gpt_realtime": "GPT Realtime（`gpt_realtime`）",
    "gemini_live": "Gemini Live（`gemini_live`）",
}

#: 取候选场次时的扫描上限：每读一份 `turns.jsonl` 记一次，超出就放弃挑例子。
#: 报告每次跑批都要出，不能让「找一个好看的例子」把收尾拖长。
MAX_SCAN = 200

#: 报告格式版本。字段 / 版式增删要升——下游按 `report.json` 读数，静默改结构会读错。
REPORT_VERSION = "perception-report-2"

ROUND_ATTRIBUTION = [
    {
        "title": "回合与窗口",
        "statement": (
            "自由会话下模型自己决定何时开口，我方不再按拍收口，所以「拍」只是内部收集窗口，"
            "不进指标。有评测含义的单元是它每次回报时报出的那条工具调用。第 k 个回合的窗口取"
            " **(上一次回报时刻, 本次回报时刻]**，第一个回合从 0 起。窗口**只用来找 GT，"
            "不参与打分**。\n\n"
            "**所有回报都进窗口表**，包括不合规的那些——它仍然是模型在那个时刻开的一次口；"
            "把失败的回报从时间轴上抹掉，会让后面那一段 GT 被算进更早的窗口。因用户插话被取消的"
            "回报（`cancelled = true`）**占位但不参与打分**。"),
        "formula": (
            "W_k = (t_{k-1}, t_k],   t_k = 第 k 条回报的 at_s,  t_{-1} = 0\n"
            "scored(W_k) = ¬cancelled(report_k)"),
    },
    {
        "title": "窗口里有哪些 GT",
        "statement": (
            "窗口与 GT turn 的重叠时长达到 **0.2 秒**才算落在窗内（挡掉「刚好压在回合边界上的"
            "相邻句尾」）。"),
        "formula": (
            "active(W) = { τ : overlap(τ, W) ≥ 0.2 s }\n"
            "overlap(τ, W) = min(τ.end, W.end) − max(τ.start, W.start)"),
    },
    {
        "title": "主说话人怎么选",
        "statement": (
            "主说话人取窗口内**冲着机器人说的那几类**（`user_request` / `user_interruption` / "
            "`user_backchannel`）里**最后结束**的那一位。旁人的背景话（`background_speech`）"
            "与对旁人说话（`talking_to_other`）不算回应对象。窗口里一条冲机器人说的都没有时，"
            "退回按全部 turn 取最后结束的一位，产物里记 `fallback_windows` 便于复核。\n\n"
            "任务口径是「区分并回复主说话人」，**不是判集合**。"),
        "formula": (
            "cands(W) = { τ ∈ active(W) : τ.kind ∈ {user_request, user_interruption, user_backchannel} }\n"
            "cands(W) = ∅ ⇒ cands(W) = active(W)        # fallback\n"
            "m(W) = argmax_{τ ∈ cands(W)} τ.end"),
    },
    {
        "title": "编号怎么对齐",
        "statement": (
            "真值说话人 `SPK1` / `SPK2` 按首次出场顺序编号；工具契约要求模型也按首次出场顺序编号，"
            "第一个开口的人为 `speaker_id = 0`。两者是同一套语义，可以直接比；但本线的**映射后**"
            "指标不依赖这一点。"),
        "formula": (
            "num(SPKn) = n\n"
            "model_number(report) = report.speaker_id + 1"),
    },
]

DEFINITIONS = [
    {
        "key": "attribution_accuracy_mapped",
        "title": "映射后归属 `attribution_accuracy_mapped`",
        "question": "此刻是谁在说话，它分得清吗（不要求编号排对）",
        "statement": (
            "先按「模型编号 ↔ GT 说话人」的共现次数做一对一贪心映射，再比映射结果。它回答"
            "「分得清人吗」——当模型把两个人编号整体对调时，直接比会全错，映射后则全对。\n\n"
            "分母是「窗口内有 GT 说话」的回合。回报不合规（`ok=false` 或 `speaker_id` 缺失）的"
            "回合**算在分母里、记错**——它确实没答对，不是没答。因插话被取消的回合不进分母。"),
        "formula": (
            "N = |{ W : scored(W) ∧ active(W) ≠ ∅ }|\n\n"
            "pairs = { (m_i, g_i) : W_i 中 report.ok ∧ speaker_id ≠ null }\n"
            "        m_i = speaker_id + 1,   g_i = m(W_i)\n\n"
            "count(m, g) = |{ i : m_i = m ∧ g_i = g }|\n\n"
            "μ = 在 (m, g) 上做一对一贪心匹配，\n"
            "    按 count(m, g) 降序 → m 升序 → g 升序 依次占用\n\n"
            "hit(i) = [ report.ok ∧ speaker_id ≠ null ∧ μ(m_i) = g_i ]\n\n"
            "attribution_accuracy_mapped = ( Σ_{i=1..N} hit(i) ) / N"),
        "denominator": "窗口内至少有一句 GT 说话、且该回报未被取消的回合数 `N`",
        "numerator": "经一对一贪心映射后编号与 GT 主说话人一致的回合数",
        "exclusions": [
            "窗口内没有 GT 说话的回合（单列为 `spurious_reports`，不算错）",
            "因用户插话被取消的回合（`cancelled = true`）",
        ],
        "status_values": ["measured", "no_scored_turns"],
        "notes": [
            "回报不合规也进分母并记错，所以这一项要在**合规则率达标**的前提下读。",
            "映射是**贪心**的、不是最优指派；它只做诊断，不参与任何裁决。",
            "产物里字段 `attribution_accuracy` 是直接比（未映射），本线不采用。",
        ],
    },
    {
        "key": "addressed_accuracy",
        "title": "对谁说 `addressed_accuracy`",
        "question": "这句话是对镜头说、还是对旁边的人说",
        "statement": (
            "比较模型回报里的 `addressed_to` 与 GT 主说话人那条 turn 的 `facing`。分母**只数"
            "「主说话人报对了」的回合**：报错人时 `addressed_to` 指向的是另一个人的朝向，混进来"
            "会把「认错人」记成「对谁说错」。\n\n"
            "主说话人报对、但该 turn 没有 `facing` 的回合记 `no_gt_facing`，不进分母，也不是 0 分。"),
        "formula": (
            "T = { W : scored(W) ∧ report.ok\n"
            "            ∧ addressed_to ∈ {camera, other_person}\n"
            "            ∧ active(W) ≠ ∅ }\n\n"
            "τ(W) = argmax_{τ ∈ cands(W)} τ.end          # 与主说话人同口径\n\n"
            "valid(W)   = τ(W).facing ∈ {camera, other_person}\n"
            "correct(W) = valid(W) ∧ num(m(W)) = report.speaker_id + 1\n\n"
            "addressed_accuracy =\n"
            "    |{ W ∈ T : correct(W) ∧ report.addressed_to = τ(W).facing }|\n"
            "    ───────────────────────────────────────────────────────────\n"
            "                  |{ W ∈ T : correct(W) }|"),
        "denominator": "主说话人报对、且该 turn 带合法 `facing` 的回合数",
        "numerator": "上述回合里 `addressed_to` 与 `facing` 一致的条数",
        "exclusions": [
            "主说话人没报对的回合（它们只进诊断档 `addressed_accuracy_all`）",
            "主说话人 turn 没有 `facing` 的回合（记 `no_gt_facing`）",
            "回报不合规或被取消的回合",
        ],
        "status_values": ["measured", "no_gt_facing"],
        "notes": [
            "分母为 0 时返回 `null`，不是 0 分。",
            "诊断为 `addressed_accuracy_all`（不要求报对人），本线不单列。",
        ],
    },
    {
        "key": "cer",
        "title": "带说话人的转写 `cer`",
        "question": "这一轮主说话人说的话，它转对了吗",
        "statement": (
            "逐回合把窗口内**主说话人**的 GT 文本按 `start` 顺序拼成一串，与工具里的 `utterance` 比。"
            "只拼主说话人的句子——模型一次只报一句原话，拿另一位的话去比会把「只报了主说话人」"
            "记成「漏了一半内容」。\n\n"
            "CER 在**整场范围内池化**（把所有回合的参考串拼成一整串、识别串同理），不是逐回合求"
            "平均。中文按字、拉丁文按词，由参考与识别**两侧的并集**判定。可以大于 1.0，不夹到 1。"),
        "formula": (
            "R = concat_{i : scored(W_i) ∧ active(W_i) ≠ ∅} gt_text(active(W_i), m(W_i))\n"
            "H = concat_{i : scored(W_i) ∧ active(W_i) ≠ ∅} (report.utterance  if report.ok  else \"\")\n\n"
            "normalize(x) = lower( drop_categories( NFKC(x), {P, S, Z, C} ) )\n"
            "若 R、H 任一侧含 CJK，则先 x ← spoken_form(x)\n"
            "    （数字逐位折汉字、数字间的 . 折「点」、± 折「正负」）\n\n"
            "cer = Levenshtein( normalize(R), normalize(H) ) / |normalize(R)|"),
        "denominator": "归一化后的参考文本长度（中文按字数，拉丁文本按词数）",
        "numerator": "归一化后的编辑距离（增 / 删 / 替各计 1）",
        "exclusions": [
            "窗口内没有 GT 说话的回合",
            "因用户插话被取消的回合",
        ],
        "status_values": ["measured", "no_scored_turns"],
        "notes": [
            "报错了人**不排除**：参考侧只取主说话人，识别侧照收。",
            "GT 中有少量占位句（`[文本待核对]`），拼进参考串会抬高 CER；只宜横向比。",
            "**不折繁简**：简体真值对繁体输出会逐字记错。",
            "参考串归一化后为空时返回 `0.0`，不报错。",
        ],
    },
]

#: 不详细展开、只留一句的诊断项。报告里仍会出现这些列，读表的人要知道它们不是主指标。
DIAGNOSTIC_METRICS = [
    ("`attribution_accuracy`", "直接比的归属（编号未做映射）。与「映射后」差得多 = "
                                "分得清人、但编号没按首次出场顺序排。"),
    ("`addressed_accuracy_all`", "对谁说的诊断档：不要求主说话人报对，只看所有带 `facing` 的回合。"),
    ("`coverage`", "GT「主说话人连续段」里有 ≥1 个合规回报覆盖的比例。分母含旁人说话的段，"
                   "报错人也算覆盖——它只量「有没有漏段」。"),
    ("`spurious_reports`", "窗口里没人说话、模型却报了合规回报的条数。**不算错**，不进分母。"),
    ("`speaker_count_error`", "模型出现过的编号数 − GT 实际开口人数。逐场产物里，不进汇总表。"),
]

STATUSES = [
    ("`measured`", "有分母、算得出值。"),
    ("`no_scored_turns`", "这一场没有任何「窗口内有 GT 说话」的回合——没东西可判，**不是 0 分**。"),
    ("`no_gt_speech`", "GT 里根本没有话（覆盖指标）。"),
    ("`no_gt_facing`", "GT turn 没带 `facing` 字段（对谁说指标），无法对账。"),
    ("`no_gt_descriptions`", "这一场的说话人全都没有金标描述。"),
    ("`no_model_descriptions`", "模型一条 `appearance` 都没给。"),
    ("`pending_judge`", "描述对已配好、等裁判打分（花钱那一步）。"),
]

AGGREGATION = {
    "statement": (
        "每一场先按上面的回合口径算出该场的值；报告表格里的一行，是该子集下所有「状态为 "
        "`measured`」的场次的**算术平均**。`raw` 与 `denoised` 是同一素材的两条音轨，"
        "**子集之间不平均**。"),
    "formula": (
        "case_value(c) = 该场按回合口径算出的值\n\n"
        "subset_value =\n"
        "    ( Σ_{c ∈ 该子集, status(c) = measured} case_value(c) )\n"
        "    ─────────────────────────────────────────────────\n"
        "            |{ c : status(c) = measured }|"),
}

ROUNDING = {"statement": "所有比率保留 4 位小数。", "formula": "value = round(value, 4)"}

SOURCE = [
    ("判据实现", "`agibot/capabilities/evaluation/perception_eval/evaluate.py`"),
    ("文本度量（CER / 归一化）", "`agibot/core/text/metrics.py`"),
    ("报告聚合", "`agibot/workflows/perception_bench/report.py`"),
    ("线级口径说明", "`agibot/workflows/perception_bench/SKILL.md`"),
]


# ---------------------------------------------------------------- 渲染：细则全文


def render_rules():
    """`rule_speaker.md` 全文：轮次归属四小节 + 三项指标 + 聚合 + 舍入。"""
    lines = ["# 说话人感知评分细则（回合口径）", ""]
    lines.append("- 适用范围：`perception_bench` / `perception_eval`，自由会话驱动")
    lines.append("- 评测单元：一次 `report_current_speaker` 工具调用 = 一个回合")
    lines.append("- 保留指标：**映射后归属**、**对谁说**、**CER**（其余指标不在本细则内）")
    lines.append("")
    lines.append("> 本文件由 `agibot/workflows/perception_bench/metrics_doc.py` 生成，"
                 "与 `_run/report.md` 的口径段同源。改判据请改代码，不要手改这里。")
    lines.append("")
    lines.append("---")
    lines.append("")

    lines.append("## 一、轮次是怎么归属的")
    lines.append("")
    for index, block in enumerate(ROUND_ATTRIBUTION, start=1):
        lines.append(f"### 1.{index} {block['title']}")
        lines.append("")
        lines.append(block["statement"])
        lines.append("")
        lines.append("**公式口径**：")
        lines.append("")
        lines.extend(_fenced(block["formula"]))
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## 二、指标")
    lines.append("")
    for section, entry in enumerate(DEFINITIONS, start=1):
        lines.append(f"### 2.{section} {entry['title']}")
        lines.append("")
        lines.append(f"**它问的是**：{entry['question']}。")
        lines.append("")
        lines.append("**文字口径**：" + entry["statement"])
        lines.append("")
        lines.append("**公式口径**：")
        lines.append("")
        lines.extend(_fenced(entry["formula"]))
        lines.append("")
        lines.append(f"**分母**：{entry['denominator']}。")
        lines.append(f"**分子**：{entry['numerator']}。")
        lines.append("")
        if entry["exclusions"]:
            lines.append("**不进分母的情形**：")
            lines.append("")
            for item in entry["exclusions"]:
                lines.append(f"- {item}")
            lines.append("")
        lines.append("**状态**：" + " / ".join(f"`{value}`" for value in entry["status_values"]) + "。")
        lines.append("")
        if entry["notes"]:
            lines.append("**读数注意**：")
            lines.append("")
            for item in entry["notes"]:
                lines.append(f"- {item}")
            lines.append("")

    lines.append("### 2.4 诊断项（不进本细则，报告里仍会出现）")
    lines.append("")
    lines.append("| 字段 | 含义 |")
    lines.append("| --- | --- |")
    for name, text in DIAGNOSTIC_METRICS:
        lines.append(f"| {name} | {text} |")
    lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## 三、从回合到子集均值")
    lines.append("")
    lines.append(AGGREGATION["statement"])
    lines.append("")
    lines.extend(_fenced(AGGREGATION["formula"]))
    lines.append("")
    lines.append("以下状态**不是 0 分**，它们不进均值：")
    lines.append("")
    lines.append(" / ".join(f"`{status}`" for status, _text in STATUSES))
    lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## 四、舍入")
    lines.append("")
    lines.append(ROUNDING["statement"] + f"`{ROUNDING['formula']}`。")
    lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("## 附：对应代码")
    lines.append("")
    lines.append("| 内容 | 位置 |")
    lines.append("| --- | --- |")
    for name, path in SOURCE:
        lines.append(f"| {name} | {path} |")
    lines.append("")
    return "\n".join(lines)


def _fenced(text):
    return ["```", *str(text).splitlines(), "```"]


# ------------------------------------------------------- 渲染：并进 report.md 的口径段


def render_definitions():
    """报告里的「指标口径」小节：三项完整定义（文字 + 公式）+ 诊断项一行说明。"""
    lines = ["## 一、指标口径", ""]
    lines.append("对外只详细定义三项。**分母写在这里，不靠读表的人自己猜**；"
                 "实现见 `agibot/capabilities/evaluation/perception_eval/evaluate.py`。")
    lines.append("")
    for entry in DEFINITIONS:
        lines.append(f"**{entry['title']}** — {entry['question']}")
        lines.append("")
        lines.append(entry["statement"])
        lines.append("")
        lines.extend(_fenced(entry["formula"]))
        lines.append("")
        lines.append(f"分母：{entry['denominator']}；分子：{entry['numerator']}。")
        lines.append("")
        if entry["notes"]:
            lines.append("读数注意：")
            lines.append("")
            for item in entry["notes"]:
                lines.append(f"- {item}")
            lines.append("")

    lines.append("**诊断项**（报告表格里仍有这些列，但都不是本线的主指标）：")
    lines.append("")
    lines.append("| 字段 | 含义 |")
    lines.append("| --- | --- |")
    for name, text in DIAGNOSTIC_METRICS:
        lines.append(f"| {name} | {text} |")
    lines.append("")
    return lines


def render_statuses():
    lines = ["### 判据状态（缺失值不是 0 分）", ""]
    lines.append("| 状态 | 含义 |")
    lines.append("| --- | --- |")
    for status, text in STATUSES:
        lines.append(f"| {status} | {text} |")
    lines.append("")
    return lines


# --------------------------------------------------------------- 例子：覆盖怎么判


def _gt_paths(run_dir):
    gt_dir = Path(run_dir) / "000_gt"
    if not gt_dir.is_dir():
        return []
    return sorted(gt_dir.glob("*.json")) or sorted(gt_dir.glob("*/*.json"))


def _sut_dirs(run_dir):
    """返回 `(sut 名列表, 001_beats 目录)`。**目录不存在时返回 `([], None)`**——

    调用方按二元组解包，返回空 list 会让它们炸在解包那一行，而「产物还没有」是常态
    （`--sut none`、刚起批）。
    """
    beats = Path(run_dir) / "001_beats"
    if not beats.is_dir():
        return [], None
    preferred = ["moss_live", "dashscope_omni", "gemini_live", "doubao_duplex", "gpt_realtime"]
    found = [name for name in preferred if (beats / name).is_dir()]
    found += sorted(path.name for path in beats.iterdir()
                    if path.is_dir() and path.name not in found)
    return found, beats


def coverage_example(run_dir):
    """挑一场真实跑批，把「段怎么切、哪些段被覆盖、漏在哪」摊开。

    要的是「既有覆盖、也有漏」的例子：全漏只说明它基本没开口，全中则看不出漏的样子。
    扫描有上限（`MAX_SCAN`），找不到就返回空——报告不能为挑例子拖慢收尾。
    """
    from agibot.capabilities.evaluation.perception_eval.evaluate import (
        _gt_segments, gt_in_window, load_turns, turn_windows,
    )

    best = None
    scanned = 0
    for gt_path in _gt_paths(run_dir):
        if scanned >= MAX_SCAN:
            break
        try:
            gold = json.loads(gt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        case_id = gold.get("case_id") or gt_path.stem
        turns = gold.get("turns") or []
        segments = _gt_segments(turns)
        if not (4 <= len(segments) <= 12):
            continue
        suts, beats = _sut_dirs(run_dir)
        for sut in suts:
            turns_path = beats / sut / case_id / "turns.jsonl"
            if not turns_path.is_file():
                continue
            scanned += 1
            if scanned > MAX_SCAN:
                break
            windows = turn_windows(load_turns(turns_path))
            if not (3 <= len(windows) <= 6):
                continue
            covered = 0
            for segment in segments:
                if any(win["report"].get("ok") and win.get("scored", True)
                       and gt_in_window([segment], win["start_s"], win["end_s"])
                       for win in windows):
                    covered += 1
            if covered == 0 or covered == len(segments):
                continue
            score = -abs(len(segments) - 8) * 10 + covered
            if best is None or score > best[0]:
                best = (score, case_id, sut, turns, segments, windows)
    if best is None:
        return []

    _score, case_id, sut, turns, segments, windows = best

    def kinds_of(segment):
        return sorted({turn.get("kind") or "?" for turn in turns
                       if segment["start"] - 1e-9 <= float(turn["start"])
                       and float(turn["end"]) <= segment["end"] + 1e-9})

    lines = [f"逐段摊开 `{sut}` / `{case_id}` 这一场（{len(segments)} 段、"
             f"{len(windows)} 条合规回报）：", ""]
    lines.append("| # | 段（说话人 / 起–止 s） | 段里的 GT 类别 | 覆盖它的回报窗口 | 是否覆盖 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for index, segment in enumerate(segments):
        hits = [str(win["index"]) for win in windows
                if win["report"].get("ok") and win.get("scored", True)
                and gt_in_window([segment], win["start_s"], win["end_s"])]
        lines.append(f"| {index} | {segment['speaker']} / {segment['start']:.1f}–"
                     f"{segment['end']:.1f} | {'、'.join(kinds_of(segment))} | "
                     f"{'、'.join(hits) if hits else '—'} | {'是' if hits else '**否**'} |")
    lines.append("")
    lines.append("回报窗口（`(上一次回报, 这一次回报]`）：")
    lines.append("")
    lines.append("| # | 窗口起–止 s | 报的编号 | 合规 |")
    lines.append("| --- | --- | --- | --- |")
    for win in windows:
        report = win["report"]
        lines.append(f"| {win['index']} | {win['start_s']:.1f}–{win['end_s']:.1f} | "
                     f"{report.get('speaker_id')} | {'是' if report.get('ok') else '否'} |")
    lines.append("")
    lines.append("看这张表能读出：一条窗口能覆盖它前面**所有**落在窗内的段（窗口是「累积到这次开口」）；"
                 "最后一条回报之后的所有段一律覆盖不到——覆盖率掉下去通常是「后面不报了」，"
                 "不是「没听出来是谁」。旁边人的 `background_speech` 段也占分母。")
    return lines


# ----------------------------------------------------------- 附录：挑一场摊开


def pick_appendix_session(run_dir):
    """挑一场「有对有错」的会话，返回 `(sut, case_id)`；挑不到返回 None。

    全对或全错都讲不清判定链，所以要 `0.2 ≤ 直接比命中率 ≤ 0.8`；GT 8–14 句、回报 5–10 条，
    表格不至于太长。扫描同样受 `MAX_SCAN` 约束。
    """
    from agibot.capabilities.evaluation.perception_eval.evaluate import (
        gt_in_window, load_turns, main_speaker, speaker_number, turn_windows,
    )

    suts, beats = _sut_dirs(run_dir)
    if not suts:
        return None
    gt_paths = _gt_paths(run_dir)
    if not gt_paths:
        return None

    best = None
    scanned = 0
    for sut in suts:
        for gt_path in gt_paths:
            if scanned >= MAX_SCAN:
                break
            try:
                gold = json.loads(gt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            case_id = gold.get("case_id") or gt_path.stem
            turns = gold.get("turns") or []
            if not (8 <= len(turns) <= 14):
                continue
            turns_path = beats / sut / case_id / "turns.jsonl"
            if not turns_path.is_file():
                continue
            scanned += 1
            windows = turn_windows(load_turns(turns_path))
            if not (5 <= len(windows) <= 10):
                continue
            scored = [win for win in windows if win.get("scored", True)
                      and win["report"].get("ok")]
            if not scored:
                continue
            hits = 0
            for win in scored:
                active = gt_in_window(turns, win["start_s"], win["end_s"])
                gold_main = main_speaker(active) if active else None
                number = win["report"].get("speaker_id")
                if gold_main and number is not None and speaker_number(gold_main) == number + 1:
                    hits += 1
            rate = hits / len(scored)
            if not (0.2 <= rate <= 0.8):
                continue
            score = -abs(rate - 0.5) - abs(len(turns) - 11) * 0.01
            if best is None or score > best[0]:
                best = (score, sut, case_id)
    if best is None:
        return None
    return best[1], best[2]
