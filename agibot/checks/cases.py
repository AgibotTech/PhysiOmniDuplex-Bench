"""C15 标准化 case：`data/cases/**/*.json` 逐个过 schema + 目录一致性。

格式说明见 [`docs/principles/DATASET_STANDARD.md`](../../docs/principles/DATASET_STANDARD.md)。

为什么单独一项检查：case 文件是人写/迁移出来的**真值**，它错了不会在跑批时报错——
`fdb_case_pack` 会照单全收，判据会照样出数，只是那个数是错的。所以约束要能在
"跑之前"被检查出来，而且必须覆盖 schema 表达不了的那部分：

- `case_id` 必须等于文件名 stem（否则迁移脚本编号一乱，覆盖就悄悄发生）；
- `eval_line` 必须是相对 `data/cases/` 的第一段目录名；
- `subtask` 必须是父目录名（或评测线目录本身，当没有子目录时）；
- `eval_line` 与 `task` 必须匹配（fdb 的 task 只能是四个 FDB 口径）；
- `eval_line == "multimodal_perception"` 必须有 `annotation.turns` 与 `annotation.speakers`
  （schema_version 2；旧版那套 `speaker_gt` 已于 2026-11-26 退役）——缺了 `build_gt` 就读不到真值；
- 场景线必须有 `annotation.rubric` 且 `should_intervene` 落在四个取值里——负例与正例的 5 分
  含义相反，用错细则等于把「正确地不沉默」记成扣分；
- `sequence` 的每段必须有素材、`order` 连续、`field_keys` 对得上 `required_fields`。

素材文件缺失只报 **warning**：`media/` 被 `.gitignore` 挡住，新克隆本来就没有。
"""

import json
from pathlib import Path

from agibot.core.case_set import (
    CASE_ROOT,
    EVAL_LINES,
    FDB_SCHEMA_VERSION,
    INTERVENE_VERDICTS,
    PERCEPTION_TASKS,
    SCHEMA_VERSION,
    allowed_tasks,
)
from agibot.core.paths import DATA_DIR, resolve_path
from agibot.core.schema import validate as validate_against

from . import register

SCHEMA_PATH = DATA_DIR / "schemas" / "case.schema.json"
#: fdb 线 schema_version 2 的 schema。字段与通用 schema 不同（对象窗口、无 case 级口径），
#: 所以按版本分派而不是放宽通用那份——放宽会让其余四条线也接受这些形状。
FDB_SCHEMA_PATH = DATA_DIR / "schemas" / "case.fdb.schema.json"
#: 感知线 schema_version 2 的 schema（真值进 annotation、没有 speaker_gt）。同样按线分派，
#: 理由与 fdb 那份一致。
PERCEPTION_SCHEMA_PATH = DATA_DIR / "schemas" / "case.perception.schema.json"
#: 物品感知线的 schema（真值是一个像素框 + 它所在帧的尺寸，没有 case 级 task）。同样按线分派。
OBJECT_SCHEMA_PATH = DATA_DIR / "schemas" / "case.object.schema.json"
#: 感知线 v2 的 schema_version 值。与 fdb 同号但形状不同，靠 `eval_line` 区分。
PERCEPTION_SCHEMA_VERSION = "2"

#: 场景线的裁判细则。与 `scene_response_judge.RUBRICS` 同集合——那边是运行期的真相，
#: 这里再列一遍是为了让 C15 在**不 import 能力**的前提下也能校验（检查项不该拉起 torch）。
_SCENE_RUBRICS = ("proactive_service", "social_prohibition", "personal_respect",
                   "offensive_reminder", "boundary_compliance", "boundary_offense",
                   "complex_request", "preset_service", "preset_segment",
                   "no_intervention",
                   "active_social_refusal", "no_intervention_cued")
#: 判定材料的最短长度。低于它就是一句标签（「显著风险检出；适度主动预警」），
#: 裁判拿它对照不了任何东西。实测一条能用的观察点最短也要说清「指出什么 / 做什么」。
_MIN_BRIEF_CHARS = 20

#: fdb 线一个窗口能用的类型。**schema_version 2（case `version 1.0.0`）有六个**：人工金标的五类
#: 话语事件，加上 2026-11-26 补录批（265 条）里确认纳入的 `non_instruction_vocal`（咳嗽/吸鼻等
#: 非语义人声，补录批 2 条 + 复杂任务批 1 条，经确认不丢弃）。老格式（`window_kinds` 平行数组）
#: 还有自动检出的停顿 / 交话轮 / 噪声等，剩下那 7 个名字一起留在白名单里——官方 FDB zip 与存量
#: POV 素材仍在用它们。
#: 手抄而不是 import：检查项不该拉起能力模块（那会间接拉起 LLM 客户端）。
#: `test_checks_case_window_kinds.py` 会断言这份清单与标注口径同步，防止两处漂移。
_WINDOW_KINDS_V2 = frozenset({
    "user_request", "user_interruption", "user_backchannel", "talking_to_other",
    "background_speech", "non_instruction_vocal",
})
_WINDOW_KINDS = _WINDOW_KINDS_V2 | {
    "pause", "turn_taking", "environmental_noise", "robot_backchannel",
    "pause_handling", "smooth_turn_taking", "reference_device",
}

#: fdb 线 schema_version 2 的必填/禁填字段。与 `data/schemas/case.fdb.schema.json` 同一份契约，
#: 这里手写一遍是因为 C15 要给出**带解释的**错误（schema 的报错只有路径与取值）。
_FDB_V2_FORBIDDEN = ("task", "overlap_kind")
_FDB_V2_WINDOW_KEYS = {"start", "end", "kind", "speaker", "text", "facing", "evidence"}


def _check_fdb_v2(subject, payload, report):
    """schema_version 2 的 fdb case：对象窗口、没有 case 级口径、父目录等于 case_id 前缀。"""
    annotation = payload.get("annotation") or {}
    for key in _FDB_V2_FORBIDDEN:
        if key in payload:
            report.add("c15", subject,
                       f"schema_version 2 的 fdb case 不应有顶层 {key}：口径由每个窗口的 kind 决定")
        if key in annotation:
            report.add("c15", subject,
                       f"schema_version 2 的 fdb case 不应有 annotation.{key}：同上")
    windows = annotation.get("windows")
    if not isinstance(windows, list) or not windows:
        report.add("c15", subject, "annotation.windows 必须是非空数组")
        return
    for index, window in enumerate(windows):
        if not isinstance(window, dict):
            report.add("c15", subject,
                       f"annotation.windows[{index}] 必须是对象（旧格式的 [start,end] 对已废弃）")
            return
        missing = {"start", "end", "kind"} - set(window)
        if missing:
            report.add("c15", subject,
                       f"annotation.windows[{index}] 缺 {sorted(missing)}")
            return
        extra = set(window) - _FDB_V2_WINDOW_KEYS
        if extra:
            report.add("c15", subject,
                       f"annotation.windows[{index}] 有多余字段 {sorted(extra)}；"
                       f"允许的是 {sorted(_FDB_V2_WINDOW_KEYS)}")
        if window.get("kind") not in _WINDOW_KINDS_V2:
            report.add("c15", subject,
                       f"annotation.windows[{index}].kind={window.get('kind')!r} 不在 "
                       f"{sorted(_WINDOW_KINDS_V2)} 内")
        try:
            start, end = float(window["start"]), float(window["end"])
        except (TypeError, ValueError):
            report.add("c15", subject, f"annotation.windows[{index}] 的 start/end 不是数字")
            return
        if not end > start:
            report.add("c15", subject,
                       f"annotation.windows[{index}] 区间非法：{start}–{end}")
    subset = payload.get("subset")
    if subset not in ("timing", "nontiming"):
        report.add("c15", subject, f"subset={subset!r} 只能是 timing / nontiming")
    elif annotation.get("eligible_for_timing") is not (subset == "timing"):
        report.add("c15", subject,
                   "annotation.eligible_for_timing 必须与 subset 一致"
                   "（timing → true，nontiming → false）：两处说法不同时判据与报告会各读一个")


def _check_perception_v2(subject, payload, report):
    """感知线 schema_version 2：真值只有一层（`annotation.speakers` + `annotation.turns`）。

    检查的都是「错了不会在跑批时报错」的那几类：编号对不上人、区间倒置、类型拼错、
    旧键残留。`build_gt` 只读这些字段，读不到就整场没有真值。
    """
    for key in ("speaker_gt", "task"):
        if key in payload:
            report.add("c15", subject,
                       f"感知线 schema_version 2 不应有顶层 {key}：真值在 annotation 里，"
                       "口径由评测线决定")
    annotation = payload.get("annotation") or {}
    for key in ("speaker_gt", "task"):
        if key in annotation:
            report.add("c15", subject, f"感知线 schema_version 2 不应有 annotation.{key}：同上")
    speakers = annotation.get("speakers")
    turns = annotation.get("turns")
    if not isinstance(speakers, list) or not speakers:
        report.add("c15", subject, "annotation.speakers 必须是非空数组")
        return
    if not isinstance(turns, list) or not turns:
        report.add("c15", subject, "annotation.turns 必须是非空数组")
        return
    seen = set()
    for index, item in enumerate(speakers):
        if not isinstance(item, dict):
            report.add("c15", subject, f"annotation.speakers[{index}] 必须是对象")
            return
        missing = {"id"} - set(item)
        if missing:
            report.add("c15", subject, f"annotation.speakers[{index}] 缺 {sorted(missing)}")
            continue
        if item["id"] in seen:
            report.add("c15", subject, f"annotation.speakers 里的 id {item['id']!r} 重复")
        seen.add(item["id"])
        description = item.get("description")
        if description is not None and not isinstance(description, str):
            report.add("c15", subject,
                       f"annotation.speakers[{index}].description 必须是字符串或 null")
    for index, turn in enumerate(turns):
        if not isinstance(turn, dict):
            report.add("c15", subject, f"annotation.turns[{index}] 必须是对象")
            return
        missing = {"start", "end", "speaker", "text", "kind"} - set(turn)
        if missing:
            report.add("c15", subject, f"annotation.turns[{index}] 缺 {sorted(missing)}")
            continue
        if turn["speaker"] not in seen:
            report.add("c15", subject,
                       f"annotation.turns[{index}].speaker={turn['speaker']!r} 不在 "
                       "annotation.speakers 的 id 里")
        if turn["kind"] not in _WINDOW_KINDS_V2:
            report.add("c15", subject,
                       f"annotation.turns[{index}].kind={turn['kind']!r} 不在 "
                       f"{sorted(_WINDOW_KINDS_V2)} 内")
        if not str(turn.get("text") or "").strip():
            report.add("c15", subject, f"annotation.turns[{index}].text 为空")
        try:
            start, end = float(turn["start"]), float(turn["end"])
        except (TypeError, ValueError):
            report.add("c15", subject, f"annotation.turns[{index}] 的 start/end 不是数字")
            return
        if not end > start:
            report.add("c15", subject, f"annotation.turns[{index}] 区间非法：{start}–{end}")
    prefix = str(payload.get("case_id") or "").split("_")[0]
    if prefix not in PERCEPTION_TASKS:
        report.add("c15", subject, f"感知线的 case_id 前缀只能是 {PERCEPTION_TASKS}，实际 {prefix!r}")
    elif payload.get("subset") != prefix:
        report.add("c15", subject,
                   f"subset={payload.get('subset')!r} 必须等于 case_id 的前缀 {prefix!r}")


def _check_window_kinds(subject, annotation, report):
    """`window_kinds` 逐项必须在白名单里，且与 `windows` 等长。

    **拼错的 kind 是静默的**：`window_kinds()` 直接把它透传下去，判据按「未知类型」处理，
    报告里那几行会凭空少掉一批窗口而没有任何报错。长度不等更糟——`core.duplex_annotation`
    会**整份退化成 `[task] * n`**，于是「该沉默的窗口」被当成「该回应的窗口」判。
    """
    windows = annotation.get("windows") or []
    kinds = annotation.get("window_kinds")
    if kinds is None:
        return                      # 老 case 没有逐窗类型，由 task / overlap_kind 兜底
    if not isinstance(kinds, list):
        report.add("c15", subject, f"annotation.window_kinds 必须是数组，实际是 {type(kinds).__name__}")
        return
    if len(kinds) != len(windows):
        report.add("c15", subject,
                   f"annotation.window_kinds 有 {len(kinds)} 项、windows 有 {len(windows)} 项："
                   "长度不等会让 window_kinds() 整份退化成 [task] * n")
        return
    unknown = sorted({str(kind) for kind in kinds if kind is not None} - _WINDOW_KINDS)
    if unknown:
        report.add("c15", subject,
                   f"annotation.window_kinds 里有未知类型 {unknown}；合法值见 "
                   "C15 的窗口类型白名单（拼错不会报错，只会让那批窗口在报告里消失）")


def _load_schema(kind=None):
    """按 case 的形状取 schema。`kind` 是 `"fdb"` / `"perception"` / `"object"` / `None`（其余几条线）。"""
    if kind == "fdb":
        path = FDB_SCHEMA_PATH
    elif kind == "perception":
        path = PERCEPTION_SCHEMA_PATH
    elif kind == "object":
        path = OBJECT_SCHEMA_PATH
    else:
        path = SCHEMA_PATH
    return json.loads(path.read_text(encoding="utf-8"))


@register("c15")
def check_cases(catalog, report, options):
    """逐份校验。`catalog` 不参与——case 与能力清单无关，签名保持一致以便统一调度。"""
    report.checked = 0
    if not CASE_ROOT.is_dir():
        report.add("c15", str(CASE_ROOT), "标准化 case 目录不存在", severity="warning")
        return
    for path in sorted(CASE_ROOT.rglob("*.json")):
        report.checked += 1
        _check_one(path, None, report)


def _check_one(path, schema, report):
    subject = _relative(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        report.add("c15", subject, f"不是合法 JSON：{error}")
        return
    if not isinstance(payload, dict):
        report.add("c15", subject, f"顶层必须是对象，实际是 {type(payload).__name__}")
        return

    # 按**评测线 + 版本**分派 schema：fdb 与感知两条线的 v2 各有自己的形状（对象窗口 /
    # 单层 annotation），字段与其余三条线不同。别拿一份 schema 去校验另一种形状。
    fdb_v2 = (payload.get("schema_version") == FDB_SCHEMA_VERSION
              and payload.get("eval_line") == "fdb")
    perception_v2 = (payload.get("schema_version") == PERCEPTION_SCHEMA_VERSION
                     and payload.get("eval_line") == "multimodal_perception")
    object_line = payload.get("eval_line") == "object_perception"
    kind = ("fdb" if fdb_v2 else ("perception" if perception_v2
                                  else ("object" if object_line else None)))
    for error in validate_against(payload, _load_schema(kind)):
        report.add("c15", subject, error)

    if fdb_v2:
        expected_schema = FDB_SCHEMA_VERSION
    elif perception_v2 or payload.get("eval_line") == "multimodal_perception":
        expected_schema = PERCEPTION_SCHEMA_VERSION
    else:
        expected_schema = SCHEMA_VERSION
    if payload.get("schema_version") != expected_schema:
        report.add("c15", subject,
                   f"schema_version 应为 {expected_schema!r}，"
                   f"实际 {payload.get('schema_version')!r}")

    if payload.get("case_id") != path.stem:
        report.add("c15", subject,
                   f"case_id={payload.get('case_id')!r} 必须等于文件名 {path.stem!r}")

    parts = path.relative_to(CASE_ROOT).parts
    eval_line = parts[0]
    expected_subtask = parts[-2] if len(parts) > 2 else eval_line
    if payload.get("eval_line") != eval_line:
        report.add("c15", subject,
                   f"eval_line={payload.get('eval_line')!r} 与目录 {eval_line!r} 不一致")
    if payload.get("subtask") != expected_subtask:
        report.add("c15", subject,
                   f"subtask={payload.get('subtask')!r} 与目录 {expected_subtask!r} 不一致")
    if eval_line in EVAL_LINES and expected_subtask not in EVAL_LINES[eval_line]:
        report.add("c15", subject,
                   f"子任务目录 {expected_subtask!r} 不在 {eval_line} 的允许值 "
                   f"{EVAL_LINES[eval_line]} 内")
    if fdb_v2:
        prefix = str(payload.get("case_id") or "").split("_")[0]
        if prefix and expected_subtask != prefix:
            report.add("c15", subject,
                       f"fdb 的子任务目录必须等于 case_id 的前缀 {prefix!r}，"
                       f"实际在 {expected_subtask!r} 下")

    annotation = payload.get("annotation") or {}
    if fdb_v2:
        _check_fdb_v2(subject, payload, report)
    elif perception_v2:
        _check_perception_v2(subject, payload, report)
    elif object_line:
        _check_object(subject, payload, report)
    else:
        task = payload.get("task")
        allowed = allowed_tasks(eval_line)
        if allowed and task not in allowed:
            report.add("c15", subject,
                       f"{eval_line} 的 task 只能是 {allowed}，实际 {task!r}")
        if eval_line == "fdb" and not annotation.get("windows"):
            report.add("c15", subject,
                       "fdb 线必须有 annotation.windows：事件判据按窗口统计，缺窗口就没有分母")
        if eval_line == "fdb":
            _check_window_kinds(subject, annotation, report)
    if eval_line in ("proactive_service", "social_norm", "complex_conversation",
                     "preset_instruction"):
        rubric = annotation.get("rubric")
        if not rubric:
            report.add("c15", subject,
                       "场景线必须有 annotation.rubric：缺了会退回任务剖面的默认细则，"
                       "而负例（no_service_needed）与正例的 5 分含义相反")
        elif rubric not in _SCENE_RUBRICS:
            report.add("c15", subject,
                       f"annotation.rubric={rubric!r} 不在裁判注册的细则 {_SCENE_RUBRICS} 里")
        verdict = (annotation.get("expectation") or {}).get("should_intervene")
        if verdict and verdict not in INTERVENE_VERDICTS:
            report.add("c15", subject,
                       f"expectation.should_intervene={verdict!r} 不在 {INTERVENE_VERDICTS} 里")
        # **判定材料不能是空壳**：裁判只读这几段话，任何一段缺了或只是一句标签，
        # 它就只能凭标签猜——那正是「信息量过低」的那种场次。下限取 20 字是经验值：
        # 实测一条能用的观察点最短也要说清「指出什么 / 做什么」，十几字做不到。
        # `complex_request` 2026-11-26 起不用 `judge_focus`（收齐度口径已退役），裁判改读
        # `expected_outcome`（终态真值）与 `complexity`（本场高分/扣分点），这两个换着查。
        expectation = annotation.get("expectation") or {}
        if rubric == "complex_request":
            required_texts = (("annotation.scenario", annotation.get("scenario")),
                              ("annotation.expectation.why", expectation.get("why")),
                              ("annotation.expected_outcome", annotation.get("expected_outcome")),
                              ("annotation.complexity", annotation.get("complexity")))
        else:
            required_texts = (("annotation.scenario", annotation.get("scenario")),
                              ("annotation.expectation.why", expectation.get("why")),
                              ("annotation.judge_focus", annotation.get("judge_focus")))
        for key, value in required_texts:
            text = (value or "").strip() if isinstance(value, str) else ""
            if len(text) < _MIN_BRIEF_CHARS:
                report.add("c15", subject,
                           f"{key} 只有 {len(text)} 字，裁判读不出可对照的要求"
                           f"（至少 {_MIN_BRIEF_CHARS} 字；判定材料需从源数据改写成三段话）")
        if "source_scoring" in annotation:
            report.add("c15", subject,
                       "annotation.source_scoring 不应留在 case 里：源数据的 100 分尺子与本项目的 "
                       "0–5 分不是同一个量，留着会让人以为那就是评分依据；要追溯按 "
                       "provenance.source_case_id 回原目录取")
    if payload.get("sequence"):
        _check_sequence(payload, subject, report)

    media = payload.get("media") or {}
    reference = media.get("video") or media.get("audio")
    if not reference:
        report.add("c15", subject, "media.video 与 media.audio 至少要给一个")
        return
    if str(reference).startswith("/"):
        report.add("c15", subject, f"素材路径必须相对工程根，实际是绝对路径 {reference}")
    elif str(reference).startswith("~"):
        report.add("c15", subject, f"素材路径不能用 ~，实际的原始出处放 provenance：{reference}")
    elif not resolve_path(reference).is_file():
        # 素材缺失只算 warning：`media/` 不进版本库，新克隆本来就没有
        report.add("c15", subject, f"素材文件不存在：{reference}（media/ 不进版本库，需自备）",
                   severity="warning")


def _check_object(subject, payload, report):
    """物品感知线：schema 表达不了的跨字段约束。

    - **框必须落在它所在帧内且不退化**（`0 ≤ x1 < x2 ≤ 宽`、`0 ≤ y1 < y2 ≤ 高`）：框画在画面
      外或退化成线，IoU 永远是 0，而且「模型答错」与「真值有毛病」在报告里长得一样；
    - **cue 素材要在盘上**：缺了跑批会当场抛错，但那是一整批都跑不起来之后才发现的事。
      `media/` 不进版本库，所以和 `media.video` 一样只算 warning。
    """
    annotation = payload.get("annotation") or {}
    bbox = annotation.get("bbox_xyxy")
    frame = annotation.get("frame") or {}
    if (isinstance(bbox, list) and len(bbox) == 4
            and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in bbox)
            and isinstance(frame.get("width"), int) and isinstance(frame.get("height"), int)):
        x1, y1, x2, y2 = bbox
        width, height = frame["width"], frame["height"]
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            report.add("c15", subject,
                       f"annotation.bbox_xyxy={bbox} 不在 {width}×{height} 的帧内或已退化"
                       "（要求 0 ≤ x1 < x2 ≤ 宽、0 ≤ y1 < y2 ≤ 高）")
    cue = (payload.get("media") or {}).get("cue")
    if cue:
        if str(cue).startswith("/"):
            report.add("c15", subject, f"素材路径必须相对工程根，实际是绝对路径 {cue}")
        elif not resolve_path(cue).is_file():
            report.add("c15", subject, f"cue 文件不存在：{cue}（media/ 不进版本库，需自备）",
                       severity="warning")


def _check_sequence(payload, subject, report):
    """多片段 session：`clips` 必须有序、`field_keys` 必须能对上 `required_fields`。

    **`field_keys` 丢了不会报错**：驱动层按它决定「问到 f1+f2 就放 A12」，一列全空会让
    追问阶段只能按顺序放，于是「只问了一个字段」与「问全了」拿到同一段素材——分数照样出，
    只是那个分数没有意义。所以在这里拦住。
    """
    clips = (payload.get("sequence") or {}).get("clips") or []
    if not clips:
        report.add("c15", subject, "sequence 存在但 clips 为空")
        return
    annotation = payload.get("annotation") or {}
    fields = annotation.get("required_fields") or []
    known = {field.get("key") for field in fields if field.get("key")}
    for position, clip in enumerate(clips, start=1):
        if clip.get("order") is not None and int(clip["order"]) != position:
            report.add("c15", subject,
                       f"sequence.clips 的 order 必须从 1 连续递增，第 {position} 段写的是 "
                       f"{clip['order']}")
        if not clip.get("video"):
            report.add("c15", subject, f"sequence 第 {position} 段缺 video")
        unknown = set(clip.get("field_keys") or ()) - known
        if unknown:
            report.add("c15", subject,
                       f"sequence 第 {position} 段的 field_keys {sorted(unknown)} 不在 "
                       f"annotation.required_fields 里")
    stages = {clip.get("stage") for clip in clips}
    if any(str(stage or "").startswith("A") for stage in stages) and not known:
        report.add("c15", subject,
                   "有答案分支（A*）却没有 annotation.required_fields：追问阶段无从判定")


def _relative(path):
    try:
        return str(path.relative_to(CASE_ROOT.parent))
    except ValueError:
        return str(path)
