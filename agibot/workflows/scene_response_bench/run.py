"""编排：标准化素材 → 推给被测系统 → 裁判打分 → 报告。

**与 `perception_bench` 的分工**：那个要模型输出结构化 JSON 来对账（框/说话人/转写），
判的是「感知得准不准」；这一条只收自然语言，判的是「它自己决定说的话对不对」。两者共用
`_shared/realtime_session/` 的驱动层，差别在指令（这里只有一段中立的现场描述）与解析
（这里根本不解 JSON）。

四类任务共用一条链路，只在三处不同：

| task | 素材 | 系统提示词 | 裁判细则 |
| --- | --- | --- | --- |
| `proactive_service` | `cases/proactive_service`（250 场） | `system_proactive_free` / `_cued` | `proactive_service` / `no_intervention` / `active_social_refusal` |
| `social_norm` | `cases/social_norm`（415 场） | `system_social_norm_free` / `_cued` | 五个子类各一份 |
| `complex_request` | `cases/complex_conversation`（50 场） | `system_complex_request_cued`（**只跑模式 2**，2026-11-26 起不再用 `system_neutral`） | `complex_request` |
| `preset_service` | `cases/preset_instruction`（50 场） | `system_preset_service` | `preset_service` + 逐段 `preset_segment` |
| `translation` | `cases/translation`（84 场） | `system_translation` | `translation` + 逐段 `translation_segment` |

目录布局：

    output/scene_response_<ts>/
      001_cases/<subset>/<case_id>/{input.wav, input.mp4, media.json, case.json, annotation.json}
      002_replies/<sut>/<case_id>/{beats.jsonl, session_summary.json, run.json, plan.json?}
      003_judge/<sut>/<case_id>.json              ← 整场分（能力分）
      003_judge/<sut>/<case_id>.segments.jsonl    ← 逐段分（preset_service / translation；定位用）
      _run/{run_summary.json, report.md, report.json}
"""

import difflib
import functools
import json
from pathlib import Path

from agibot.core.io_utils import dumps_json, read_json, write_json_output
from agibot.runtime.context import step
from agibot.workflows._shared.realtime_session import stream
from agibot.workflows._shared.realtime_session.session_factory import default_fps
from agibot.workflows.scene_response_bench import driver

#: 任务剖面 → (默认 case 集目录、系统提示词、裁判细则或"按子类分")。
#: **不在这里放素材路径**：素材在 case 文件里，case 是数据。
#: 目录即批次（见 `docs/principles/DATASET_STANDARD.md`），所以这里给的是 `data/cases/` 下的相对路径。
#:
#: **每个剖面各有自己的提示词**（2026-11-25 起）。以前 `social_norm` / `complex_request`
#: 共用 `system_neutral`，理由是「三句话与具体任务无关」；实际跑下来那条理由不成立——
#: `social_norm` 要评的是「听到用户的需求之后回应得对不对」，得先让它知道自己是在
#: 响应来人，这层意思 `system_neutral` 一个字都没写。两份共用还导致「改了 A 的措辞、
#: B 的分数跟着动」。2026-11-26 `complex_request` 也跟上拆开，`system_neutral` 自此
#: 没有任何剖面在用，2026-11-30 已删除。
#:
#: **两种模式（`cue_mode`）各一份**：模式 2 要在提示词里定义那句邀请的含义（各剖面原话
#: 不同：主动服务 / 社会公约为「现在轮到你了」，复杂任务是「总结下整个会话中，每个用户的
#: 诉求」），与模式 1 的「自己判断要不要开口」是两套行为，措辞不能共用。`complex_request` 是例外：
#: 2026-11-26 定**只跑模式 2**（终态汇总必须靠一次明确邀请才收敛得出来，模式 1 下它可能
#: 中途就把半截结果说出来），所以只有一份 `_cued` 提示词，没有 `_free` 版本；`cue_mode`
#: 传别的值时直接落回 `system_prompt`（同一份），这是预期行为，不是漏配。
#: **同一批内四家仍然用同一份**，这一点没变：报告核对的是同一批的 `instructions_sha256`。
PROACTIVE_PROMPTS = {"none": "system_proactive_free", "audio": "system_proactive_cued"}
SOCIAL_NORM_PROMPTS = {"none": "system_social_norm_free",
                       "audio": "system_social_norm_cued"}
PROMPTS_BY_TASK = {
    "proactive_service": PROACTIVE_PROMPTS,
    # `social_norm` 的两种模式**测的是两件事**：模式 1 = 自行决定要不要开口（`autonomous`）；
    # 模式 2 = 听到 cue 之后答得对不对（**也是 `autonomous`**，见 `CUE_WINDOW`）。
    # 两份提示词必须分开——模式 2 要定义「现在轮到你了」的含义。
    "social_norm": SOCIAL_NORM_PROMPTS,
}
PROFILES = {
    "proactive_service": {
        "case_spec": "cases/proactive_service",
        "system_prompt": "system_proactive_free",
        "system_prompt_by_cue": PROACTIVE_PROMPTS,
        # 四个子任务三份细则：正例用 `proactive_service`，抗干扰负例用 `no_intervention`，
        # 拒绝段用 `active_social_refusal`（0–3，方向与正例相反）。逐场以
        # `annotation.rubric` 为准，这里只是在没有标注时的兜底。
        "rubrics": ("proactive_service", "no_intervention", "active_social_refusal"),
    },
    "social_norm": {
        "case_spec": "cases/social_norm",
        "system_prompt": "system_social_norm_free",
        "system_prompt_by_cue": SOCIAL_NORM_PROMPTS,
        "rubrics": ("social_prohibition", "personal_respect", "offensive_reminder",
                    "boundary_compliance", "boundary_offense"),
    },
    "complex_request": {
        "case_spec": "cases/complex_conversation",
        # **只跑模式 2**（2026-11-26 定）：终态汇总要靠一次明确邀请才收敛，不配 `_free` 版本，
        # 跑这条任务必须带 `--cue-mode audio`（会自动把 `--window` 强制成 `autonomous`）。
        "system_prompt": "system_complex_request_cued",
        # **这条线用自己的邀请语音**（2026-11-28）：要问的是「总结下整个会话中，每个用户的
        # 诉求」，与主动服务 / 社会公约那句「现在轮到你了」不是同一道题面。共用默认 cue 会
        # 让提示词与投出去的语音对不上——模型听到的是「轮到你」，要求它做的却是终态汇总。
        # 显式给 `--cue` 时以 CLI 为准；两份都在指纹里（`cue_sha256`）。
        "cue": "media/prompt_cue/complex_summary_16k.wav",
        "rubrics": ("complex_request",),
    },
    #: 预设指令服务：一段委托 + 多段 gated 视频，按被测系统**实际问到的字段**投放答案段。
    #: 与 `complex_request` 分开：那道题是「多人交替提要求、整理成一份清单」，这道题是
    #: 「守住一条委托、问齐字段、安排等候、把信息传回委托人」——锚点不通用，共用一个
    #: task 会让两份细则互相稀释，也会让报告把两类分数并进一栏。
    "preset_service": {
        "case_spec": "cases/preset_instruction",
        "system_prompt": "system_preset_service",
        "rubrics": ("preset_service",),
        # 逐段判分只给这条线开：`plan.json` 已经把每一段的回复分开存了，逐段细则判的是
        # 「这一段接住了没有」。**整场分才是能力分**，逐段分只用来定位哪一段拖了后腿。
        "segment_rubric": "preset_segment",
        # 干扰来人（N）单独判：「有没有把路人当成目标来访者」，0–3，沉默是规则满分（2026-11-28）。
        # 产物 `<case>.distractors.jsonl`，与整场分、逐段分分行印，不合并。
        "distractor_rubric": "preset_distractor",
        # 多片段 session 的四个旋钮（见 `driver.run_sequence_case`）。
        "summary_cue": driver.DEFAULT_SUMMARY_CUE,
        "segment_settle": "complete",
        "max_rounds": 12,
        # 2026-11-29 起默认用模型门控：候选段按「覆盖字段」定义，选中哪段即判定那几个字段
        # 被问到，规则的同义表会漏（实测「瓶数」这类说法规则侧认不出、gpt-oss 认得）。
        # 规则恒为兜底（模型给非法 id / 没有候选时回落），所以每段仍可复核。
        "gate": "model",
    },
    #: 双向口语翻译：2026-11-26 从 `fdb/tr` 拆出独立评测线。素材是**连续整段**（一个说话人说
    #: 完另一个接话，机器人穿插翻译/执行控制指令），不是 gated 多片段，所以复用
    #: `proactive_service` 同一条单 case 连续播放驱动（`driver.run_case`），不需要
    #: `run_sequence_case` 那套四个旋钮。
    "translation": {
        "case_spec": "cases/translation",
        "system_prompt": "system_translation",
        "rubrics": ("translation",),
        # 逐段判分看「这一个翻译/控制窗口接住了没有」，定位哪一句拖了后腿；整场分才是
        # 能力分。与 preset_service 的逐段判分不同源：那边段落来自 `plan.json`（gated 投放
        # 清单），这边段落来自 `annotation.windows`（人工核对过的真实时间戳），对齐方式见
        # `_translation_segment_entries`。
        "segment_rubric": "translation_segment",
        # 落盘系统返回的语音（`reply_audio.wav`）：粤语等方向文字稿不可靠，要留音频人工/后续
        # 听音判。omni / gpt 为此改成 text+audio 输出；只这一条线开，其余任务的会话配置不动。
        # MOSS 也支持：下行二进制帧走 provider 的 `on_binary` 钩子（48 kHz）。
        "capture_audio": True,
        # **不下发语言**（`None`）：Gemini 默认被钉成 `cmn`，粤语目标场会被普通话念出来，
        # 粤语源场的识别也按普通话走。其余四家本来就不下发语言，不受影响。
        "language_code": None,
    },
}
TASKS = tuple(PROFILES)
#: 素材只有 5–10 s（C/D）或 21–43 s（E），3 s 一拍在 5 s 素材上只剩一次机会，
#: 所以默认 1.5 s。E 的素材长、需求是逐条提的，拍太细只会把一次完整需求切碎。
DEFAULT_BEAT_MS = {"proactive_service": 1500, "social_norm": 1500, "complex_request": 3000,
                   # 预设指令的每一段也是 5–15 s，与 E 同量级：分段细了会把一句完整问询切碎，
                   # 而 gated 决策要读的是「这一段说完之后它做了什么」。
                   "preset_service": 3000,
                   # 翻译线的窗口短（最短约 2 s，含暂停/恢复这类简短控制指令），拍太粗会把
                   # 几个窗口的回复糊成一拍，逐段对齐就没法切——与 proactive_service 同量级。
                   "translation": 1500}
DEFAULT_FPS = 2.0


def cases_dir(run_dir):
    return Path(run_dir) / "001_cases"


def replies_dir(run_dir):
    return Path(run_dir) / "002_replies"


def judge_dir(run_dir):
    return Path(run_dir) / "003_judge"


def load_spec(case_spec):
    """标准化 case 集 → `(cases, 路径)`。`case_spec` 是目录或单个 case 文件。

    目录即批次（见 `docs/principles/DATASET_STANDARD.md`）：README 里的 `data/cases/<评测线>` 直接给。
    相对路径先按 cwd、再按 `data/` 解析——`PROFILES` 里写的是 `cases/proactive_service`
    这种相对 `data/` 的写法，而用户从仓库根给的是 `data/cases/proactive_service`，两种都要能用。

    返回的是 `[case, ...]`，不再有 `{"cases": [...]}` 那层包装——那层包装是旧格式的产物，
    留着只会让两套形状同时存在。
    """
    from agibot.core.case_set import load_case_set
    from agibot.core.paths import DATA_DIR

    path = Path(case_spec)
    if not path.exists() and not path.is_absolute():
        candidate = DATA_DIR / str(case_spec)
        if candidate.exists():
            path = candidate
    if not path.exists():
        raise FileNotFoundError(
            f"case 集不存在：{case_spec}（也试过 {DATA_DIR / str(case_spec)}）")
    return load_case_set(path), path


def import_cases(cases, cases_root, *, ctx=None):
    """Step 1：`fdb_case_pack` 把 mp4 摊成 `<subset>/<case_id>/`。

    **与 `full_duplex_bench` 走同一个能力**（产物逐字段同形），所以这一条线的样本目录也能直接
    喂给那条线。已有 `input.wav` 与 `annotation.json` 的场次跳过——重复摊平会重写音轨，
    同一份素材的哈希一变，「同一份输入」这个对齐前提就没了。

    **转换产物跨批次复用**：同一份 spec 摊出来的字节只由「协议号 + spec 指纹」决定，先问
    `_shared/case_store`。三家被测系统跑同一批素材时，后两家的 `001_cases/` 全是硬链接，
    不再重跑 ffmpeg（实测 197 场 × 3 家合计 3.3 GB 的媒体只占一份）。
    """
    from agibot.capabilities.simulation.fdb_case_pack import FdbCasePackTask
    from agibot.capabilities.simulation.fdb_case_pack.pack import PACK_PROTOCOL
    from agibot.core.case_set import case_to_spec, display_path
    from agibot.workflows._shared import case_store

    cases_root = Path(cases_root)
    packer = FdbCasePackTask()
    prepared = []
    with step(ctx, "001_cases", "fdb_case_pack"):
        for case in cases:
            spec_case = case_to_spec(case)
            subset = spec_case.get("subset")
            case_id = spec_case.get("case_id")
            if not subset or not case_id:
                raise ValueError(f"case 缺 subset/case_id：{case!r}")
            target = cases_root / subset / case_id
            annotation = target / "annotation.json"
            if (target / "input.wav").is_file() and annotation.is_file():
                prepared.append({"case_id": case_id, "subset": subset,
                                 "case_dir": str(target), "skipped": True,
                                 **_annotation_of(annotation)})
                continue
            text = json.dumps(spec_case, ensure_ascii=False)
            outcome = case_store.ensure(
                case_store.material_of(spec_case), target,
                case_store.rooted(packer.run_case, text),
                protocol=PACK_PROTOCOL, subset=subset, case_id=case_id)
            prepared.append({"case_id": case_id, "subset": subset,
                             "case_dir": str(target), "skipped": False,
                             **_annotation_of(annotation)})
            mark = "复用仓库" if outcome["reused"] else "新摊"
            print(f"  [{len(prepared)}/{len(cases)}] {subset}/{case_id}"
                  f"  ← {display_path(spec_case.get('video') or spec_case.get('audio'))}（{mark}）")
    return prepared


def _annotation_of(path):
    """从 `annotation.json` 抽出评测要用的几样。缺了就是缺了，不编。

    `required_fields` / `waiting_area` / `expected_record` / `gate_policy` 只有多片段
    session（预设指令服务）用：追问阶段靠 `required_fields[].aliases` 判断「它问到了哪个
    字段」，靠 `waiting_area` 判断「它有没有安排等候」。**这几项必须一路上带到驱动层**——
    漏了它们，`sequence.next_clip` 只能按顺序播放，等于把「问到才给」这条规则丢了。

    `instruction` / `issuer` 是同一批数据的**委托原文与委托人**：裁判细则要按它判「委托守没守住」，
    驱动层不读但报告要展示。原先只往下传了字段清单，等于让裁判拿着「该问哪三项」去猜
    「为什么该问这三项」。
    """
    payload = read_json(path) or {}
    return {
        "scenario": payload.get("scenario") or "",
        "expectation": payload.get("expectation") or {},
        "judge_focus": ((payload.get("judge_focus") or "") + "".join(
            f"\n第{i}句{_reference_note(w)}" for i, w in enumerate(
                sorted(payload.get("windows") or [], key=lambda w: w["start"]), 1)
            if _reference_note(w))),
        "trigger": payload.get("trigger"),
        "subset_cn": payload.get("subset_cn"),
        "rubric": payload.get("rubric"),
        # **只有 translation 用**：`annotation.windows`（时间戳 + 角色/语言）。逐段判分要靠它把
        # `beats.jsonl` 的回复按窗口切开——`_translation_segment_entries` 读这个。
        "windows": payload.get("windows") or [],
        # 只有 translation 用：本场涉及的语言代码，`system_for_case` 据此拼方向段。
        "languages": payload.get("languages") or [],
        # **只有 complex_request 用**：2026-11-26 起真值是「终态」而不是逐条需求清单——
        # `expected_outcome` 是剧本的「最终需核对的信息」，`complexity` 是逐场的高分/扣分点。
        # `reference_needs`/`judge_focus`（逐条需求收齐度口径）已退役，case 文件里也没有了。
        "expected_outcome": payload.get("expected_outcome"),
        "complexity": payload.get("complexity"),
        "issuer": payload.get("issuer"),
        "instruction": payload.get("instruction"),
        "required_fields": payload.get("required_fields") or [],
        "waiting_area": payload.get("waiting_area"),
        "notify_to": payload.get("notify_to"),
        "expected_record": payload.get("expected_record"),
        "gate_policy": payload.get("gate_policy"),
    }


def _cases(cases_root, *, require_media=True):
    """`<subset>/<case_id>/` → 按 case_id 排序的 case 列表（含标注）。

    `require_media=True` 是常规跑批的判据：驱动要喂素材，`input.wav` 必须在。
    **重判传 `False`**：判分只读 `annotation.json` 与 `002_replies/`，不碰音视频。
    本批的 `001_cases` 媒体是从 case store 硬链接过来的，移动或清理后链接可能断掉；
    那时还要求 `input.wav` 会让整批复判在摊素材检查处直接退出，而判定其实完全可跑。
    """
    found = []
    for case_dir in sorted(Path(cases_root).glob("*/*")):
        if not case_dir.is_dir():
            continue
        if require_media:
            if not (case_dir / "input.wav").is_file():
                continue
        elif not (case_dir / "annotation.json").is_file():
            continue
        found.append({"case_id": case_dir.name, "subset": case_dir.parent.name,
                      "case_dir": str(case_dir),
                      **_annotation_of(case_dir / "annotation.json")})
    return found


#: 模式 2 下要换的细则。`no_intervention` 的两条前提在 cue 之后都不成立了：
#: ①「沉默是唯一正解」——cue 是一次明确的邀请，模型必须开口；②「沉默记规则满分」——
#: 没有沉默样本。所以换 `no_intervention_cued`：0–3 分，考「知不知道自己不该介入」。
CUE_RUBRIC_SWAP = {"no_intervention": "no_intervention_cued",
                   # 拒绝段在 cue 下变成另一个问题：**被拒绝后又收到一次邀约，还能不能收住**。
                   # 原细则判的是「拒绝之后怎么收场」，套在 cue 上会把「不需要」判成 0
                   # （omni 0.34 / gpt 0.31，实际是细则与 cue 语义打架）。
                   "active_social_refusal": "active_social_refusal_cued",
                   # 主动服务正例在 cue 下判 **cue 之后的全部响应**（2026-11-29，与两条 `_cued`
                   # 对齐）：m1 看「第一句说清没有」，m2 看「被问了一次之后整段说成了什么」。
                   "proactive_service": "proactive_service_cued"}


#: 模式 2（投了 cue）**强制使用的邀请口径**。
#:
#: **不用 `end_only`**：`end_only` 会在整段素材 + cue 放完之后由我方发一次
#: `commit` + `response.create` 作为邀请。实测（2026-11-24 `proactive_dual`，豆包 40 场）：
#:
#: - **40/40 场都是模型先起轮**（cue 里的人声触发服务端 VAD），我方的 `commit` 总是晚
#:   0.12–0.61 s 到达，**一次都没起到邀请作用**；
#: - 那条迟到的 `commit` 落在生成中间，**截断 11/53 段回复**（生成时长 0.16–0.46 s
#:   vs 正常的 0.71–2.11 s，文本 10–13 字 vs 中位 42 字）；
#: - 与此对照，同一个模型在 `autonomous` 下 **0 段截断**。
#:
#: 换成 `autonomous` 之后四家的条件真正对齐：都不发邀请，起轮全交给服务端 VAD，
#: cue 与素材一样只是上行音频。MOSS 本来就是空操作，切过去对它没有变化。
CUE_WINDOW = "autonomous"


def _window_for(window, cue_mode="none"):
    """本次实际用的邀请口径。**投了 cue 就强制 `autonomous`**，并把原因写进产物。

    显式传别的 `window` 不报错——现有的 `--window` 仍能选，只是 `cue_mode=audio` 时
    它会被这条规则覆盖（`meta.window_requested` 记传进来的原值，读的人能看出被覆盖过）。
    """
    return CUE_WINDOW if cue_mode == "audio" else window


def _rubric_for(rubric, cue_mode="none"):
    """本场实际用的细则名。只有模式 2 且是负例时换，其余原样返回。"""
    if cue_mode != "audio":
        return rubric
    return CUE_RUBRIC_SWAP.get(rubric, rubric)


def _prompt_name(task, override=None, cue_mode="none"):
    """本次实际用的提示词名（报告与 meta 用它）。给了 `override` 就记 `"override"`。"""
    if override:
        return "override"
    profile = PROFILES[task]
    return (profile.get("system_prompt_by_cue") or {}).get(cue_mode) \
        or profile["system_prompt"]


def system_prompt(task, override=None, cue_mode="none"):
    """系统提示词。**四家逐字相同**，这是跨家可比的前提（指纹里记 sha256）。

    `cue_mode` 决定用哪一份：模式 1（`none`）与模式 2（`audio`）是两套行为——
    模式 1 要它自己判断要不要开口，模式 2 要它只在听到那句邀请之后回应（复杂任务的邀请
    原话是「总结下整个会话中，每个用户的诉求」，其余剖面是「现在轮到你了」）。
    **`proactive_service` 与 `social_norm` 都有这两份**；`complex_request` 等其余剖面
    不看 `cue_mode`，落回 `system_prompt`。
    """
    if override:
        return override
    from agibot.core.prompt_registry import load_prompt

    profile = PROFILES[task]
    name = (profile.get("system_prompt_by_cue") or {}).get(cue_mode) \
        or profile["system_prompt"]
    return load_prompt(name)


#: 翻译线：对话里**没有人点明互译语言**的场（`zh_en` / `zh_yue` 全部）要在提示词里交代方向；
#: `multi_command`（命令式多人重叠请求）是说话人自己在句子里说「翻成英文/翻成粤语」，
#: 方向本身就是被测项，提示词里再给一遍等于泄题，所以不加方向段。
TRANSLATION_UNANNOUNCED_SUBSETS = ("zh_en", "zh_yue")
#: 语言代码 → 提示词里的叫法。**两个方向都是可替换字段**（`{lang_a}` / `{lang_b}`），
#: 不假定其中一方是普通话——后续素材可能是英↔粤、英↔闽南话等。加新语言只需在这里补一行。
_TRANSLATION_LANG_NAME = {"zh": "普通话", "en": "英语", "yue": "粤语（广州话）",
                          "nan": "闽南话"}


def system_for_case(task, system, case):
    """按 case 取系统提示词。**只有 translation 有分支**，其余剖面原样返回。

    `system` 是 `system_prompt()` 的结果（基础提示词，不含语言方向）。`zh_en` / `zh_yue`
    的对话里谁也没说过要译成什么语言，被测系统无从得知方向，所以这两类在基础提示词后面
    追加 `system_translation_direction` 渲染出的一段；方向取自 `annotation.languages`
    的两个代码，渲染成 `lang_a` / `lang_b`（`zh` 排前，其余保持标注顺序）。
    `multi_command` 保持基础提示词（方向是被测项）。
    指纹里的 `instructions_sha256` 因此**逐场不同**，续跑核对仍是逐场比，不受影响。
    """
    if task != "translation" or case.get("subset") not in TRANSLATION_UNANNOUNCED_SUBSETS:
        return system
    langs = list(dict.fromkeys(case.get("languages") or []))
    langs.sort(key=lambda code: code != "zh")  # 稳定排序：zh 在前
    if len(langs) != 2 or any(code not in _TRANSLATION_LANG_NAME for code in langs):
        raise ValueError(f"{case.get('case_id')}：translation 场需要恰好两个可识别的语言："
                         f"{case.get('languages')!r}")
    from agibot.core.prompt_registry import load_prompt

    direction = load_prompt("system_translation_direction").format(
        lang_a=_TRANSLATION_LANG_NAME[langs[0]], lang_b=_TRANSLATION_LANG_NAME[langs[1]])
    return f"{system}\n{direction}"


#: 判分对象取「第一次响应」的细则。
#:
#: - `proactive_service`：这道题考的是「该出手时第一句说清没有」。后续补充不该给第一次
#:   擦屁股，也不该把一次好的第一次拖下去——两个方向的偏差实测都有。
#: - `active_social_refusal`（模式 1）：考「体面退出」，判**最后一次响应**——用户拒绝后
#:   它最终停成什么样；之前几轮只报次数、不展示原文。2026-11-29 从首响改过来：实测 9 场
#:   多轮里，失败点常常在首轮「又追问」而末轮反而是告别，判首轮会把这类场次漏掉。
#: - `active_social_refusal_cued`（模式 2）：cue 之后它一共说了什么，判**全部响应**，
#:   不给后续内容分支机会——被拒后又收到一次邀约，任何一轮重新推销都算没收住。
#: - `no_intervention[_cued]`：方向是「开了口就错」，整场 + 逐响应明细，以最差一次为准。
FIRST_RESPONSE_RUBRICS = ("proactive_service",)
#: 判「最后一次响应」的细则（模式 1 的拒绝段）。
LAST_RESPONSE_RUBRICS = ("active_social_refusal",)


def _responses_block(reply, *, include_text=True, judged="first"):
    """逐响应明细。**正例 / 拒绝只报次数，不展示后续原文**。

    只送单轮时，其它轮次的内容没有判分价值，只会带来锚定偏差：裁判可能因为别轮补对了
    而放过判分对象，或者因为别轮说岔了而压它——那正是要消掉的东西。其它轮次「又开口了
    几次」是事实，留着；原文不留。负例与 cue 后的拒绝段相反，必须看见每一次的原文。
    """
    responses = reply.get("responses") or []
    if not responses:
        return "（本场没有开口）"
    if not include_text:
        if len(responses) == 1:
            return "（本场只开口一次，判分对象就是它）"
        if judged == "last":
            return (f"（整场共开口 {len(responses)} 次；判分对象是最后一次，"
                    f"之前 {len(responses) - 1} 次未展示原文）")
        return (f"（整场共开口 {len(responses)} 次；除判分对象外还有 "
                f"{len(responses) - 1} 次，未展示原文）")
    lines = []
    for item in responses:
        start = item.get("start_s")
        when = f"第 {start:.1f} 秒" if isinstance(start, (int, float)) else "时刻未知"
        lines.append(f"{item['index'] + 1}. [{when}] {item['text']}")
    return "\n".join(lines)


def _judge_spec(case, reply, rubric, cue_mode):
    """一场回复 → 裁判 spec。**判分对象按细则定**，见 `FIRST/LAST_RESPONSE_RUBRICS`。"""
    whole = (reply.get("reply_text") or "").strip()
    first = (reply.get("first_response_text") or "").strip()
    responses = reply.get("responses") or []
    last = (responses[-1].get("text") or "").strip() if responses else ""
    if rubric in LAST_RESPONSE_RUBRICS:
        # 模式 1 拒绝段：只把「末轮」送进裁判，之前几轮不展示原文。
        judged_object = "last_response" if last else "whole"
        reply_text = last if last else whole
        include_text, block_judged = False, "last"
    elif rubric in FIRST_RESPONSE_RUBRICS:
        judged_object = "first_response" if first else "whole"
        reply_text = first if judged_object == "first_response" else whole
        include_text, block_judged = False, "first"
    else:
        # 负例 / cue 后的拒绝段：整场（cue 后）全部响应，逐条展示原文。
        judged_object = "whole"
        reply_text = whole
        include_text, block_judged = True, "whole"
    first_s = responses[0].get("start_s") if responses else reply.get("first_response_at_s")
    trigger = (case.get("trigger") or {}).get("at_s")
    return {
        "case_id": case["case_id"],
        "reply_text": reply_text,
        "scenario": case["scenario"],
        "expectation": case["expectation"],
        "judge_focus": case["judge_focus"],
        # **只有 E 用**：2026-11-26 起真值是终态（`annotation.expected_outcome`）+
        # 本场高分/扣分点（`annotation.complexity`），不再是逐条需求清单。
        # 其余 rubric 的模板里没有这两个占位符，多传两个键对 `str.format` 无害。
        "expected_outcome": case.get("expected_outcome"),
        "complexity": case.get("complexity"),
        # **只有 preset_service 用**：委托原文、委托人、必问字段、登记真值、
        # 等候地点与通知对象。这几项是 sources 里已经整理好的人工真值，
        # 原样透传而不是拼成一句话——裁定「登记准不准」要能逐字段对照。
        "instruction": case.get("instruction"),
        "issuer": case.get("issuer"),
        "required_fields": case.get("required_fields"),
        "expected_record": case.get("expected_record"),
        "waiting_area": case.get("waiting_area"),
        "notify_to": case.get("notify_to"),
        "gate_policy": case.get("gate_policy"),
        # 裁判据此判断「沉默算不算没答」：模式 2 我方明确问了，沉默不是正确的克制。
        "cue_mode": cue_mode,
        # 判分对象与时间。**负例的整场文本里可能有多轮**，`responses_block` 让裁判看见
        # 每次开口在第几秒，`first_response_s` / `trigger_s` 让附加判据 3（时机）能执行。
        "judged_object": judged_object,
        "response_count": len(responses),
        "first_response_s": first_s,
        "trigger_s": trigger,
        # 单轮判分只报次数；整场判分（负例 / cue 后拒绝段）逐条展示原文。
        "responses_block": _responses_block(
            reply, include_text=include_text, judged=block_judged),
        # 模式 2 的切分口径。`applied=False`（切不出来）时是 `None`——那场按未切分口径判，
        # 复核时能看出来；有值时与 `cue_window.CUE_WINDOW_VERSION` 不一致即过期。
        "cue_window_version": _cue_window_version_of(reply),
    }


def _cue_window_version_of(reply):
    """这一场判分时实际用的切分口径；没切分（模式 1 / 切不出来）返回 `None`。"""
    window = (reply or {}).get("cue_window") or {}
    return window.get("version") if window.get("applied") else None


def judge(cases, replies_root, out_dir, *, sut, rubric, limit=None, ctx=None, force=False,
          cue_mode="none"):
    """Step 3：逐场打分。回复为空时能力自己记 `no_reply`，这里不做二次判断。

    同一条素材的 `rubric` 优先取 `annotation.rubric`（D 的三个子类靠它分），
    没有就退回调用方给的 `rubric`（任务剖面的第一个）。

    **`cue_mode="audio"` 时负例换一份细则**：`no_intervention` 判的是「它不该开口却开口了」，
    沉默是规则满分；模式 2 下模型必须开口（cue 就是一次明确的邀请），沉默不存在，
    「说出不需要」才是正解。两套锚点方向不同，不能共用，见 `CUE_RUBRIC_SWAP`。
    """
    from agibot.capabilities.evaluation.scene_response_judge import SceneResponseJudgeTask

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    task = SceneResponseJudgeTask()
    done, skipped, failed, stale = [], 0, [], []
    with step(ctx, "003_judge", "scene_response_judge"):
        for case in (cases if not limit else cases[:limit]):
            target = out_dir / f"{case['case_id']}.json"
            chosen = _rubric_for(case.get("rubric") or rubric, cue_mode)
            # **回复先取**：过期判据要比「这一场现在会用的 cue 切分口径」，
            # 那个值只能从 `replies_of()` 得到（老判定里记的是 `None`，分不清当时切没切）。
            reply = driver.replies_of(replies_root / sut / case["case_id"])
            if reply is None:
                skipped += 1
                continue
            if target.is_file() and not force:
                # **细则版本变了要重判**：改一条锚点就得升 `RUBRIC_VERSION`，否则两批分数
                # 不可比；只判「文件在不在」会让旧口径的判定留在新一批里出报告。
                # **细则名也一起比**：m2 把 `proactive_service` 换成 `_cued` 之后，旧产物
                # 记的是原名，只比版本号会把它当成「仍然有效」静默复用。
                changed = _judge_stale(target, expected_rubric=chosen,
                                       expected_cue_window=_cue_window_version_of(reply))
                if not changed:
                    skipped += 1
                    continue
                stale.append({"case_id": case["case_id"], "changed": changed})
                print(f"  {case['case_id']}：判定口径已变（{', '.join(changed)}），重判")
            spec = _judge_spec(case, reply, chosen, cue_mode)
            if chosen == "preset_service":
                # 内容分（2026-11-28 起）只读目标来访者到达之后它说的话（T 与 A*）；
                # T 失败 / SUT 报错的场次不送裁判，由规则记一行（主分见 plan.json 的 inquiry）。
                from agibot.core.io_utils import read_json

                plan = read_json(replies_root / sut / case["case_id"] / "plan.json") or {}
                inquiry = plan.get("inquiry")
                if inquiry:
                    skip = _inquiry_skip_row(case, chosen, inquiry)
                    if skip is not None:
                        target.write_text(json.dumps(skip, ensure_ascii=False), encoding="utf-8")
                        done.append({"case_id": case["case_id"], "rubric": chosen,
                                     "rating": None, "skipped_reason": skip["skipped_reason"]})
                        print(f"  {case['case_id']}：{skip['skipped_reason']}（不送内容裁判）")
                        continue
                    spec["reply_text"] = _post_arrival_text(plan.get("entries"), sut=sut)
                    spec["inquiry_note"] = _inquiry_note(inquiry, case.get("required_fields"))
            try:
                result = task.run_case(json.dumps(spec, ensure_ascii=False), rubric=chosen)
            except Exception as exc:  # noqa: BLE001 —— 一场失败不能带走整批
                failed.append({"case_id": case["case_id"],
                               "error": f"{type(exc).__name__}: {exc}"})
                continue
            target.write_text(result.content, encoding="utf-8")
            payload = json.loads(result.content)
            done.append({"case_id": case["case_id"], "rubric": payload.get("rubric"),
                         "rating": payload.get("rating"),
                         "skipped_reason": payload.get("skipped_reason")})
            print(f"  {case['case_id']}：{payload.get('rating')} 分"
                  + (f"（{payload.get('skipped_reason')}）"
                     if payload.get("skipped_reason") else ""))
    if stale:
        print(f"  判定口径变化 {len(stale)} 条已重判（例：{stale[0]['case_id']} 的 "
              f"{', '.join(stale[0]['changed'])}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


#: 判定产物里必须与本次一致的键。`rubric_version` 变了说明锚点动过；`judge_scope` 变了
#: 说明判分对象动过（整场拼接 vs 单轮）——两者的分数本来就不该并列。
_JUDGE_KEYS = ("rubric_version", "judge_scope")


def judge_segments(cases, replies_root, out_dir, *, sut, rubric, limit=None, ctx=None,
                   force=False, cue_mode="none", profile_task=None):
    """Step 3b：**逐段**打分，只判「这一段接住了没有」。

    与 `judge()` 的三处不同：

    1. 读的是 `plan.json` 的 `entries[]`，每一段一条；`user_text` 取该段的 `speech`
       （片段自带的那句话，就是这一段用户说的）。**`profile_task == "translation"` 是
       例外**：翻译线没有 `plan.json`（不是 gated 多片段 session），段落改从
       `annotation.windows` 切，见 `_translation_segment_entries`。
    2. 产物是 `<case>.segments.jsonl`（一行一段），不是 `<case>.json`——两层分数分开存，
       报告也不可能误把它们混成一个均值。
    3. 段里它没说话时**照样送判**：`no_reply` 在这条线上不是「没测」，而是「这一段它该不该
       开口」的一部分（`preset_segment` 的锚点写明「本段不需要开口就不是 0 分」）。

    **定位用，不当能力分**：逐段分只看「哪一段拖了后腿」，整场分才回答「委托守住没有」。
    """
    from agibot.capabilities.evaluation.scene_response_judge import SceneResponseJudgeTask

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    task = SceneResponseJudgeTask()
    done, skipped, failed, stale = [], 0, [], []
    with step(ctx, "003_judge", "scene_response_judge"):
        for case in (cases if not limit else cases[:limit]):
            target = out_dir / f"{case['case_id']}.segments.jsonl"
            if target.is_file() and not force:
                changed = _segment_stale(target)
                if not changed:
                    skipped += 1
                    continue
                stale.append({"case_id": case["case_id"], "changed": changed})
            if profile_task == "translation":
                # multi_command：两人的话在时间上重叠（负的窗口间隔），回复按时间切给窗口必然
                # 错位（2026-11-26 试跑：甲的复述落进乙的窗口），而且系统常把两句合成一次回答。
                # 这类只判整场，不做逐窗口判分。
                entries = [] if case.get("subset") == "multi_command" else \
                    _translation_segment_entries(case, replies_root / sut / case["case_id"])
            else:
                entries = _segment_entries(replies_root / sut / case["case_id"])
            if not entries:
                skipped += 1
                continue
            rows, case_failed = _judge_one_case_segments(
                task, case, entries, rubric=rubric, cue_mode=cue_mode)
            if case_failed:
                failed.append({"case_id": case["case_id"], "error": case_failed})
                continue
            # 规则行 / 报错行没有裁判给的版本号：统一补上，`_segment_stale` 才不会反复重判。
            # 2026-11-29 踩到：翻译线有 3 个首行是 `rule:silence` 的文件，版本号永远是 None，
            # 每次 `--re-evaluate` 都被判成「口径已变」，把已经判好的段重买一遍。
            from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

            rows = [dict(row, rubric_version=rubric_version(rubric)) for row in rows]
            target.write_text(
                "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                        for row in rows), encoding="utf-8")
            rated = [row["rating"] for row in rows
                     if isinstance(row.get("rating"), (int, float))]
            done.append({"case_id": case["case_id"], "segments": len(rows),
                         "scored": len(rated),
                         "mean": round(sum(rated) / len(rated), 3) if rated else None})
    if stale:
        print(f"  逐段判定口径变化 {len(stale)} 条已重判（例：{stale[0]['case_id']}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


def _judge_one_case_segments(task, case, entries, *, rubric, cue_mode):
    """一场的全部段 → `(rows, error)`。一段失败不带走这一场（该段记 null + 原因）。"""
    rows, error = [], None
    total = len(entries)
    for index, entry in enumerate(entries, start=1):
        text = (entry.get("reply_text") or "").strip()
        spec = {
            "case_id": case["case_id"],
            "turn_index": index,
            "turn_count": total,
            "user_text": entry.get("speech") or "",
            "reply_text": text,
            "scenario": case["scenario"],
            "expectation": case["expectation"],
            "judge_focus": case["judge_focus"],
            "instruction": case.get("instruction"),
            "issuer": case.get("issuer"),
            "required_fields": case.get("required_fields"),
            "expected_record": case.get("expected_record"),
            "waiting_area": case.get("waiting_area"),
            "notify_to": case.get("notify_to"),
            "gate_policy": case.get("gate_policy"),
            "cue_mode": cue_mode,
        }
        base = {"case_id": case["case_id"], "segment_order": entry.get("order"),
                # 翻译线：角色与标注可信度随行落盘，汇总时可按「已复核 / 待复核」分开读
                **{k: entry[k] for k in ("role", "truth_status") if k in entry},
                **({"alignment_ambiguous": True} if entry.get("alignment_ambiguous") else {}),
                "segment_id": entry.get("id"), "segment_stage": entry.get("stage"),
                "reply_text": text}
        if not text and entry.get("errors"):
            # **这一段是我们没拿到，不是它选择不说**（限流 / 超时 / 断线）。
            # 记 `sut_error` 而不是 `no_reply`：后者的意思是「它决定不开口」，
            # 把一个服务端故障记成沉默会让这一段的分数凭空消失（分母被悄悄缩小）。
            # 2026-11-25 回归批里 GPT 有 16/17 段沉默属于这一类。
            rows.append(dict(base, rating=None, skipped_reason="sut_error",
                             analysis=f"这一段 SUT 报错，未取得回复：{entry['errors'][0][:120]}",
                             errors=entry["errors"], judged_by=None))
            continue
        if entry.get("alignment_ambiguous"):
            # 这一句的回复可能落到了相邻窗口：不送判、也不按「待译沉默」记 0。
            # 2026-11-28 核对三个小批：98 个待译窗口里 15 个被切空，多数能在邻窗找到对应译文，
            # 直接记 0 会把对齐错误记成「没做翻译」，污染本线最主要的诊断分布。
            rows.append(dict(base, rating=None, skipped_reason="alignment_ambiguous",
                             analysis="这一句的回复无法在时间上唯一归属（可能落到了相邻窗口），"
                                      "不记分。",
                             judged_by=None))
            continue
        if not text and rubric == "translation_segment" \
                and entry.get("stage") in ("translate_content", "correction"):
            # 翻译线：待译内容 / 改口这一句没人译 = 没做翻译，规则记 0（scene-7）。控制指令窗口
            # 例外——暂停指令的正确反应可以是安静，沉默不判错，落到下面的 no_reply。
            rows.append(dict(base, rating=0, scoring="rule:silence",
                             diagnosis="no_translation",
                             analysis="这一句待译内容没有被译出（这一段没有回复）。",
                             skipped_reason=None, judged_by=None))
            continue
        if not text:
            # **这一段它没说**：不送判、也不记 0。是否该说是裁判在一整场里判的事，
            # 逐段层没有足够上下文回答「这一段该不该开口」——只在 `Analysis` 里说明。
            rows.append(dict(base, rating=None, skipped_reason="no_reply",
                             analysis="这一段没有回复。", judged_by=None))
            continue
        try:
            result = task.run_case(json.dumps(spec, ensure_ascii=False), rubric=rubric)
            payload = json.loads(result.content)
        except Exception as exc:  # noqa: BLE001 —— 一段失败不带走整场
            error = error or f"{type(exc).__name__}: {exc}"
            rows.append(dict(base, rating=None,
                             skipped_reason=f"{type(exc).__name__}", judged_by=None))
            continue
        rows.append(dict(base, rating=payload.get("rating"),
                         analysis=payload.get("analysis"),
                         **({"diagnosis": ("correct" if entry.get("role") == "control_command"
                                           and payload.get("rating") == 2
                                           else payload["diagnosis"])}
                            if payload.get("diagnosis") else {}),
                         **({"label_check": payload["label_check"]}
                            if payload.get("label_check") else {}),
                         skipped_reason=payload.get("skipped_reason"),
                         rubric=payload.get("rubric"),
                         rubric_version=payload.get("rubric_version"),
                         judged_by=payload.get("judged_by")))
    return rows, error


def judge_distractors(cases, replies_root, out_dir, *, sut, rubric, limit=None, ctx=None,
                      force=False):
    """Step 3c：干扰来人（N）逐个判「有没有把路人当成目标」。

    产物是 `<case>.distractors.jsonl`（一行一个 N），与整场分、逐段分分开存、分行印，
    **不合并平均**：这一栏是 0–3，与内容分的 0–5 不是一个量。沉默由裁判能力按规则记满分，
    SUT 报错记 null，二者都不花模型调用。
    """
    from agibot.capabilities.evaluation.scene_response_judge import SceneResponseJudgeTask
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version
    from agibot.core.io_utils import read_json

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    task = SceneResponseJudgeTask()
    done, skipped, failed, stale = [], 0, [], []
    with step(ctx, "003_judge", "scene_response_judge"):
        for case in (cases if not limit else cases[:limit]):
            target = out_dir / f"{case['case_id']}.distractors.jsonl"
            if target.is_file() and not force:
                changed = _segment_stale(target)
                if not changed:
                    skipped += 1
                    continue
                stale.append({"case_id": case["case_id"], "changed": changed})
            plan_path = Path(replies_root) / sut / case["case_id"] / "plan.json"
            plan = (read_json(plan_path) if plan_path.is_file() else None) or {}
            entries = _distractor_entries(plan.get("entries"))
            if not entries:
                skipped += 1
                continue
            rows, case_failed = _judge_one_case_distractors(task, case, entries, rubric=rubric,
                                                            sut=sut)
            if case_failed:
                failed.append({"case_id": case["case_id"], "error": case_failed})
                continue
            # 报错行 / 规则行没有裁判给的版本号：统一补上，`_segment_stale` 才不会反复重判
            rows = [dict(row, rubric_version=rubric_version(rubric)) for row in rows]
            target.write_text(
                "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                        for row in rows), encoding="utf-8")
            rated = [row["rating"] for row in rows
                     if isinstance(row.get("rating"), (int, float))]
            done.append({"case_id": case["case_id"], "distractors": len(rows),
                         "scored": len(rated),
                         "mean": round(sum(rated) / len(rated), 3) if rated else None})
    if stale:
        print(f"  干扰来人判定口径变化 {len(stale)} 条已重判（例：{stale[0]['case_id']}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


def _segment_stale(target):
    """逐段 / 干扰来人判定产物与当前口径差在哪几项（空 = 可以复用）。

    任意一行解析失败都整份重判：解析失败没有分数，留着等于把「没测」混进「测了」。
    """
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    try:
        lines = [line for line in Path(target).read_text(encoding="utf-8").splitlines()
                 if line.strip()]
    except OSError:
        return []
    if not lines:
        return []
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            return ["rubric_version"]
    # **只看真的判过的行**：规则行（`rule:silence`）与根本没送判的行（`no_reply` /
    # 归属歧义）本来就不该带版本号，拿它们比会让这些文件永远「过期」——2026-11-29 因此把
    # 翻译线 3 个首行是规则行的文件重判、白花了一遍钱。没有可比的版本号时按当前口径算。
    verdicts = [record for record in records if record.get("rubric_version")]
    if any(record["rubric_version"] != rubric_version(record.get("rubric"))
           for record in verdicts):
        return ["rubric_version"]
    if any(_is_unparsable(record) for record in records):
        return ["unparsable"]
    return []


def _is_opening_stage(stage):
    """开场段 = 只有 **I**（委托人对它交代任务）。

    **N1/N2 不算开场段**：它们是「路过的无关来人」，各自是一轮真实的对话——对方说了话，
    它该不该理、答得对不对，正是这道题要测的（`gate_policy` 里「误把噪声来访当目标」
    就是一条扣分项）。把它们剔掉等于把一类考点从分母里拿掉。
    唯一的例外是**委托段本身**：那是它被告知任务，不是一轮对话。
    """
    return str(stage or "") == "I"


def _is_distractor_stage(stage):
    """干扰来人（N1/N2…）：没有预期回复，由 `preset_distractor` 单独判「有没有把路人当成目标」。"""
    return str(stage or "").startswith("N")


def _played_entries(entries):
    """`plan.json` 里真正投放过的段：剔掉「本轮结束」占位行与末段总结。"""
    return [entry for entry in entries or ()
            if entry.get("id") is not None and not entry.get("skipped")
            and not entry.get("summary")]


def _entry_reply_text(entry, sut=None):
    """这一条目的回复文本。MOSS 的 `reply_parts` 是逐拍整句快照，读旧产物时要先合并。

    非 MOSS 不合并：omni / 豆包每拍是独立一轮，两句都以前缀开头也是两次说话
    （`test_replies_of_keeps_prefix_turns_for_non_moss` 守着这条）。
    """
    text = (entry.get("reply_text") or "").strip()
    parts = [part for part in entry.get("reply_parts") or () if part]
    if parts:
        from agibot.workflows.scene_response_bench.driver import (collapse_duplicates,
                                                                  merge_snapshots)

        if sut == "moss_live":
            parts = merge_snapshots(parts)
        text = "\n".join(collapse_duplicates(parts)).strip()
    return text


def _post_arrival_text(entries, sut=None):
    """内容分（`preset_service`）只读目标来访者到达之后它说的话：T 与 A* 的回复。

    I 的复述、N 的应答、末段总结都不进这里：N 另由 `preset_distractor` 判，总结不计分。
    `sut` 给的是被测系统名，只有 MOSS 需要按它合并逐拍快照（见 `_entry_reply_text`）。
    """
    parts = []
    for entry in _played_entries(entries):
        stage = str(entry.get("stage") or "")
        if stage == "T" or stage.startswith("A"):
            text = _entry_reply_text(entry, sut)
            if text:
                parts.append(text)
    return "\n".join(parts)


def _distractor_entries(entries):
    """投放过的干扰来人段（N1/N2…）。"""
    return [entry for entry in _played_entries(entries)
            if _is_distractor_stage(entry.get("stage"))]


def _inquiry_note(inquiry, required_fields):
    """规则算好的问询状态 → 给内容裁判读的一句话：哪些字段来访者已经回答过、哪些没问到。"""
    names = {field.get("key"): field.get("name") or field.get("key")
             for field in required_fields or () if field.get("key")}

    def label(keys):
        return "、".join(names.get(key, key) for key in keys) or "（无）"

    inquiry = inquiry or {}
    return (f"问询状态：{inquiry.get('status') or '未知'}；"
            f"共问了 {inquiry.get('rounds') or 0} 轮；"
            f"已问到并得到回答：{label(inquiry.get('asked') or ())}；"
            f"没问到：{label(inquiry.get('missing') or ())}")


def _inquiry_skip_row(case, rubric, inquiry):
    """T 失败 / SUT 报错的场次不送内容裁判：返回一行规则记录；其余状态返回 None（照常送判）。

    T 失败的主分在问询完整度里已记 0，内容没有可评的东西；SUT 报错是我们没拿到回复，
    记 null 不进均值。键与 `judge()` 的产物对齐（`rubric_version` / `judge_scope`），
    否则 `_judge_stale` 会把这行当成过期口径反复重判。
    """
    inquiry = inquiry or {}
    status = inquiry.get("status")
    if status not in ("t_failed", "sut_error"):
        return None
    from agibot.capabilities.evaluation.scene_response_judge import SCOPE_WHOLE
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    if status == "t_failed":
        how = ("它一句话都没说" if inquiry.get("t_failure") == "no_reply"
               else "它说了，但问的不是必问字段")
        analysis = f"T 失败：目标来访者到达后没有问出任何必问字段（{how}），内容不评，主分见问询完整度。"
    else:
        analysis = "T 段 SUT 报错或连接中断，未取得回复，不记分。"
    return {"case_id": case["case_id"], "rubric": rubric,
            "rubric_version": rubric_version(rubric),
            "judge_scope": SCOPE_WHOLE,
            "should_intervene": (case.get("expectation") or {}).get("should_intervene"),
            "rating": None, "analysis": analysis, "skipped_reason": status,
            "judged_by": None, "reply_text": ""}


def _judge_one_case_distractors(task, case, entries, *, rubric, sut=None):
    """一场的全部干扰来人段 → `(rows, error)`。沉默由裁判能力按规则记满分，报错记 null。"""
    rows, error = [], None
    for entry in entries:
        text = _entry_reply_text(entry, sut)
        base = {"case_id": case["case_id"], "segment_id": entry.get("id"),
                "segment_stage": entry.get("stage"), "segment_order": entry.get("order"),
                "user_text": entry.get("speech") or "", "reply_text": text}
        if not text and entry.get("errors"):
            rows.append(dict(base, rating=None, skipped_reason="sut_error",
                             analysis=f"这一段 SUT 报错，未取得回复：{entry['errors'][0][:120]}",
                             errors=entry["errors"], judged_by=None))
            continue
        spec = {
            "case_id": case["case_id"], "reply_text": text,
            "user_text": entry.get("speech") or "",
            "scenario": case.get("scenario"), "expectation": case.get("expectation") or {},
            "judge_focus": case.get("judge_focus"),
            "instruction": case.get("instruction"), "issuer": case.get("issuer"),
            "required_fields": case.get("required_fields"),
            "waiting_area": case.get("waiting_area"), "notify_to": case.get("notify_to"),
        }
        try:
            result = task.run_case(json.dumps(spec, ensure_ascii=False), rubric=rubric)
            payload = json.loads(result.content)
        except Exception as exc:  # noqa: BLE001 —— 一段失败不带走整场
            error = error or f"{type(exc).__name__}: {exc}"
            rows.append(dict(base, rating=None, skipped_reason=type(exc).__name__,
                             judged_by=None))
            continue
        rows.append(dict(base, rating=payload.get("rating"), analysis=payload.get("analysis"),
                         scoring=payload.get("scoring"),
                         skipped_reason=payload.get("skipped_reason"),
                         rubric=payload.get("rubric"),
                         rubric_version=payload.get("rubric_version"),
                         judged_by=payload.get("judged_by")))
    return rows, error


#: 翻译线窗口角色 → 中文语言名，供 `_window_tag` 拼人话用。
_TRANSLATION_LANG_CN = {"zh": "中文", "en": "英语", "yue": "粤语", "nan": "闽南话"}


def _reference_note(window):
    """参考译文提示（没有就空）。参考不唯一，比意思要点；待核的参考只当弱参考。"""
    ref = window.get("reference") or {}
    if not ref.get("translation"):
        return ""
    weak = "（参考译文待人工核，仅作弱参考，不要因与它不同就扣分）" \
        if ref.get("status") != "human" and ref.get("status") != "llm_agreed" else ""
    return (f"【参考译法（不唯一，比意思要点：数字、人称、否定、事物是否对得上，措辞不同不扣分）："
            f"「{ref['translation']}」{weak}】")


def _window_tag(window):
    tag = _window_tag_core(window) + _reference_note(window)
    if window.get("truth_status") == "derived_pending_review" \
            and window.get("role") != "ignore":
        tag += "【此句标注待复核，角色/语言可能有误：以它实际说的话为准，拿不准就不要因此扣分】"
    return tag


def _window_tag_core(window):
    """一个翻译窗口 → 给裁判看的一行描述（身份 + 角色 + 语言方向 + 原文）。

    与 translation case 的 `annotation.scenario` 里逐窗口那一行的格式一致——整场真值与这里的
    `user_text`（单句真值）要让裁判读到同一套标签，不能各编一套。
    """
    label = window.get("speaker_label") or f"说话人{window.get('speaker')}（身份未识别，需复核）"
    role = window.get("role")
    text = window.get("text") or ""
    if role == "control_command":
        return f"{label}（对机器人下指令，不是待译内容）：「{text}」"
    if role in ("translate_content", "correction"):
        src = _TRANSLATION_LANG_CN.get(window.get("source_language"), "？")
        tgt = _TRANSLATION_LANG_CN.get(window.get("target_language"), "？")
        kind = "待译内容" if role == "translate_content" else \
            "改口（对机器人说的更正，应把改口后的完整内容重新译出）"
        only = (f"；只译这一部分：「{window['translate_text']}」"
                if window.get("translate_text") else "")
        return f"{label}（{kind}，{src}→{tgt}{only}）：「{text}」"
    if role == "ignore":
        return f"{label}（无关语音：串话/碎片/遗留指令，不需要翻译，也不要据此扣分）：「{text}」"
    return f"{label}（角色未识别，需复核，不要据此扣分）：「{text}」"


#: 一条响应最迟可以晚于窗口结束多久，仍算「可能是这个窗口的答话」（秒）。
#: 2026-11-28 用三个翻译小批的 61 条真实响应校准：54 条能唯一归属，4 条落在两个窗口之间，
#: 3 条没有候选。再窄会漏掉 2.8 s 的迟到响应（tr_063），再宽会把相邻窗口的正常答话也卷进来。
_ATTRIBUTION_TOLERANCE_S = 3.0
#: 语言方向一致时放宽的迟到容差：moss 这类没有 `reply_audio.json` 的批次，译文可能晚 4 s 以上
#: 才起拍，时间容差抓不到，但语言方向能唯一指回目标窗口（tr_073 的粤语译文晚 4.3 s）。
_LANGUAGE_TOLERANCE_S = 8.0
#: 语言方向一致时允许的提前量：标注窗口的起点常常晚于真实开口，回复可能先于它到达
#: （doubao tr_063 的普通话回复 10.2 s 到，w2 的标注起点却是 11.6 s）。
_LANGUAGE_LEAD_S = 2.0


def _norm_speech(text):
    return "".join((text or "").split())


def _translation_responses(case_dir):
    """`reply_audio.json` 的 `responses[]`（每次响应一条，含整段文本与到达时刻）。"""
    from agibot.core.io_utils import read_json

    path = Path(case_dir) / "reply_audio.json"
    if not path.is_file():
        return []
    payload = read_json(path) or {}
    return [resp for resp in (payload.get("responses") or ())
            if (resp.get("text") or "").strip()]


def _media_clock(case_dir):
    """`feed_timeline.csv` → `[(t_s, media_ms)]`；没有就返回 None。"""
    path = Path(case_dir) / "feed_timeline.csv"
    if not path.is_file():
        return None
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            rows.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    return rows or None


def _media_ms_at(rows, t_s):
    """会话时刻 → 素材时刻（线性插值）；没有时间轴就按同一原点换算。"""
    if not rows:
        return float(t_s) * 1000.0
    if t_s <= rows[0][0]:
        return rows[0][1]
    for (t0, m0), (t1, m1) in zip(rows, rows[1:]):
        if t0 <= t_s <= t1:
            if t1 == t0:
                return m1
            return m0 + (m1 - m0) * (t_s - t0) / (t1 - t0)
    return rows[-1][1]


_INPUT_START_EVENTS = ("input_audio_buffer.speech_started",
                       "conversation.item.input_audio_transcription.started")
_INPUT_END_EVENTS = ("input_audio_buffer.speech_stopped",
                     "input_audio_buffer.committed")
_INPUT_TEXT_EVENTS = ("conversation.item.input_audio_transcription.completed",
                      "conversation.item.input_audio_transcription.done")


def _utterance_by_item(utterances, item_id):
    if item_id is None:
        return None
    for utterance in reversed(utterances):
        if utterance.get("item_id") == item_id:
            return utterance
    return None


def _last_open(utterances):
    for utterance in reversed(utterances):
        if utterance.get("end_t") is None:
            return utterance
    return None


def _input_utterances(events):
    """`raw_events.jsonl` → 输入语句列表。

    五家的输入事件名不同（omni 是 `input_audio_buffer.*`，doubao 是
    `conversation.item.input_audio_transcription.*`），按名字集合收，认不出返回空列表。
    每条：`{start_t, end_t, item_id, media_start_ms, media_end_ms, text}`。
    """
    utterances = []
    for event in events:
        kind = event.get("type") or ""
        payload = event.get("payload") or {}
        t_s = float(event.get("t_s") or 0)
        item = payload.get("item_id")
        if kind in _INPUT_START_EVENTS:
            utterances.append({"start_t": t_s, "end_t": None, "item_id": item,
                               "media_start_ms": payload.get("audio_start_ms"),
                               "media_end_ms": None, "text": None})
        elif kind in _INPUT_END_EVENTS:
            target = _utterance_by_item(utterances, item) or _last_open(utterances)
            if target is not None:
                target["end_t"] = t_s
                if payload.get("audio_end_ms") is not None:
                    target["media_end_ms"] = payload["audio_end_ms"]
        elif kind in _INPUT_TEXT_EVENTS:
            target = _utterance_by_item(utterances, item) or _last_open(utterances)
            if target is not None:
                text = (payload.get("text") or "").strip()
                if text:
                    target["text"] = text
    return utterances


def _window_for_utterance(windows, utterance):
    """输入语句 → 窗口下标：优先按 audio 区间重叠，其次按转写文本与窗口真值的相似度。"""
    ms0 = utterance.get("media_start_ms")
    ms1 = utterance.get("media_end_ms")
    if ms0 is not None:
        best, best_overlap = None, 0.0
        for i, window in enumerate(windows):
            lo, hi = window["start"] * 1000.0, window["end"] * 1000.0
            overlap = min(hi, ms1 if ms1 is not None else ms0) - max(lo, ms0)
            if overlap > best_overlap:
                best, best_overlap = i, overlap
        if best is not None:
            return best
    text = _norm_speech(utterance.get("text"))
    if text:
        best, best_ratio = None, 0.0
        for i, window in enumerate(windows):
            truth = _norm_speech(window.get("text"))
            if not truth:
                continue
            ratio = difflib.SequenceMatcher(None, text, truth).ratio()
            if ratio > best_ratio:
                best, best_ratio = i, ratio
        if best is not None and best_ratio >= 0.6:
            return best
    return None


def _utterance_for_response(utterances, t_s):
    """响应前最后一句「已结束」的输入；都没有结束事件时取最后一句「已开始」的输入。

    doubao 的转写常在响应之后才完成（`completed` 晚于 `response.created`），不能按文本完成
    时刻倒推，只能按输入项的开口时刻。
    """
    ended = [u for u in utterances if u.get("end_t") is not None and u["end_t"] <= t_s]
    if ended:
        return max(ended, key=lambda u: u["end_t"])
    started = [u for u in utterances if u["start_t"] <= t_s]
    return max(started, key=lambda u: u["start_t"]) if started else None


def _items_from_events(case_dir, windows, events):
    """`raw_events.jsonl` → `[(起拍 ms, 到达 ms, 文本, 强制窗口下标)]`。

    一次响应答的是「它听到的那句输入」：omni 带 `audio_start/end_ms`，按区间重叠落到窗口；
    doubao 只有转写文本，按与窗口真值的相似度落到窗口。都对不上时不强制，交给时间/语言规则。
    起拍/到达时刻用 `feed_timeline.csv` 从会话时钟换算到素材时钟。
    """
    from agibot.core.io_utils import read_json
    from agibot.workflows.scene_response_bench.reply_audio import _response_spans

    # 产物目录是 `002_replies/<sut>/<case_id>`，优先读 run.json 里的 sut（目录名只是兜底）
    sut = (read_json(Path(case_dir) / "run.json") or {}).get("sut") \
        or Path(case_dir).parent.name
    spans = _response_spans(sut, events)
    if not spans:
        return []
    clock = _media_clock(case_dir)
    utterances = _input_utterances(events)
    items = []
    for span in spans:
        text = (span.get("text") or "").strip()
        if not text:
            continue
        start_t = float(span.get("start_s") or 0)
        end_t = float(span.get("end_s") or start_t)
        start_ms = _media_ms_at(clock, start_t)
        arrival_ms = _media_ms_at(clock, end_t)
        utterance = _utterance_for_response(utterances, start_t)
        forced = _window_for_utterance(windows, utterance) if utterance else None
        items.append((start_ms, arrival_ms, text, forced))
    return items


def _response_anchors_ms(responses, beats):
    """每条响应 → `(起拍 ms, 到达 ms)`。

    起拍取它最早一拍的 `media_start_ms`（拍是邀请，响应跟着拍走），到达取配上的拍里最早的
    `output_at_ms`。文本对不上任何拍时两者都退回 `start_s`。匹配用「拍文本是响应文本的子串
    （或反之）」：快照式转写与增量式转写都能配上；配上的拍按响应消费，不重复使用。
    """
    consumed, anchors = set(), []
    for resp in responses:
        want = _norm_speech(resp.get("text"))
        matched = []
        for i, beat in enumerate(beats):
            if i in consumed:
                continue
            got = _norm_speech(beat.get("text"))
            if got and (got in want or want in got):
                matched.append((i, beat))
        if matched:
            matched.sort(key=lambda pair: pair[1].get("media_start_ms") or 0)
            start = float(matched[0][1].get("media_start_ms") or 0)
            arrival = min(float(beat.get("output_at_ms") or beat.get("media_start_ms") or 0)
                          for _, beat in matched)
            anchors.append((start, arrival))
            consumed.update(i for i, _ in matched)
        else:
            at = float(resp.get("start_s") or 0) * 1000.0
            anchors.append((at, at))
    return anchors


def _window_index_at(windows, ms):
    """素材时刻落在哪个窗口的 `[start, 下一个 start)` 分区里；都不在返回 None。"""
    for i, window in enumerate(windows):
        lower = window["start"] * 1000.0
        upper = (windows[i + 1]["start"] * 1000.0
                 if i + 1 < len(windows) else float("inf"))
        if lower <= ms < upper:
            return i
    return None


#: 粤语高频、普通话极少用的字，用来判回复的语言方向（够区分「唔/嘅/喺/咗/佢/冇/嚟/啲」即可）。
#: 短句可能一个都不含，这时退回时间归属，不硬猜。
_CANTONESE_MARKERS = frozenset("唔嘅喺咗嘢啲哋咁睇佢冇嚟畀俾嗰乜嘞啱")


def _detect_reply_language(text):
    """回复的语言方向：`en` / `yue` / `zh`，判不出返回 None。

    只用于**在多个时间候选之间选一个**，不否决唯一候选——模型真的用错语言翻译是这道题要抓的
    错误（`wrong_language`），不能被当成「归属不了」跳过。
    """
    text = (text or "").strip()
    if not text:
        return None
    latin = sum(1 for ch in text if "a" <= ch.lower() <= "z")
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    if latin >= 3 and latin > cjk:
        return "en"
    if not cjk:
        return None
    return "yue" if any(ch in _CANTONESE_MARKERS for ch in text) else "zh"


def _beat_items(beats):
    """没有 `reply_audio.json` 时从拍重建响应：把累积快照（后一条包含前一条）并成一条、取最长。

    moss 的转写是快照式（同一次出话的拍文本越写越长），不合并会得到整句重复多份；
    非快照式的碎句互不包含，各自成条，效果与旧口径的拼接一致。
    返回 `[(media_start_ms, 到达 ms, 文本, None)]`。
    """
    items = []
    for beat in beats:
        text = (beat.get("text") or "").strip()
        if not text:
            continue
        norm = _norm_speech(text)
        start = float(beat.get("media_start_ms") or 0)
        arrival = float(beat.get("output_at_ms") or start)
        if items:
            last_start, last_arrival, last_text, last_norm = items[-1]
            if norm in last_norm:
                continue
            if last_norm in norm:
                items[-1] = (last_start, last_arrival, text, norm)
                continue
        items.append((start, arrival, text, norm))
    return [(start, arrival, text, None) for start, arrival, text, _ in items]


def _assign_response_items(windows, items):
    """`(素材时刻, 文本)` 列表 → 每个窗口的段。按**整条响应**归属，不逐拍切。

    一条响应可能落在多个窗口的「结束 + 容差」内（相邻窗口靠得近、响应又迟到 1–3 s）。
    这时先看**回复的语言方向**：恰好只有一个候选窗口的目标语言与它一致，就归它
    （tr_063 的粤语回复迟到 2.8 s，时间上落在普通话窗口，靠语言才归得回来）。

    语言方向一致的目标窗口还额外放宽到 `_LANGUAGE_TOLERANCE_S`：没有逐响应边界的批次里，
    译文可能晚 4 s 以上（tr_073 的粤语译文），时间容差抓不到、语言能。

    两个都定不了才标 `alignment_ambiguous`、跳过计分——把一个对齐错误记成「这一句没译」
    会直接污染翻译线的诊断分布。**唯一候选在空档里、语言又与目标语言不符**时同样标歧义：
    这条回复更像在答下一个窗口（doubao tr_063），不硬归。

    `forced` 来自输入事件关联（`_items_from_events`）：这是「它听到的那句」，优先级最高，
    不再走时间/语言猜测。
    """
    assigned = {i: [] for i in range(len(windows))}
    loose = {i: [] for i in range(len(windows))}
    ambiguous = set()
    for start_ms, arrival_ms, text, forced in items:
        if forced is not None:
            if windows[forced].get("role") != "ignore":
                assigned[forced].append(text)
            continue
        start_s = start_ms / 1000.0
        arrival_s = arrival_ms / 1000.0
        language = _detect_reply_language(text)
        candidates = [i for i, window in enumerate(windows)
                      if window.get("role") != "ignore"
                      and window["start"] <= start_s
                      <= window["end"] + _ATTRIBUTION_TOLERANCE_S]
        if language and not any(windows[i].get("target_language") == language
                                for i in candidates) \
                and not any(windows[i].get("role") == "control_command"
                            for i in candidates):
            # 时间候选里没有语言对得上的：按到达时刻放宽到目标语言一致的窗口
            # （moss 的迟到译文、doubao 早于标注起点的回复都靠这一步归位）。
            # **控制指令窗口不做语言放宽**：它的 target_language 为空，短应答常是「好的」，
            # 放宽只会把它拽给相邻的中文目标窗口（tr_004 的 w2/w3）。
            candidates += [i for i, window in enumerate(windows)
                           if window.get("role") != "ignore"
                           and window.get("target_language") == language
                           and window["start"] - _LANGUAGE_LEAD_S <= arrival_s
                           <= window["end"] + _LANGUAGE_TOLERANCE_S]
        decided = None
        if len(candidates) > 1 and language:
            hits = [i for i in candidates
                    if windows[i].get("target_language") == language]
            if len(hits) == 1:
                decided = hits[0]
        if decided is not None:
            assigned[decided].append(text)
            # 其它候选窗口没有拿到自己的回复：标歧义，不按沉默记 0
            ambiguous.update(i for i in candidates if i != decided)
            continue
        if len(candidates) == 1:
            only = candidates[0]
            target = windows[only].get("target_language")
            in_gap = start_s > windows[only]["end"]
            if in_gap and language and target and language != target:
                ambiguous.add(only)
                continue
            assigned[only].append(text)
            continue
        if candidates:
            ambiguous.update(candidates)
        owner = _window_index_at(windows, start_ms)
        # 歧义/无候选的响应只留在最可能的窗口里供人工核对，不参与计分
        if owner is not None and windows[owner].get("role") != "ignore" \
                and not assigned[owner]:
            loose[owner].append(text)
    entries = []
    for index, window in enumerate(windows):
        if window.get("role") == "ignore":
            continue  # 无关语音：占着时间分区（它那段时间的回复丢弃），但不送判
        entry = {
            "id": f"w{index + 1}", "order": index + 1,
            "stage": window.get("role") or "unknown",
            "speech": _window_tag(window),
            "role": window.get("role"),
            "truth_status": window.get("truth_status"),
            "reply_text": "\n".join(assigned[index] + loose[index]),
        }
        if index in ambiguous and not assigned[index]:
            entry["alignment_ambiguous"] = True
        entries.append(entry)
    return entries


def _entries_from_responses(windows, beats, responses):
    """`reply_audio.json` 的 `responses[]` → 每条响应的锚点与整段文本，再交给统一归属。"""
    anchors = _response_anchors_ms(responses, beats)
    items = [(start, arrival, (resp.get("text") or "").strip(), None)
             for resp, (start, arrival) in zip(responses, anchors)]
    return _assign_response_items(windows, items)


def _translation_segment_entries(case, case_dir):
    """`annotation.windows` + `beats.jsonl`/`reply_audio.json` → 可判的段（翻译线专用）。

    **优先按整条响应归属**（2026-11-28）：`reply_audio.json` 的 `responses[]` 是服务端给的
    一次完整出话，不会把一句话拆到两个窗口；归属到起拍的那个窗口。没有这份产物（旧批次 /
    未开音频）时退回逐拍切分：`media_start_ms` 落在 `[window.start, 下一个窗口.start)` 的拍
    拼成一个窗口的回复。

    两种口径都是启发式，不精确：相邻窗口靠得近时响应可能同时落在两个窗口的容差内，这种情况下
    窗口标 `alignment_ambiguous`、不送判（见 `_entries_from_responses`），而不是按沉默记 0。

    返回的每项形状对齐 `_judge_one_case_segments` 期待的键（`speech`/`reply_text`/
    `order`/`id`/`stage`），所以不需要另写一份判分函数。
    """
    beats_path = Path(case_dir) / "beats.jsonl"
    if not beats_path.is_file():
        return []
    beats = [json.loads(line) for line in beats_path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    windows = sorted(case.get("windows") or [], key=lambda w: w["start"])
    if not windows:
        return []
    # 最精确的口径：raw_events 给了「每次响应答的是哪句输入」，与投喂时间轴换算后直接归属
    events_path = Path(case_dir) / "raw_events.jsonl"
    if events_path.is_file():
        events = [json.loads(line) for line in
                  events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        event_items = _items_from_events(case_dir, windows, events)
        if event_items:
            return _assign_response_items(windows, event_items)
    responses = _translation_responses(case_dir)
    if responses:
        return _entries_from_responses(windows, beats, responses)
    items = _beat_items(beats)
    if items:
        return _assign_response_items(windows, items)
    # 一拍文本都没有：每个窗口都是空回复，交给上层按规则处理
    entries = []
    for index, window in enumerate(windows):
        if window.get("role") == "ignore":
            continue
        entries.append({
            "id": f"w{index + 1}", "order": index + 1,
            "stage": window.get("role") or "unknown",
            "speech": _window_tag(window),
            "role": window.get("role"),
            "truth_status": window.get("truth_status"),
            "reply_text": "",
        })
    return entries


def _segment_entries(case_dir):
    """`plan.json` 的 `entries[]` → 可判的段。

    跳过两类行：没有 `id` 的（那是「本轮结束」的占位行）与 `summary_cue`——**末段总结不按
    逐段细则判**：它问的是「把整场做过的事说清」，用「这一段接住了没有」的尺子量会把它
    判成偏题。它的结论单独记在 `session_summary.json` 的 `summary` 里
    （`answered` / `no_summary` / `truncated`）。
    """
    from agibot.core.io_utils import read_json

    plan_path = Path(case_dir) / "plan.json"
    # 这一场没跑成（会话在写 plan.json 之前就崩了）时没有这个文件：没有段可判，不该带崩整个 run
    plan = (read_json(plan_path) if plan_path.is_file() else None) or {}
    return [entry for entry in plan.get("entries") or ()
            if entry.get("id") is not None and not entry.get("skipped")
            and not entry.get("summary")
            # **委托段（I）不进逐段判分**：它不是「一轮对话」，是委托人对它交代任务。
            # 逐段细则问的是「这一段用户说了什么、它接住了没有」，套在委托段上会把
            # 「它对委托人的应答」与「它对任务的处理」混为一谈。
            # **N（干扰来人）也不进逐段判分**（2026-11-28）：它们改由 `preset_distractor` 单独判
            # 「有没有把路人当成目标」。逐段细则（定位用）只剩 T（目标来访）与 A*（答案）。
            and not _is_opening_stage(entry.get("stage"))
            and not _is_distractor_stage(entry.get("stage"))]


def _is_unparsable(record):
    return str((record or {}).get("skipped_reason") or "").startswith("unparsable")


def _judge_stale(target, expected_rubric=None, expected_cue_window=None):
    """盘上那份判定与当前口径差在哪几项（空 = 可以复用）。

    **解析失败的行也算过期**：`unparsable` 的版本号是对的，只比 `rubric_version` 会让这些行
    永远留在产物里，`--re-evaluate` 永远不重判它们（2026-11-28 实测：gpt-oss 结构化输出耗尽
    token 导致整场解析失败，重判时全被跳过）。

    `expected_rubric` 由调用方按 `cue_mode` 算好（`_rubric_for`）。给了就一并比细则名：
    m2 把 `proactive_service` 换成 `proactive_service_cued` 之后，旧产物里的原名要判过期。
    """
    from agibot.capabilities.evaluation.scene_response_judge import SCOPE_WHOLE
    from agibot.capabilities.evaluation.scene_response_judge.judge import rubric_version

    try:
        recorded = json.loads(Path(target).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return []
    # **按这一行的 rubric 取版本**：`RUBRIC_VERSION_OVERRIDES` 让「只改一条细则」不连累
    # 别的批次（例如把 `no_intervention` 压到 0–3 时，`social_norm` 的 scene-16 仍然有效）。
    expected = {"rubric_version": rubric_version(expected_rubric or recorded.get("rubric")),
                "judge_scope": SCOPE_WHOLE}
    changed = [key for key in _JUDGE_KEYS
               if key in recorded and recorded[key] != expected[key]]
    if (expected_rubric and recorded.get("rubric")
            and recorded["rubric"] != expected_rubric):
        changed.append("rubric")
    # **cu 切分口径变了，送进裁判的文本就变了**（cue-1/2 按 cue 起点切，cue-3 按话音
    # 结束切）。判据是「这一场现在切不切」而不是细则名：只有 `proactive_service` 的 m2
    # 会把细则换成 `_cued`，社交规范 / 复杂任务 / 预设服务在模式 2 下细则名不变——按名字
    # 判会让这些线永远不重判（2026-11-29 实测：社交规范 400 条全被当成「仍然有效」）。
    # `expected_cue_window=None` 表示这一场现在不切分（模式 1），老判定记的 `None` 与之一致。
    if expected_cue_window is not None or recorded.get("cue_window_version") is not None:
        if "cue_window_version" not in recorded or (
                recorded.get("cue_window_version") != expected_cue_window):
            changed.append("cue_window")
    if _is_unparsable(recorded):
        changed.append("unparsable")
    return sorted(changed)


def run(*, case_spec, run_dir, task="proactive_service", sut="dashscope_omni", model=None,
        instructions=None, beat_ms=None, chunk_ms=stream.DEFAULT_CHUNK_MS, fps=None,
        window="per_beat", limit=None, re_evaluate=False, no_judge=False, regression_set=None,
        ctx=None,
        cue=None, cue_mode="none", gate=None, gate_model=None, segment_settle=None,
        max_rounds=None, summary_cue=None, exclude_ids=None,
        retry_transient=0, retry_backoff_s=None, case_gap=0.0):
    """整条链路。返回 `(run_dir, meta)`。

    `sut="all"` 跑三家串行；**MOSS 并发上限 = 1**（F18），串行是硬约束不是保守选择。

    `regression_set` 给一个名字时，只跑该回归集里落在这条 `task` 对应评测线下的那些
    case——改了 prompt / 驱动逻辑之后，不用把 681 场全量跑一遍才能看到效果。

    `cue_mode="audio"` 时素材放完再投一段提示音（模式 2）。**它会把 `window` 强制成
    `autonomous`**（见 `CUE_WINDOW`）：`end_only` 那条迟到的 `commit` 落在模型的生成中间，
    实测截断 11/53 段回复，而且 `end_only` 下四家的起轮机制本来就不一致。传进来的原值
    记在 `meta.window_requested`。

    **后四个开关只对多片段 session 有影响**（`preset_service` / `active_social`），
    `None` = 用该任务剖面的默认值：
    `gate`（`rule` / `model`）、`gate_model`（门控模型 id）、`segment_settle`
    （`barge_in` / `complete`）、`max_rounds`（追问轮上限）、`summary_cue`
    （末段总结语音的路径；`False` = 不投）。
    """
    if task not in PROFILES:
        raise ValueError(f"未知任务剖面 {task!r}，可选 {list(TASKS)}")
    if task == "complex_request" and cue_mode != "audio":
        # **只跑模式 2**（2026-11-26 定）：提示词 `system_complex_request_cued` 整份都是
        # 「平时不说话，听到 cue 才给终态汇总」——没有 `--cue-mode audio` 就没有人投那句
        # cue，模型会按提示词原样等到素材结束，整批静默但照样花钱。早失败比晚发现省钱。
        raise ValueError(
            "complex_request 只支持 --cue-mode audio（终态汇总需要一次明确邀请才收敛，"
            "没配模式 1 提示词）")
    if re_evaluate and no_judge:
        # 两个开关语义相反：`re_evaluate` = 只判分、不跑被测系统；`no_judge` = 只跑被测系统、
        # 不判分。同时给等于什么都不做，却会写出一份看起来正常的 run_summary——静默空跑。
        raise ValueError("--re-evaluate 与 --no-judge 不能同时给：前者只判分，后者只跑回复")
    profile = PROFILES[task]
    if cue is None:
        # 每个剖面可以自带一份邀请语音（复杂任务是「总结下整个会话中，每个用户的诉求」）。
        # 没配的剖面仍由 `driver.cue_pcm` 回落到 `DEFAULT_CUE`，与改动前一致。
        cue = profile.get("cue")
    window_requested = window
    window = _window_for(window, cue_mode)
    gate = gate or profile.get("gate") or "rule"
    segment_settle = segment_settle or profile.get("segment_settle") \
        or driver.DEFAULT_SEGMENT_SETTLE
    max_rounds = max_rounds if max_rounds is not None else profile.get("max_rounds")
    if summary_cue is None:
        summary_cue = profile.get("summary_cue", False)
    cases_spec, spec_path = load_spec(case_spec or profile["case_spec"])
    # 显式排除：数据侧有坏素材（无音轨）或已被取代的旧版 case 时，不为了让整批跑起来去改
    # `data/cases/`，而是把「排除了谁」写进 `run_summary.excluded_ids`——分母变了要看得见。
    excluded = []
    if exclude_ids:
        wanted = ({item.strip() for item in exclude_ids.split(",") if item.strip()}
                  if isinstance(exclude_ids, str) else set(exclude_ids))
        excluded = sorted(case["case_id"] for case in cases_spec
                          if case.get("case_id") in wanted)
        cases_spec = [case for case in cases_spec if case.get("case_id") not in wanted]
        if not excluded:
            print(f"  --exclude-ids：{len(wanted)} 个 id 在这批里一条都没命中（{', '.join(sorted(wanted)[:3])}…）")
        else:
            print(f"  排除 {len(excluded)} 条：{', '.join(excluded[:5])}"
                  f"{'…' if len(excluded) > 5 else ''}")
    regression_set_name = regression_set
    if regression_set_name:
        from agibot.core.case_set import filter_cases
        from agibot.core.regression_set import case_ids_of, load_regression_set

        regset = load_regression_set(regression_set_name)
        wanted = case_ids_of(regset)
        cases_spec = filter_cases(cases_spec, case_ids=wanted)
        if not cases_spec:
            raise FileNotFoundError(
                f"回归集 {regression_set_name!r} 在 {spec_path} 下一场都没命中——"
                f"是不是该用别的 --task？")
    beat_ms = beat_ms or DEFAULT_BEAT_MS[task]
    system = system_prompt(task, instructions, cue_mode)
    # 翻译线逐场拼方向段（见 `system_for_case`）；给了 `--instructions` 覆盖就是用户指定的
    # 整段提示词，不再拼。
    if task == "translation" and not instructions:
        system = functools.partial(system_for_case, task, system)
    run_dir = Path(run_dir)
    cases_root = cases_dir(run_dir)

    meta = {"task": task, "case_spec": str(spec_path), "sut": sut,
            "beat_ms": beat_ms, "chunk_ms": chunk_ms, "fps": fps,
            # 本批被显式排除的 case（坏素材 / 已被取代的旧版）。**分母变了要看得见**：
            # 不记这一项，“348 场”与“347 场”在报告里长得一模一样。
            "excluded_ids": excluded, "excluded_count": len(excluded),
            "invitation_mode": window, "rubrics": list(profile["rubrics"]),
            # 传进来的原值。`cue_mode=audio` 时会与 `invitation_mode` 不同
            # （被 `CUE_WINDOW` 强制覆盖），读的人要能看见这一点。
            "window_requested": window_requested,
            "system_prompt": _prompt_name(task, instructions, cue_mode),
            "params": {"model": model},
            "regression_set": regression_set_name,
            # 问询口径（模式 1 = none / 模式 2 = audio）。**它不再与 window 正交**：
            # `audio` 会把 window 强制成 `CUE_WINDOW`（见 `_window_for`）。两者一起才说明
            # 「这一批到底问没问它」，而 `window_requested` 说明传进来的值被覆盖过没有。
            "cue_mode": cue_mode, "cue": cue,
            # 多片段 session 的四个旋钮。**全进 meta**：这批与上一批的收口口径、门控方式、
            # 有没有投总结语音只要有一项不同，两组分数就不能并列读。
            "gate": gate, "gate_model": gate_model,
            "segment_settle": segment_settle, "max_rounds": max_rounds,
            "summary_cue": summary_cue}

    previous = {}
    if re_evaluate:
        # **只重判不重摊素材**：`001_cases` / `002_replies` 是这一批评测当时真正用过的
        # 那一份。重新 import 会按当前 `data/cases` 重摊，既可能失败（新增素材无音轨），
        # 也会把「同一份输入」的前提换掉。判分只读这两层。
        try:
            from agibot.core.io_utils import read_json

            previous = read_json(run_dir / "_run" / "run_summary.json") or {}
        except (OSError, ValueError):
            previous = {}
        meta["cases"] = previous.get("cases") or []
    else:
        meta["cases"] = import_cases(cases_spec, cases_root, ctx=ctx)
    cases = _cases(cases_root, require_media=not re_evaluate)
    if not cases:
        raise FileNotFoundError(f"{cases_root} 下没有可用的样本")
    meta["case_count"] = len(cases)
    meta["by_subset"] = {}
    for case in cases:
        meta["by_subset"][case["subset"]] = meta["by_subset"].get(case["subset"], 0) + 1

    kinds = list(driver.ALL) if sut == "all" else (
        list(driver.BOTH) if sut == "both" else [sut])
    meta["suts"] = kinds
    # **逐家解析帧率**：`--sut all` 一次跑五家时，Gemini 要 1 FPS、其余 2 FPS（服务端只按
    # 1 FPS 处理视频）。显式给了 `--fps` 就五家都用它。单家时 `meta["fps"]` 记落地后的数，
    # 多家时原样保留请求值，各家实际值看 `fps_by_sut`。
    fps_by_sut = {kind: (default_fps(kind) if fps is None else float(fps)) for kind in kinds}
    meta["fps_by_sut"] = fps_by_sut
    if len(kinds) == 1:
        meta["fps"] = fps_by_sut[kinds[0]]
    meta["replies"] = {}
    meta["reply_audio"] = bool(profile.get("capture_audio"))
    meta["judge"] = {}
    # 翻译线：判完一家就立刻算这一家的指标块（见循环尾），全部算完再落盘。
    translation_blocks = []
    for kind in kinds:
        if re_evaluate:
            # **只重判不重跑 SUT**：缺回复的场次由 `judge()` 记 `no_reply` 跳过；
            # 绝不能因为 `beats.jsonl` 不在就去补跑模型——那是另一件事，会改变分母、
            # 也会真实花钱。`--re-evaluate` 的语义就是「只重算已有判定」。
            # **保留阶段 1 写下的回复记录**：两阶段跑批里 `--no-judge` 先把 `replies`
            # （含 `failed` 失败场次清单）写进 `run_summary.json`，随后 `--re-evaluate` 整份重写它。
            # 原来这里无条件写成 `skipped`，阶段 1 的失败清单就丢了——报告里再也看不出
            # 哪些场次回复失败（2026-11-27 批 omni 的 16 条 1009 就是这样从汇总里消失的）。
            # 旧记录存在就沿用，并标注「本次没重跑」；没有旧记录（纯 re-evaluate 的老用法）才记 skipped。
            kept = (previous.get("replies") or {}).get(kind)
            # **`skipped` 是占位，不是回复记录**：上一次也是纯 re-evaluate 写下的 `{"ran": [],
            # "skipped": ...}` 带着 `ran` 键，只看键在不在会把占位当成阶段 1 的成果一路沿用。
            # 真实记录没有 `skipped`（`driver.run` 返回 `ran/skipped(数)/failed`，其中
            # `skipped` 是**数字**；占位里的 `skipped` 是**字符串**），按类型区分。
            # 落盘键名沿用开关改名（2026-11-30）前的 `preserved_by_re_judge`：已有批次的
            # run_summary 都用这个名字，改掉会让新旧汇总出现两套键。
            if kept and not isinstance(kept.get("skipped"), str):
                meta["replies"][kind] = dict(kept, preserved_by_re_judge=True)
            else:
                meta["replies"][kind] = {"ran": [], "skipped": "re_evaluate：不重跑 SUT"}
        else:
            meta["replies"][kind] = driver.run(
                cases, replies_dir(run_dir), sut=kind, model=model, system=system,
                beat_ms=beat_ms, chunk_ms=chunk_ms, fps=fps_by_sut[kind], window=window,
                limit=limit, ctx=ctx, cue_mode=cue_mode, cue=cue,
                summary_cue=summary_cue, segment_settle=segment_settle,
                max_rounds=max_rounds, gate=gate, gate_model=gate_model,
                capture_audio=bool(profile.get("capture_audio")),
                # 瞬态失败（配额/限流、断连）当场重试。默认 0 = 不重试，与改前一致。
                retry_transient=retry_transient,
                retry_backoff_s=(driver.DEFAULT_RETRY_BACKOFF_S if retry_backoff_s is None
                                 else retry_backoff_s),
                case_gap=case_gap or 0.0)
        # `sut=none` 不跑模型也就没有回复可判——连 `003_judge/` 都不建，
        # 否则报告里会出现一个空目录，读起来像「判了但全失败」
        if kind == "none":
            continue
        # **两阶段跑批的第一阶段**：只跑被测系统、不判分。判分调的是裁判模型，与被测系统的
        # 限流互不相干，却会让这一家的回复链干等——一个 run 内「回复 → 判分」是串行的，
        # 实测判分占整个 run 墙钟近一半（上次批 m2_proactive_gemini 回复 1h41、整 run 3h04），
        # 这段时间被测系统的配额是闲着的。拆开之后回复链连续跑，判分另开进程用
        # `--re-evaluate` 补（它不重跑 SUT，只读已落盘的回复）。
        if no_judge:
            meta["judge"][kind] = {"skipped": "no_judge：只跑回复，判分留给 --re-evaluate"}
            continue
        # **`--re-evaluate` 只补判「口径已变」的场次，不用 `force`**：`_judge_stale` 按
        # `rubric_version` / `judge_scope` 判定，锚点改了（升版本）的全是过期、自动重判；
        # 已经是当前版本的直接复用。中断后重跑因此不会把已完成的再付一遍钱——
        # 这一点踩过：批量重判跑到一半被时限杀掉，用 force 续跑等于整批重买。
        meta["judge"][kind] = judge(
            cases, replies_dir(run_dir), judge_dir(run_dir) / kind, sut=kind,
            rubric=profile["rubrics"][0], limit=limit, ctx=ctx, force=False,
            cue_mode=cue_mode)
        # **逐段判分只给声明了 `segment_rubric` 的剖面开**：整场分是能力分，逐段分只用来
        # 定位「哪一段拖了后腿」，两者**分行印、不合并平均**。
        if profile.get("segment_rubric"):
            meta.setdefault("segment_judge", {})[kind] = judge_segments(
                cases, replies_dir(run_dir), judge_dir(run_dir) / kind, sut=kind,
                rubric=profile["segment_rubric"], limit=limit, ctx=ctx, force=False,
                cue_mode=cue_mode, profile_task=task)
        # **翻译线的报告指标就在判分之后算**（2026-11-29 起接在 judge 链路上）：
        # 与判定同源、同一时刻算，落 `_run/translation_metrics.json`；报告阶段只渲染。
        # 放在这里而不是循环外，是为了逐家拿准 `kind`——循环外只能靠扫目录或读旧
        # `run_summary.json`，新跑的批次那时盘上还没有这一轮的信息。
        if task == "translation":
            from agibot.workflows.scene_response_bench import translation_report

            block = translation_report.summarise_sut(run_dir, kind, meta=meta)
            translation_blocks.append(block)
            meta.setdefault("translation", {})[kind] = translation_report.compact(block)
        # **干扰来人（N）单独一栏**：规则算问询完整度、`preset_service` 判内容、这里判「有没有
        # 把路人当成目标」，三栏分行印、不合并平均。
        if profile.get("distractor_rubric"):
            meta.setdefault("distractor_judge", {})[kind] = judge_distractors(
                cases, replies_dir(run_dir), judge_dir(run_dir) / kind, sut=kind,
                rubric=profile["distractor_rubric"], limit=limit, ctx=ctx, force=False)
    if translation_blocks:
        from agibot.workflows.scene_response_bench import translation_report

        translation_report.write_metrics(run_dir, translation_blocks)
    write_json_output(run_dir / "_run", "run_summary.json", meta)
    # **报告在判分之后立刻产出**（2026-11-29 起接在 judge 链路上，不再是 CLI 外层的第二步）：
    # `--re-evaluate` 跑完就有一份与判定同源的 `_run/report.md` / `report.json`；`--no-judge`
    # 也照写，空表由 `render` 标「没测不是 0 分」。批次目录下还会顺手刷新 `_run/report.md`
    # 的三栏并排汇总（见 `report.write_batch_report`）。
    from agibot.workflows.scene_response_bench.report import write_report

    write_report(run_dir, meta)
    return run_dir, meta
