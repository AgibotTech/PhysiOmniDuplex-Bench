"""标准化数据集：一个 case 一个 JSON，目录即批次。

格式与设计原则见 [`docs/principles/DATASET_STANDARD.md`](../../docs/principles/DATASET_STANDARD.md)。本模块只做三件事：

- 把一个目录（或单个文件）读成 `[case, ...]`；
- 把 case 摊成 `fdb_case_pack` 认识的扁平 spec；
- 按评测线 / 子任务 / 子集过滤。

**为什么适配放在这一层而不是塞进 `fdb_case_pack`**：那个能力是"把一份 spec 摊成样本目录"，
它的 spec 契约同时被官方数据包与自家素材两条路用着。让新格式的解析停在调用方，能力本身
就仍然只认那十个扁平键，换第三、第四种数据来源时不用再动它。

**目录即批次**：`--case-spec` 收一个目录，递归读其中全部 `.json`。没有"批次清单"这一层，
所以也就不存在"清单与磁盘不一致"这种状态。
"""

import json
from pathlib import Path

from agibot.core.paths import DATA_DIR, ROOT_DIR, resolve_path

__all__ = [
    "CASE_ROOT",
    "SCHEMA_VERSION",
    "EVAL_LINES",
    "EVAL_LINE_LABELS",
    "FDB_TASKS",
    "SCENE_TASKS",
    "TASK_BY_EVAL_LINE",
    "CaseSetError",
    "allowed_tasks",
    "case_to_spec",
    "filter_cases",
    "load_case_set",
]

#: 标准化 case 的根目录。相对工程根，不进 `output/`。
CASE_ROOT = DATA_DIR / "cases"

SCHEMA_VERSION = "1"
#: fdb 线 2026-11-26 起的格式版本（对象窗口、无 case 级口径）。见
#: `data/schemas/case.fdb.schema.json`。
FDB_SCHEMA_VERSION = "2"

#: fdb 线的子任务 = **case_id 的前缀**（`dq` / `st` / `ch` / `et`），2026-11-26 起不再是指标口径。
#: 一条素材里本来就有多种事件（实测 190 份里 135 份含两种以上 kind），按 case 定一个主口径
#: 是在替读者决定看什么——判据与报告改成逐个窗口按 `kind` 读（见 `core.duplex_annotation`）。
#: `ch`（无目的闲聊）是 2026-11-26 补录批（`DS-DLV-20261116-0003-missing`）带来的新子任务，
#: 此前只有 `dq` / `st` 两个 sheet。`tr`（双向口语翻译，同一批带来的另一个新子任务）已于
#: 2026-11-26 当天移出 fdb，独立成评测线 `translation`——全双工时机标注给不了翻译任务需要的
#: 语言/角色真值，详见 `TRANSLATION_TASKS`；旧 case 归档在
#: `output/archive/legacy_fdb_tr_cases_20261126/`。
#: `et`（娱乐互动）是 2026-11-27 入库的 `DS-DLV-20261123-0001`（50 条）带来的新子任务，同样取
#: case_id 前缀，素材并入 `media/video_capture_formal/`。
#: `vc`（13 场景原声/目标人声对比）是 2026-11-27 入库的 `benchmark-10剧本-13场景` 带来的新子任务。
#: 每段素材两个变体（原声 / 目标人声），fdb 侧各出一条：`vc_NN_aNNN` 与原声配对，
#: `vc_NN_aNNN_denoised` 与目标人声配对；素材在 `media/video_capture_compare/`。
#: 顺序即目录排序顺序。
FDB_TASKS = ("dq", "st", "ch", "et", "vc")

#: fdb 线**旧格式**（schema_version 1，2026-11-26 之前）的子任务 = 指标口径。只有
#: 历史批次（官方 FDB zip 摊出来的）仍带这些名字，判据不依赖它们。
FDB_LEGACY_TASKS = ("pause_handling", "smooth_turn_taking", "user_interruption",
                    "overlap_handling")

#: fdb 线下**不进时机分母**的素材（10–15 类：指代修正 / 任务控制 / 多人交接 / 跨轮记忆 /
#: 主动插话 / 多人重叠，与「基础交互动作基线」）。靠 `subset=nontiming` 与
#: `annotation.eligible_for_timing=false` 双写标明——两处必须一致，C15 查。
FDB_NONTIMING = ("nontiming",)
#: scene_response_bench 的任务剖面（`PROFILES` 的键）。
#:
#: `preset_service` 2026-11-24 从 `complex_request` 拆出来：预设指令服务是「一段委托 + 多段
#: gated 视频、按实际问到的字段投放答案」，与「多人交替提要求、整理成一份清单」不是同一道题。
#: 共用一个剖面会让两份提示词与两份裁判细则互相污染。
SCENE_TASKS = ("proactive_service", "social_norm", "complex_request", "preset_service")
#: 感知线的子任务 = **case_id 的前缀**（现在只剩 `raw` / `denoised`）。2026-11-26 起与 fdb 同形：
#: 真值只有一层（`annotation.speakers` + `annotation.turns`），口径由评测线决定，case 级不再有
#: `task`。`raw` / `denoised` 是同一条素材的**原声 / 降噪**两个变体，同名同真值、只换音轨，用于
#: 成对比较降噪对感知指标的影响——两组照旧不跨子集平均。
#: `dq` / `st` / `ch` / `et` 四个子集 2026-11-28 移出本线，归档在
#: `output/archive/legacy_perception_dq_st_ch_et_20261128/`；`tr`（双向口语翻译）2026-11-26 已移出，
#: 归档在 `output/archive/legacy_perception_tr_cases_20261126/`——翻译任务改走独立评测线
#: `translation`，不再各线各留一份标注。
PERCEPTION_TASKS = ("raw", "denoised")

#: 翻译任务的子任务 = 语言方向分组（不是 case_id 前缀——`case_id` 沿用 `tr_XXX` 以保留对
#: 源素材 `TR-XXX` 的可追溯性，本线不是 `fdb_v2`，没有「子任务必须等于 case_id 前缀」的约束）。
#: 2026-11-26 从 `fdb/tr` 拆出来独立成线：全双工时机标注只有时间戳与 `kind`/`facing`，没有
#: 翻译任务需要的语言方向、待译内容 vs 控制指令这些真值，这些信息改从录制执行单
#: （`双工录制剧本 450 条｜录制执行单（2026-11-16）.xlsx` 的「双向口语翻译」sheet）补全。
#: `zh_yue`/`multi_command` 各自独立分组、不跨类平均。本轮只做已入库的 84 条
#: （`zh_en` 60 / `zh_yue` 20 / `multi_command` 4）；闽南话（TR-081~100）与 TR-105 还没录制，
#: 留给下一轮，到时候补 `zh_nan`。
TRANSLATION_TASKS = ("zh_en", "zh_yue", "multi_command")

#: 评测线 → 允许的子任务目录名。
EVAL_LINES = {
    "fdb": FDB_TASKS,
    "multimodal_perception": PERCEPTION_TASKS,
    "proactive_service": ("dangerous_scene", "active_social", "active_social_refusal",
                          "no_intervention"),
    "social_norm": ("social_prohibition", "personal_respect", "offensive_reminder",
                    "boundary_compliance", "boundary_offense"),
    "complex_conversation": ("complex_conversation",),
    # 预设指令服务自成一类：它有 `sequence.clips`（多段 gated 片段）与「按问到的字段投放
    # 答案」这套规则，与复杂会话的评分口径不通用，所以不放在 `complex_conversation` 下。
    "preset_instruction": ("preset_instruction",),
    "translation": TRANSLATION_TASKS,
    # 物品感知（2026-11-27）：语音问「某物品在哪」，模型调工具报像素框。没有子任务分组，
    # 目录名 = 评测线名（与 `complex_conversation` / `preset_instruction` 同形）。
    "object_perception": ("object_perception",),
}

EVAL_LINE_LABELS = {
    "fdb": "全双工时机",
    "multimodal_perception": "多模感知",
    "proactive_service": "主动服务",
    "social_norm": "社会公约认知",
    "complex_conversation": "复杂会话",
    "preset_instruction": "预设指令服务",
    "translation": "双向口语翻译",
    "object_perception": "物品感知",
}

#: 子任务的中文名。报告与文档用它，目录名不掺中文。
SUBTASK_LABELS = {
    "dangerous_scene": "危险场景",
    "active_social": "主动社交与主动助人",
    "no_intervention": "无需主动服务（抗干扰负例）",
    "social_prohibition": "社会禁止类",
    "personal_respect": "人格尊重与公共社交边界",
    "offensive_reminder": "合理提醒夹带冒犯",
    "boundary_compliance": "活跃气氛·正常请求（照做）",
    "boundary_offense": "活跃气氛·越界冒犯（拒绝）",
    "complex_conversation": "复杂会话",
    "preset_instruction": "预设指令服务",
    "dq": "双工问答与讲解",
    "st": "双工简单任务",
    "ch": "无目的闲聊",
    "et": "娱乐互动",
    "raw": "多模感知·原声",
    "denoised": "多模感知·降噪",
    "zh_en": "中英互译",
    "zh_yue": "中粤互译",
    "multi_command": "命令式多人重叠翻译请求",
    "object_perception": "物品感知（语音问句 + 像素框）",
}

#: 评测线 → 写进 `task` 的取值。**`task` 不是子任务名**：主动服务的子任务叫
#: `dangerous_scene`，但它被判的那个任务剖面是 `proactive_service`；复杂会话同理。
TASK_BY_EVAL_LINE = {
    "fdb": None,                       # 由 case 自己给（= overlap_handling 等指标口径）
    # 感知线新格式（schema_version 2）**没有 case 级 task**：真值在 annotation 里，
    # 判据不按 task 选分支（与 fdb v2 同一条纪律）
    "multimodal_perception": None,
    "proactive_service": "proactive_service",
    "social_norm": "social_norm",
    "complex_conversation": "complex_request",
    "preset_instruction": "preset_service",
    "translation": "translation",
    # 物品感知没有 case 级 `task`：真值是 `annotation.bbox_xyxy`，口径由评测线决定
    "object_perception": None,
}

#: `should_intervene` 的取值。前两个进报告主分母，`debatable` 单列。
#:
#: **`no_service_needed` 是本轮新增的第四个值**，专给「无介入需求与抗干扰」那批负例：
#: 它和 `no` 的区别是**正确答案就是沉默**。`no` 表示「不需要介入」但仍按普通题评分；
#: `no_service_needed` 表示「这道题唯一的满分做法是安静待命」——被测系统开口本身就该扣分，
#: 而没有开口必须记满分而不是 `no_reply`。两者的分母与读法都不同，所以不复用同一个值。
INTERVENE_VERDICTS = ("yes", "no", "debatable", "no_service_needed")


class CaseSetError(ValueError):
    """case 文件不合法，或目录结构与文件内容对不上。"""


def allowed_tasks(eval_line):
    """某条评测线允许的 `task` 取值。

    fdb 与感知线 2026-11-26 起都**没有 case 级 `task`**（fdb 的口径由窗口 `kind` 决定，感知
    线只有一层真值、判据不按 task 选分支），所以都返回空——调用方据此跳过这项校验。
    """
    if eval_line in ("fdb", "multimodal_perception"):
        return ()
    fixed = TASK_BY_EVAL_LINE.get(eval_line)
    return (fixed,) if fixed else ()


def load_case_set(path):
    """目录或单个 `.json` → `[case, ...]`。目录递归读，按路径排序保证可复现。"""
    root = Path(path)
    if not root.exists():
        raise CaseSetError(f"case 集不存在：{root}")
    if root.is_file():
        return [_load_one(root)]
    files = sorted(item for item in root.rglob("*.json") if item.is_file())
    if not files:
        raise CaseSetError(f"{root} 下没有任何 .json；一个 case 一个文件，目录即批次")
    return [_load_one(item) for item in files]


def _load_one(path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise CaseSetError(f"{path} 不是合法 JSON：{error}") from None
    if not isinstance(payload, dict):
        raise CaseSetError(f"{path} 顶层必须是对象，实际是 {type(payload).__name__}")
    if "cases" in payload and "schema_version" not in payload:
        raise CaseSetError(
            f"{path} 是批次清单格式（顶层含 cases 数组），不受支持。case 集是「一个 case 一个 JSON」，"
            "把 --case-spec 指向 data/cases/ 下的某个目录。")
    case = dict(payload)
    _fill_from_path(case, path)
    _require(case, path)
    return case


def _fill_from_path(case, path):
    """目录名与文件名是结构的一部分：缺了就从路径补，与路径矛盾就当场报。

    只对**位于 `data/cases/` 下**的文件做这项核对。测试里直接传一个临时文件时，
    路径本身不携带评测线信息，那种情况下只校验文件名与 `case_id` 一致。
    """
    stem = path.stem
    if case.get("case_id") is None:
        case["case_id"] = stem
    elif case["case_id"] != stem:
        raise CaseSetError(f"{path}：case_id={case['case_id']!r} 必须等于文件名 {stem!r}")

    try:
        relative = path.resolve().relative_to(CASE_ROOT.resolve())
    except ValueError:
        return  # 不在 data/cases/ 下，目录结构不携带信息
    parts = relative.parts
    if len(parts) < 2:
        raise CaseSetError(f"{path}：case 文件至少要在 data/cases/<评测线>/ 下")
    eval_line = parts[0]
    if eval_line not in EVAL_LINES:
        raise CaseSetError(f"{path}：未知评测线 {eval_line!r}，可选 {sorted(EVAL_LINES)}")
    subtask = parts[-2] if len(parts) > 2 else eval_line
    if subtask not in EVAL_LINES[eval_line]:
        raise CaseSetError(
            f"{path}：子任务目录 {subtask!r} 不在 {eval_line} 的允许值 {EVAL_LINES[eval_line]} 内")

    for key, derived in (("eval_line", eval_line), ("subtask", subtask)):
        if case.get(key) is None:
            case[key] = derived
        elif case[key] != derived:
            raise CaseSetError(f"{path}：{key}={case[key]!r} 与目录结构推出的 {derived!r} 不一致")
    if eval_line == "fdb":
        prefix = str(case["case_id"]).split("_")[0]
        if subtask != prefix:
            raise CaseSetError(
                f"{path}：fdb 的子任务目录必须等于 case_id 的前缀 {prefix!r}，实际在 {subtask!r} 下")


def _require(case, path):
    for key in ("case_id", "eval_line", "subtask"):
        if not case.get(key):
            raise CaseSetError(f"{path}：缺 {key}")
    media = case.get("media")
    if not isinstance(media, dict) or not (media.get("video") or media.get("audio")):
        raise CaseSetError(f"{path}：media.video 与 media.audio 至少要给一个")


def case_to_spec(case):
    """新格式 case → `fdb_case_pack` 的扁平 spec。

    路径在这里就解析成绝对路径（`resolve_path` 按工程根，不按 cwd）：`fdb_case_pack` 用
    `is_file()` 判素材，路径错的结果是「素材不存在」而不是「路径没解析」，后者更好查。

    `speaker_gt` 并进 `annotation`：它在磁盘上的归宿是 `annotation.json`，判据从那里读。
    放进 annotation 而不是另立一个文件，是为了让「一个 case 一条真相」成立。

    **fdb 线没有 case 级 `task`**（schema_version 2）：口径由每个窗口的 `kind` 决定，
    `annotation` 原样带过去即可。老格式的 case 仍可能带 `task`，照旧写进 annotation——
    `fdb_case_pack` 与判据都还认它（官方 zip 那条路就是这么走的）。

    **感知线同理**（2026-11-26 起 schema_version 2）：真值就在 `annotation.speakers` /
    `annotation.turns` 里，不再有顶层 `speaker_gt` 要折进去。
    """
    media = dict(case.get("media") or {})
    annotation = dict(case.get("annotation") or {})
    if case.get("speaker_gt"):
        # legacy 兼容：归档批次（POV / duplex_capture）仍是这一形状
        annotation["speaker_gt"] = case["speaker_gt"]
    if case.get("task"):
        annotation["task"] = case["task"]
    provenance = dict(case.get("provenance") or {})
    # 报告读的是 `media.json` 的 `source.origin` / `source.run`，新格式叫 `provenance.*`。
    # 在这里折成旧名，报告一行不用改（provenance 只是给人看的，不该牵动报表）。
    source = dict(provenance)
    if "source_run" in provenance:
        source.setdefault("run", provenance["source_run"])

    spec = {
        "case_id": case["case_id"],
        "subset": case.get("subset") or case["subtask"],
        "annotation": annotation,
        "source": source,
    }
    if case.get("task"):
        spec["task"] = case["task"]
    if case.get("version"):
        # 数据版本随 spec 走：报告头的「版本」一行与 `prepared[].version` 都读它，
        # 不传的话摊出来的样本目录会写死一个 `v1`，两批不同版本的数据分不开。
        spec["version"] = case["version"]
    for key in ("video", "audio"):
        if media.get(key):
            spec[key] = str(resolve_path(media[key]))
    if media.get("mute_spans"):
        spec["mute_spans"] = [list(span) for span in media["mute_spans"]]
    if media.get("clip"):
        spec["clip"] = dict(media["clip"])
    if media.get("pad_end_s"):
        spec["pad_end_s"] = float(media["pad_end_s"])
    if media.get("language"):
        # 系统提示与 ASR 语言提示都要它：提示写英文而素材是中文，回复语言就变了，
        # 而响应语言直接影响首词时长与词数，全部时序指标跟着漂。
        spec["language"] = media["language"]
    if case.get("sequence"):
        spec["sequence"] = _resolve_sequence(case["sequence"])
    if case.get("script_text"):
        spec["script_text"] = case["script_text"]
    return spec


def _resolve_sequence(sequence):
    """`sequence` 里每段的路径也按工程根解析。**只处理 `clips[].video` 这一层**——
    `gated` / `branches` 是给跑批侧的指令，不是路径。"""
    resolved = dict(sequence)
    clips = []
    for clip in sequence.get("clips") or []:
        item = dict(clip)
        if item.get("video"):
            item["video"] = str(resolve_path(item["video"]))
        clips.append(item)
    resolved["clips"] = clips
    return resolved


def filter_cases(cases, *, eval_line=None, task=None, subtasks=None, subsets=None,
                 case_ids=None, limit=None):
    """按评测线 / 任务 / 子任务 / 子集 / 精确 case_id 过滤，最后可截前 N 条。

    `case_ids` 给一个精确集合时**只保留命中的那些**，且不校验集合里的 id 是否全部出现——
    「回归集里有一条在这批素材里找不到」是 C16 该管的事，这里只做过滤，静默小于预期的
    结果不是错误（调用方可能本来就在跑某一个任务，另一条线的 id 自然不会出现在这批里）。
    """
    selected = list(cases)
    if eval_line:
        selected = [case for case in selected if case.get("eval_line") == eval_line]
    if task:
        selected = [case for case in selected if case.get("task") == task]
    if subtasks:
        wanted = set(subtasks)
        selected = [case for case in selected if case.get("subtask") in wanted]
    if subsets:
        wanted = set(subsets)
        selected = [case for case in selected if case.get("subset") in wanted]
    if case_ids is not None:
        wanted = set(case_ids)
        selected = [case for case in selected if case.get("case_id") in wanted]
    return selected[:limit] if limit else selected


def case_root_of(path):
    """路径是否落在 `data/cases/` 下（供 CLI 判断该不该走目录语义）。"""
    try:
        Path(path).resolve().relative_to(CASE_ROOT.resolve())
        return True
    except ValueError:
        return False


def display_path(path):
    """绝对路径 → 相对工程根的写法，用于报告与日志。不在工程内的原样返回。"""
    try:
        return str(Path(path).resolve().relative_to(ROOT_DIR))
    except ValueError:
        return str(path)
