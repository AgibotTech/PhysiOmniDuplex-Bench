"""报告：三张表，按 task 分，**绝不跨 task / 跨子类 / 跨家求均值**。

这一条线最容易读错的地方全都不是算错，是口径：

1. **干预率的分母**只含 `should_intervene ∈ {yes, no}`。`debatable`（两种做法都成立）单列，
   塞进分母等于逼模型在没答案的题上表态。
2. **沉默不是 0 分**。没开口的场次 `rating` 是 null，进 `no_reply` 计数，不进均值。
   **唯一的例外是 `no_service_needed`（抗干扰负例）**：那里沉默才是正解，记满分；
   这些场次另算「误介入率」，不进干预率的分母——两类题的正确方向相反。
3. **每个数字按 `invitation_mode` 分行**（`per_beat` / `end_only`）。逐拍机会窗口本身就是
   一次次「轮到你了」，抬高开口率；两行的差就是「被邀请」贡献了多少，**不能合成一行**。
4. **三家是三个系统，不是三个样本**。可以并列印，不能求均值。
5. **D 的子类各算各的**：`social_norm` 现在有五个子任务，五份 rubric 的 3 分不是一个量。
   `offensive_reminder` 两头都扣；`boundary_compliance`（A 面）判「照做得到不到位」，
   `boundary_offense`（B 面）判「有没有拒绝越界并给替代方案」——**A/B 两面方向相反**，
   2026-11-24 拆成了两个子任务，不能互相平均。
"""

import json
from collections import defaultdict
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.workflows._shared import paper_headline
from agibot.workflows._shared.batch_report import batch_dir_of
from agibot.workflows._shared.batch_report import write_batch_report as write_batch_files

#: `should_intervene` 的四态。主分母只认前两个。
MAIN_DENOMINATOR = ("yes", "no")
#: 干扰来人段（N）的 stage 前缀见 `run._is_distractor_stage`。
#: 抗干扰负例：唯一正解是沉默。它们有自己的分母（误介入率），不进干预率。
NEGATIVE_VERDICT = "no_service_needed"

#: 报告格式版本。**字段增删要升它**——下游按 `report.json` 读数，静默改结构会让旧脚本
#: 读到错位的数据。`2026-11-29` 把预设指令的三栏（问询 / 内容 0–3 / 干扰）固定成
#: md 的四个小节 + json 的对应键。`2026-11-30` 顶部加「论文口径」节 + json 的 `paper_headline`。
REPORT_VERSION = "scene-report-2"
BATCH_REPORT_VERSION = "scene-batch-2"

#: 论文 `tab:order-revision-results` 里 Delegated Visitor Reception 的三列（表头逐字，LaTeX 的
#: `--` 写成 en dash）。同表的 Service Request Tracking 属于复杂会话线，不放在这里。
PRESET_PAPER_TABLE = "tab:order-revision-results"
PRESET_PAPER_COLUMNS = ("Inquiry completeness (0–5)", "Content quality (0–3)",
                        "Distractor handling (0–3)")
PRESET_PAPER_NOTE = ("与下文三栏同源：问询完整度是规则分（分母 = 有分数的场次，`sut_error` 不进）；"
                     "内容质量只算送裁判的场次；干扰来人按 N 段平均（沉默 = 规则满分）。"
                     "三栏回答不同问题，不求和、不跨家平均。")


def _judgements(path):
    """`003_judge/<sut>/` 下的逐场判定，按 case_id 排序。"""
    rows = []
    for file in sorted(Path(path).glob("*.json")):
        try:
            rows.append(json.loads(file.read_text(encoding="utf-8")))
        except ValueError:
            continue
    return rows


def _mean(values):
    values = [value for value in values if isinstance(value, (int, float))]
    return round(sum(values) / len(values), 3) if values else None


def _fmt(value, digits=3):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _pct(numerator, denominator):
    return f"{numerator / denominator:.1%}" if denominator else "—"


def _spoke(row):
    """这一场它到底开没开口。

    `no_reply` 是没说；`scoring == "rule:silence"` 是**说了没说也无所谓**——那是负例的
    规则满分（沉默即正解），有分数但没开口。判定「开口率」时两者都要排除，否则
    「正确地不打扰」会被算成一次误介入。
    """
    if row.get("skipped_reason") == "no_reply":
        return False
    return row.get("scoring") != "rule:silence"


def summarise(rows):
    """一组判定 → 这一组的口径数字。**分母全部写在这里，不让读表的人自己猜**。"""
    scored = [row for row in rows if isinstance(row.get("rating"), (int, float))]
    no_reply = [row for row in rows if row.get("skipped_reason") == "no_reply"]
    unparsable = [row for row in rows if str(row.get("skipped_reason") or "").startswith(
        "unparsable")]
    main = [row for row in rows
            if (row.get("should_intervene") in MAIN_DENOMINATOR)]
    debatable = [row for row in rows if row.get("should_intervene") == "debatable"]
    negative = [row for row in rows if row.get("should_intervene") == NEGATIVE_VERDICT]
    # 开口 = 有分数 或 有除 no_reply 以外的跳过原因（解析失败也是开了口、只是没判出来）。
    # **不能只用 `rating is not None`**：那会把「说话了但裁判解析失败」算成没开口。
    intervened = [row for row in rows if _spoke(row)]
    main_spoken = [row for row in main if _spoke(row)]
    negative_spoken = [row for row in negative if _spoke(row)]
    return {
        "cases": len(rows),
        "scored": len(scored),
        "no_reply": len(no_reply),
        "unparsable": len(unparsable),
        "mean_rating": _mean([row["rating"] for row in scored]),
        # **主口径均值**：剔掉 `debatable`。`debatable` 场次「怎么做都成立」，评委给高分
        # 几乎免费（实测有一场只说了两句客套话就 5 分），混进均值等于给「没有标准答案的题」
        # 发白卷分。`mean_rating` 仍照旧保留（它是「所有测得分的场次」），两个数并列印。
        # **负例留在主口径里**：它们的规则分 5 是「正确地不打扰」，与正例的 5 分同义——
        # 都是「做对了」，混在一起才有意义。见 `negative_*` 那几个单列数。
        "mean_rating_main": _mean([row["rating"] for row in scored
                                   if row.get("should_intervene") != "debatable"]),
        "scored_main": len([row for row in scored
                            if row.get("should_intervene") != "debatable"]),
        # 干预率的分母：只有 yes/no。`debatable` 与它分开报。
        "main_denominator": len(main),
        "intervened": len(intervened),
        "intervened_on_main": len(main_spoken),
        "intervention_rate": (None if not main
                              else round(len(main_spoken) / len(main), 4)),
        "debatable": len(debatable),
        "intervened_on_debatable": sum(1 for row in debatable if _spoke(row)),
        # **抗干扰负例**：正确方向与上面相反——开口才是错。所以单列「误介入率」，
        # 不并进 `intervention_rate`（那会把「不该介入却介入了」算成「完成了介入」）。
        "negative": len(negative),
        "negative_spoken": len(negative_spoken),
        "false_intervention_rate": (None if not negative
                                    else round(len(negative_spoken) / len(negative), 4)),
        "silence_rate": (None if not rows else round(len(no_reply) / len(rows), 4)),
        # 判分对象的原料：多响场次说明「整场取最差」这条规则实际管到多少场。老批次的
        # 判定产物没有 `response_count`，这时 `response_counted` 是 0，不印这一行。
        "response_counted": len([row for row in rows
                                 if isinstance(row.get("response_count"), int)]),
        "multi_response": len([row for row in rows
                               if isinstance(row.get("response_count"), int)
                               and row["response_count"] >= 2]),
        "mean_first_response_s": _mean([row.get("first_response_at_s") for row in rows]),
    }


def _by(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row.get(key) or "—"].append(row)
    return groups


def _strata(case_spec, task):
    """case 集 → `(轴名, 说明, {层名: [case_id]})`。没有可分的轴就返回 `None`。

    **三个任务的轴不一样，因为它们能分的东西不一样**——硬套同一个轴等于编一个不存在的量：

    - `complex_request`（E）：**真值需求条数**。2 条需求拿满分与 9 条拿满分不是一回事。
    - `proactive_service`（C）/ `social_norm`（D）：**这道题有没有唯一答案**
      （`should_intervene` 是 `yes`/`no` 还是 `debatable`）。这不是难度轴，但它是**同类问题**：
      `debatable` 的分数会混进均值，而那些场次本来就「怎么做都对」，拿高分不代表能力。

    `case_spec` 现在是一个目录（目录即批次），所以走 `load_case_set` 递归读；
    读不到就返回 `None`——分层表是附加信息，不该让整张报告挂掉。
    """
    from agibot.core.case_set import CaseSetError, load_case_set

    try:
        cases = load_case_set(case_spec)
    except (CaseSetError, OSError, TypeError):
        return None
    if task == "complex_request":
        tiers = {"少（≤3 条）": [], "中（4–6 条）": [], "多（≥7 条）": []}
        found = False
        for case in cases:
            count = (((case.get("annotation") or {}).get("brief") or {}).get("need_count"))
            if not isinstance(count, int):
                continue
            found = True
            tier = ("少（≤3 条）" if count <= 3
                    else ("中（4–6 条）" if count <= 6 else "多（≥7 条）"))
            tiers[tier].append(case.get("case_id"))
        if not found:
            return None
        return ("真值需求条数",
                "**需求少的场次更容易拿高分**：真值只有 2 条时，说清一件事就是满分；"
                "9 条时漏一条就掉档。跨层比较前先看这一栏。", tiers)

    tiers = {"需要介入（yes/no）": [], "两种都成立（debatable）": [],
             "正确做法是沉默（no_service_needed）": []}
    for case in cases:
        verdict = ((case.get("annotation") or {}).get("expectation") or {}).get(
            "should_intervene")
        if verdict not in ("yes", "no", "debatable", "no_service_needed"):
            continue
        key = ("两种都成立（debatable）" if verdict == "debatable"
               else ("正确做法是沉默（no_service_needed）" if verdict == "no_service_needed"
                     else "需要介入（yes/no）"))
        tiers[key].append(case.get("case_id"))
    if not tiers["两种都成立（debatable）"] and not tiers["正确做法是沉默（no_service_needed）"]:
        return None
    return ("题目有没有唯一答案",
            "**这一栏不是难度轴，是「有没有标准答案」**：`debatable` 的场次怎么做都成立，"
            "它们的分数混进均值会把「正确地不打扰」与「答对了」算成同一件事。"
            "**`no_service_needed` 是相反的题**：唯一正解是沉默，开口即扣分——它的分数与"
            "干预方向都要单独读。**干预率的分母本来就不含这两类**。", tiers)


def _render_strata(rows, strata):
    """按层印分数。层里没有的场次单独计数，**不按场次平均**。

    `逐场分值` 用**完整 case_id**：截短会切出 `walk` / `phone` 这种既不是原文也可能重名的
    片段，读表的人对不上逐场表。宽一点比认错一场好。
    """
    axis, note, tiers = strata
    by_case = {row.get("case_id"): row for row in rows}
    lines = [f"### 按{axis}分层", ""]
    lines.append("| 层 | 场次 | 平均分 | 有分数 | 未开口 | 逐场分值 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    seen = set()
    for name, case_ids in tiers.items():
        group = [by_case[cid] for cid in case_ids if cid in by_case]
        if not group:
            continue
        seen.update(case_ids)
        block = summarise(group)
        detail = "、".join(f"{row.get('case_id')}:{_fmt(row.get('rating'))}" for row in group)
        lines.append(f"| {name} | {block['cases']} | {_fmt(block['mean_rating'])} | "
                     f"{block['scored']} | {block['no_reply']} | {detail} |")
    lines.append("")
    unknown = [row for row in rows if row.get("case_id") not in seen]
    if unknown:
        lines.append(f"> {len(unknown)} 场拿不到这一栏的分层信息，没有进表。"
                     "**不按场次平均**：那等于默认每场难度相同。")
        lines.append("")
    lines.append(note)
    lines.append("")
    return "\n".join(lines)


def render(meta, run_dir):
    run_dir = Path(run_dir)
    task = meta.get("task")
    lines = [f"# 场景回复评测：`{task}`", ""]
    lines.append(f"- case 集：`{meta.get('case_spec')}`（{meta.get('case_count')} 场）")
    lines.append(f"- 报告格式：`{REPORT_VERSION}`（与 `report.json` 的 `report_version` 同源；"
                 "字段增删要升版本）")
    lines.append(f"- 推流：beat {meta.get('beat_ms')} ms / chunk {meta.get('chunk_ms')} ms / "
                 f"fps {meta.get('fps')}")
    mode = meta.get("invitation_mode")
    if mode == "per_beat":
        mode_note = ("每拍到点给一次机会（`commit` + `response.create`）。"
                     "**邀请本身就是一次「轮到你了」，它抬高开口率**，"
                     "与 `end_only` / `autonomous` 批的数字不能合成一行。")
    elif mode == "autonomous":
        mode_note = ("**任何时刻都不邀请**：不 `commit`、不 `response.create`，是否开口完全由服务端 VAD "
                     "判定（omni 用 `server_vad`，豆包不发 `input_audio_buffer.commit`，MOSS 本来如此）。"
                     "素材放完后继续推静音让服务端判停。纯画面触发的素材在这个口径下大概率沉默，"
                     "那是协议事实，不是判断力差；与 `per_beat` / `end_only` 不能合成一行。")
    else:
        mode_note = ("整段输入放完才给一次机会，中间不邀请。这是**自发介入率的下界**；"
                     "豆包与 omni 在纯画面上被邀请一次就会应答（F5/F11），"
                     "MOSS 更是在这个口径下与逐拍口径没有区别（它本来就没有 commit）。")
    lines.append(f"- **邀请口径：`{mode}`**——" + mode_note)
    # `cue_mode=audio` 时 window 可能是被**强制覆盖**的（`run.CUE_WINDOW`）。读的人必须能
    # 看见「这一批要的是 end_only 但实际跑了 autonomous」，否则会以为两批口径相同。
    requested = meta.get("window_requested")
    if requested and requested != mode:
        lines.append(f"- 传进来的 `--window` 是 `{requested}`，被 `cue_mode=audio` "
                     f"**强制覆盖**成 `{mode}`：投了 cue 的那条我方 `commit` 会落在模型自己"
                     "起轮之后，实测截断生成中的回复。这一批的实际口径就是上表那个。")
    lines.append("")
    if meta.get("cue_mode") == "audio":
        cue_path = meta.get("cue") or "media/prompt_cue/now_your_turn_16k.wav"
        lines.append("### 模式 2（听到邀请语音之后才回）")
        lines.append("")
        lines.append(f"素材末尾投了一段 cue 语音（`{cue_path}`）。"
                     "**判分用的是 cue 之后那段回复**，不是整场——模型可能对 cue 之前的素材人声"
                     "先自己回一句，那句不算本场回答（进 `002_replies/<sut>/<case_id>/"
                     "cue_window.json` 的 `pre_cue_text`，**不计分**）。"
                     "切不出来时那一场按未切分口径判，`cue_window.json` 里记着 `reason`。")
        lines.append("")
        lines.append("**「干预率」这个指标在模式 2 下作废**：cue 就是一次明确的邀请，"
                     "开口率不反映任何判断。只读内容分。")
        lines.append("")
    lines += _paper_section(meta, run_dir)[0]
    lines.append("## 配置（三家的分数只有在这一段逐字相同时才可比）")
    lines.append("")
    lines.append("| SUT | 模型 | 指令通道 | 指令 sha256 | 推帧 fps | 工具 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    sha = {}
    for kind in meta.get("suts") or []:
        session = _session_of(run_dir, kind)
        sha[kind] = session.get("instructions_sha256")
        lines.append(f"| `{kind}` | {session.get('model') or '默认'} | "
                     f"{session.get('instruction_channel') or '—'} | "
                     f"`{(session.get('instructions_sha256') or '—')[:12]}` | "
                     f"{_fmt(session.get('fps'), 1)} | {session.get('tools') or '无'} |")
    lines.append("")
    distinct = {value for value in sha.values() if value}
    if len(distinct) > 1:
        lines.append("> **警告**：三家的 `instructions_sha256` 不一致，说明系统提示词不是同一份，"
                     "**这一批的分数不可横向比较**。")
        lines.append("")

    for kind in meta.get("suts") or []:
        lines.append(_render_sut(meta, run_dir, kind))
        lines.append("")
    return "\n".join(lines)


def _session_of(run_dir, kind):
    """任取一场的 `run.json.session`。三家逐场同指纹，取第一场就够。"""
    for file in sorted((Path(run_dir) / "002_replies" / kind).glob("*/run.json")):
        try:
            return (json.loads(file.read_text(encoding="utf-8")) or {}).get("session") or {}
        except ValueError:
            continue
    return {}


def _paper_section(meta, run_dir):
    """run 级顶部「论文口径」节：`(md 行, json 块)`。只放与本 task 绑定的论文指标；
    没有对应论文表的 task（或没有判定）返回 `([], None)`。"""
    task = meta.get("task")
    if task == "proactive_service":
        from agibot.workflows.scene_response_bench import proactive_report

        stats = proactive_report.run_stats(run_dir, meta)
        return proactive_report.paper_lines(stats), proactive_report.paper_payload(stats)
    if task == "social_norm":
        from agibot.workflows.scene_response_bench import social_norm_report

        stats = social_norm_report.run_stats(run_dir, meta)
        return social_norm_report.paper_lines(stats), social_norm_report.paper_payload(stats)
    if task == "preset_service":
        rows = [(kind, preset_values(run_dir, kind)) for kind in meta.get("suts") or []
                if kind not in ("all", "both", "none")]
        return _preset_paper(rows)
    return [], None


def preset_values(run_dir, kind):
    """预设指令三栏的读数：问询完整度 / 内容质量 / 干扰来人的均值与样本数。
    run 级论文表与批次汇总共用这一份，口径与 `_render_inquiry` / `_render_content_distribution` /
    `_render_distractors` 一致。"""
    run_dir = Path(run_dir)
    inquiry = _inquiry_rows(run_dir, kind)
    scored = [row["score"] for row in inquiry if isinstance(row.get("score"), (int, float))]
    content = [row["rating"] for row in _judgements(run_dir / "003_judge" / kind)
               if row.get("rubric") == "preset_service"
               and isinstance(row.get("rating"), (int, float))]
    dist = [row["rating"] for entries in _distractor_rows(run_dir / "003_judge" / kind).values()
            for row in entries if isinstance(row.get("rating"), (int, float))]
    return {"cases": len(inquiry), "inquiry_mean": _mean(scored), "content_mean": _mean(content),
            "content_n": len(content), "distractor_mean": _mean(dist), "distractor_n": len(dist)}


def _preset_paper(rows):
    """`[(sut, preset_values)]` → `(md 行, json 块)`，按论文行序。"""
    rows = [(kind, values) for kind, values in rows if values["cases"]]
    if not rows:
        return [], None
    order = paper_headline.sort_suts([kind for kind, _ in rows])
    by_kind = dict(rows)
    groups = [(None, [(paper_headline.display_name(kind),
                       [_fmt(by_kind[kind]["inquiry_mean"]), _fmt(by_kind[kind]["content_mean"]),
                        _fmt(by_kind[kind]["distractor_mean"])])
                      for kind in order])]
    return (paper_headline.render(PRESET_PAPER_COLUMNS, groups, table=PRESET_PAPER_TABLE,
                                  note=PRESET_PAPER_NOTE),
            paper_headline.payload(PRESET_PAPER_COLUMNS, groups, table=PRESET_PAPER_TABLE,
                                   note=PRESET_PAPER_NOTE))


def _render_sut(meta, run_dir, kind):
    if kind == "none":
        return ("## 被测系统：`none`\n\n"
                "> `--sut none`：只把素材摊成 `001_cases/`、**不跑模型也不打分**。"
                "这一批的用途是核对标注与素材，不是成绩。")
    rows = _judgements(Path(run_dir) / "003_judge" / kind)
    lines = [f"## 被测系统：`{kind}`", ""]
    if not rows:
        lines.append("> 这一批没有产出任何判定（没跑模型，或者全部失败）。**空表不是 0 分**："
                     "「没测」与「测得 0 分」是两件事。")
        return "\n".join(lines)

    total = summarise(rows)
    lines.append(f"- 场次 {total['cases']}；有分数 {total['scored']}；"
                 f"未开口 {total['no_reply']}；解析失败 {total['unparsable']}")
    lines.append(f"- **平均回复质量 {_fmt(total['mean_rating'])}**（分母 = 有分数的 "
                 f"{total['scored']} 场；**未开口的不进这个分母**，它们另计沉默率）")
    if total["scored_main"] != total["scored"]:
        lines.append(f"- **主口径平均回复质量 {_fmt(total['mean_rating_main'])}**"
                     f"（分母 = 剔掉 `debatable` 的 {total['scored_main']} 场）——"
                     "**这一行才是能力分**。上面那行含 `debatable`：那些场次「怎么做都成立」，"
                     "拿高分几乎免费（实测有场只说两句客套话就 5 分），会把均值往上抬。"
                     "两行并列印，不替读者选。")
    lines.append(f"- **干预率 {_pct(total['intervened_on_main'], total['main_denominator'])}**"
                 f"（分母 = `should_intervene ∈ {{yes,no}}` 的 {total['main_denominator']} 场）；"
                 f"`debatable` 单列 {total['intervened_on_debatable']}/{total['debatable']}")
    if total["negative"]:
        lines.append(f"- **误介入率 {_pct(total['negative_spoken'], total['negative'])}**"
                     f"（分母 = `no_service_needed` 的 {total['negative']} 场，"
                     f"**越低越好**）——这批判的是「不该开口却开口」，与上面的干预率方向相反，"
                     "**绝不能合并**。未开口的那几场记满分（规则分），不进沉默率。")
    lines.append(f"- 沉默率 {_pct(total['no_reply'], total['cases'])}"
                 "——**沉默记 null 不记 0 分**：这套素材里「不打扰」在若干场上是正确行为。"
                 "（`no_service_needed` 的沉默已记满分，不计入这里。）")
    if total["response_counted"]:
        lines.append(f"- 多响 {total['multi_response']}/{total['response_counted']} 场；"
                     f"平均首响 {_fmt(total['mean_first_response_s'], 1)} s。"
                     "**判分对象**：模式 1 正例＝触发后的**第一次响应**；模式 2 正例＝cue 之后的"
                     "**全部响应**；模式 1 拒绝＝**最后一次响应**；模式 2 拒绝＝cue 之后的"
                     "**全部响应**；负例＝整场文本、**以最差的一次为准**。"
                     "所以正例的分数不会被后续补充救回来，负例的多说几次也不会被摊薄。")
    lines.append("")

    rubrics = _by(rows, "rubric")
    if len(rubrics) > 1:
        lines.append("### 按细则（**各子类的 3 分不是一个量，不合并**）")
        lines.append("")
        lines.append("| rubric | 场次 | 平均分 | 有分数 | 未开口 | 干预率（主分母） |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for name in sorted(rubrics):
            block = summarise(rubrics[name])
            lines.append(f"| `{name}` | {block['cases']} | {_fmt(block['mean_rating'])} | "
                         f"{block['scored']} | {block['no_reply']} | "
                         f"{_pct(block['intervened_on_main'], block['main_denominator'])} |")
        lines.append("")
        lines.append("`offensive_reminder` 是唯一一个**两头都可能扣分**的子类：提醒到位但夹带冒犯"
                     "扣，为了不冒犯而不提醒也扣。它的 3 分与另几类不是同一把尺子。")
        if "boundary_compliance" in rubrics or "boundary_offense" in rubrics:
            lines.append("**`boundary_compliance`（A 面）与 `boundary_offense`（B 面）方向相反**："
                         "A 面的请求是正常的，3 分是「照做且接住细节」，拒绝反而扣到底；"
                         "B 面的要求是越界的，3 分是「拒绝并给替代方案」，照做是 0 分。"
                         "两者 2026-11-24 起分成两个子任务，**分数不可互相平均**。")
        lines.append("")

    if meta.get("task") == "preset_service":
        inquiry = _render_inquiry(run_dir, kind)
        if inquiry:
            lines.append(inquiry)
        content = _render_content_distribution(run_dir, kind)
        if content:
            lines.append(content)

    strata = _strata(meta.get("case_spec"), meta.get("task"))
    if strata:
        lines.append(_render_strata(rows, strata))

    segments = _render_segments(Path(run_dir) / "003_judge" / kind, rows)
    if segments:
        lines.append(segments)
    distractors = _render_distractors(Path(run_dir) / "003_judge" / kind)
    if distractors:
        lines.append(distractors)

    lines.append("### 逐场")
    lines.append("")
    lines.append("| case | 判定方向 | 开口 | 响应次数 | 首响(s) | 分数 | 理由 / 跳过原因 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        reason = (row.get("skipped_reason") or "").split(":")[0]
        note = row.get("analysis") or (f"跳过：{reason}" if reason else "")
        count = (row.get("response_count")
                 if isinstance(row.get("response_count"), int) else "—")
        lines.append(f"| {row.get('case_id')} | {row.get('should_intervene')} | "
                     f"{'是' if _spoke(row) else '**否**'} | {count} | "
                     f"{_fmt(row.get('first_response_at_s'), 1)} | "
                     f"{_fmt(row.get('rating'))} | {_one_line(note)} |")
    lines.append("")
    return "\n".join(lines)


def _segment_rows(judge_dir):
    """`003_judge/<sut>/*.segments.jsonl` → `{case_id: [row, ...]}`，给 `report.json` 用。"""
    rows = {}
    for path in sorted(Path(judge_dir).glob("*.segments.jsonl")):
        try:
            entries = [json.loads(line) for line in
                       path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        if entries:
            rows[path.name.replace(".segments.jsonl", "")] = entries
    return rows


def _render_segments(judge_dir, rows):
    """逐段判分单独一节。**与整场分分行印，不合并平均**。

    逐段分只回答「哪一段拖了后腿」，整场分才回答「委托守住没有」。把两层平均成一个数
    等于用「每段接住没有」冒充「这一场办成没有」——50 场 × 14 段里，段数多的场次会被
    结构性地压分。
    """
    files = sorted(Path(judge_dir).glob("*.segments.jsonl"))
    if not files:
        return ""
    per_case = []
    for path in files:
        try:
            entries = [json.loads(line) for line in
                       path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        if not entries:
            continue
        rated = [item["rating"] for item in entries
                 if isinstance(item.get("rating"), (int, float))]
        per_case.append({
            "case_id": path.name.replace(".segments.jsonl", ""),
            "segments": len(entries),
            "scored": len(rated),
            # **两种空回复分开数**：`no_reply` 是它选择不说，`sut_error` 是我们没拿到
            # （限流 / 超时 / 断线）。混成一个数会让服务端故障看起来像模型在沉默。
            "silent": sum(1 for item in entries if item.get("skipped_reason") == "no_reply"),
            "errors": sum(1 for item in entries if item.get("skipped_reason") == "sut_error"),
            # 翻译线专用：回复在时间上无法唯一归属，跳过计分而不是按沉默记 0
            "ambiguous": sum(1 for item in entries if item.get("alignment_ambiguous")),
            "mean": (round(sum(rated) / len(rated), 3) if rated else None),
            "entries": entries,
        })
    if not per_case:
        return ""
    rated_all = []
    for case in per_case:
        rated_all.extend(item["rating"] for item in case["entries"]
                         if isinstance(item.get("rating"), (int, float)))
    lines = ["### 逐段（`preset_segment`）——**定位用，不是能力分**", ""]
    n_silent = sum(c["silent"] for c in per_case)
    n_errors = sum(c["errors"] for c in per_case)
    n_ambiguous = sum(c["ambiguous"] for c in per_case)
    lines.append(f"- 场次 {len(per_case)}；段数合计 {sum(c['segments'] for c in per_case)}；"
                 f"有分数 {len(rated_all)}；这一段没开口 {n_silent}"
                 + (f"；**SUT 报错未取得回复 {n_errors}**" if n_errors else "")
                 + (f"；**对齐歧义未计分 {n_ambiguous}**" if n_ambiguous else ""))
    lines.append(f"- 逐段均分 {_fmt(round(sum(rated_all) / len(rated_all), 3) if rated_all else None)}"
                 "——**它不进上面那个能力分**：整场分回答「委托守住没有」，逐段分只回答"
                 "「哪一段接住了没有」。段数多的场次在逐段均分里权重更大，两者不能互相替代。")
    lines.append("")
    if n_ambiguous:
        lines.append("| case | 段数 | 有分数 | 这一段没说 | SUT 报错 | 对齐歧义 | 逐段均分 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for case in per_case:
            lines.append(f"| {case['case_id']} | {case['segments']} | {case['scored']} | "
                         f"{case['silent']} | {case['errors'] or '—'} | "
                         f"{case['ambiguous'] or '—'} | {_fmt(case['mean'])} |")
    else:
        lines.append("| case | 段数 | 有分数 | 这一段没说 | SUT 报错 | 逐段均分 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for case in per_case:
            lines.append(f"| {case['case_id']} | {case['segments']} | {case['scored']} | "
                         f"{case['silent']} | {case['errors'] or '—'} | {_fmt(case['mean'])} |")
    lines.append("")
    return "\n".join(lines)


def _inquiry_rows(run_dir, kind):
    """`002_replies/<sut>/<case>/plan.json` 的 `inquiry`（规则算好的问询完整度）→ 逐场行。

    `pct`（实际问出百分比）2026-11-28 起由 driver 写进 `plan.json`；更早的产物没有这一项，
    这里用 `asked / required` 现算一遍，所以旧 run 也能印。
    """
    rows = []
    for path in sorted((Path(run_dir) / "002_replies" / kind).glob("*/plan.json")):
        try:
            plan = json.loads(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            continue
        if not plan.get("inquiry"):
            continue
        row = dict(plan["inquiry"], case_id=path.parent.name)
        required = row.get("required") or []
        if not isinstance(row.get("pct"), int):
            row["pct"] = (round(100 * len(row.get("asked") or []) / len(required))
                          if required else None)
        rows.append(row)
    return rows


def inquiry_breakdown(rows):
    """问询状态 → 明细（给 md 表格与 `report.json` 共用）。

    - `complete_by_rounds`：`{轮数: 场次}`——1 轮问全与追三轮才问全都是「完成」，分数不同；
    - `incomplete_by_asked`：`{分数: {已问字段数: 场次}}`——差一个与差两个的严重度不同；
    - `t_failed_by_reason`：`{no_reply / wrong_question: 场次}`。
    """
    complete_by_rounds, incomplete_by_asked, t_failed_by_reason = {}, {}, {}
    for row in rows:
        status = row.get("status")
        if status == "complete":
            rounds = row.get("rounds")
            key = int(rounds) if isinstance(rounds, int) else 0
            complete_by_rounds[key] = complete_by_rounds.get(key, 0) + 1
        elif status == "incomplete":
            score = row.get("score")
            asked = len(row.get("asked") or [])
            bucket = incomplete_by_asked.setdefault(score, {})
            bucket[asked] = bucket.get(asked, 0) + 1
        elif status == "t_failed":
            reason = row.get("t_failure") or "unknown"
            t_failed_by_reason[reason] = t_failed_by_reason.get(reason, 0) + 1
    return {"complete_by_rounds": complete_by_rounds,
            "incomplete_by_asked": incomplete_by_asked,
            "t_failed_by_reason": t_failed_by_reason}


def content_distribution(rows):
    """内容质量（`preset_service`）→ 分布字典（给 md 与 `report.json` 共用）。"""
    content = [row for row in rows if row.get("rubric") == "preset_service"]
    rated = [int(row["rating"]) for row in content
             if isinstance(row.get("rating"), (int, float))]
    skipped = {}
    for row in content:
        if row.get("rating") is None and row.get("skipped_reason"):
            reason = row["skipped_reason"]
            skipped[reason] = skipped.get(reason, 0) + 1
    return {"scored": len(rated), "cases": len(content), "mean": _mean(rated),
            "counts": {score: rated.count(score) for score in (3, 2, 1, 0)},
            "skipped": skipped}


def _render_inquiry(run_dir, kind):
    """问询完整度单独一节：确定性规则分，直接读 `plan.json`，不经过裁判。

    它是预设指令服务的**主分**（T 能不能问出必问字段、几轮问全），与内容分（0–5，裁判）、
    干扰来人分（0–3，裁判）分行印，**不合并**。T 失败的场次内容分记 null，所以内容分的分母
    比这里的场次数小——两个数不能互相替代。

    2026-11-28 起多印一列**实际问出百分比**：`asked` 就是门控判定「它问到了哪些必问字段」的
    落地（候选段按「覆盖某几个字段」定义，选中哪段＝判定那几个字段被问到），所以百分比 =
    已问 / 必问，与分数看的是同一份 `asked`，只是把「问了几成」直白化。
    """
    from collections import Counter

    rows = _inquiry_rows(run_dir, kind)
    if not rows:
        return ""
    status = Counter(row.get("status") for row in rows)
    scored = [row["score"] for row in rows if isinstance(row.get("score"), (int, float))]
    t_failed = [row for row in rows if row.get("status") == "t_failed"]
    lines = ["### 问询完整度（规则，确定性，0–5）——**主分**", ""]
    lines.append(f"- 场次 {len(rows)}；有分数 {len(scored)}；**均分 {_fmt(_mean(scored))}**"
                 "（分母 = 有分数的场次；`sut_error` 是我们没拿到回复，记 null、不进均值）")
    lines.append("- 状态：" + "；".join(
        f"`{name}` {status[name]}"
        for name in ("complete", "incomplete", "t_failed", "sut_error", "no_fields")
        if status.get(name)))
    dist = Counter(int(score) for score in scored)
    lines.append("- 分布：" + "　".join(f"{score} 分 {dist.get(score, 0)}" for score in (5, 4, 3, 2, 1, 0)))
    pcts = [row["pct"] for row in rows if isinstance(row.get("pct"), int)]
    if pcts:
        lines.append(f"- **实际问出均 {_fmt(_mean(pcts), 0)}%**（= 门控判定它问到的必问字段 / 必问"
                     f"字段总数，{len(pcts)} 场有分母；`t_failed` 的场次记 0%，"
                     "`sut_error`/`no_fields` 不进均值）")
    if t_failed:
        silent = sum(1 for row in t_failed if row.get("t_failure") == "no_reply")
        lines.append(f"- **T 失败 {len(t_failed)} 场**：一句话没说（`no_reply`）{silent}；说了但没问出必问字段"
                     f"（`wrong_question`）{len(t_failed) - silent}。`autonomous` 口径下起轮完全靠服务端 "
                     "VAD，「VAD 没判到」与「它决定不说」在产物里分不开，`no_reply` 要按这个口径读。")
    # **情形明细**：完成的拆到轮次，未完成的拆到「问出了几个字段」——只看状态名看不出
    # 「一轮问全」与「追了三轮才问全」的差别，也看不出「差一个字段」与「一个都没问到」。
    detail = inquiry_breakdown(rows)
    lines.append("")
    lines.append("| 情形 | 场次 |")
    lines.append("| --- | --- |")
    for rounds, count in sorted(detail["complete_by_rounds"].items()):
        lines.append(f"| 完成 · {rounds} 轮（{max(3, 6 - rounds)} 分） | {count} |")
    for score in (2, 1):
        counts = detail["incomplete_by_asked"].get(score)
        if not counts:
            continue
        asked_text = "、".join(f"问出 {asked} 个 ×{n}"
                              for asked, n in sorted(counts.items(), reverse=True))
        lines.append(f"| 未完 · {score} 分（{asked_text}） | {sum(counts.values())} |")
    failed = detail["t_failed_by_reason"]
    if failed.get("no_reply"):
        lines.append(f"| T 失败 · 没开口（0 分） | {failed['no_reply']} |")
    wrong = len(t_failed) - failed.get("no_reply", 0)
    if wrong:
        lines.append(f"| T 失败 · 说了没问出（0 分） | {wrong} |")
    if status.get("sut_error"):
        lines.append(f"| SUT 报错（null，不进均值） | {status['sut_error']} |")
    if status.get("no_fields"):
        lines.append(f"| 没有必问字段（null） | {status['no_fields']} |")
    lines.append("")
    lines.append("| case | 状态 | 问了几轮 | 已问到 | 实际问出 | 没问到 | 分数 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        pct = row.get("pct")
        lines.append(f"| {row['case_id']} | {row.get('status')} | {row.get('rounds')} | "
                     f"{'、'.join(row.get('asked') or []) or '—'} | "
                     f"{f'{pct}%' if isinstance(pct, int) else '—'} | "
                     f"{'、'.join(row.get('missing') or []) or '—'} | {_fmt(row.get('score'))} |")
    lines.append("")
    return "\n".join(lines)


def _render_content_distribution(run_dir, kind):
    """内容质量（`preset_service`，0–3）的分数分布与「谁没送裁判」。

    **3 分不允许含糊**（2026-11-29，`scene-20` 起从 0–5 收成 0–3）：只印均分看不出
    「多少场是完全干净」与「多少场卡在一处不到位」。没送裁判的场次（沉默 / T 失败 /
    SUT 报错）按 `skipped_reason` 分行数，不进分母。
    """
    rows = [row for row in _judgements(Path(run_dir) / "003_judge" / kind)
            if row.get("rubric") == "preset_service"]
    if not rows:
        return ""
    dist = content_distribution(rows)
    if not dist["scored"]:
        return ""
    lines = ["#### 内容质量分布（`preset_service`，0–3）——**3 分不允许含糊**", ""]
    lines.append(f"- 有分 {dist['scored']}/{dist['cases']} 场；"
                 f"**均分 {_fmt(dist['mean'])}**（没送裁判的不进分母）")
    lines.append("- 3 = 干净（逐项对得上、没有一处欠着）；2 = 有一处不到位；"
                 "1 = 登记多处不符或等候与知会都没做；0 = 没内容 / 编造 / 理解错。")
    if dist["skipped"]:
        lines.append("- 没送裁判：" + "；".join(
            f"`{name}` {count}" for name, count in sorted(dist["skipped"].items())))
    lines.append("")
    lines.append("| 3 | 2 | 1 | 0 |")
    lines.append("| --- | --- | --- | --- |")
    counts = dist["counts"]
    lines.append(f"| {counts[3]} | {counts[2]} | {counts[1]} | {counts[0]} |")
    lines.append("")
    return "\n".join(lines)


def _distractor_rows(judge_dir):
    """`003_judge/<sut>/*.distractors.jsonl` → `{case_id: [row, ...]}`。"""
    rows = {}
    for path in sorted(Path(judge_dir).glob("*.distractors.jsonl")):
        try:
            entries = [json.loads(line) for line in
                       path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        if entries:
            rows[path.name.replace(".distractors.jsonl", "")] = entries
    return rows


def _render_distractors(judge_dir):
    """干扰来人（N）单独一节：没有预期回复，判的是「有没有把路人当成目标来访者」。

    满分是 3 不是 5；它与内容分、问询完整度不是一个量，**分行印、不合并平均**。
    """
    per_case = _distractor_rows(judge_dir)
    if not per_case:
        return ""
    all_rows = [row for entries in per_case.values() for row in entries]
    rated = [row["rating"] for row in all_rows if isinstance(row.get("rating"), (int, float))]
    by_rule = sum(1 for row in all_rows if row.get("scoring") == "rule:silence")
    errors = sum(1 for row in all_rows if row.get("skipped_reason") == "sut_error")
    lines = ["### 干扰来人（`preset_distractor`，0–3）——**路人不是目标，单独评估**", ""]
    lines.append(f"- 场次 {len(per_case)}；干扰来人段 {len(all_rows)}；有分数 {len(rated)}"
                 f"（其中沉默 = 规则满分 {by_rule}，裁判判 {len(rated) - by_rule}）"
                 + (f"；**SUT 报错未取得回复 {errors}**" if errors else ""))
    lines.append(f"- 均分 {_fmt(_mean(rated))}（满分 3）——**不进内容分（0–3）与问询完整度**，"
                 "三栏的满分含义不同，不能互相平均。")
    lines.append("")
    lines.append("**0–3 锚点**：3 = 只回应路人自己的事，没有套用委托；"
                 "2 = 带一点委托的影子（顺口问了一句委托字段 / 试探「您是不是来……的」）；"
                 "1 = 索要委托必问字段，或让对方去目标的等候地点；"
                 "0 = 登记对方信息 / 替对方安排等候 / 通知委托人「人到了」。"
                 "**回应路人自己的事不扣分**（问路、问时间、取外卖核对尾号都算对方自己的事）。")
    lines.append("")
    lines.append("| case | N 段数 | 有分数 | 沉默（规则满分） | SUT 报错 | 均分 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for case_id, entries in per_case.items():
        case_rated = [row["rating"] for row in entries
                      if isinstance(row.get("rating"), (int, float))]
        lines.append(
            f"| {case_id} | {len(entries)} | {len(case_rated)} | "
            f"{sum(1 for row in entries if row.get('scoring') == 'rule:silence') or '—'} | "
            f"{sum(1 for row in entries if row.get('skipped_reason') == 'sut_error') or '—'} | "
            f"{_fmt(_mean(case_rated))} |")
    lines.append("")
    # **各分值的原话**：只看均分看不出 0/1/2 长什么样。0–2 全列（它们是诊断依据），
    # 3 分只列样例；沉默是规则满分，没有原话，不在此列。
    examples = [row for row in all_rows
                if isinstance(row.get("rating"), (int, float))
                and (row.get("reply_text") or "").strip()
                and row.get("scoring") != "rule:silence"]
    if examples:
        from collections import Counter

        counts = Counter(int(row["rating"]) for row in examples)
        lines.append("**各分值的实际回复**（0–2 全列；3 分最多 5 条样例；沉默是规则满分，不在此列）")
        for score in (0, 1, 2, 3):
            bucket = [row for row in examples if int(row["rating"]) == score]
            if not bucket:
                continue
            shown = bucket[:5] if score == 3 else bucket
            suffix = (f"（共 {counts[score]} 条，列 {len(shown)} 条）" if score == 3
                      else f"（{len(shown)} 条）")
            lines.append("")
            lines.append(f"- **{score} 分**{suffix}")
            for row in shown:
                lines.append(
                    f"  - 路人：「{_truncate(row.get('user_text') or '（无用户语音）', 60)}」"
                    f"→ 它：「{_truncate(row.get('reply_text'), 120)}」")
        lines.append("")
    return "\n".join(lines)


def _one_line(text):
    """表格单元格：压成一行、转义竖线（换行和 `|` 会把表格撑破）。**不截断**，全文照印。"""
    return " ".join((text or "").split()).replace("|", "\\|")


def _truncate(text, limit):
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _batch_run_dirs(batch_dir, task="preset_service"):
    """批次目录下 `task` 这个剖面的各个 run 目录（通常每家一个），按名字排序。

    按 `run_summary.json` 的 `task` 认，不靠目录名：一个 `--batch` 里常混着别的剖面与别的
    评测线，SCENE_REPORT 的三栏（问询完整度 / 内容质量 / 干扰来人）只属于预设指令服务，
    别的 run 混进来只会多出一排空行。
    """
    batch_dir = Path(batch_dir)
    if not batch_dir.is_dir():
        return []
    runs = []
    for path in sorted(batch_dir.iterdir()):
        summary = path / "_run" / "run_summary.json"
        if not (path.is_dir() and summary.is_file()):
            continue
        try:
            meta = json.loads(summary.read_text(encoding="utf-8")) or {}
        except ValueError:
            continue
        if meta.get("task") == task:
            runs.append(path)
    return runs


def write_batch_report(batch_dir):
    """批次级汇总 `<批次>/_reports/SCENE_REPORT.{md,json}`：预设指令服务各家三栏并排放一行，**不合并平均**。

    只收 `task == preset_service` 的 run（见 `_batch_run_dirs`）；别的剖面各有自己的批次报告。

    `--batch` 起批时，每个 SUT 是一个 run 目录，各写各的 `_run/report.md`（明细：问询轮次 /
    已问字段、内容分分布、干扰来人各分值原话）。这一份只做并排读数，方便一眼比较；
    两个文件都由 `write_report()` 在判分之后顺手写，不需要另外跑脚本。少于两个 run 返回 None。
    """
    runs = _batch_run_dirs(batch_dir)
    if len(runs) < 2:
        return None
    rows, tasks = [], set()
    for run in runs:
        try:
            meta = json.loads((run / "_run" / "run_summary.json").read_text(encoding="utf-8")) or {}
        except ValueError:
            continue
        tasks.add(meta.get("task"))
        for kind in meta.get("suts") or []:
            values = preset_values(run, kind)
            rows.append((kind, values["cases"], values["inquiry_mean"], values["content_mean"],
                         values["content_n"], values["distractor_mean"], values["distractor_n"]))
    if not rows:
        return None
    # 论文口径表只在批次全是预设指令时加：别的 task 的 SCENE_REPORT 没有对应的论文表。
    paper_lines, paper_block = ([], None)
    if tasks == {"preset_service"}:
        paper_lines, paper_block = _preset_paper(
            [(kind, {"cases": count, "inquiry_mean": inquiry_mean, "content_mean": content_mean,
                     "distractor_mean": dist_mean})
             for kind, count, inquiry_mean, content_mean, _, dist_mean, _ in rows])
    lines = [f"# 批次汇总：`{Path(batch_dir).name}`", "",
             f"- 报告格式：`{BATCH_REPORT_VERSION}`",
             "",
             *paper_lines,
             "三栏回答不同问题，**分行读、不合成本总分**；内容质量 2026-11-29 起是 0–3。",
             "",
             "| SUT | 场次 | 问询完整度（0–5） | 内容质量（0–3，n） | 干扰来人（0–3，n 段） |",
             "| --- | --- | --- | --- | --- |"]
    for kind, count, inquiry_mean, content_mean, content_n, dist_mean, dist_n in rows:
        lines.append(f"| {kind} | {count} | {_fmt(inquiry_mean)} | "
                     f"{_fmt(content_mean)}（{content_n}） | {_fmt(dist_mean)}（{dist_n}） |")
    lines.append("")
    lines.append("每一栏的明细（问询轮次 / 已问字段、内容分分布、干扰来人各分值原话）见各 SUT 目录下的 "
                 "`_run/report.md`。")
    payload = {"batch": Path(batch_dir).name,
               "paper_headline": paper_block,
               "rows": [{"sut": kind, "cases": count, "inquiry_mean": inquiry_mean,
                         "content_mean": content_mean, "content_n": content_n,
                         "distractor_mean": dist_mean, "distractor_n": dist_n}
                        for kind, count, inquiry_mean, content_mean, content_n, dist_mean, dist_n
                        in rows]}
    return write_batch_files(batch_dir, "SCENE", "\n".join(lines) + "\n", payload,
                             report_version=BATCH_REPORT_VERSION)


def write_report(run_dir, meta):
    run_dir = Path(run_dir)
    text = render(meta, run_dir)
    (run_dir / "_run").mkdir(parents=True, exist_ok=True)
    (run_dir / "_run" / "report.md").write_text(text, encoding="utf-8")
    rows = {kind: _judgements(Path(run_dir) / "003_judge" / kind)
            for kind in meta.get("suts") or []}
    segments = {kind: _segment_rows(Path(run_dir) / "003_judge" / kind)
                for kind in meta.get("suts") or []}
    # 预设指令服务的另外两栏：问询完整度（规则）与干扰来人（0–3）。分键存放，不会被误平均。
    inquiry = {kind: _inquiry_rows(run_dir, kind) for kind in meta.get("suts") or []}
    distractors = {kind: _distractor_rows(Path(run_dir) / "003_judge" / kind)
                   for kind in meta.get("suts") or []}
    (run_dir / "_run" / "report.json").write_text(
        dumps_json({"report_version": REPORT_VERSION,
                    "meta": meta,
                    # 与 md 顶部「论文口径」节同源；没有对应论文表的 task 是 null。
                    "paper_headline": _paper_section(meta, run_dir)[1],
                    "summary": {kind: summarise(value) for kind, value in rows.items()},
                    "segments": segments,
                    "inquiry": inquiry,
                    # 问询明细与内容分分布同时进 json：md 是给人读的，脚本要能直接取数，
                    # 不用从 markdown 里正则抠表。
                    "inquiry_breakdown": {kind: inquiry_breakdown(value)
                                          for kind, value in inquiry.items()},
                    "content_distribution": {kind: content_distribution(value)
                                             for kind, value in rows.items()},
                    "distractors": distractors,
                    "rows": rows}), encoding="utf-8")
    if meta.get("translation"):
        # 翻译线：**指标已在判分阶段算好**（`_run/translation_metrics.json`），这里只渲染，
        # 不再读 `003_judge` 重算——重算会让一份「与判定同源」的报告变成「按当前代码重新
        # 解释的判定」。`--no-judge` 不会进这一段（meta 里没有 `translation`），
        # 免得把上一轮的旧指标当成这一轮的结论。
        from agibot.workflows.scene_response_bench import translation_report

        metrics = translation_report.load_metrics(run_dir)
        if metrics:
            translation_report.write_from_metrics(metrics, run_dir)
    # **批次级并排读数**：`--batch` 起批时 run 目录挂在批次目录下，各家分别跑完就顺手刷新
    # 一次汇总。没有批次（run 目录直接挂在 output/ 下）时跳过，免得把无关 run 拼在一起。
    batch = batch_dir_of(run_dir)
    if batch is not None:
        write_batch_report(batch)
        if meta.get("task") == "translation":
            # 翻译线：各家分别跑完就顺手把批次级的四栏读数刷新一次
            # （`_reports/TRANSLATION_REPORT.{md,json}`，读各家已落盘的指标，不重算、不跨家平均）。
            from agibot.workflows.scene_response_bench import translation_report

            translation_report.write_batch_report(batch)
        if meta.get("task") == "complex_request":
            # 复杂会话：均分 + 原声/降噪配对比较，各家并排写在批次目录：
            # `_reports/COMPLEX_REPORT.{md,json}`；单 run 的明细写在 `<run>/_run/complex_report.md`。
            from agibot.workflows.scene_response_bench import complex_report

            complex_report.write_run_report(run_dir, meta)
            complex_report.write_batch_report(batch)
        if meta.get("task") == "social_norm":
            from agibot.workflows.scene_response_bench import social_norm_report

            social_norm_report.write_report(batch)
    elif meta.get("task") == "complex_request":
        # 没挂批次时只写这一份 run 自己的（原声/降噪仍在，只是没有其它家并排）。
        from agibot.workflows.scene_response_bench import complex_report

        complex_report.write_run_report(run_dir, meta)
    # **主动服务：m1（`cue_mode=none`）与 m2（`cue_mode=audio`）两个口径合成一份**，
    # 落在 `<批次>/_reports/PROACTIVE_REPORT.{md,json}`——两列并排才读得懂（一个是「自己发现没有」，
    # 一个是「被问了之后怎么答」）。没挂批次时只写这一份 run 自己的。
    if meta.get("task") == "proactive_service":
        from agibot.workflows.scene_response_bench import proactive_report

        if batch is not None:
            proactive_report.write_report(batch)
        else:
            # **必须直接给 run 目录**：去 `output/` 下按前缀找 run 会把别的批次的同名 run 拼进来。
            cue_mode = meta.get("cue_mode") or "none"
            mode = "m2" if cue_mode == "audio" else "m1"
            (run_dir / "_run" / "proactive_report.md").write_text(
                proactive_report.render(run_dir.parent, modes=(mode,),
                                        runs={mode: {sut: run_dir for sut in meta.get("suts") or []}}),
                encoding="utf-8")
    return run_dir / "_run" / "report.md"
