"""Full-Duplex-Bench 评测的批量编排（`bench_cli.py fdb`）。

一条命令把自采视频 case 集（`data/cases/fdb`，`--case-spec`）跑成一份可对照的报告：

    摊平（case → 样本目录） → 跑被测系统（→ output.wav） → 逐样本判据 → 汇总

**只跑视频 case 集**：官方 FDB 数据包那条路（zip 直读、`--data-root`、`--version/--subset`、
ICC 真值自动发现、JSD）已整体删除——本仓库的正式批全部来自自采视频素材，两条路径并存只会
让「同一份输入」这个前提说不清。要评官方音频集，请用带 `--data-root` 的历史提交。

**四步各自可续跑**，判据是"产物已存在"：样本目录建好了不重建、`output.wav` 有了不重跑模型、
指标 JSON 有了不重算。所以中途断掉重跑同一条命令只补缺的部分。

**为什么摊平要落成磁盘上的样本目录**：把"磁盘形状"收敛成一个目录之后，判据只认 `input.wav` /
`output.wav` / `annotation.json` 三件东西——判据与汇总一行不用动。

目录布局：

    output/<name>_<ts>/
      001_cases/<subset>/<id>/{input.wav, input.mp4, annotation.json, output.wav?, run.json?}
      002_metrics/<subset>/<id>/<id>.json
      003_video/<subset>/<id>/{user.mp4, duplex.mp4}      # --video 时才有
      _run/report.json、report.md
"""

import json
import shutil
from pathlib import Path

from agibot.capabilities.evaluation.duplex_event_eval import DuplexEventEvalTask
from agibot.core.code_version import code_version, pin_code_snapshot
from agibot.core.io_utils import read_json
from agibot.providers.playback import UNDERRUN_WARN_S
from agibot.workflows._shared.realtime_session.session_factory import default_fps

from agibot.runtime.context import step
from agibot.workflows._shared.duplex_report import write_report
from agibot.workflows._shared.duplex_report.report import load_metrics as _load_metrics
from agibot.workflows.full_duplex_bench import sut

#: 代码身份缓存：键是 scope 的名字（`workflow` 或能力名），值是钉好的哈希
_CODE_IDENTITY = {}


def code_identity(scope="workflow.full_duplex_bench"):
    """某个 scope 的代码身份：**只算那个 scope 目录里的 `.py`**，进程内算一次。

    不用 `loaded_code_hash()`：那个口径是「进程此刻载入的全部本仓库 `.py`」，随入口而变——
    同一份源码从 `bench_cli.py` CLI 起来载入 280 个文件、从 `python3 -c` 直调只载入 3 个，
    于是算出两个不同的值（实测，任务 #89）。用这个值判产物新鲜度，跨入口补算就会把
    「代码没变」读成「代码变了」，整批产物被判过期重算。

    **默认 scope 是整个 workflow（自己 + `compose` 闭包）**，用于报告头的出处声明。
    判产物新鲜度时传具体的那个能力（`code_identity("duplex_event_eval")`）：
    声学产的数只由声学那几行代码决定，改 `run.py` 的编排不该让它重算——实测一次误判
    要花 1 小时重跑 672 条 UTMOSv2。

    scope 取自清单本身：`capability.json` 的 `compose` 是机器可核的声明，C12 保证它与实际
    import 一致，所以这里不需要维护第二份文件清单。
    """
    if scope not in _CODE_IDENTITY:
        _CODE_IDENTITY[scope] = pin_code_snapshot(_code_scope(scope))
    return _CODE_IDENTITY[scope]


def _code_scope(scope="workflow.full_duplex_bench"):
    """scope → 目录集合。`workflow.full_duplex_bench` 展开成闭包，其余就是该能力自己的目录。"""
    from agibot.catalog.registry import load_catalog

    catalog = load_catalog()
    own = catalog.get(scope)
    if own is None:
        return [Path(__file__).resolve().parent]
    paths = [Path(own.path)]
    if scope != "workflow.full_duplex_bench":
        return paths
    for name in (own.compose.uses if own.compose else ()):
        dependency = catalog.get(name)
        if dependency is not None:
            paths.append(Path(dependency.path))
    for module in (own.compose.shared if own.compose else ()):
        paths.append(_shared_dir(module))
    return paths


def _shared_dir(module):
    """`agibot.workflows._shared.duplex_report` → 那个包的目录。反推不出来就退回 `_shared` 根。"""
    from agibot.core.paths import ROOT_DIR

    parts = module.split(".")
    candidate = ROOT_DIR.joinpath(*parts)
    if candidate.is_dir():
        return candidate
    if candidate.with_suffix(".py").is_file():
        return candidate.parent
    return ROOT_DIR.joinpath(*parts[:-1]) if len(parts) > 1 else ROOT_DIR


def cases_dir(run_dir):
    return Path(run_dir) / "001_cases"


def metrics_dir(run_dir):
    return Path(run_dir) / "002_metrics"


def video_dir(run_dir):
    return Path(run_dir) / "003_video"


def _sample_id(entry):
    """样本目录名就是样本 id。目录是唯一事实源——摊平只写目录。"""
    return Path(entry["case_dir"]).name


def import_cases(spec_path, run_dir, *, subsets=None, limit=None, ctx=None):
    """Step 1：标准化 case 集 → 样本目录。

    `spec_path` 是 `data/cases/` 下的一个目录（目录即批次），也接受单个 case 文件。
    每个 case 的字段见 `docs/principles/DATASET_STANDARD.md`；这里经 `core.case_set.case_to_spec`
    摊成 `fdb_case_pack` 的扁平 spec，下游 `run_sut` / `evaluate` / `render_videos` 一行不改。

    **真值已内联**：`annotation`（含 `spans` / `windows`）直接来自 case 文件，
    不再有 `label: reuse|relabel` 这层指针——那种设计把真值留在另一份文件里，
    文件一挪就静默退化。

    **转换产物跨批次复用**：一份 spec 摊出来的字节只由「协议号 + spec 指纹」决定，所以
    先问 `_shared/case_store` 要；命中的 run 只做硬链接 + 复制元数据，不再跑 ffmpeg。
    续跑判定（`input.wav` 与 `annotation.json` 都在）留在最前面：那是"这个 run 自己的
    目录已经齐了"，与仓库命中是两件事，前者更便宜。
    """
    from agibot.capabilities.simulation.fdb_case_pack import FdbCasePackTask
    from agibot.capabilities.simulation.fdb_case_pack.pack import PACK_PROTOCOL
    from agibot.core.case_set import case_to_spec, display_path, load_case_set
    from agibot.workflows._shared import case_store

    cases = load_case_set(spec_path)
    # 非时机素材（`subset=nontiming`，10–15 类）与时机样本放在同一棵目录树里，但它们不是
    # 时机题。**默认排除**，只有 `--subsets nontiming` 显式点名才装载——否则跑一次整目录
    # fdb 就会把它们并进时机分母，而那些 case 的窗口期望值方向相反（多数窗口的正确答案是
    # 沉默），会把起轮率 / 抢话率往好看的方向拉。
    if not subsets:
        cases = [case for case in cases
                 if (case.get("annotation") or {}).get("eligible_for_timing") is not False]
    if subsets:
        wanted = set(subsets)
        cases = [case for case in cases if (case.get("subset") or case["subtask"]) in wanted]
    if limit:
        cases = cases[:limit]
    specs = [case_to_spec(case) for case in cases]
    if not specs:
        raise ValueError(f"{spec_path} 里没有可用的 case（是否被 --subsets 过滤空了）")

    packer = FdbCasePackTask()
    prepared = []
    with step(ctx, "001_cases", "workflow.full_duplex_bench"):
        for spec in specs:
            subset, case_id = spec.get("subset"), spec.get("case_id")
            target = cases_dir(run_dir) / subset / case_id
            annotation_path = target / "annotation.json"
            # 续跑：音轨与标注都在就跳过（重复摊平会重写音轨，哈希一变
            # 「同一份输入」这个对齐前提就没了）
            if (target / "input.wav").is_file() and annotation_path.is_file():
                # 官方字段的回填必须做：这条分支不重写 annotation.json——
                # 不在这里补，存量样本永远缺 context/interrupt/window/timestamp 那一批字段。
                from agibot.capabilities.simulation.fdb_case_pack.pack import (
                    ensure_official_fields,
                )

                changed, written = ensure_official_fields(target)
                if changed or written:
                    print(f"  [{len(prepared) + 1}/{len(specs)}] {subset}/{case_id}："
                          f"回填官方字段 {changed} {written}")
                prepared.append(_prepared_of(target, subset, case_id, skipped=True))
                continue
            text = json.dumps(spec, ensure_ascii=False)
            outcome = case_store.ensure(
                case_store.material_of(spec), target, case_store.rooted(packer.run_case, text),
                protocol=PACK_PROTOCOL, subset=subset, case_id=case_id)
            prepared.append(_prepared_of(target, subset, case_id, skipped=False))
            mark = "复用仓库" if outcome["reused"] else "新摊"
            print(f"  [{len(prepared)}/{len(specs)}] {subset}/{case_id}"
                  f"  ← {display_path(spec.get('video') or spec.get('audio'))}（{mark}）")
    print(f"导入完成：{len(prepared)} 个样本 → {cases_dir(run_dir)}")
    return prepared


def _case_versions(cases):
    """自家 case 的数据版本组合，如 `["1.0.0"]`。`prepared[]` 里的 `version` 就是它。"""
    seen = {str(case["version"]) for case in cases or () if case.get("version")}
    return sorted(seen) or ["unknown"]


def _prepared_of(target, subset, case_id, *, skipped, annotation=None):
    """`prepared[]` 的一行。**`task`/`windows` 以 `annotation.json` 为准**：

    重标路径上 `case.json` 是 `fdb_case_pack` 写媒体时落的（那时还没有标注），
    `task` 会是 None；判据按 `task` 选指标，None 会让整场退化成一个都不判。
    """
    target = Path(target)
    payload = json.loads(annotation) if annotation is not None else {}
    case_path = target / "case.json"
    if case_path.is_file():
        payload = json.loads(case_path.read_text(encoding="utf-8")) | payload
    annotation_path = target / "annotation.json"
    if annotation_path.is_file():
        mark = json.loads(annotation_path.read_text(encoding="utf-8"))
        payload["task"] = mark.get("task")
        payload["windows"] = mark.get("windows")
        payload.setdefault("version", mark.get("version", "v1"))
        # 重标路径上 `case.json` 的 task 要一起纠正，否则续跑时读到的是过期的 None
        if case_path.is_file():
            stored = json.loads(case_path.read_text(encoding="utf-8"))
            if stored.get("task") != payload["task"]:
                stored["task"] = payload["task"]
                stored["windows"] = payload["windows"]
                case_path.write_text(json.dumps(stored, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
    return {"case_id": f"{subset}/{case_id}", "case_dir": str(target), "subset": subset,
            "sample_id": case_id, "version": payload.get("version", "v1"),
            "task": payload.get("task"), "audio": str(target / "input.wav"),
            "video": (str(target / "input.mp4") if (target / "input.mp4").is_file() else None),
            "windows": payload.get("windows"), "skipped": skipped}


def _sut_of(case_dir):
    """样本目录里那份 `output.wav` 是谁产的。没有 `run.json` 就返回 None（来源不明）。"""
    path = Path(case_dir) / "run.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("sut")
    except ValueError:
        return None


#: 续跑时**必须一致**的会话字段。换了任何一项，盘上的 `output.wav` 就不是本次配置产的。
#:
#: `frames_sent` / `frames_deferred` 不入列：它们描述这一次推了多少帧，随素材而变；
#: 要防的是「换了开关还复用旧轨」。`model` / `voice` 在 moss 那一路不存在（它没有这两个旋钮），
#: 比的时候按「两边都有才比」处理。
_RESUME_KEYS = ("model", "voice", "instructions_sha256", "chunk_ms", "tick_ms", "flush_s",
                "silence_duration_ms", "interrupt_response", "reasoning_effort",
                # 语义判停是另一种判停机制，旧轨不能复用。旧产物记的 turn_detection 恒为
                # server_vad、没有 eagerness 键（只比两边都有的键），所以不会被误判成不一致。
                "turn_detection", "eagerness",
                "tail_policy", "fps", "frame_max_width", "pending_policy",
                # 2026-11-27 起豆包 fdb 默认不发收尾 commit。旧批次的 run.json 里记的是
                # `True`，不进续跑判据就会被静默复用——那是两种判停口径。
                "commit_after_input")

#: **必须存在**的会话字段：老产物没有这一项时不能默认「一致」，必须判为不一致重新跑。
#:
#: `_resume_mismatch` 只比「两边都有」的键，那是为了防止「某家根本没有这个旋钮」被误判；
#: 但对**新增**的口径键，缺键恰恰说明产物是旧代码产的——`pending_policy` 缺席的
#: `output.wav` 是用「全清 / 不清」的旧语义跑的，与按轮丢弃的批次不能混。
_REQUIRED_SESSION_KEYS = ("pending_policy",)


def _session_of(case_dir):
    """样本目录里那份 `run.json` 的会话指纹。老产物没有 `session` 就返回 `{}`。"""
    path = Path(case_dir) / "run.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    session = payload.get("session")
    return session if isinstance(session, dict) else {}


def _resume_mismatch(case_dir, expected):
    """盘上的产物是不是**本次配置**产的。返回不一致的字段名（空 = 可以复用）。

    只比两边都有的键：moss 没有 `voice` / `silence_duration_ms`，老产物可能没有 `chunk_ms`。
    这不是「不比对」，而是「该家根本不支持这个旋钮」——真要比对的是那几个它确实记下来的。
    """
    recorded = _session_of(case_dir)
    if not recorded:
        return []
    missing = [key for key in _REQUIRED_SESSION_KEYS
               if key in expected and key not in recorded]
    return sorted(missing + [key for key in _RESUME_KEYS
                             if key in recorded and key in expected
                             and recorded[key] != expected[key]])


def _usable_output(case_dir, name="output.wav"):
    """盘上的 `output.wav` 能不能用：存在、非空、且产它的 SUT 与本次一致。

    只看 `is_file()` 会把两种坏状态当成"已完成"：上次跑到一半断掉的 0 字节文件，以及
    **换被测系统后仍复用上一家的产物**。后者最危险——报告头会写新 SUT，数字却来自旧系统。
    """
    audio = Path(case_dir) / name
    return audio.is_file() and audio.stat().st_size > 0


def _video_of(case_dir):
    """样本目录里的 `input.mp4`（音画已对齐）。没有就返回 None——纯音频样本不该报错。"""
    path = Path(case_dir) / "input.mp4"
    return path if path.is_file() else None


def _frames_of(case_dir, fps=2.0):
    """按**本次**的 `fps` 从 `input.mp4` 现抽帧。

    **为什么不在数据集里预抽**：推给 SUT 的帧率是测试时的选择（豆包 2 FPS 上限、MOSS 无上限、
    想做稀疏对照时还会降到 1 fps）。预抽等于把帧率与这份数据绑死，换一个值就得重建整个数据集，
    而"帧数 ÷ 时长"还会与推流侧记的 fps 悄悄脱钩。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import extract_frames

    video = _video_of(case_dir)
    if video is None:
        return ()
    return tuple(extract_frames(video, Path(case_dir) / "frames", fps))


def _language_of(case_dir):
    """样本目录 `media.json` 里的语言；没有就返回 None（由 SUT 用英文默认提示兜底）。

    **不在这里推断语言**：`media.language` 是数据侧写的，推断（比如"有汉字就算中文"）
    会让"数据没写语言"与"数据写了语言"看起来一样，下次换素材就无法归因了。
    """
    path = Path(case_dir) / "media.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("language")
    except ValueError:
        return None


def _keeps_tail(case_dir):
    """这份样本要不要「等这一轮说完、保留尾巴」：数据侧 `clip_policy=prefix` 的才要。

    前缀截断的片段事件就在片尾，被测系统的回答必然越过输入长度——FDB 口径裁到输入长度会把
    它整段裁掉。官方 FDB 数据与存量自采素材不带这个标记，口径保持不变（仍裁到输入长度）。
    """
    path = Path(case_dir) / "annotation.json"
    if not path.is_file():
        return False
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("clip_policy") == "prefix"
    except ValueError:
        return False


def _knobs(tick_ms, chunk_ms, flush_s, silence_duration_ms=None, interrupt_response=None,
           reasoning_effort=None, turn_detection=None, eagerness=None):
    """只把**显式给了**的旋钮下传。`None` 表示「用该家的默认值」，传下去会覆盖成 None。"""
    out = {}
    for name, value in (("tick_ms", tick_ms), ("chunk_ms", chunk_ms), ("flush_s", flush_s),
                        ("silence_duration_ms", silence_duration_ms),
                        ("interrupt_response", interrupt_response),
                        ("reasoning_effort", reasoning_effort),
                        ("turn_detection", turn_detection),
                        ("eagerness", eagerness)):
        if value is not None:
            out[name] = value
    return out


#: 欠载重跑的留档目录名前缀。`_` 开头：与样本产物分得开，扫目录的代码不会当成一条样本。
_ATTEMPT_DIR = "_attempt{}"

#: 进留档目录的两件东西：音轨与它的 `run.json`（playback / session 都记在里面）。
_ATTEMPT_FILES = ("output.wav", "run.json")

#: **重跑那一次**用的收尾窗口。首跑仍按该家默认（Gemini 8 s）。
#:
#: 欠载与截断是两件事：8 s 窗口下，起轮晚、或一轮要 18 s 才说完的场次会被
#: `total_ticks = input_s + flush_s` 硬切（实测 dq_003 连 `generation_complete` 都没有）。
#: 但**不能全局提**：窗口一变，`underrun_s` 的统计区间跟着变、`dropped_s` 每场凭空多一截、
#: 而且 `flush_s` 在 `_RESUME_KEYS` 里，一改就是整批重跑。所以只给异常场的第二次。
RETRY_FLUSH_S = 20.0


def _retry_flush_s(flush_s):
    """重跑用的收尾窗口：**只放大、不缩小**。

    首跑没显式给（`None` = 用该家默认）时直接用 `RETRY_FLUSH_S`；CLI 显式给了更大的值就
    尊重 CLI。合成一个值而不是写死，是为了让「重跑」不是另一种配置跑法。
    """
    return RETRY_FLUSH_S if flush_s is None else max(float(flush_s), RETRY_FLUSH_S)


def _retry_flush_of(case_dir):
    """盘上这份产物是重跑出来的吗？是的话返回它最后一次用的 `flush_s`。

    续跑要比会话指纹，而重跑那一次**刻意**用了更大的窗口。拿首跑的 8 s 去比，会把已经跑好的
    产物判成「配置变了」，每续一次就重跑一次，重跑也就白做了。
    """
    path = Path(case_dir) / "run.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    history = (payload.get("retry") or {}).get("history") or []
    for item in reversed(history):
        if isinstance(item, dict) and item.get("flush_s") is not None:
            return item["flush_s"]
    return None


def _playback_slow(summary):
    """这一场是不是「服务端吐得比实时慢」。

    **判据只看到达节奏，不看模型说了什么。** 一旦写成「答得不好就重跑」，这个功能就从
    「换掉一次服务抖动」变成了「挑好看的样本」——整批数字不能再读。

    只看**同一轮内、第一块音频之后**的中途空洞（2026-11-27 起）。首包等待（`lead_s`）与
    整轮无音频的空取消轮（`empty_turns`）**不触发重跑**：前者是首响延迟，后者是判停/取消
    行为，重跑一次也不会变，反而会把「模型起轮又取消」这一现象洗掉。

    阈值不另起一个：`max_continuous_s >= UNDERRUN_WARN_S` 正是 `playback.unreliable()`
    判样本不可靠的那条线。两处用同一个数，才不会出现「报告说不可靠、重跑却没触发」。
    """
    if not summary:
        return False                       # 没测过欠载 ≠ 欠载（与 unreliable() 同口径）
    value = summary.get("max_continuous_s")
    return value is not None and value >= UNDERRUN_WARN_S


def _stash_attempt(case_dir, index):
    """把这一次的产物拷进 `_attempt<index>/`。

    **拷不是移**：重跑中途崩掉时，盘上那份首跑音轨仍然是完整的、可用的。
    """
    target = Path(case_dir) / _ATTEMPT_DIR.format(index)
    target.mkdir(exist_ok=True)
    for name in _ATTEMPT_FILES:
        source = Path(case_dir) / name
        if source.is_file():
            shutil.copy2(source, target / name)
    return target


def _restore_attempt(case_dir, index):
    """重跑失败时把留档拷回去——首跑是好的，不该因为第二次崩了把这一场记成失败。"""
    stash = Path(case_dir) / _ATTEMPT_DIR.format(index)
    for name in _ATTEMPT_FILES:
        source = stash / name
        if source.is_file():
            shutil.copy2(source, Path(case_dir) / name)


def _retry_record(history, attempts, error, flushes=None):
    """写进 `run.json.retry` 的那一笔。`history` 逐次一条，**首跑在最前**。

    报告要按「时序读首跑、内容读重跑」分开取，所以首跑的数字必须留在这里，
    不能只留一句「重跑过」。

    `flush_s` 逐次记：重跑用的窗口与首跑不同（`RETRY_FLUSH_S`），不记下来这两次的
    `underrun_s` 就没法比——窗口一变，统计区间也变了。`None` = 那次没显式指定，用该家默认。
    """
    flushes = list(flushes or ())
    entries = []
    for index, summary in enumerate(history, start=1):
        summary = summary or {}
        entries.append({
            "attempt": index,
            "max_continuous_s": summary.get("max_continuous_s"),
            "underrun_s": summary.get("underrun_s"),
            # 首包等待与空轮不触发重跑，但两次尝试的这两个数要留：重跑放大 `flush_s` 后
            # 首包/空轮可能变，读的人得能分辨「中途空洞恢复了」与「只是首包变短了」。
            "lead_s": summary.get("lead_s"),
            "lead_max_s": summary.get("lead_max_s"),
            "empty_turns": summary.get("empty_turns"),
            "flush_s": (flushes[index - 1] if index <= len(flushes) else None),
            # 最后一次尝试的产物就是盘上的 output.wav，不进留档目录
            "stashed_at": _ATTEMPT_DIR.format(index) if index < attempts else None,
        })
    return {
        "reason": "playback_underrun",
        "attempts": attempts,
        # 重跑崩了不算「恢复了」；慢尾确实消失了才算
        "recovered": error is None and len(history) > 1 and not _playback_slow(history[-1]),
        "error": error,
        "history": entries,
    }


def _invoke(kind, case_dir, *, model=None, voice=None, existing_root=None,
            instructions=None, frames=(), fps=2.0, keeps_tail=False,
            tick_ms=None, chunk_ms=None, flush_s=None, silence_duration_ms=None,
            interrupt_response=None, reasoning_effort=None, turn_detection=None,
            eagerness=None):
    """按被测系统分发一次。抽成函数是为了让 `--retry-underrun` 能用**同一套参数**再跑一遍。"""
    if kind == "existing":
        return sut.adopt_existing(case_dir, existing_root)
    if kind == "moss_live":
        return sut.run_moss_live(case_dir, model=model, instructions=instructions,
                                 frames=frames, fps=fps, keep_tail=keeps_tail,
                                 **_knobs(tick_ms, chunk_ms, flush_s))
    if kind == "doubao_duplex":
        return sut.run_doubao_duplex(case_dir, model=model, voice=voice,
                                     instructions=instructions, frames=frames, fps=fps,
                                     keep_tail=keeps_tail,
                                     **_knobs(tick_ms, chunk_ms, flush_s))
    if kind == "gpt_realtime":
        return sut.run_gpt_realtime(case_dir, model=model, voice=voice,
                                    instructions=instructions, frames=frames, fps=fps,
                                    keep_tail=keeps_tail,
                                    **_knobs(tick_ms, chunk_ms, flush_s,
                                             silence_duration_ms,
                                             interrupt_response,
                                             reasoning_effort,
                                             turn_detection, eagerness))
    if kind == "gemini_live":
        # **不传 `interrupt_response`**：本家没有这个旋钮（打断由服务端决定）。
        # 传下去的后果不是报错，而是 `run_gemini_live` 签名里根本没有这个参数——
        # 直接 TypeError，一条都跑不起来，比静默无效好。
        return sut.run_gemini_live(case_dir, model=model, voice=voice,
                                   instructions=instructions, frames=frames, fps=fps,
                                   keep_tail=keeps_tail,
                                   **_knobs(tick_ms, chunk_ms, flush_s,
                                            silence_duration_ms))
    if kind == "dashscope_duplex":
        # omni-realtime 的网关**收图**（F1）。这条会话过去没有推帧的代码，
        # 所以「dashscope 收不到帧」曾经是事实描述；现在补上了，`--frames`
        # 对三家都真的生效。
        return sut.run_dashscope_duplex(
            case_dir, model=model, voice=voice, instructions=instructions,
            frames=frames, fps=fps, keep_tail=keeps_tail,
            **_knobs(tick_ms, chunk_ms, flush_s, silence_duration_ms,
                     interrupt_response, turn_detection=turn_detection))
    raise ValueError(f"未知被测系统 {kind!r}，可选：{list(sut.SUTS)}")


def run_sut(cases, *, kind=sut.SUTS[0], model=None, voice=None, existing_root=None,
            limit=None, frames=True, fps=None, instructions=None,
            tick_ms=None, chunk_ms=None, flush_s=None, silence_duration_ms=None,
            interrupt_response=None, reasoning_effort=None, turn_detection=None,
            eagerness=None, retry_underrun=0, ctx=None):
    """Step 2：跑被测系统。已有可用 `output.wav` 的样本跳过。

    **换 SUT 不会静默复用旧产物**：`output.wav` 的 `run.json` 记着产它的系统，与本次
    `--sut` 不一致就当场报错，要求换 `--name/--start-time` 或先清掉旧产物。悄悄跳过会让
    报告头写新系统、数字来自旧系统。

    `frames=True` **（默认）** 时从 `case_dir/input.mp4` **按本次 `fps` 现抽帧**推给 SUT。
    这条线测的是多模全双工，不推画面就只剩音频双工，所以默认是开；纯音频对照批走 CLI 的
    `--no-frames`。帧率是测试时的选择，不是数据集的属性——所以抽在这里而不是建数据集时。
    **五家都收帧**：豆包 1.3.0.0、MOSS、omni-realtime（网关接 `input_image_buffer.append`，
    F1）、GPT Realtime、Gemini。
    `frames_sent=0` 在 `run.json` 里可读：它只表示这次没给帧或素材没有画面；
    `frames_deferred` 恒 0（五家都按名义素材时刻正常推帧，不做生成窗口压制）。
    """
    if kind not in sut.SUTS:
        raise ValueError(f"未知被测系统 {kind!r}，可选：{list(sut.SUTS)}")
    # 花钱之前拦下不成立的 VAD 组合（moss / doubao / gemini 没有这个旋钮，semantic_vad_ec 只有 omni）
    sut.validate_vad(kind, turn_detection, eagerness)
    if limit:
        cases = cases[:limit]
    # `fps=None` = 没在 CLI 上指定 → 按该家默认（Gemini 1.0，其余 2.0）。给了就以 CLI 为准。
    fps = default_fps(kind) if fps is None else float(fps)
    retry_underrun = int(retry_underrun or 0)
    done, failed, mismatched, stale, retried = [], [], [], [], []
    with step(ctx, "002_sut", "workflow.full_duplex_bench"):
        for index, case in enumerate(cases, start=1):
            case_dir = Path(case["case_dir"])
            if kind == "none":
                continue
            keeps_tail = _keeps_tail(case_dir)
            # 提示的取值顺序：显式给的 > 数据侧写的语言 > SUT 自己的英文默认。**在判据之前
            # 解析**：续跑比的是真正下传给 SUT 的那一份，不是 CLI 的原始值。
            prompt = instructions
            if prompt is None:
                language = _language_of(case_dir)
                if language:
                    prompt = sut.instructions_for(language)
            if _usable_output(case_dir):
                previous = _sut_of(case_dir)
                if previous and previous != kind:
                    mismatched.append({"case_id": case["case_id"], "previous": previous})
                    print(f"  [{index}/{len(cases)}] {case['case_id']}："
                          f"已有 {previous} 的产物，与本次 {kind} 不符，跳过")
                    continue
                # 重跑过的产物**刻意**用了更大的窗口；拿首跑的默认值去比，会把它判成
                # 「配置变了」，每续一次就重跑一次，重跑也就白做了。显式给了 `--flush-s`
                # 时仍以 CLI 为准（人改了配置就该重跑）。
                recorded_flush = _retry_flush_of(case_dir) if flush_s is None else None
                expected = sut.expected_session(
                    kind, model=model, voice=voice, instructions=prompt,
                    keep_tail=keeps_tail, fps=fps if frames else None,
                    tick_ms=tick_ms, chunk_ms=chunk_ms,
                    flush_s=(recorded_flush if recorded_flush is not None else flush_s),
                    silence_duration_ms=silence_duration_ms,
                    interrupt_response=interrupt_response,
                    reasoning_effort=reasoning_effort,
                    turn_detection=turn_detection, eagerness=eagerness)
                changed = _resume_mismatch(case_dir, expected)
                if changed:
                    # 换了 chunk_ms / model / voice / prompt 之后复用旧轨，等于把旧配置的数字
                    # 贴上新配置的名。**重跑**（不是跳过、也不是整批中止）：配置变了就该有新轨。
                    stale.append({"case_id": case["case_id"], "changed": changed})
                    print(f"  [{index}/{len(cases)}] {case['case_id']}："
                          f"会话配置已变（{', '.join(changed)}），重跑")
                else:
                    continue
            try:
                call = dict(model=model, voice=voice, existing_root=existing_root,
                            instructions=prompt,
                            frames=_frames_of(case_dir, fps) if frames else (),
                            fps=fps, keeps_tail=keeps_tail,
                            tick_ms=tick_ms, chunk_ms=chunk_ms, flush_s=flush_s,
                            silence_duration_ms=silence_duration_ms,
                            interrupt_response=interrupt_response,
                            reasoning_effort=reasoning_effort,
                            turn_detection=turn_detection, eagerness=eagerness)
                meta = _invoke(kind, case_dir, **call)
                # 欠载重跑：**只重跑、不改判据**。首跑的数字留在 `history` 里，
                # 报告要按「时序读首跑、内容读重跑」分开取。
                #
                # 重跑那一次**放大 `flush_s`**：8 s 窗口会把「起轮晚、或一轮说 18 s」的场次
                # 硬切在 `total_ticks` 上（连 `generation_complete` 都不来）。只在异常场放大，
                # 正常场仍按该家默认，`underrun_s` 的统计区间才不变。
                attempt = 1
                history = [(meta or {}).get("playback")]
                flushes = [flush_s]          # `None` = 没显式指定，用该家默认
                retry_error = None
                while _playback_slow(history[-1]) and attempt <= retry_underrun:
                    _stash_attempt(case_dir, attempt)
                    retry_flush = _retry_flush_s(flush_s)
                    try:
                        meta = _invoke(kind, case_dir, **dict(call, flush_s=retry_flush))
                    except Exception as exc:  # noqa: BLE001 —— 第二次崩了不该抹掉第一次
                        _restore_attempt(case_dir, attempt)
                        retry_error = f"{type(exc).__name__}: {exc}"
                        attempt += 1
                        break
                    attempt += 1
                    history.append((meta or {}).get("playback"))
                    flushes.append(retry_flush)
                if len(history) > 1 or retry_error:
                    record = _retry_record(history, attempt, retry_error, flushes)
                    meta["retry"] = record
                    (case_dir / "run.json").write_text(
                        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
                    retried.append({"case_id": case["case_id"], **record})
                    first = record["history"][0].get("max_continuous_s")
                    last = record["history"][-1].get("max_continuous_s")
                    print(f"  [{index}/{len(cases)}] {case['case_id']}："
                          f"首跑欠载最长 {first}s → 重跑到 {last}s"
                          f"{'' if record['recovered'] else '（仍未恢复）'}")
                done.append({"case_id": case["case_id"], **meta})
                print(f"  [{index}/{len(cases)}] {case['case_id']}："
                      f"{meta.get('output_duration_s', 0)}s 模型轨")
            except Exception as exc:  # noqa: BLE001 —— 一条失败不能带走整批
                failed.append({"case_id": case["case_id"], "error": f"{type(exc).__name__}: {exc}"})
                print(f"  [{index}/{len(cases)}] {case['case_id']}：失败 {type(exc).__name__}: {exc}")
    if mismatched:
        raise RuntimeError(
            f"{len(mismatched)} 个样本已有别的被测系统产出的 output.wav（如 "
            f"{mismatched[0]['case_id']} ← {mismatched[0]['previous']}），本次是 {kind}。"
            "换系统请用新的 --name/--start-time，或先删掉旧的 output.wav 与 run.json——"
            "复用会让报告头写新系统、数字来自旧系统。")
    if stale:
        print(f"  会话配置变化 {len(stale)} 条已重跑（例：{stale[0]['case_id']} 的 "
              f"{', '.join(stale[0]['changed'])}）")
    return {"ran": done, "failed": failed, "restaled": stale, "retried": retried}


def _metrics_fresh(target, case_dir, code_hash=None):
    """盘上这条指标还能不能复用。

    "产物已存在就跳过"在这里会留下三类永久错误：

    - **失败被缓存**。`status` 为 `error` / `missing_model_track` 的 JSON 也是文件，
      下次续跑直接复用，一次网络抖动或早跑一步就永远算不出来。
    - **输入比指标新**。典型顺序错误：先跑判据、后补 `transcript.json`，指标就永远停在
      `null`（实测：补齐转写后重跑仍是 `null`）。同理 `output.wav` 被重跑覆盖后，
      指标还是旧音频算的。
    - **判据代码改过**。上面两条都只看文件时间，改口径（例如把起轮时延从 VAD 段首尾
      换成词首到词尾）之后旧 JSON 依旧"新鲜"。所以每条指标都记下算它的代码身份
      （`_code_hash`），不一致就重算。

    复用条件是：状态 `measured`、`_code_hash` 与本次一致、且输入文件都不比它新。
    """
    if not target.is_file():
        return False
    try:
        payload = read_json(target)
    except ValueError:
        return False
    if payload.get("status") != "measured":
        return False
    if code_hash and payload.get("_code_hash") != code_hash:
        return False
    # 纳秒精度直接比：早先用「> mtime + 1 秒」留余量，结果同一秒内补上的 transcript.json
    # 被当成"没更新"，指标依旧停在 null（实测复现）。
    stamp = target.stat().st_mtime_ns
    for name in ("run.json", "annotation.json"):
        source = Path(case_dir) / name
        if source.is_file() and source.stat().st_mtime_ns > stamp:
            return False
    return True


def evaluate(cases, run_dir, *, limit=None, ctx=None):
    """Step 3：逐样本判据（事件口径）。可复用的指标跳过（判据见 `_metrics_fresh`）。"""
    task = DuplexEventEvalTask()
    target_root = metrics_dir(run_dir)
    code_hash = code_identity("duplex_event_eval")
    results, skipped = [], 0
    with step(ctx, "003_metrics", "workflow.full_duplex_bench"):
        for case in cases if not limit else cases[:limit]:
            case_dir = Path(case["case_dir"])
            target = target_root / case["subset"] / f"{_sample_id(case)}.json"
            if _metrics_fresh(target, case_dir, code_hash):
                results.append(read_json(target))
                skipped += 1
                continue
            try:
                payload = json.loads(task.run_case(case_dir=case_dir).content)
            except Exception as exc:  # noqa: BLE001
                payload = {"case_id": case["case_id"], "case_dir": str(case_dir),
                           "status": "error", "error": f"{type(exc).__name__}: {exc}"}
            payload["_code_hash"] = code_hash
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
            results.append(payload)
    print(f"判据完成：{len(results)} 条（其中 {skipped} 条续跑复用）")
    return results


def render_videos(cases, run_dir, *, limit=None, ctx=None):
    """Step 4（可选）：纯音频 → 视频。**零模型调用**，只调 ffmpeg。

    渲染本身是 `duplex_video` 能力（`--video` 打开时才有这一步）。这里是它的批量外壳：
    标注窗口取自 `annotation.json`，用户轨在上、模型轨在下，合成音轨把两边叠在一起。
    这是给"后续引入视频评测数据"留的口子：判据不读视频，视频只是人看证据的载体；
    将来换成真视频素材时，替换 `input.wav` 为 `input.mp4`、这一层直接沿用。
    """
    import shutil

    from agibot.capabilities.simulation.duplex_video.render import parse_markers, render

    if shutil.which("ffmpeg") is None:
        print("跳过视频合成：没有 ffmpeg")
        return []
    produced = []
    with step(ctx, "004_video", "workflow.full_duplex_bench"):
        for case in cases if not limit else cases[:limit]:
            case_dir = Path(case["case_dir"])
            audio = case_dir / "input.wav"
            if not audio.is_file():
                continue
            target = video_dir(run_dir) / case["subset"] / _sample_id(case)
            if (target / "duplex.mp4").is_file():
                continue
            annotation = json.loads((case_dir / "annotation.json").read_text(encoding="utf-8")) \
                if (case_dir / "annotation.json").is_file() else {}
            target.mkdir(parents=True, exist_ok=True)
            output = case_dir / "output.wav"
            render(audio, target / "duplex.mp4",
                   model_audio=output if output.is_file() else None,
                   markers=parse_markers(annotation.get("windows")))
            # 单轨版另存一份：双轨 mp4 音轨是混音，想单独听用户轨时还得重新渲染
            if output.is_file():
                render(audio, target / "user.mp4", markers=parse_markers(annotation.get("windows")))
            produced.append({"case_id": case["case_id"], "dir": str(target)})
    print(f"视频完成：{len(produced)} 个样本 → {video_dir(run_dir)}")
    return produced


def _provenance_of(cases, fps=2.0):
    """逐样本的来源：素材从哪来、标注是复用的还是现标的。

    **为什么必须进报告**：素材性质决定同一个延迟数字的可信度。老版批里 `video_pov` 是真实
    拍摄、`video_pause` 是文生视频（画面与台词都是模型产的），两者不可混读（已于 2026-11-25
    退役归档）；正式批全批是真实拍摄，报告里那一节只剩一行。`media.json` 是 `fdb_case_pack`
    写的，`label_reused` 记在标注里，两处合起来才是完整的来源。
    """
    rows = []
    for case in cases or ():
        case_dir = Path(case["case_dir"])
        media_path = case_dir / "media.json"
        if not media_path.is_file():
            continue  # 官方数据包那条路没有 media.json，不该在这里造一份空来源
        try:
            media = json.loads(media_path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        source = media.get("source") or {}
        rows.append({
            "case_id": case["case_id"],
            "origin": source.get("origin"),
            "source_video": media.get("source_video"),
            "source_audio": media.get("source_audio"),
            "source_run": source.get("run"),
            # 帧率与帧数是**这次跑批**的选择（`--fps`），不是数据集属性——数据集里只有 mp4
            "fps": fps,
            "frames": None if not media.get("has_video") else "按 --fps 现抽",
            "has_video": bool(media.get("has_video")),
            "video_fps": media.get("video_fps"),
            "duration_sec": media.get("duration_sec"),
            # 静音段数：`input.wav` 被改过多少，只有这里能看出来
            "mute_spans": len(media.get("mute_spans") or ()),
        })
    return rows


def _provenance_section(provenance):
    """来源表：一份自家素材跑批必须能说清"这些数字是哪批片子来的"。

    按来源（`origin`）分组给一行计数，再逐样本列路径与时长。"真实拍摄"与"文生视频"
    不能混成一个数——后者的画面与台词都是模型产的，它的时机数字描述的是模型对模型的反应。
    """
    if not provenance:
        return ()
    from collections import Counter

    counts = Counter(row.get("origin") for row in provenance if row.get("origin"))
    lines = []
    meanings = {
        "real_footage": "真实拍摄的第一视角视频，音轨是现场录音",
        "generated_video": "文生视频成品，画面与台词都由模型生成",
    }
    if counts:
        lines += ["| 来源 | 样本 | 含义 |", "| --- | --- | --- |"]
        for origin, count in sorted(counts.items()):
            lines.append(f"| `{origin}` | {count} | {meanings.get(origin, '—')} |")
        lines.append("")
    # 新格式（schema_version 2）的 case 不再记 `provenance.origin`：整批都是真实拍摄，
    # 一列全写「未标注」比不印更误导。缺这一项时整张小表都不出，只留逐样本明细。
    lines += ["| 样本 | 时长(s) | 素材视频 | 静音段 | 来源文件 |",
              "| --- | --- | --- | --- | --- |"]
    for row in provenance:
        source = row.get("source_video") or row.get("source_audio") or "—"
        if row.get("origin") == "real_footage" and row.get("source_audio"):
            source = f"{row.get('source_audio')}"
        video = (f"有（源 {row.get('video_fps')} fps，帧按 `--fps` 现抽）"
                 if row.get("has_video") else "—（纯音频）")
        muted = row.get("mute_spans") or 0
        lines.append(f"| `{row['case_id']}` | {row.get('duration_sec')} | {video} "
                     f"| {muted or '—'} | `{source}` |")
    if counts:
        lines.append("> `origin` 是素材性质，不是数据质量评级。真实拍摄那批的标注是从既有"
                     " 既有标注产物复用的（同一份素材重新标注会因 LLM 抖动与既有指标不一致）；"
                     "文生视频那批的标注是新跑的，`task`/`windows` 由成品音轨实测覆盖。")
    if any(row.get("mute_spans") for row in provenance):
        # 只在真的有静音段时印：全批都是 `—` 时那句话不解释任何东西
        lines.append("> **「静音段」列非 `—` 的样本，`input.wav` / `input.mp4` 的音轨里那些区间已被写成"
                     "严格零**（参考设备播报，被测系统听到的是电信号不是外放）。这与评测线的"
                     "判据输入同一口径；代价是「设备说话时模型让不让出话轮」这条信息在这些样本上没有了。")
    return [("素材来源", lines)]


def _session_config(sut_result, sut_kind, cases=None):
    """这一批实际用的会话配置（取第一条有 `run.json` 的样本）。

    `existing` 来源没有会话配置——它是别人的产物，只能说"用了这份文件"，不能编一份配置出来。
    `moss_live` 有：`run_moss_live` 把 model / tick_ms / flush_s 等都写进了 `run.json.session`，
    而且它确实是时间对齐的（写游标保证），所以不能沿用 `existing` 那句"对齐方式无从得知"。
    `doubao_duplex` 同理，且多几项必须并列陈述的能力事实：`has_commit`、
    `interrupts_on_speech`（有，会停）与 `explicit_cancel_signal`（有）。

    **续跑时必须回盘上读**：续跑时所有样本都已有 `output.wav`，`sut_result["ran"]` 是空的，
    只看它会让报告丢掉配置表——而"两次跑批的分数差是系统变了还是配置变了"正是这张表要答的。
    """
    if sut_kind not in ("dashscope_duplex", "moss_live", "doubao_duplex", "gpt_realtime",
                        "gemini_live"):
        return {"sut": sut_kind, "note": "该来源不产生会话配置，比较前请自行确认对齐方式"}
    for entry in sut_result.get("ran") or ():
        if entry.get("session"):
            return entry["session"]
    for case in cases or ():
        run_json = Path(case["case_dir"]) / "run.json"
        if not run_json.is_file():
            continue
        try:
            meta = json.loads(run_json.read_text(encoding="utf-8"))
        except ValueError:
            continue
        session = meta.get("session")
        if session:
            # 早期批次的 `session` 里只有 instructions_sha256；全文在顶层，补进去让报告
            # 承诺的 "report.json 的 run.session.instructions" 真的存在
            if not session.get("instructions") and meta.get("instructions"):
                session = {**session, "instructions": meta["instructions"]}
            return session
    return {}


def run(run_dir=None, *, subsets=None, limit=None,
        sut_kind=sut.SUTS[0], model=None, voice=None, existing_root=None,
        video=False,
        case_spec=None, frames=True, fps=None, instructions=None,
        tick_ms=None, chunk_ms=None, flush_s=None, silence_duration_ms=None,
        interrupt_response=None, reasoning_effort=None, turn_detection=None, eagerness=None,
        retry_underrun=0, ctx=None):
    run_dir = Path(run_dir)
    if not case_spec:
        raise ValueError("必须给 --case-spec（自采视频 case 集）；官方 FDB 数据包那条路已删除")
    # 与 `run_sut` 同一个解析：`provenance` 要记**真正用到的**帧率，不是 CLI 原值。
    fps = default_fps(sut_kind) if fps is None else float(fps)
    prepared = import_cases(case_spec, run_dir, subsets=subsets, limit=limit, ctx=ctx)
    sut_result = run_sut(prepared, kind=sut_kind, model=model, voice=voice,
                         existing_root=existing_root, frames=frames, fps=fps,
                         instructions=instructions, tick_ms=tick_ms, chunk_ms=chunk_ms,
                         flush_s=flush_s, silence_duration_ms=silence_duration_ms,
                         interrupt_response=interrupt_response,
                         reasoning_effort=reasoning_effort,
                         turn_detection=turn_detection, eagerness=eagerness,
                         retry_underrun=retry_underrun, ctx=ctx)
    if sut_kind == "none":
        # `--sut none` = 只摊平不跑：没有模型轨，判据只会写出 `status: error` 的占位记录，
        # 报告（只认事件口径）会因此拒绝渲染。所以摊完就收：核对素材与标注看 `001_cases/`。
        print(f"--sut none：只摊平 {len(prepared)} 个样本，不判分、不出报告：{cases_dir(run_dir)}")
        return run_dir, None
    results = evaluate(prepared, run_dir, ctx=ctx)
    if video:
        render_videos(prepared, run_dir, ctx=ctx)
    run_meta = {"case_spec": str(case_spec),
                "sut": sut_kind, "model": model, "voice": voice,
                "frames": bool(frames),
                # 帧率是这次跑批的选择（`--fps`），与是否真的推了帧分开记：
                # `frames=false` 时 fps 不生效，写成同一个布尔值会让人以为推了 0 帧
                "fps": fps if frames else None,
                "versions": _case_versions(prepared),
                "case_count": len(prepared), "sut_runs": len(sut_result["ran"]),
                "sut_failures": sut_result["failed"],
                # 配置与代码身份：没有这两行，两次跑批的分数差就不知道是系统变了还是配置/代码变了
                "session": _session_config(sut_result, sut_kind, prepared),
                # 欠载重跑：`retried` 里每一场都带首跑的数字。**慢尾不能因为重跑成功就从
                # 记录里消失**——这一栏正是「服务端这次抖了多久」的度量。
                "retry": {"enabled": int(retry_underrun or 0),
                          "count": len(sut_result.get("retried") or ()),
                          "recovered": sum(1 for item in (sut_result.get("retried") or ())
                                           if item.get("recovered")),
                          "cases": sut_result.get("retried") or []},
                "provenance": _provenance_of(prepared, fps),
                "code_version": code_version(),
                "code_hash": code_identity()}
    # 事件级起轮：纯事件、零模型调用，每次收尾都重算（读 654 份 run.json 不到 1 s）。
    # 它不进主评分，只回答「该回应时起没起轮、起得多快、打断后多久接上」。
    # 局部导入：包的 `__init__` 会先导入本模块，顶层再导入 `event_metrics` 会让
    # `python3 -m ...event_metrics` 触发重复导入警告。
    from agibot.workflows.full_duplex_bench import event_metrics
    try:
        event_metrics_summary = event_metrics.summarize(cases_dir(run_dir))
    except Exception as exc:  # noqa: BLE001 —— 诊断报告失败不该带走主报告
        print(f"事件级评估失败（不影响主报告）：{type(exc).__name__}: {exc}")
        event_metrics_summary = {}
    extra_sections = list(_provenance_section(run_meta.get("provenance")))
    if event_metrics_summary.get("cases"):
        extra_sections.append(
            ("事件级评估（事件流）",
             event_metrics.render(event_metrics_summary)))
    report_path, report = write_report(
        run_dir, run_meta, extra_sections=extra_sections)
    if event_metrics_summary.get("cases"):
        event_metrics.write(run_dir, event_metrics_summary)
        print(f"事件级评估：{run_dir / '_run' / 'event_metrics.md'}")
        # 挂在批次下（`--batch`）时顺手刷新 `<批次>/_reports/FDB_REPORT.{md,json}`。
        from agibot.workflows.full_duplex_bench import fdb_report

        batch_md = fdb_report.write_for_run(run_dir)
        if batch_md:
            print(f"批次汇总：{batch_md}")
    print(f"完成：{run_dir}")
    return run_dir, report


__all__ = ["run", "import_cases", "run_sut", "evaluate", "render_videos",
           "cases_dir", "metrics_dir", "video_dir", "load_metrics"]


def load_metrics(run_dir):
    """读回逐样本指标（`<run_dir>/002_metrics/<subset>/<id>.json`）。"""
    return _load_metrics(metrics_dir(run_dir))
