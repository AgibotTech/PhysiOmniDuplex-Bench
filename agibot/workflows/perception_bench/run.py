"""编排：标准化数据集 → 真值 → 逐拍推给模型 → 归属/转写指标 → 描述判分 → 报告。

**只评两件感知能力**：同一说话人说的话归给同一个人、以及说出这个人的样子。**不评框（bbox）。**

**真值只有一层**：case 文件的 `annotation.speakers` + `annotation.turns` 是人工金标，
`build_gt` 只做形状转换、不重算。

**输入是已经规整好的数据集**（由 `fdb_case_pack` 产出）。本 workflow 只读它：不重新摊平、
不重新静音、不预抽帧。三条理由各自都成立：

- 重新摊平会造出第二份素材，两份之间的差异（静音段、mp4 音轨编码）会让"同一份输入"
  这个对齐前提失效；
- `input.wav` 里的设备播报段已经是严格零，再静音一次得到的文件内容相同但哈希不同，
  跨批次对照时看不出它们是同一份；
- 帧率是**跑批参数**（与全双工任务同一个 `--fps`、同一个 `extract_frames`），预抽就把
  帧率焊死在数据上。

目录布局：

    output/perception_<ts>/
      000_gt/<case_id>.json                 说话人 + 转写真值（从 case 的 annotation 读出）
      001_beats/<sut>/<case_id>/beats.jsonl 逐拍结构化输出（一场一份，原子）
      002_metrics/<sut>/<case_id>.json       归属 / 转写 / 描述配对（perception_eval）
      002_metrics/<sut>/<case_id>.description.json  描述判分（speaker_description_judge）
      _run/{run_summary.json, report.md}
"""

import asyncio
import json
import tempfile
from pathlib import Path

from agibot.core.io_utils import dumps_json, read_json, write_json_output
from agibot.core.media.ffmpeg import decode_pcm16, probe
from agibot.core.prompt_registry import render_prompt
from agibot.runtime.context import step
from agibot.workflows._shared.realtime_session import stream
from agibot.workflows._shared.realtime_session.session_factory import (
    ALL, BOTH, STREAM_SUTS, default_fps, default_model,
)

#: 能选的全部取值（被测系统 + `none`）。`both` / `all` 是**跑批范围**，不是被测系统。
SUTS = (*STREAM_SUTS, "none")
#: `--fps` 没给时按**该家默认**（`default_fps`）：Gemini 1 FPS（服务端只按 1 FPS 处理），
#: 其余 2 FPS（豆包网关硬上限就是这个数）。换 fps 就是换一份输入，`session.fps` 会记进去。
DEFAULT_FPS = 2.0


def pack_cases(cases, cases_root, *, ctx=None):
    """Step 0：标准化 case → `<cases_root>/<subset>/<case_id>/`，与另两条线同一个能力。

    已有 `input.wav` 与 `annotation.json` 的场次跳过——重复摊平会重写音轨，哈希一变
    「同一份输入」这个对齐前提就没了（与 `full_duplex_bench.import_cases` 同一条纪律）。

    **转换产物跨批次复用**：先问 `_shared/case_store`（键是「协议号 + spec 指纹」），
    命中就不跑 ffmpeg，只做硬链接。感知与另两条线摊的是同一批素材，因此常能直接命中。
    """
    from agibot.capabilities.simulation.fdb_case_pack import FdbCasePackTask
    from agibot.capabilities.simulation.fdb_case_pack.pack import PACK_PROTOCOL
    from agibot.core.case_set import case_to_spec, display_path
    from agibot.workflows._shared import case_store

    cases_root = Path(cases_root)
    packer = FdbCasePackTask()
    with step(ctx, "001_cases", "fdb_case_pack"):
        imported = reused = 0
        for case in cases:
            spec = case_to_spec(case)
            subset, case_id = spec["subset"], spec["case_id"]
            target = cases_root / subset / case_id
            if (target / "input.wav").is_file() and (target / "annotation.json").is_file():
                continue
            text = json.dumps(spec, ensure_ascii=False)
            outcome = case_store.ensure(
                case_store.material_of(spec), target,
                case_store.rooted(packer.run_case, text),
                protocol=PACK_PROTOCOL, subset=subset, case_id=case_id)
            imported += 1
            reused += 1 if outcome["reused"] else 0
            mark = "复用仓库" if outcome["reused"] else "新摊"
            print(f"  {subset}/{case_id}  ← "
                  f"{display_path(spec.get('video') or spec.get('audio'))}（{mark}）")
    print(f"摊平完成：新增 {imported}（其中复用 {reused}），"
          f"跳过 {len(cases) - imported}（已有产物）")


def _case_dirs(cases_root):
    """`001_cases/<subset>/<case_id>/` → `[{case_id, subset, subtask, case_dir}]`，按 id 排序。

    `subtask` 取摊平目录名：感知线按 `DATASET_STANDARD.md` §一的规定
    `subset == subtask`（`dq` / `st`，= case_id 前缀）。指标侧靠它分组——**摊平后的目录里
    没有原始 case 文件**，只能从目录名读。
    """
    root = Path(cases_root)
    found = []
    for case_dir in sorted(root.glob("*/*")):
        if not case_dir.is_dir():
            continue
        if not (case_dir / "input.wav").is_file():
            continue
        found.append({"case_id": case_dir.name, "subset": case_dir.parent.name,
                      "subtask": case_dir.parent.name, "case_dir": str(case_dir)})
    return found


def build_gt(cases, gt_dir, *, ctx=None, limit=None):
    """Step 1：说话人与转写真值，从 case 的 `annotation` 直接落 `000_gt/<id>.json`。

    真值只有一层（case 文件里的 `annotation.speakers` + `annotation.turns`，人工金标），
    这里只做形状转换，**不重新推导**：2026-11-26 之前那条「剧本对齐 / labels.jsonl 现算」
    的路已经随旧数据下线（POV 与 duplex_capture 两批已归档）。缺 `turns` 直接记失败，
    不退回任何现算路径——那会静默造出第二套精度不同的真值。

    已存在的真值直接跳过——重算不会得到不同结果。
    """
    gt_dir = Path(gt_dir)
    gt_dir.mkdir(parents=True, exist_ok=True)
    done, skipped, failed = [], 0, []
    with step(ctx, "000_gt", "perception_bench"):
        for case in (cases if not limit else cases[:limit]):
            target = gt_dir / f"{case['case_id']}.json"
            if target.is_file():
                skipped += 1
                continue
            try:
                payload = _gt_of(case)
            except ValueError as exc:
                failed.append({"case_id": case["case_id"], "error": str(exc)})
                continue
            target.write_text(dumps_json(payload), encoding="utf-8")
            done.append({"case_id": case["case_id"],
                         "source": payload.get("speaker_gt_source"),
                         "speakers": payload.get("expected_people"),
                         "turns": len(payload.get("turns") or ())})
    return {"ran": done, "skipped": skipped, "failed": failed}


def _gt_of(case):
    """`annotation.json`（摊平后的 case）→ `000_gt/<id>.json`。

    `perception_eval` 只认这一种形状。`expected_people` 按 turns 里**实际开口**的说话人数
    算，不按 `speakers` 数组长度——源里有登记了但没开口的角色。`alignment` 是旧字段，
    现在只剩「人工金标」一种来源，仍写出来供报告与历史产物同形。
    """
    annotation = read_json(Path(case["case_dir"]) / "annotation.json") or {}
    turns = annotation.get("turns") or []
    speakers = annotation.get("speakers") or []
    if not isinstance(turns, list) or not turns:
        raise ValueError("annotation.turns 为空：感知线没有可评的真值")
    if not isinstance(speakers, list) or not speakers:
        raise ValueError("annotation.speakers 为空：描述与归属都无从对账")
    described = {str(item.get("id")): item.get("description") if isinstance(item, dict) else None
                 for item in speakers}
    wanted = [{"id": str(item.get("id")), "description": described.get(str(item.get("id")))}
              for item in speakers]
    return {
        "case_id": case["case_id"],
        # `kind` 必须留着：判据要按它挑「冲机器人说的那几类」当主说话人
        # （`talking_to_other` / `background_speech` 是旁人，不是回应对象）。
        "turns": [{"start": float(turn["start"]), "end": float(turn["end"]),
                   "speaker": str(turn["speaker"]), "text": str(turn.get("text") or ""),
                   "kind": turn.get("kind"), "facing": turn.get("facing")}
                  for turn in turns],
        "speakers": wanted,
        "expected_people": len({str(turn["speaker"]) for turn in turns}),
        "speaker_gt_source": "inline:human_gold",
        "asr_gt_source": "human_gold",
        "alignment": {"reliable": True, "similarity": None},
        "truth_status": annotation.get("truth_status"),
        "speaker_count": len({str(turn["speaker"]) for turn in turns}),
    }


def _pcm16(wav_path):
    """wav → 裸 PCM16 单声道 16 kHz。经 ffmpeg 过一道，不按字节偏移切头部。"""
    with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        decode_pcm16(wav_path, tmp, sample_rate=stream.SAMPLE_RATE)
        return tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)


def _session_fingerprint(*, model, instructions, beat_ms, chunk_ms, fps, frames_dir,
                         interrupt_response=True):
    """会话配置指纹：换任何一项都会改变模型行为，必须能逐批对比。

    与 `full_duplex_bench` 的 `run.json.session` 同名字段同结构，这样两批的数字可以直接
    放在一张表里对照——「同一份输入、同一个 fps」这件事在两次产物里都能查证。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
    from agibot.core.io_utils import text_hash
    from agibot.workflows._shared.sampling import sampling

    return {
        "model": model,
        "instructions_sha256": text_hash(instructions or ""),
        "instructions": instructions,
        "beat_ms": beat_ms,
        "chunk_ms": chunk_ms,
        "fps": fps,
        # 抽帧宽度上限（px），与 `fps` 同级：决定模型看到的画面清晰度，进指纹才能防止续跑
        # 时静默混用 640 / 1280 两种口径的产物。
        "frame_max_width": DEFAULT_FRAMES_MAX_WIDTH,
        "frames": frames_dir,
        # 自由会话：轮次由服务端 VAD 判定，我方不 commit、不邀请。
        "turn_detection": "server_vad",
        "invitation_mode": "autonomous",
        "interrupt_response": bool(interrupt_response),
        "drive": "free",
        "task_instruction": FREE_INSTRUCTION,
        # 采样参数：我们从不显式传，记的是**模型默认值**（见 `_shared/sampling.py`）。
        # 换模型（3.5→3.8）时这一组整组变了，输出风格差异有一部分来自这里。
        "sampling": sampling(model),
    }


def _perception_tools(path="taxonomies/perception_tools.json"):
    """读工具 schema。自由会话口径只有一个工具 `report_current_speaker`，四家共用。

    旧的 `speakers` / `utterances` / `merged` 三组随逐拍口径退役，2026-11-29 已从 taxonomy
    删除——它们退役后没有任何代码读这个文件的那三组（`parse.py` 读的是自己硬编码的旧名表）。
    """
    from agibot.core.config_loader import load_task_config

    tools = load_task_config(path).get("current_speaker")
    if not tools:
        raise ValueError(f"{path} 里没有 'current_speaker' 这组工具定义")
    return [dict(tool) for tool in tools]


#: 自由会话的指令模板。四家用同一份——指令里同时写着人设、打断方式与工具契约，
#: 所以 `instruction_channel` 对四家都是 `session_tools`。
FREE_INSTRUCTION = "perception_free_conversation"


def task_instruction_for():
    """这一场发给被测系统的**唯一一段指令**（人设 + 任务 + 工具契约）。

    **渲染只此一份**：模板里点名了工具名，而四家的 schema 都用同一个工具，所以不需要
    按通道渲染。旧的逐拍模板（`perception_task*`）已于 2026-11-29 删除。
    """
    tool_name = _perception_tools()[0]["name"]
    return render_prompt(FREE_INSTRUCTION, tool_name=tool_name)


#: 续跑时比对的键。`instructions_sha256` 必须在内：换了提示词数字就变，不比它等于允许
#: 「换提示词续用旧回复」。`instruction_channel` 记的是指令走哪条通道，它变了说明拼法变了。
#: **`task_instruction` 不在这里**：它只是模板名，而模板一换 `instructions_sha256` 必然跟着
#: 变（渲染进去的文本不同），再比一次是冗余——冗余的那一项还会把历史产物判成"变了"，
#: 白白触发一次计费重跑。
#: 续跑时比对的键。`instructions_sha256` 必须在内：换了提示词数字就变，不比它等于允许
#: 「换提示词续用旧回复」。`invitation_mode` / `interrupt_response` 是同一条纪律：自由会话
#: 与逐拍口径的「模型开不开口」不是同一件事，混用旧产物会让报告头写新口径、数字来自旧口径。
_RESUME_KEYS = ("model", "instructions_sha256", "instruction_channel", "beat_ms", "chunk_ms",
                "fps", "frame_max_width", "invitation_mode", "interrupt_response", "drive")


def expected_session(sut, *, model=None, instructions=None, beat_ms=None, chunk_ms=None,
                     fps=None, interrupt_response=True, drive="free"):
    """本次配置**应当**产出的会话指纹（只含可比的键）。与 `_run_case` 的产物同一套算法。

    与 `full_duplex_bench.sut.expected_session` 同一个用途：判据要在**跑之前**就问
    「这份旧产物还能不能用」，所以不能依赖一次真实跑批。

    `model` 要给**该家的默认值**：不给时 provider 会填默认并写进 `run.json`，判据若拿
    `None` 去比，同一份配置会被判成"变了"。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
    from agibot.core.io_utils import text_hash

    instruction = task_instruction_for()
    return {
        "model": model or default_model(sut),
        "instructions_sha256": text_hash(instruction),
        "instruction_channel": "session_tools",
        "beat_ms": beat_ms,
        "chunk_ms": chunk_ms,
        "fps": fps,
        "frame_max_width": DEFAULT_FRAMES_MAX_WIDTH,
        "invitation_mode": "autonomous",
        "interrupt_response": bool(interrupt_response),
        "drive": drive,
    }


def _resume_changed(case_out, expected):
    """盘上这场 `run.json` 的会话指纹与本次预期差在哪几项（空 = 可以复用）。"""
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


def _open_session(sut, *, model, instructions, beat_ms=3000, fps=2.0,
                  interrupt_response=True):
    """按 SUT 建会话。**四条分支在 `_shared/realtime_session/session_factory.py`** 收口。

    自由会话口径只有一件事要补：四家共用同一个工具 `report_current_speaker`。
    `autonomous=True` —— 不发 `commit`、不发 `response.create`、不插 `[系统节拍]`。
    """
    from agibot.workflows._shared.realtime_session.session_factory import open_session

    return open_session(
        sut, model=model, system=instructions,
        tools=_perception_tools(), beat_ms=beat_ms, fps=fps, autonomous=True,
        interrupt_response=interrupt_response)


async def _run_case(case, out_dir, *, sut, model, instructions, beat_ms, chunk_ms, fps, parse,
                    interrupt_response=True):
    case_dir = Path(case["case_dir"])
    pcm = _pcm16(case_dir / "input.wav")
    duration_s = probe(case_dir / "input.wav").duration
    frames = _frames_of(case_dir, fps)
    instruction = task_instruction_for()

    session, channel = _open_session(sut, model=model, instructions=instruction,
                                     beat_ms=beat_ms, fps=fps,
                                     interrupt_response=interrupt_response)
    async with session:
        # **自由会话口径**：`window="autonomous"` 时 `stream._exchange` 什么邀请都不发，
        # 轮次全由服务端 VAD 判定；`pause_feed` / `force_turn` 也一并关掉（那是逐拍口径的
        # 驱动手段，自由会话里没有任何「这一拍」要催）。
        state = await stream.run_stream(
            case_id=case["case_id"], pcm=pcm, frames=frames,
            duration_ms=int(round(duration_s * 1000)), session=session,
            instructions=None, parse=parse, beat_ms=beat_ms,
            chunk_ms=chunk_ms, fps=fps, wait_s=_wait_s_for(sut, beat_ms),
            window="autonomous")
        # 素材放完之后按真实节奏推静音收尾：服务端 VAD 要听到静音才会判停最后一句。
        settle_text, _ = await stream.settle_with_silence(session, chunk_ms=chunk_ms)
        if (settle_text or "").strip():
            stream.merge_tail_into_last_beat(
                state, settle_text.strip(), list(session.last_tool_calls or ()), parse,
                settle_info=getattr(session, "last_settle", None))
    final = not state.feed_error
    stream.write_beats(state, out_dir, final=final)
    from agibot.core.raw_events import write_raw_events

    raw_events = list(getattr(session, "raw_events", None) or ())
    write_raw_events(raw_events, out_dir)
    from agibot.workflows.perception_bench.turns import write_turns

    write_turns(raw_events, out_dir, sut=sut)
    fingerprint = _session_fingerprint(
        model=session.model, instructions=instruction, beat_ms=beat_ms,
        chunk_ms=chunk_ms, fps=fps, frames_dir=str(case_dir / "frames"),
        interrupt_response=interrupt_response)
    fingerprint["instruction_channel"] = channel
    fingerprint["invitation_mode"] = "autonomous"
    fingerprint["drive"] = "free"
    fingerprint["tools"] = [tool["name"] for tool in _perception_tools()]
    fingerprint["settle_policy"] = "turn_end(max_s=30,pending_s=3,quiet_ms=700)"
    fingerprint["interrupts"] = list(getattr(session, "interrupts", None) or ())
    # 因轮次被取消而没回填的工具调用数（与「模型没调工具」分得开）。
    fingerprint["dropped_acks"] = getattr(session, "dropped_acks", None)
    return state, final, fingerprint


def _wait_s_for(sut, beat_ms):
    """`read_response` 的上限。

    自由会话口径下这一家只是「排空队列」用的宽限上界：`stream._exchange` 每次只被动收一批
    事件，真正的收尾由 `settle_with_silence` 负责。给一拍的量级就够，给大了会让拍边界的
    记账变粗（一拍吃掉后面几拍的音频）。
    """
    return max(1.0, beat_ms / 1000.0)


def _frames_of(case_dir, fps):
    """按本次 `fps` 现抽帧。**与全双工任务同一个函数**，所以真值框与模型看到的图同源。"""
    from agibot.capabilities.simulation.fdb_case_pack import extract_frames

    video = Path(case_dir) / "input.mp4"
    if not video.is_file():
        return []
    return list(extract_frames(video, Path(case_dir) / "frames", fps))


def run_sut(cases, out_dir, *, sut="dashscope_omni", model=None, instructions=None,
            beat_ms=stream.DEFAULT_BEAT_MS, chunk_ms=stream.DEFAULT_CHUNK_MS,
            fps=None, limit=None, ctx=None, interrupt_response=True,
            run_model=True):
    """Step 2：逐场推给被测系统（**自由会话口径**）。已有 `turns.jsonl` 的跳过。

    四家用同一套驱动：`window="autonomous"`、一个工具 `report_current_speaker`、
    指令一次给完。**没有逐拍邀请、没有 `[系统节拍]`、没有豆包双会话**——旧的那套
    （逐拍三通道：`speakers` / `utterances` / `merged`）已随逐拍口径退役。

    **`run_model=False`（`--re-evaluate`）时一步模型都不调**：这是这一层的硬约束，不是
    优化。2026-11-24 出过一次事故——重算指标前删了 `turns.jsonl` 想让它们重新生成，结果
    `run_sut` 把「缺产物」当成「没跑过」，把 119 场按计费重跑了一遍。`--re-evaluate` 的
    语义是**只重算**，缺产物就该报「缺」而不是悄悄补跑。
    """
    if sut not in SUTS:
        raise ValueError(f"未知 SUT {sut!r}，可选：{list(SUTS)}")
    if sut == "none":
        return {"ran": [], "skipped": 0, "failed": [], "note": "sut=none，只出真值不做模型调用"}
    # `fps=None` = CLI 没指定 → 按该家默认（Gemini 1.0，其余 2.0）
    fps = default_fps(sut) if fps is None else float(fps)
    if not run_model:
        missing = [case["case_id"] for case in (cases if not limit else cases[:limit])
                   if not (Path(out_dir) / sut / case["case_id"] / "turns.jsonl").is_file()]
        if missing:
            print(f"  **{sut}：{len(missing)} 场没有 turns.jsonl，跳过不补跑**"
                  f"（{', '.join(missing[:5])}{'…' if len(missing) > 5 else ''}）")
        return {"ran": [], "skipped": len(cases), "failed": [],
                "note": "re-evaluate：只重算，不调模型", "missing": missing}

    from agibot.workflows.perception_bench.parse import parse_perception

    system = instructions or task_instruction_for()
    done, skipped, failed, stale = [], 0, [], []
    with step(ctx, "001_beats", "workflow.perception_bench"):
        for case in (cases if not limit else cases[:limit]):
            case_out = Path(out_dir) / sut / case["case_id"]
            if (case_out / "turns.jsonl").is_file():
                changed = _resume_changed(case_out, expected_session(
                    sut, model=model, beat_ms=beat_ms, chunk_ms=chunk_ms, fps=fps,
                    interrupt_response=interrupt_response))
                if changed:
                    stale.append({"case_id": case["case_id"], "changed": changed})
                    print(f"  {case['case_id']}：会话配置已变（{', '.join(changed)}），重跑")
                else:
                    skipped += 1
                    continue
            try:
                state, final, fingerprint = asyncio.run(_run_case(
                    case, case_out, sut=sut, model=model, instructions=system,
                    beat_ms=beat_ms, chunk_ms=chunk_ms, fps=fps, parse=parse_perception,
                    interrupt_response=interrupt_response))
            except Exception as exc:  # noqa: BLE001 —— 一场失败不能带走整批
                failed.append({"case_id": case["case_id"],
                               "error": f"{type(exc).__name__}: {exc}"})
                print(f"  {case['case_id']}：失败 {type(exc).__name__}: {exc}")
                continue
            case_out.mkdir(parents=True, exist_ok=True)
            (case_out / "run.json").write_text(
                dumps_json({"case_id": case["case_id"], "sut": sut,
                            "session": fingerprint, "complete": final}),
                encoding="utf-8")
            turns = _count_turns(case_out)
            done.append({"case_id": case["case_id"], "turns": turns,
                         "interrupts": len(fingerprint.get("interrupts") or ()),
                         "frames_sent": len(state.frame_sent), "complete": final})
            print(f"  {case['case_id']}：{turns} 个回合"
                  + ("" if final else f"，**中断**：{state.feed_error}"))
    if stale:
        print(f"  会话配置变化 {len(stale)} 条已重跑（例：{stale[0]['case_id']} 的 "
              f"{', '.join(stale[0]['changed'])}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


def _count_turns(case_out):
    """`turns.jsonl` 的行数（报告与日志用）。文件不存在 = 0 回合。"""
    path = Path(case_out) / "turns.jsonl"
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def evaluate(cases, gt_dir, beats_dir, metrics_dir, *, sut="dashscope_omni", limit=None,
             ctx=None, force=False):
    """Step 3：三项指标（**按回合**）。没有 `turns.jsonl` 的场次跳过（那不是零分，是没跑）。

    `force=True` 时重算已有指标：判据本身改了之后必须重算，否则盘上留的是旧口径的数字。
    重算只读 `turns.jsonl` 与真值，零模型调用。
    """
    from agibot.capabilities.evaluation.perception_eval import PerceptionEvalTask

    metrics_dir = Path(metrics_dir)
    (metrics_dir / sut).mkdir(parents=True, exist_ok=True)
    task = PerceptionEvalTask()
    done, skipped, failed = [], 0, []
    with step(ctx, "002_metrics", "perception_eval"):
        for case in (cases if not limit else cases[:limit]):
            turns = Path(beats_dir) / sut / case["case_id"] / "turns.jsonl"
            target = metrics_dir / sut / f"{case['case_id']}.json"
            if not turns.is_file() or (target.is_file() and not force):
                skipped += 1
                continue
            run_meta = json.loads((turns.parent / "run.json").read_text(encoding="utf-8"))                 if (turns.parent / "run.json").is_file() else {}
            spec = {"case_id": case["case_id"], "sut": sut,
                    "subtask": case.get("subtask"),
                    "model": (run_meta.get("session") or {}).get("model"),
                    "instruction_channel": (run_meta.get("session") or {}).get(
                        "instruction_channel"),
                    "turns": str(turns),
                    "gt": str(Path(gt_dir) / f"{case['case_id']}.json")}
            try:
                result = task.run_case(json.dumps(spec))
            except Exception as exc:  # noqa: BLE001
                failed.append({"case_id": case["case_id"],
                               "error": f"{type(exc).__name__}: {exc}"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(result.content, encoding="utf-8")
            payload = json.loads(result.content)
            done.append({"case_id": case["case_id"],
                         "attribution": payload["attribution"].get("status"),
                         "transcription": payload["transcription"].get("status"),
                         "description": payload["description"].get("status")})
    return {"ran": done, "skipped": skipped, "failed": failed}


def describe(cases, metrics_dir, *, sut="dashscope_omni", limit=None, ctx=None, force=False):
    """Step 2b：说话人描述判分。逐对调 `speaker_description_judge`。

    读 `002_metrics/<sut>/<case>.json` 里 `description.pairs` 配好的对（`perception_eval`
    负责聚合与映射，这里只负责判）。写 `002_metrics/<sut>/<case>.description.json`。

    **没有可判的对就不写文件**：`no_gt_descriptions`（存量 46 条全是这种）与
    `no_model_descriptions`（模型没给描述）都不是 0 分，也不该在盘上留一份空结果让下游误读。
    已在盘上的 `.description.json` 默认跳过——重判要 `force=True`（它花钱）。

    **裁判任务是懒建的**：没有任何可判的对时（存量 46 条全是这种）不建实例，省掉一次
    选模型的计费探针。
    """
    metrics_dir = Path(metrics_dir)
    task = None
    done, skipped, failed = [], 0, []
    with step(ctx, "002_metrics_description", "speaker_description_judge"):
        for case in (cases if not limit else cases[:limit]):
            metrics_path = metrics_dir / sut / f"{case['case_id']}.json"
            target = metrics_dir / sut / f"{case['case_id']}.description.json"
            if not metrics_path.is_file() or (target.is_file() and not force):
                skipped += 1
                continue
            payload = json.loads(metrics_path.read_text(encoding="utf-8"))
            block = payload.get("description") or {}
            pairs = block.get("pairs") or []
            if block.get("status") != "pending_judge" or not pairs:
                skipped += 1
                continue
            if task is None:
                from agibot.capabilities.evaluation.speaker_description_judge import (
                    SpeakerDescriptionJudgeTask,
                )

                task = SpeakerDescriptionJudgeTask()
            rows, errors = [], []
            for pair in pairs:
                spec = {"case_id": case["case_id"], "speaker": pair.get("speaker"),
                        "label": pair.get("label"), "gold": pair.get("gold"),
                        "model_descriptions": pair.get("model_descriptions") or ()}
                try:
                    result = task.run_case(dumps_json(spec))
                except Exception as exc:  # noqa: BLE001 —— 一对判不了不带走整场
                    errors.append({"speaker": pair.get("speaker"),
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue
                rows.append(json.loads(result.content))
            if not rows and not errors:
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(dumps_json({
                "case_id": case["case_id"], "sut": sut,
                "subtask": payload.get("subtask"),
                "judged": rows, "failed": errors,
            }), encoding="utf-8")
            done.append({"case_id": case["case_id"], "judged": len(rows),
                         "failed": len(errors)})
    return {"ran": done, "skipped": skipped, "failed": failed}


def run(*, cases_root=None, run_dir, sut="dashscope_omni", model=None, instructions=None,
        beat_ms=stream.DEFAULT_BEAT_MS, chunk_ms=stream.DEFAULT_CHUNK_MS, fps=None,
        limit=None, describe_speakers=True, re_evaluate=False, ctx=None,
        interrupt_response=True, case_spec=None, case_ids=None):
    """整条链路。返回 `(run_dir, run_meta)`。

    驱动口径只有一档：**自由会话**（`window="autonomous"` + 一个工具 `report_current_speaker`）。
    逐拍口径（每 `beat_ms` 强制收口、豆包双会话、`[系统节拍]`）已退役，代码不再暴露。

    两种输入**二选一**：

    - `case_spec`（推荐）：标准化 case 集的目录。先经 `fdb_case_pack` 摊成
      `<run>/001_cases/`，再照旧往下评。
    - `cases_root`：已经摊好的样本目录（别人跑批留下的 `001_cases/`）。用来对历史产物
      重算指标，不再重新摊平。

    `case_ids` 直接点名要跑哪几条（小样用），与 `limit` 二选一；两边都给时以它为准。

    `describe_speakers=False`（CLI 的 `--no-describe`）跳过 Step 2b：归属与转写指标照出，
    描述那一项留空。它花钱（每对一个模型调用），只关心归属时可以关。

    **`re_evaluate=True` 不跑被测系统**：`run_sut` 拿到 `run_model=False` 只做核对，
    `evaluate` 重算指标（零模型调用）；`describe` 拿到 `force=True`，`pending_judge` 的对会
    **重调裁判**（花钱，`describe_speakers=False` 可关）。缺产物的场次会被明确列出而不是
    补跑——2026-11-24 有一次把它当成了「缺就重跑」，按计费白跑了 119 场。

    `interrupt_response=False` 关掉服务端 VAD 的打断取消（omni / gpt 可配）。默认开：
    目标口径要测「用户插话时它停不停」，产物里记 `session.interrupts`。
    """
    run_dir = Path(run_dir)
    if bool(case_spec) == bool(cases_root):
        raise ValueError("case_spec 与 cases_root 必须二选一：前者摊新样本，后者评已有样本")
    spec_path = None
    if case_spec:
        from agibot.core.case_set import load_case_set

        prepared = load_case_set(case_spec)
        spec_path = str(case_spec)
        cases_root = run_dir / "001_cases"
        print(f"导入 {len(prepared)} 个 case → {cases_root}")
        pack_cases(prepared, cases_root, ctx=ctx)
    cases = _case_dirs(cases_root)
    if not cases:
        raise FileNotFoundError(f"{cases_root} 下没有找到 `<subset>/<case_id>/input.wav`")
    if case_ids:
        wanted = set(case_ids)
        missing = wanted - {case["case_id"] for case in cases}
        if missing:
            raise FileNotFoundError(f"直接指定的 case 不存在：{sorted(missing)[:5]}")
        cases = [case for case in cases if case["case_id"] in wanted]
    gt_dir = run_dir / "000_gt"
    kinds = list(BOTH) if sut == "both" else (list(ALL) if sut == "all" else [sut])
    # **逐家解析帧率**：`--sut all` 一次跑五家时，Gemini 要 1 FPS、其余 2 FPS。
    # 显式给了 `--fps` 就五家都用它（想做稀疏对照就会这么用）。
    fps_by_sut = {kind: (default_fps(kind) if fps is None else float(fps)) for kind in kinds}
    meta = {"cases_root": str(cases_root), "case_spec": spec_path,
            "case_count": len(cases), "sut": sut,
            "suts": kinds,
            # 单家时记落地后的数；`all` / `both` 下各家的值见 `fps_by_sut`
            "fps": (fps_by_sut[kinds[0]] if len(kinds) == 1 else fps),
            "fps_by_sut": fps_by_sut,
            "beat_ms": beat_ms, "chunk_ms": chunk_ms,
            "drive": "free", "interrupt_response": bool(interrupt_response),
            "tools": [tool["name"] for tool in _perception_tools()],
            "params": {"model": model, "instructions": instructions}}

    meta["gt"] = build_gt(cases, gt_dir, ctx=ctx, limit=limit)
    meta["sut_run"] = {}
    meta["metrics"] = {}
    for kind in kinds:
        meta["sut_run"][kind] = run_sut(
            cases, run_dir / "001_beats", sut=kind, model=model,
            instructions=instructions, beat_ms=beat_ms, chunk_ms=chunk_ms,
            fps=fps_by_sut[kind], limit=limit, ctx=ctx,
            interrupt_response=interrupt_response,
            run_model=not re_evaluate)
        meta["metrics"][kind] = evaluate(
            cases, gt_dir, run_dir / "001_beats", run_dir / "002_metrics",
            sut=kind, limit=limit, ctx=ctx, force=re_evaluate)
        # `--sut none` 没有模型输出，描述无从判起
        meta.setdefault("describe", {})[kind] = (
            describe(cases, run_dir / "002_metrics", sut=kind, limit=limit, ctx=ctx,
                     force=re_evaluate)
            if describe_speakers and kind != "none" else {"skipped_reason": "describe_speakers=False"})
    write_json_output(run_dir / "_run", "run_summary.json", meta)
    return run_dir, meta
