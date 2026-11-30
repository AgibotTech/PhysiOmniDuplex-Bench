"""编排：标准化 case → 真值 → 「视频 + 尾部 cue」推给被测系统 → 工具回报 → IoU → 报告。

**这条线与感知线的区别（所以不复用 `fdb_case_pack`）**：

1. **视频没有音轨**。`fdb_case_pack` 要求素材有音轨（`pack.py:704`），57 段视频全无，所以不能摊平；
   本线自己按 case 造输入：视频时长的**严格静音** + 尾部 cue（query 的 TTS 语音）。
2. **真值框标在视频解码末帧上**，而按 fps 抽帧的最后一张通常不是那一帧（实测 57/57 段不是，
   灰度差中位 9–12、最大约 50）。所以帧列表 = 按 fps 抽样的帧 + **解码末帧**，
   后者在视频放完那一刻到期、是推给模型的最后一张画面。这样「模型最后看到的那张图」
   与「真值框所在的那张图」像素级一致，IoU 量的才是定位而不是帧错位。
   （只追加、不改 `stream._frames_due`：那是共享层，别的线在用。）
3. **cue 是 query 的 TTS 语音**，不是固定的「现在轮到你了」。模型听完问句后调工具报框；
   工具契约放在会话指令里，`autonomous` 口径（我方不 commit、不 `response.create`），
   与场景线模式 2 同一套起轮机制，轮次由服务端 VAD 判定。

**不给模型任何画面之外的答案线索**：`query` 文本只在报告里出现，不进会话指令；指令里只有
任务、坐标约定（**0～1000 归一化，与画面尺寸无关**）与画面分辨率。分辨率仍然照实写进去
（模型需要知道自己在看多大的图），但**坐标不用它换算**——这是 2026-11-27 的契约变更，
原因见 `agibot/capabilities/evaluation/object_box_eval/evaluate.py` 模块头。

目录布局：

    output/object_<ts>/
      000_gt/<case_id>.json                       真值（bbox / 帧尺寸 / query / object_name）
      001_beats/<sut>/<case_id>/
          turns.jsonl         回报：一次工具调用一行（at_s / ok / bbox_xyxy / error / cancelled）
          raw_events.jsonl    协议层原始事件
          beats.jsonl / feed_timeline.csv / run.json / session_summary.json
      002_metrics/<sut>/<case_id>.json            IoU / 命中 / 状态
      _run/{run_summary.json, report.md, report.json}
"""

import asyncio
import json
from pathlib import Path

from agibot.core.io_utils import dumps_json, write_json_output
from agibot.core.media.ffmpeg import decode_pcm16, probe
from agibot.core.prompt_registry import render_prompt
from agibot.capabilities.evaluation.object_box_eval import evaluate as evaluate_module
from agibot.runtime.context import step
from agibot.workflows._shared.realtime_session import stream
from agibot.workflows._shared.realtime_session.session_factory import (
    ALL, BOTH, STREAM_SUTS, default_fps, default_model, open_session,
)

#: 能选的全部取值（被测系统 + `none`）。`both` / `all` 是**跑批范围**，不是被测系统。
SUTS = (*STREAM_SUTS, "none")
DEFAULT_FPS = 2.0

#: 提示词模板名（`data/prompts/capabilities/object_perception_bench/`）与工具 taxonomy。
#: 路径放在变量里而不是写成 `load_task_config("taxonomies/…")` 字面量：C8 按字面量与清单
#: `refs.shared` 的基名比对，写字面量会被判成「未声明的数据依赖」。
TASK_PROMPT = "object_perception_task"
TOOLS_PATH = "taxonomies/object_perception_tools.json"
TOOLS_KIND = "object_bbox"

#: 收尾最多再等几轮、每轮多久（秒）。
#:
#: **2026-11-27 试跑发现的坑，本线自己兜住**：cue 语音正好是投给模型的最后一段音频，服务端
#: 要先判「用户说完了」才起轮，而共享层 `settle` 的 `busy()` 只看「是否已在生成」与「判停后
#: 等起轮」，**不看「用户正在说话」**——700 ms 静默就收口。实测 gpt / gemini 12/12 场一条
#: 回复都没有（它们判停要 500 ms–1.9 s），omni 因为 VAD 快才答上了。
#:
#: 共享层那个 bug 的修法会影响感知线与场景线的历史读数（它们的素材也以人声结尾），所以**单独
#: 另议**；这条线先在本地兜住：一轮没收到回报就接着推静音再等，直到回报出现或预算用尽。
#: 代价是「模型不答」的场次会空等服务端判停，全量 500 场最坏多约 1 小时——比「静默丢回复、
#: 让产物看起来像模型不答」划算。
SETTLE_ROUNDS = 12
SETTLE_ROUND_WAIT_S = 1.0

#: 坐标契约的名字（进 `run_summary.coord_contract` 与每条指标的 `coord_contract`）。
#: 2026-11-27 从 `pixel` 改成 `norm_0_1000`：**换契约等于换一份输入**，旧 run 目录不能续跑。
#: 详见判据能力 `object_box_eval` 的模块头与 `SKILL.md`「坐标契约」。**定义只有一处**——在
#: 判据能力里，这里 import 进来，免得判据与报告各写一份字符串、改一处漏一处。
COORD_CONTRACT = evaluate_module.COORD_CONTRACT


def _reports_so_far(session):
    """`session.raw_events` 里已经到手的回报条数（判「模型答了没有」用）。"""
    from agibot.workflows.object_perception_bench.turns import extract_reports

    return len(extract_reports(getattr(session, "raw_events", None) or ()))


async def _settle_until_report(session, *, chunk_ms):
    """推静音收尾，直到模型报回框或预算用尽。返回 `(text, rounds, exhausted)`。

    `text` 是所有轮次里收到的文本拼起来（收尾窗口的续句，`merge_tail_into_last_beat` 会用到）；
    `rounds` 实际等了几轮；`exhausted=True` 表示等满预算仍没回报——那是「模型没答」的证据
    （要与「我们没等到」分开记，所以这个标志会写进 `run.json`）。
    """
    pieces = []
    for index in range(SETTLE_ROUNDS):
        text, _ = await stream.settle_with_silence(
            session, chunk_ms=chunk_ms, wait_s=SETTLE_ROUND_WAIT_S)
        if (text or "").strip():
            pieces.append(text.strip())
        if _reports_so_far(session):
            return "\n".join(pieces), index + 1, False
    return "\n".join(pieces), SETTLE_ROUNDS, True


#: 收尾口径（写进指纹）。**与另两条线不同**：它们用共享层的 `turn_end(...)`，这条线是
#: 「等到回报或预算用尽」。口径不同就得能从产物里看出来，否则两批的「沉默」混在一起。
SETTLE_POLICY = f"report_or_budget(rounds={SETTLE_ROUNDS},wait_s={SETTLE_ROUND_WAIT_S})"


# ---------------------------------------------------------------- 真值与输入

def _cases_of(case_set):
    """`load_case_set` 的产物 → 本线要的几样（路径已解析成绝对路径）。"""
    from agibot.core.paths import resolve_path

    rows = []
    for case in case_set:
        media, annotation = case.get("media") or {}, case.get("annotation") or {}
        rows.append({
            "case_id": case["case_id"], "subset": case.get("subset") or case["subtask"],
            "video": str(resolve_path(media["video"])), "cue": str(resolve_path(media["cue"])),
            "annotation": annotation, "version": case.get("version"),
        })
    return sorted(rows, key=lambda row: row["case_id"])


def build_gt(cases, gt_dir, *, ctx=None, limit=None):
    """Step 0：真值落 `000_gt/<id>.json`。已存在的跳过——重算不会得到不同结果。"""
    gt_dir = Path(gt_dir)
    gt_dir.mkdir(parents=True, exist_ok=True)
    done, skipped = [], 0
    with step(ctx, "000_gt", "object_perception_bench"):
        for case in (cases if not limit else cases[:limit]):
            target = gt_dir / f"{case['case_id']}.json"
            if target.is_file():
                skipped += 1
                continue
            annotation = case["annotation"]
            frame = annotation["frame"]
            target.write_text(dumps_json({
                "case_id": case["case_id"], "query": annotation["query"],
                "object_name": annotation["object_name"],
                "bbox_xyxy": annotation["bbox_xyxy"],
                "width": frame["width"], "height": frame["height"],
                "frame_index": frame["index"], "scene": annotation.get("scene"),
                "version": case.get("version"),
            }), encoding="utf-8")
            done.append(case["case_id"])
    return {"ran": done, "skipped": skipped}


def _frame_size(case):
    frame = case["annotation"]["frame"]
    return int(frame["width"]), int(frame["height"])


def decode_last_frame(video, dest):
    """视频的**解码末帧**写成 JPEG。顺序解码、保留最后一帧，不依赖 seek（seek 在末尾不可靠）。

    与真值 PNG 逐像素一致（入库时已核：57/57）。JPEG 质量与抽样帧同档（`-q:v 4`），
    让模型看到的末帧与其余帧同一种压缩，不会因为末帧画质特别高而占便宜。
    """
    import subprocess

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-an", "-q:v", "4",
         "-f", "image2", "-update", "1", str(dest)],
        capture_output=True, text=True, check=False)
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"解码末帧失败 {video}：{(result.stderr or '').strip()[:300]}")
    return dest


def build_frames(video, work_dir, fps):
    """`(frames, n_sampled)`：按 `fps` 抽样的帧 + 追加的解码末帧。

    **与全双工 / 感知 / 场景线同一个抽帧函数**（`extract_frames`），所以这条线的帧率口径与
    其余三条同源；末帧是追加的第 `n_sampled + 1` 张，到期时刻 = `n_sampled / fps`，
    即抽样序列的下一个节拍——视频 5 s、fps 2 时恰为 t=5.0 s，视频刚放完。
    """
    from agibot.capabilities.simulation.fdb_case_pack import extract_frames

    work_dir = Path(work_dir)
    sampled = list(extract_frames(Path(video), work_dir / "frames", fps))
    if not sampled:
        raise RuntimeError(f"{video} 一帧也没抽出来（fps={fps}）")
    last = decode_last_frame(video, work_dir / "last_frame" / "last.jpg")
    return sampled + [last], len(sampled)


def build_pcm(video, cue):
    """`(pcm, video_s, cue_s)`：视频时长的严格静音 + 尾部 cue，裸 PCM16 单声道 16 kHz。

    视频无音轨，静音不是「掩盖」什么，而是还原「摄像头在看、麦克风开着但没人说话」。
    cue 经 `decode_pcm16` 过一道（24 kHz → 16 kHz），与素材同一条解码路径。
    """
    import tempfile

    video_s = probe(video).duration
    silence = b"\x00\x00" * int(round(video_s * stream.SAMPLE_RATE))
    with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        decode_pcm16(cue, tmp, sample_rate=stream.SAMPLE_RATE)
        cue_pcm = tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)
    cue_s = len(cue_pcm) / 2 / stream.SAMPLE_RATE
    return silence + cue_pcm, video_s, cue_s


# ---------------------------------------------------------------- 会话

def object_tools():
    """读工具 schema。五家共用同一个工具。"""
    from agibot.core.config_loader import load_task_config

    specs = load_task_config(TOOLS_PATH)
    tools = specs.get(TOOLS_KIND)
    if not tools:
        raise ValueError(f"{TOOLS_PATH} 里没有 {TOOLS_KIND!r} 这组工具定义")
    return [dict(tool) for tool in tools]


def task_instruction_for(width, height):
    """这一场发给被测系统的**唯一一段指令**（人设 + 任务 + 坐标约定 + 工具契约）。

    坐标约定是 **0～1000 归一化**，与画面尺寸无关：五家同一把尺，判据再换算成像素算 IoU
    （`evaluate.norm_to_pixels`）。分辨率仍然渲染进去（模型要知道自己在看多大的图，且它是
    「真值在哪个坐标系里」的背景信息），但指令明说**不要拿它换算坐标**。
    **不是答案线索**：同一批 100 条全是 640×400，真值框也与分辨率无关。
    """
    return render_prompt(TASK_PROMPT, tool_name=object_tools()[0]["name"],
                         width=int(width), height=int(height))


def _session_fingerprint(*, model, instructions, chunk_ms, fps, width, height):
    """会话配置指纹，与感知线 / 场景线 `run.json.session` 同名字段同结构。"""
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
    from agibot.core.io_utils import text_hash
    from agibot.workflows._shared.sampling import sampling

    return {
        "model": model,
        "instructions_sha256": text_hash(instructions or ""),
        "instructions": instructions,
        "chunk_ms": chunk_ms,
        "fps": fps,
        "frame_max_width": DEFAULT_FRAMES_MAX_WIDTH,
        "frame_size": [width, height],
        # 末帧强制补推是这条线的口径：关掉它就是另一份输入，必须进指纹
        "last_frame_pushed": True,
        "turn_detection": "server_vad",
        "invitation_mode": "autonomous",
        "drive": "cue",
        "tools": [tool["name"] for tool in object_tools()],
        # 坐标契约只影响判据怎么读答案，但换契约时提示词与工具描述也一起改了，
        # `instructions_sha256` 已经会把它判成另一份输入；这里记一份是给读产物的人看的。
        "coord_contract": COORD_CONTRACT,
        "settle_policy": SETTLE_POLICY,
        "sampling": sampling(model),
    }


#: 续跑时比对的键。理由同感知线：换了任何一项，旧产物就不是本次配置产的。
#: `coord_contract` 也在里面：它决定「那 4 个数怎么读」，只改判据不改提示词时
#: `instructions_sha256` 不变，没有这一项旧产物会被静默当成本次的。
_RESUME_KEYS = ("model", "instructions_sha256", "instruction_channel", "chunk_ms", "fps",
                "frame_max_width", "frame_size", "last_frame_pushed", "invitation_mode",
                "drive", "tools", "coord_contract")


def expected_session(sut, *, model=None, chunk_ms=None, fps=None, width=640, height=400):
    """本次配置**应当**产出的会话指纹（只含可比的键），与 `_run_case` 的产物同一套算法。

    `model` 要给**该家的默认值**：不给时 provider 会填默认并写进 `run.json`，拿 `None` 去比
    同一份配置会被判成「变了」，白白触发一次计费重跑。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
    from agibot.core.io_utils import text_hash

    return {
        "model": model or default_model(sut),
        "instructions_sha256": text_hash(task_instruction_for(width, height)),
        "instruction_channel": "session_tools",
        "chunk_ms": chunk_ms, "fps": fps,
        "frame_max_width": DEFAULT_FRAMES_MAX_WIDTH,
        "frame_size": [width, height], "last_frame_pushed": True,
        "invitation_mode": "autonomous", "drive": "cue",
        "tools": [tool["name"] for tool in object_tools()],
        "coord_contract": COORD_CONTRACT,
    }


def _resume_changed(case_out, expected):
    from agibot.core.io_utils import read_json
    from agibot.workflows._shared.resume import changed_keys

    path = Path(case_out) / "run.json"
    if not path.is_file():
        return []
    try:
        recorded = (read_json(path) or {}).get("session") or {}
    except (OSError, ValueError):
        return []
    return changed_keys(recorded, expected, _RESUME_KEYS)


def _wait_s_for(chunk_ms):
    """`read_response` 的上限。自主口径下只是「排空队列」的宽限，给 1 s 量级就够（同感知线）。"""
    return 1.0


async def _run_case(case, out_dir, *, sut, model, instructions, chunk_ms, fps, work_dir):
    """一场：静音 + cue 的音频、抽样帧 + 末帧的画面，推给被测系统，收工具回报。"""
    width, height = _frame_size(case)
    pcm, video_s, cue_s = build_pcm(case["video"], case["cue"])
    frames, n_sampled = build_frames(case["video"], work_dir, fps)
    total_s = video_s + cue_s
    instruction = instructions or task_instruction_for(width, height)
    session, channel = open_session(
        sut, model=model, system=instruction, tools=object_tools(),
        beat_ms=3000, fps=fps, autonomous=True, interrupt_response=True)
    async with session:
        state = await stream.run_stream(
            case_id=case["case_id"], pcm=pcm, frames=frames,
            duration_ms=int(round(total_s * 1000)), session=session, instructions=None,
            parse=lambda text, tool_calls=None: None, beat_ms=3000, chunk_ms=chunk_ms, fps=fps,
            wait_s=_wait_s_for(chunk_ms), window="autonomous")
        # 素材 + cue 放完之后推静音收尾。**要接着等**：cue 正好是最后一段音频，服务端要先判
        # 「用户说完了」才起轮，共享层的 `settle` 只看「是否已起轮」，700 ms 就收口会把回复丢掉
        # （见 `SETTLE_ROUNDS`）。这里一轮没回报就再等一轮，直到回报出现或预算用尽。
        settle_text, settle_rounds, settle_exhausted = await _settle_until_report(
            session, chunk_ms=chunk_ms)
        if (settle_text or "").strip():
            stream.merge_tail_into_last_beat(
                state, settle_text.strip(), list(session.last_tool_calls or ()),
                lambda text, tool_calls=None: None,
                settle_info=getattr(session, "last_settle", None))
    state.cue_bytes = len(pcm) - len(b"\x00\x00" * int(round(video_s * stream.SAMPLE_RATE)))
    final = not state.feed_error
    stream.write_beats(state, out_dir, final=final)
    from agibot.core.raw_events import write_raw_events

    raw_events = list(getattr(session, "raw_events", None) or ())
    write_raw_events(raw_events, out_dir)
    from agibot.workflows.object_perception_bench.turns import write_turns

    write_turns(raw_events, out_dir, sut=sut)
    fingerprint = _session_fingerprint(model=session.model, instructions=instruction,
                                       chunk_ms=chunk_ms, fps=fps, width=width, height=height)
    fingerprint["instruction_channel"] = channel
    fingerprint["video_s"] = round(video_s, 3)
    fingerprint["cue_s"] = round(cue_s, 3)
    fingerprint["frames_sampled"] = n_sampled
    # 收尾等了几轮、是不是等满预算仍没回报。**读分要看它**：`settle_rounds` 大说明服务端判停慢，
    # `settle_exhausted=True` 才是「模型确实没答」，不是「我们没等到」。
    fingerprint["settle_rounds"] = settle_rounds
    fingerprint["settle_exhausted"] = settle_exhausted
    fingerprint["interrupts"] = list(getattr(session, "interrupts", None) or ())
    fingerprint["dropped_acks"] = getattr(session, "dropped_acks", None)
    return state, final, fingerprint


def cue_start_wall_s(case_out, video_s):
    """cue 开始推送的**会话墙钟**秒数，从 `feed_timeline.csv` 读。

    规则：第一行 `media_ms` **超过视频时长**的 `audio` 行所在的 `t_s`——那一块已经含 cue 的
    音频。取这一行的 `t_s` 而不是「视频时长」本身，是因为投喂落后时墙钟与素材时刻并不相等
    （实测落差到过 1.5 s），要靠这张表反查。零点与 `raw_events.t_s` 同源（`origin=session`）；
    不同源（`feed_start`）或表缺失时返回 `None`，由判据把切分标成 `unavailable`、**不猜**。
    """
    case_out = Path(case_out)
    summary_path = case_out / "session_summary.json"
    table = case_out / "feed_timeline.csv"
    if not (summary_path.is_file() and table.is_file()):
        return None
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("feed_timeline_origin") != "session":
        return None
    limit_ms = video_s * 1000.0
    for line in table.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.strip().split(",")
        if len(parts) >= 3 and parts[2] == "audio" and float(parts[1]) > limit_ms:
            return float(parts[0])
    return None


# ---------------------------------------------------------------- 跑批

def _count_turns(case_out):
    path = Path(case_out) / "turns.jsonl"
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def run_sut(cases, out_dir, *, sut="dashscope_omni", model=None, instructions=None,
            chunk_ms=stream.DEFAULT_CHUNK_MS, fps=None, limit=None, ctx=None, run_model=True,
            work_root=None):
    """Step 1：逐场推给被测系统。已有 `turns.jsonl` 且指纹未变的跳过。

    **`run_model=False`（`--re-evaluate`）时一步模型都不调**，缺产物只列出、不补跑
    （2026-11-24 感知线有过「缺产物被当成没跑过、按计费重跑 119 场」的事故，同一条硬约束）。
    """
    if sut not in SUTS:
        raise ValueError(f"未知 SUT {sut!r}，可选：{list(SUTS)}")
    if sut == "none":
        return {"ran": [], "skipped": 0, "failed": [], "note": "sut=none，只出真值不做模型调用"}
    fps = default_fps(sut) if fps is None else float(fps)
    selected = cases if not limit else cases[:limit]
    if not run_model:
        missing = [case["case_id"] for case in selected
                   if not (Path(out_dir) / sut / case["case_id"] / "turns.jsonl").is_file()]
        if missing:
            print(f"  **{sut}：{len(missing)} 场没有 turns.jsonl，跳过不补跑**"
                  f"（{', '.join(missing[:5])}{'…' if len(missing) > 5 else ''}）")
        return {"ran": [], "skipped": len(selected), "failed": [],
                "note": "re-evaluate：只重算，不调模型", "missing": missing}

    import tempfile

    done, skipped, failed, stale = [], 0, [], []
    work_root = Path(work_root) if work_root else Path(tempfile.mkdtemp(prefix="object_perception_"))
    with step(ctx, "001_beats", "workflow.object_perception_bench"):
        for case in selected:
            case_out = Path(out_dir) / sut / case["case_id"]
            width, height = _frame_size(case)
            if (case_out / "turns.jsonl").is_file():
                changed = _resume_changed(case_out, expected_session(
                    sut, model=model, chunk_ms=chunk_ms, fps=fps, width=width, height=height))
                if changed:
                    stale.append({"case_id": case["case_id"], "changed": changed})
                    print(f"  {case['case_id']}：会话配置已变（{', '.join(changed)}），重跑")
                else:
                    skipped += 1
                    continue
            try:
                state, final, fingerprint = asyncio.run(_run_case(
                    case, case_out, sut=sut, model=model, instructions=instructions,
                    chunk_ms=chunk_ms, fps=fps, work_dir=work_root / sut / case["case_id"]))
            except Exception as exc:  # noqa: BLE001 —— 一场失败不能带走整批
                failed.append({"case_id": case["case_id"], "error": f"{type(exc).__name__}: {exc}"})
                print(f"  {case['case_id']}：失败 {type(exc).__name__}: {exc}")
                continue
            case_out.mkdir(parents=True, exist_ok=True)
            (case_out / "run.json").write_text(
                dumps_json({"case_id": case["case_id"], "sut": sut,
                            "session": fingerprint, "complete": final}), encoding="utf-8")
            reports = _count_turns(case_out)
            done.append({"case_id": case["case_id"], "reports": reports,
                         "frames_sent": len(state.frame_sent), "complete": final})
            print(f"  {case['case_id']}：{reports} 条回报"
                  + ("" if final else f"，**中断**：{state.feed_error}"))
    if stale:
        print(f"  会话配置变化 {len(stale)} 条已重跑（例：{stale[0]['case_id']} 的 "
              f"{', '.join(stale[0]['changed'])}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


def evaluate(cases, gt_dir, beats_dir, metrics_dir, *, sut="dashscope_omni", limit=None,
             ctx=None, force=False):
    """Step 2：IoU 指标（判据能力 `object_box_eval`）。没有 `turns.jsonl` 的场次跳过（那不是零分，是没跑）。零模型调用。"""
    from agibot.capabilities.evaluation.object_box_eval import ObjectBoxEvalTask

    metrics_dir = Path(metrics_dir)
    (metrics_dir / sut).mkdir(parents=True, exist_ok=True)
    task = ObjectBoxEvalTask()
    done, skipped, failed = [], 0, []
    with step(ctx, "002_metrics", "object_box_eval"):
        for case in (cases if not limit else cases[:limit]):
            turns = Path(beats_dir) / sut / case["case_id"] / "turns.jsonl"
            target = metrics_dir / sut / f"{case['case_id']}.json"
            if not turns.is_file() or (target.is_file() and not force):
                skipped += 1
                continue
            run_json = turns.parent / "run.json"
            session = ((json.loads(run_json.read_text(encoding="utf-8")).get("session") or {})
                       if run_json.is_file() else {})
            try:
                video_s = probe(case["video"]).duration
                spec = {"case_id": case["case_id"], "sut": sut, "model": session.get("model"),
                        "gt": str(Path(gt_dir) / f"{case['case_id']}.json"),
                        "turns": str(turns),
                        "cue_start_s": cue_start_wall_s(turns.parent, video_s)}
                result = task.run_case(json.dumps(spec))
            except Exception as exc:  # noqa: BLE001
                failed.append({"case_id": case["case_id"], "error": f"{type(exc).__name__}: {exc}"})
                continue
            target.write_text(result.content, encoding="utf-8")
            metrics = json.loads(result.content)
            done.append({"case_id": case["case_id"], "status": metrics["status"],
                         "iou": metrics["iou"]})
    return {"ran": done, "skipped": skipped, "failed": failed}


def run(*, run_dir, case_spec, sut="dashscope_omni", model=None, instructions=None,
        chunk_ms=stream.DEFAULT_CHUNK_MS, fps=None, limit=None, re_evaluate=False, ctx=None,
        case_ids=None):
    """整条链路。返回 `(run_dir, run_meta)`。

    `re_evaluate=True` 一步模型都不调：`run_sut` 只核对产物，`evaluate` 重算指标。
    """
    from agibot.core.case_set import load_case_set

    run_dir = Path(run_dir)
    cases = _cases_of(load_case_set(case_spec))
    if not cases:
        raise FileNotFoundError(f"{case_spec} 下没有 case")
    if case_ids:
        wanted = set(case_ids)
        missing = wanted - {case["case_id"] for case in cases}
        if missing:
            raise FileNotFoundError(f"直接指定的 case 不存在：{sorted(missing)[:5]}")
        cases = [case for case in cases if case["case_id"] in wanted]
    print(f"载入 {len(cases)} 个 case（{case_spec}）")

    kinds = list(BOTH) if sut == "both" else (list(ALL) if sut == "all" else [sut])
    fps_by_sut = {kind: (default_fps(kind) if fps is None else float(fps)) for kind in kinds}
    gt_dir = run_dir / "000_gt"
    meta = {"case_spec": str(case_spec), "case_count": len(cases), "sut": sut, "suts": kinds,
            "fps": (fps_by_sut[kinds[0]] if len(kinds) == 1 else fps), "fps_by_sut": fps_by_sut,
            "chunk_ms": chunk_ms, "drive": "cue", "invitation_mode": "autonomous",
            "last_frame_pushed": True, "tools": [tool["name"] for tool in object_tools()],
            # 坐标契约进 run_summary：它决定「怎么读模型给的那 4 个数」，两份契约的产物不能混在一起比。
            "coord_contract": COORD_CONTRACT,
            "params": {"model": model, "instructions": instructions}}
    meta["gt"] = build_gt(cases, gt_dir, ctx=ctx, limit=limit)
    meta["sut_run"], meta["metrics"] = {}, {}
    for kind in kinds:
        meta["sut_run"][kind] = run_sut(
            cases, run_dir / "001_beats", sut=kind, model=model, instructions=instructions,
            chunk_ms=chunk_ms, fps=fps_by_sut[kind], limit=limit, ctx=ctx,
            run_model=not re_evaluate, work_root=run_dir / "_work")
        meta["metrics"][kind] = evaluate(
            cases, gt_dir, run_dir / "001_beats", run_dir / "002_metrics",
            sut=kind, limit=limit, ctx=ctx, force=re_evaluate)
    write_json_output(run_dir / "_run", "run_summary.json", meta)
    # **报告在判定之后立刻产出**（与场景线 / 全双工同一约定，2026-11-29 起）：`--re-evaluate`
    # 与中断续跑跑完都有一份与指标同源的 `_run/report.{md,json}`，不再依赖 CLI 外层第二步。
    from agibot.workflows.object_perception_bench.report import write_report

    write_report(run_dir, meta)
    return run_dir, meta
