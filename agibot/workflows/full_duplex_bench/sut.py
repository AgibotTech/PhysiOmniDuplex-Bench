"""被测系统（SUT）适配：一条 FDB 用户音轨 → 一条**时间对齐**的模型音轨。

三种来源，选择由 `--sut` 决定：

- `dashscope_duplex`（默认）：DashScope omni-realtime，真实双工（模型可以在用户说话时开口）。
  延迟与重叠类指标只有它能给出有意义的数。
- `moss_live`：MOSS `moss-live-1.0`，另一家的全双工语音模型（开放平台 Beta）。
  与 DashScope 的两处关键差别：**没有 `commit`**（它自己判轮次）、**下行音频约 1.3 倍速到达**
  （所以同样要写游标）。它的 barge-in 是服务端主动停，`response.interrupted` 带已说文本。
- `doubao_duplex`：豆包 Doubao-Seed-Realtime-1.0（模型号 `1.3.0.0`）。纯 JSON 文本帧（音频
  base64 塞字段里），认视频帧。它有 `commit`（强制判停）但服务端自己也判停；**用户插话时
  服务端会自己停**（约 0.7 s）并发显式 `response.canceled`，停止时刻按事件算。
  下行 24 kHz、成串到达（某秒内到 8.4 s 内容），同样必须写游标。
- `existing`：数据目录里已经有 `output.wav`（别人跑完的结果、或官方发布的参考输出）。
  零模型调用，用来复现 FDB 论文里的数字、或在离线数据上做判据回归。
- `none`：只把数据集摊平出来（`--dry-run` 用），不产生模型轨。

**为什么 SUT 单独一层而不是塞进 workflow**：换被测系统是评测的常规动作（FDB 自己也有
freeze-omni / moshi / sonic / gemini 四套客户端）。这一层把"怎么拿到模型轨"与"拿到之后怎么算"
分开，加第四个系统就只加一个函数。
"""

import asyncio
import json
from pathlib import Path

from agibot.core.audio.wav import pcm_to_wav
from agibot.core.io_utils import text_hash
from agibot.core.media.ffmpeg import decode_pcm16, probe
from agibot.core.prompt_registry import load_prompt
from agibot.providers.feed_timeline import FeedTimeline

SUTS = ("dashscope_duplex", "moss_live", "doubao_duplex", "gpt_realtime", "gemini_live",
        "existing", "none")
SAMPLE_RATE = 16000

#: 待播缓冲的取消策略，写进 `run.json` 并按它判续跑。**这不是描述性的键**：
#: 换策略之后 `output.wav` 会变（豆包 / MOSS 尤其），旧产物必须被拦下来。
_PENDING_POLICY = "per_turn"
#: Gemini 的上行采样率**就是**协议采样率（16 kHz），没有重采样这一步。
INPUT_WIRE_RATE = 16000
#: 豆包 1.3.0.0 的推帧上限（实测：超过 2 FPS 的帧被网关静默丢弃，客户端不报错）。
DOUBAO_MAX_FPS = 2.0
#: 双工会话的系统提示。FDB 的对比系统各有自己的 prompt；这里用一份中性的部署态机器人设定，
#: 五家逐字相同——换了 prompt 数字会变，所以要换就写明。
#:
#: 只描述部署条件（在真实现场持续运行、看得到现场、听得到现场说话）与输出方式（语音播放、
#: 语言跟随对方、自然口语）。**不写**「被打断要停」「别人互相说话别接」「背景人声不用理」
#: 「只在被叫到才开口」——这些沉默期正是 `user_interruption` / `talking_to_other` /
#: `background_speech` 窗口要测的，写进提示词就等于把判断从被测系统手里拿走。
#:
#: 按语言分两份文件只是让提示的书写语言与素材一致；正文写的是「用对方正在说的语言回应」，
#: 不像固定「用英语回答」那样在中文素材上造成语言伪影（响应语言一变，首词时长、词数、
#: 起轮判定与重叠全部跟着变）。
DEFAULT_INSTRUCTIONS = load_prompt("system_sut_en")

INSTRUCTIONS_BY_LANGUAGE = {
    "en": DEFAULT_INSTRUCTIONS,
    "zh": load_prompt("system_sut_zh"),
}


def instructions_for(language):
    """素材语言 → 系统提示。未知语言回落到英文默认值（不猜）。"""
    return INSTRUCTIONS_BY_LANGUAGE.get((language or "").strip().lower(), DEFAULT_INSTRUCTIONS)


def _write_aligned_wav(pcm, sample_rate, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(pcm_to_wav(pcm, sample_rate, 1, 16))
    return dest


def _tail_policy(keep_tail):
    """收尾口径进指纹：`input_length` 是 FDB 口径（裁到输入长度），否则是 `TailTracker` 的参数。

    两种口径的出声率、窗后开口不可比——片尾才开口的回答在前者里整段不存在。
    """
    from agibot.providers.turn_tail import TAIL_POLICY

    return TAIL_POLICY if keep_tail else "input_length"


def _frame_max_width(fps):
    """抽帧宽度上限；没推帧（`fps` 为空）时没有这个概念，记 `None`。

    惰性导入：`workflows/` 之间与 `capabilities/` 的依赖只在函数内取（C14）。
    """
    if not fps:
        return None
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH

    return DEFAULT_FRAMES_MAX_WIDTH


def run_dashscope_duplex(case_dir, *, model=None, voice=None, instructions=None,
                         transcription_model=None, config=None, flush_s=8.0,
                         tick_ms=30, chunk_ms=20,
                         silence_duration_ms=500, interrupt_response=True,
                         frames=None, fps=2.0, keep_tail=False, turn_detection="server_vad"):
    """跑一次真实双工，落 `output.wav` + `run.json`。返回 run 元数据。

    **全部影响输出的旋钮都写进 `run.json`**（`session` 字段）：同一批音频换一个 voice、
    换一句 instructions、改一次 `silence_duration_ms`，模型的行为就变了。报告里不记这些，
    两次跑批的数字就没法判断"是系统变好了还是 prompt 换了"。`session` 是这份配置指纹。

    `frames` 非空时带画面跑。**omni 的 realtime 网关是收图的**（F1：`input_image_buffer.append`
    被接受、单帧 ≤1MB、无 dropped 事件），只是这条音频专用的会话过去没有推帧的代码。
    推帧按名义素材时刻正常推，只遵守文档明确的顺序约束：音必须先于图（F2）。
    图片进图像缓冲区、随 commit 提交；`frames_deferred` 恒 0。
    """
    from agibot.providers.omni import DEFAULT_MODEL, DEFAULT_VOICE, as_credentials, run_duplex

    model = model or DEFAULT_MODEL
    voice = voice or DEFAULT_VOICE
    instructions = instructions if instructions is not None else DEFAULT_INSTRUCTIONS

    case_dir = Path(case_dir)
    pcm_path = case_dir / ".input_16k.pcm"
    decode_pcm16(case_dir / "input.wav", pcm_path, sample_rate=SAMPLE_RATE)
    pcm16 = pcm_path.read_bytes()

    frame_bytes = tuple(Path(frame).read_bytes() for frame in (frames or ()))
    # 墙钟 ↔ 上行素材位置的映射（与 `run.json.events[].at_s` 同零点），落 `feed_timeline.csv`
    timeline = FeedTimeline()
    result = asyncio.run(run_duplex(
        as_credentials(config), pcm16, model=model, voice=voice, instructions=instructions,
        transcription_model=transcription_model, tick_ms=tick_ms, chunk_ms=chunk_ms,
        flush_s=flush_s, silence_duration_ms=silence_duration_ms,
        interrupt_response=interrupt_response, frames=frame_bytes, fps=fps,
        keep_tail=keep_tail, turn_detection=turn_detection, feed_timeline=timeline,
    ))

    _write_aligned_wav(result.pcm, result.sample_rate, case_dir / "output.wav")
    timeline.write(case_dir / "feed_timeline.csv")
    meta = {
        "sut": "dashscope_duplex",
        "model": model,
        "voice": voice,
        "instructions": instructions,
        "text": result.text,
        "transcripts": result.transcripts,
        "user_transcripts": result.user_transcripts,
        "responses": result.responses,
        "input_duration_s": round(result.input_duration_s, 3),
        "output_duration_s": result.output_duration_s,
        "dropped_s": result.dropped_s,
        "frames_sent": result.frames_sent,
        "frames_deferred": result.frames_deferred,
        # 撞上服务端 VAD 提交边界、被上游拒掉的帧数（已从 frames_sent 扣除）。
        # omni 独有；非 0 表示每次停口边界可能少看 0～1 帧，不影响音频侧的时机判据。
        "frames_rejected": getattr(result, "frames_rejected", 0),
        # 时间对齐是这一类 SUT 的定义性质：按 30 ms 一帧写、不足补静音。
        "time_aligned": True,
        "tail": result.tail,
        # 事件到达戳的来源与配对情况：`arrival_source=on_event` 才是真实到达时刻，
        # `consumer` 说明这批事件时间戳被消费延迟污染过，诊断差值不可直接解读
        "event_clock": _event_clock(result),
        # 播放欠载（复核项 E）：同一轮第一块音频之后缓冲不够一拍的累计时长。**不是模型行为**，
        # 是「这次测量可不可信」的标记——欠载多的样本「停顿/停口」结论不可靠。
        "playback": getattr(result, "playback", None),
        # 被取消的轮次与丢弃的音频秒数（与豆包同名同义）。**取消只丢被取消那一轮**，
        # 上一轮还没播完的尾巴保留（见 `agibot/providers/pending.py`）。
        "cancels": getattr(result, "cancels", []),
        "discarded_after_cancel_s": getattr(result, "discarded_after_cancel_s", 0.0),
        # 每一轮首个非空音频 delta 的到达戳 `[{response_id, at_s, bytes}]`：把
        # 「`response.created` → 模型轨起振」拆成「生成到首包」与「音频自带的起音静音」。
        "audio_onsets": getattr(result, "audio_onsets", None),
        # 产物每一拍属于哪一轮 `[{turn, start_s, end_s}]`：与 `cancels` 一起才能验收
        # 「取消后该轮再没播出、别的轮尾巴还在」（见 `agibot/providers/output_turns.py`）。
        "out_turn": getattr(result, "out_turn", None),
        "pending_policy": _PENDING_POLICY,
        "pending_attribution": "response_id",
        "events": result.events,
        "session": session_fingerprint(
            model=model, voice=voice, instructions=instructions,
            silence_duration_ms=silence_duration_ms, interrupt_response=interrupt_response,
            flush_s=flush_s, chunk_ms=chunk_ms, tick_ms=tick_ms, keep_tail=keep_tail,
            turn_detection=turn_detection,
            fps=fps if frame_bytes else None, frames_sent=result.frames_sent,
            frames_deferred=result.frames_deferred,
            output_sample_rate=result.sample_rate,
            event_clock=_event_clock(result)),
    }
    (case_dir / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pcm_path.unlink(missing_ok=True)
    return meta


def run_gpt_realtime(case_dir, *, model=None, voice=None, instructions=None, config=None,
                     flush_s=8.0, tick_ms=30, chunk_ms=20,
                     silence_duration_ms=500, interrupt_response=True,
                     frames=None, fps=2.0, keep_tail=False, reasoning_effort=None,
                     turn_detection="server_vad", eagerness=None):
    """跑 Azure OpenAI GPT Realtime，落时间对齐的 ``output.wav`` 与 ``run.json``。

    产物与另三家**同形**：`event_clock`（事件到达戳来源与配对）与 `playback`（播放欠载）
    都写进 `run.json`：`event_clock` 同时在 `session` 里（它是配置的一部分），`playback`
    只在顶层（它描述这一次的测量，不是配置）。

    `reasoning_effort` 是 `session.reasoning.effort`（`minimal`/`low`/`medium`/`high`/
    `xhigh`）；不给就不下发，用本家默认的 `low`。**它直接改变首字延迟**，所以指纹里照记。
    """
    from agibot.providers.gpt_realtime import (
        DEFAULT_MODEL, DEFAULT_VOICE, as_credentials, run_duplex,
    )

    model = model or DEFAULT_MODEL
    voice = voice or DEFAULT_VOICE
    instructions = instructions if instructions is not None else DEFAULT_INSTRUCTIONS
    case_dir = Path(case_dir)
    pcm_path = case_dir / ".input_16k.pcm"
    decode_pcm16(case_dir / "input.wav", pcm_path, sample_rate=SAMPLE_RATE)
    try:
        pcm16 = pcm_path.read_bytes()
        frame_bytes = tuple(Path(frame).read_bytes() for frame in (frames or ()))
        timeline = FeedTimeline()
        result = asyncio.run(run_duplex(
            as_credentials(config), pcm16, model=model, voice=voice,
            instructions=instructions, tick_ms=tick_ms, chunk_ms=chunk_ms,
            flush_s=flush_s, silence_duration_ms=silence_duration_ms,
            interrupt_response=interrupt_response, frames=frame_bytes, fps=fps,
            keep_tail=keep_tail, reasoning_effort=reasoning_effort,
            turn_detection=turn_detection, eagerness=eagerness or DEFAULT_EAGERNESS,
            feed_timeline=timeline,
        ))
        _write_aligned_wav(result.pcm, result.sample_rate, case_dir / "output.wav")
        timeline.write(case_dir / "feed_timeline.csv")
        session = session_fingerprint(
            model=model, voice=voice, instructions=instructions,
            silence_duration_ms=silence_duration_ms,
            interrupt_response=interrupt_response, flush_s=flush_s,
            chunk_ms=chunk_ms, tick_ms=tick_ms, keep_tail=keep_tail,
            turn_detection=turn_detection,
            eagerness=(eagerness or DEFAULT_EAGERNESS) if turn_detection == "semantic_vad" else None,
            fps=fps if frame_bytes else None, frames_sent=result.frames_sent,
            frames_deferred=result.frames_deferred,
            output_sample_rate=result.sample_rate,
            event_clock=_event_clock(result))
        session.update({"provider": "azure_openai", "deployment": model,
                        "input_sample_rate": SAMPLE_RATE,
                        "wire_input_sample_rate": 24000,
                        # 没下发时写 `provider_default` 而不是 `None`：报告配置表里 `None`
                        # 与「该家没有这个旋钮」长得一样，而这里的意思是「用了服务端那一档」。
                        "reasoning_effort": reasoning_effort or "provider_default"})
        meta = {
            "sut": "gpt_realtime",
            "model": model, "deployment": model, "voice": voice,
            "instructions": instructions, "text": result.text,
            "transcripts": result.transcripts,
            "user_transcripts": result.user_transcripts,
            "responses": result.responses,
            "input_duration_s": round(result.input_duration_s, 3),
            "output_duration_s": result.output_duration_s,
            "dropped_s": result.dropped_s,
            "frames_sent": result.frames_sent,
            "frames_deferred": result.frames_deferred,
            "time_aligned": True, "tail": result.tail,
            # 事件到达戳的来源与配对情况（与另三家同名同义）：`arrival_source=on_event`
            # 才是真实到达时刻，`consumer` 说明被消费延迟污染过。
            "event_clock": _event_clock(result),
            # 播放欠载（复核项 E）：同一轮第一块音频之后缓冲不够一拍的累计时长。
            "playback": getattr(result, "playback", None),
            # 被取消的轮次与丢弃的音频秒数（与豆包同名同义）。取消只丢被取消那一轮。
            "cancels": getattr(result, "cancels", []),
            "discarded_after_cancel_s": getattr(result, "discarded_after_cancel_s", 0.0),
            # 每一轮首个非空音频 delta 的到达戳 `[{response_id, at_s, bytes}]`：把
            # 「`response.created` → 模型轨起振」拆成「生成到首包」与「音频自带的起音静音」。
            # 老产物没有这个键，读的人按 `None` 处理。
            "audio_onsets": getattr(result, "audio_onsets", None),
            # 产物归属：与 `cancels` 一起才能验收取消语义（见 GPT 同名字段）
            "out_turn": getattr(result, "out_turn", None),
            "pending_policy": _PENDING_POLICY,
            "pending_attribution": "response_id",
            "events": result.events, "session": session,
        }
        (case_dir / "run.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return meta
    finally:
        pcm_path.unlink(missing_ok=True)


def run_gemini_live(case_dir, *, model=None, voice=None, instructions=None, config=None,
                    flush_s=8.0, tick_ms=30, chunk_ms=20,
                    silence_duration_ms=500, frames=None, fps=2.0, keep_tail=False):
    """跑 Gemini 3.8 Live（Developer API，API key），落时间对齐的 `output.wav` 与 `run.json`。

    与 `run_gpt_realtime` 逐段对应，**只有三处不同**，都是协议事实（见 `docs/principles/PROTOCOL_FACTS.md` F31 起）：

    1. **上行不重采样**：本家输入就是 16 kHz，与仓库统一采样率一致（GPT 要插值到 24 kHz）；
    2. **没有 `interrupt_response` 旋钮**：打断由服务端决定，所以 `session` 里把这一项写成
       `None`——「该家没有这个旋钮」与「设成了关」必须分得开（`report.py` 的 SESSION_KEYS
       注释里正是这条理由）；
    3. **`has_commit: False`**：本家既没有 `commit` 也没有 `response.create`，
       唯一的邀请是 `clientContent(turnComplete=true)`。

    产物与另四家同形：`event_clock` / `playback` / `cancels` / `frames_deferred` 等键一个不少。
    """
    from agibot.providers.gemini import (
        DEFAULT_MODEL, DEFAULT_VOICE, as_credentials, run_duplex,
    )

    model = model or DEFAULT_MODEL
    voice = voice or DEFAULT_VOICE
    instructions = instructions if instructions is not None else DEFAULT_INSTRUCTIONS
    case_dir = Path(case_dir)
    pcm_path = case_dir / ".input_16k.pcm"
    decode_pcm16(case_dir / "input.wav", pcm_path, sample_rate=SAMPLE_RATE)
    try:
        pcm16 = pcm_path.read_bytes()
        frame_bytes = tuple(Path(frame).read_bytes() for frame in (frames or ()))
        timeline = FeedTimeline()
        result = asyncio.run(run_duplex(
            as_credentials(config), pcm16, model=model, voice=voice,
            instructions=instructions, tick_ms=tick_ms, chunk_ms=chunk_ms,
            flush_s=flush_s, silence_duration_ms=silence_duration_ms,
            frames=frame_bytes, fps=fps, keep_tail=keep_tail,
            feed_timeline=timeline,
        ))
        _write_aligned_wav(result.pcm, result.sample_rate, case_dir / "output.wav")
        timeline.write(case_dir / "feed_timeline.csv")
        session = session_fingerprint(
            model=model, voice=voice, instructions=instructions,
            silence_duration_ms=silence_duration_ms,
            # 本家没有这个开关；指纹里照记（`session_fingerprint` 的必填参数），
            # 下面 update 里再改成 None 表示「不可配」。
            interrupt_response=True, flush_s=flush_s,
            chunk_ms=chunk_ms, tick_ms=tick_ms, keep_tail=keep_tail,
            fps=fps if frame_bytes else None, frames_sent=result.frames_sent,
            frames_deferred=result.frames_deferred,
            output_sample_rate=result.sample_rate,
            event_clock=_event_clock(result))
        session.update({
            "provider": "google_gemini", "deployment": model,
            "input_sample_rate": SAMPLE_RATE,
            # 输入即协议采样率，没有上行重采样这一步
            "wire_input_sample_rate": INPUT_WIRE_RATE,
            "has_commit": False,
            # **None = 该家没有这个旋钮**（不是「设成了关」）
            "interrupt_response": None,
            # 本家两种口径的差别就在这一项：强制口径关自动 VAD（我方邀请），自主口径交给服务端
            "turn_detection": "server_vad",
        })
        meta = {
            "sut": "gemini_live",
            "model": model, "deployment": model, "voice": voice,
            "instructions": instructions, "text": result.text,
            "transcripts": result.transcripts,
            "user_transcripts": result.user_transcripts,
            "responses": result.responses,
            "input_duration_s": round(result.input_duration_s, 3),
            "output_duration_s": result.output_duration_s,
            "dropped_s": result.dropped_s,
            "frames_sent": result.frames_sent,
            "frames_deferred": result.frames_deferred,
            "time_aligned": True, "tail": result.tail,
            "event_clock": _event_clock(result),
            "playback": getattr(result, "playback", None),
            # 被打断的轮次与丢弃的音频秒数（与另四家同名同义）
            "cancels": getattr(result, "cancels", []),
            "discarded_after_cancel_s": getattr(result, "discarded_after_cancel_s", 0.0),
            # 每一轮首个非空音频 delta 的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）
            "audio_onsets": getattr(result, "audio_onsets", None),
            # 产物归属：与 `cancels` 一起才能验收取消语义（见 GPT 同名字段）
            "out_turn": getattr(result, "out_turn", None),
            "pending_policy": _PENDING_POLICY,
            "pending_attribution": "response_id",
            "events": result.events, "session": session,
        }
        (case_dir / "run.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return meta
    finally:
        pcm_path.unlink(missing_ok=True)


def _event_clock(result):
    """`run_duplex` 结果上的统一时钟摘要；老结果对象（或测试里的假件）没有这个字段。

    **不返回 `{}`**：`None` 说明这一批事件的可信度未知，与「已知是消费时刻」是两件事。
    """
    return getattr(result, "event_clock", None)


def session_fingerprint(*, model, voice, instructions, silence_duration_ms, interrupt_response,
                        flush_s, chunk_ms, tick_ms, keep_tail, fps, frames_sent,
                        frames_deferred, output_sample_rate, event_clock=None,
                        turn_detection="server_vad", eagerness=None):
    """会话配置的身份：换任何一项都会改变模型行为，必须能逐批对比。

    只记值、不记 api key。`fps` 在没给帧时是 `None`：`frames_sent=0` 既可能是"没给帧"也可能是
    "全压在生成窗口里"，只有配上 `fps` 与 `frames_deferred` 才读得出是哪一种。
    """
    return {
        "model": model,
        "voice": voice,
        # 取消时「只丢被取消那一轮」还是「全清 / 不清」：会改变 `output.wav`，必须进指纹
        "pending_policy": _PENDING_POLICY,
        "instructions_sha256": text_hash(instructions or ""),
        "instructions": instructions,
        "turn_detection": turn_detection,
        # 只有 gpt 的 semantic_vad 才有 eagerness；其余档位没有这个键，指纹不凭空多出一项
        **({"eagerness": eagerness} if eagerness else {}),
        "silence_duration_ms": silence_duration_ms,
        "interrupt_response": interrupt_response,
        "flush_s": flush_s,
        "chunk_ms": chunk_ms,
        "tick_ms": tick_ms,
        "output_sample_rate": output_sample_rate,
        "tail_policy": _tail_policy(keep_tail),
        "fps": fps,
        # 抽帧宽度上限（px）。**只在推了帧时记**（`fps` 非空）：纯音频的批没有画面，记一个
        # 宽度只会让它与带帧的批被判成「配置不同」。决定模型看到的清晰度，2026-11-26 从 640
        # 提到 1280；不进指纹的话，续跑旧目录会静默混用两种清晰度的产物。
        "frame_max_width": _frame_max_width(fps),
        "supports_video": True,
        "frames_sent": frames_sent,
        "frames_deferred": frames_deferred,
        # 事件时间戳的可信度声明：`arrival_source=on_event` 才是真实到达时刻。
        # 两次跑批的 `events[].at_s` 只有在这一项一致时才能互相比。
        "event_clock": event_clock,
        # 采样参数：我们从不显式传，这里记的是**模型默认值**（`source=model_default`）。
        # 换模型（3.5→3.8）时 temperature / top_p / repetition / presence 整组变了，
        # 输出风格的差异有一部分来自这里而不是模型能力。不认识的模型记 `None`（= 未知）。
        "sampling": _sampling(model),
    }


def _sampling(model):
    """模型默认采样参数（只记不传）。

    **不能进 `_RESUME_KEYS`**：它是模型的属性，不是本次配置的旋钮——进了续跑判据，
    任何一次「表里补了一个模型」都会把那批产物判成「配置变了」并触发一次计费重跑。
    """
    from agibot.workflows._shared.sampling import sampling

    return sampling(model)


#: 各家的默认模型号（与各自 `credentials.DEFAULT_MODEL` 同值）。续跑判据预判指纹时要用，
#: 但这里不能真去 import 四个 provider——判据是纯逻辑，import 会拖进 websockets。
DEFAULT_MODEL_BY_SUT = {
    "dashscope_duplex": "qwen3.8-omni-flash-realtime",
    "gpt_realtime": "GPT-Realtime-2.1",
    "moss_live": "moss-live-1.0",
    "doubao_duplex": "1.3.0.0",
    "gemini_live": "gemini-3.8-live",
}

#: 各家的默认音色（与各自 `credentials.DEFAULT_VOICE` 同值）。MOSS 没有 voice 旋钮。
#: **续跑判据必须用它**：`--voice` 不给时 provider 会填这个值并写进 run.json，判据若拿
#: CLI 的 `None` 去比，同一份配置会被判成「变了」——实测三家 545 份产物全部被拦。
DEFAULT_VOICE_BY_SUT = {
    "dashscope_duplex": "Tina",
    "gpt_realtime": "marin",
    "doubao_duplex": "zh_female_vv_jupiter_bigtts",
    "gemini_live": "Aoede",
}

#: 各家的推帧率上限。豆包超过 2 FPS 的帧会被网关静默丢弃，`run_doubao_duplex` 会先压到上限
#: 再写指纹——判据预判时也要压，否则 `--fps 5` 续跑会假拦。
FPS_CAP_BY_SUT = {"doubao_duplex": DOUBAO_MAX_FPS}

#: 各家可选的 VAD 类型（只列真有这个旋钮的）。语义档是**另一种判停机制**，不是调参：换了它，
#: `output.wav` 就不是旧配置产的，所以进指纹与续跑判据。`semantic_vad_ec` 是百炼 3.8 专属，gpt 没有。
VAD_TYPES_BY_SUT = {
    "dashscope_duplex": ("server_vad", "semantic_vad", "semantic_vad_ec"),
    "gpt_realtime": ("server_vad", "semantic_vad"),
}
EAGERNESS_LEVELS = ("low", "medium", "high", "auto")
#: 与 `providers/gpt_realtime.DEFAULT_EAGERNESS` 同值（官方默认，等价 medium）。这里不 import
#: provider：判据是纯逻辑，import 会拖进 websockets。
DEFAULT_EAGERNESS = "auto"


def validate_vad(kind, turn_detection=None, eagerness=None):
    """花钱之前拦下不成立的 VAD 组合：宁可报错，也不静默忽略。

    `None` = 没在 CLI 上指定，等价默认的 `server_vad`。`none` / `existing` 不连服务，不校验。
    moss / doubao / gemini 没有可配的 VAD 类型；`eagerness` 只在 gpt 的 `semantic_vad` 下有意义。
    """
    if kind not in SUT_DEFAULTS:
        return
    effective = turn_detection or "server_vad"
    allowed = VAD_TYPES_BY_SUT.get(kind)
    if allowed is None:
        if effective != "server_vad":
            raise ValueError(f"{kind} 没有可配的 VAD 类型（判停在服务端），"
                             f"不能用 --turn-detection {effective}")
    elif effective not in allowed:
        raise ValueError(f"{kind} 的 --turn-detection 只能是 {list(allowed)} 之一，"
                         f"收到 {effective!r}")
    if eagerness is not None:
        if kind != "gpt_realtime" or effective != "semantic_vad":
            raise ValueError("--eagerness 只在 gpt_realtime 且 --turn-detection semantic_vad 时有效")
        if eagerness not in EAGERNESS_LEVELS:
            raise ValueError(f"--eagerness 只能是 {list(EAGERNESS_LEVELS)} 之一，收到 {eagerness!r}")


#: 各家的默认旋钮。`run()` 把 CLI 的值下传到 `run_*` 时用的是同一份数字——
#: 续跑判据要预判「本次会产出什么样的指纹」，所以这两处必须同源。
#:
#: **2026-11-26 起四家统一 `chunk_ms=20`**（与豆包同档）。依据是探针
#: `output/chunk20_probe/`（四家 × `dq_003`/`dq_005_1` × 默认/20 ms，共 40 个 run）：
#: 协议层零拒绝，首响差异小于各家自身抖动（GPT 的 Mann-Whitney p=0.37/0.86）。
#: 它把服务端「块尾前视」从 100 ms 降到 20 ms。**旧批的分数与这一档不可混比**。
#:
#: **2026-11-27 起五家统一 `flush_s=8`**。omni / MOSS 原来 1 s，但两家都有「一轮生成
#: 明显长于输入」的场次，1 s 会在 `response.done` 之前关会话、那一轮落不了盘。统一到 8 s
#: 后五家的收尾观察窗口相同，`dropped_s` / 尾部诊断才有可比性。**`flush_s` 在
#: `_RESUME_KEYS` 里，改默认值会让旧产物在续跑时被判成不一致——必须开新 run 目录。**
SUT_DEFAULTS = {
    "dashscope_duplex": {"tick_ms": 30, "chunk_ms": 20, "flush_s": 8.0,
                         "silence_duration_ms": 500, "interrupt_response": True,
                         "turn_detection": "server_vad"},
    # `flush_s=8`：这一家一轮生成可达输入的 2–3 倍（实测 16 s 输入生成 36–46 s），
    # `flush_s=1` 会话关得太早，`response.done` 根本等不到（dq_003 实测缺失）。
    "gpt_realtime": {"tick_ms": 30, "chunk_ms": 20, "flush_s": 8.0,
                     "silence_duration_ms": 500, "interrupt_response": True,
                     "turn_detection": "server_vad",
                     # 没显式给 `--reasoning-effort` 时下发的是「什么都不发」，让服务端用它
                     # 自己那一档（当前是 `low`）。指纹里记 `provider_default` 而不是猜成
                     # `low`：猜了会在服务端换默认值之后仍显示「没变」。
                     "reasoning_effort": "provider_default"},
    # MOSS 一轮也可能在输入结束前才开始、之后继续说很久；1 s 收尾会丢整轮音频。
    "moss_live": {"tick_ms": 30, "chunk_ms": 20, "flush_s": 8.0},
    "doubao_duplex": {"tick_ms": 30, "chunk_ms": 20, "flush_s": 8.0,
                      # 2026-11-27 起 fdb 不发收尾 commit；进指纹是为了让旧的 True 产物
                      # 在续跑时被判成不一致，而不是静默混用两种判停口径。
                      "commit_after_input": False},
    # 与 GPT 同档的 `flush_s=8`：一轮生成可以远超输入长度，`flush_s=1` 会在
    # `response.done` 之前关会话，那一轮一个字节都落不了盘。
    # **不放 `interrupt_response`**：本家没有这个开关。`expected_session` 只在键存在时才比，
    # 所以续跑判据不会拿一个本家产不出来的字段去比。
    "gemini_live": {"tick_ms": 30, "chunk_ms": 20, "flush_s": 8.0,
                    "silence_duration_ms": 500},
}


def expected_session(kind, *, model=None, voice=None, instructions=None, keep_tail=False,
                     fps=None, tick_ms=None, chunk_ms=None, flush_s=None,
                     silence_duration_ms=None, interrupt_response=None, reasoning_effort=None,
                     turn_detection=None, eagerness=None):
    """本次配置**应当**产出的会话指纹（只含可比的键）。续跑判据拿它与盘上的 `run.json` 比。

    与 `session_fingerprint` 同一套默认值，但**不依赖一次真实跑批**——判据要在跑之前就问
    「这份旧产物还能不能用」。所以各家默认值抄在 `SUT_DEFAULTS` 里，改默认值时两处一起改。
    """
    defaults = SUT_DEFAULTS.get(kind)
    if defaults is None:
        return {}
    # 音色与帧率要按**provider 落地后的值**预判，不是 CLI 原值：provider 会填默认音色、
    # 豆包会把 fps 压到上限。拿 CLI 原值去比，同一份配置会被判成「变了」。
    cap = FPS_CAP_BY_SUT.get(kind)
    expected = {
        "model": model or DEFAULT_MODEL_BY_SUT.get(kind),
        "voice": voice or DEFAULT_VOICE_BY_SUT.get(kind),
        # `instructions_sha256` 必须进指纹：换了 prompt 数字就变（RUNBOOK 里写死的一条），
        # 不比它就等于允许「换提示词续用旧轨」。
        "instructions_sha256": text_hash(instructions or ""),
        "chunk_ms": chunk_ms if chunk_ms is not None else defaults.get("chunk_ms"),
        "tick_ms": tick_ms if tick_ms is not None else defaults.get("tick_ms"),
        "flush_s": flush_s if flush_s is not None else defaults.get("flush_s"),
        "tail_policy": _tail_policy(keep_tail),
        "pending_policy": _PENDING_POLICY,
        "fps": (min(fps, cap) if (fps is not None and cap is not None) else fps),
        "frame_max_width": _frame_max_width(fps),
    }
    if "silence_duration_ms" in defaults:
        expected["silence_duration_ms"] = (silence_duration_ms if silence_duration_ms is not None
                                           else defaults["silence_duration_ms"])
    if "interrupt_response" in defaults:
        expected["interrupt_response"] = (interrupt_response if interrupt_response is not None
                                          else defaults["interrupt_response"])
    if "reasoning_effort" in defaults:
        expected["reasoning_effort"] = (reasoning_effort if reasoning_effort is not None
                                        else defaults["reasoning_effort"])
    if "turn_detection" in defaults:
        # 旧产物的指纹里 turn_detection 一律是 server_vad，默认值与之同源，不会触发重跑。
        expected["turn_detection"] = (turn_detection if turn_detection is not None
                                      else defaults["turn_detection"])
        if kind == "gpt_realtime" and expected["turn_detection"] == "semantic_vad":
            expected["eagerness"] = eagerness or DEFAULT_EAGERNESS
    if "commit_after_input" in defaults:
        # 目前只有豆包有这个键，且 fdb 不开放 CLI 覆盖；默认值就是实际会产出的值。
        expected["commit_after_input"] = defaults["commit_after_input"]
    return expected


def run_moss_live(case_dir, *, model=None, instructions=None, config=None, flush_s=8.0,
                  tick_ms=30, chunk_ms=20, max_long_side=None,
                  frames=None, fps=1.0, keep_tail=False):
    """跑一次 `moss-live-1.0` 双工，落 `output.wav` + `run.json`。返回 run 元数据。

    与 `run_dashscope_duplex` 的三个差异，都来自实测（`scripts/diagnostics/probe_moss_live.py`）：

    1. **没有 `commit`**：模型自己判轮次。所以"输入放完就补静音"这一步是唯一的收口手段，
       `flush_s` 直接决定它有没有机会回答——给太短会把"它回答了"误判成"它没说话"。
    2. **下行音频约 1.3 倍速到达**：`run_duplex` 内部按 30 ms 写游标摊回时间轴，产物与
       `input.wav` 等长。不做这件事，延迟与重叠指标全部作废。
    3. **没有 voice 参数**：音色只能靠 `change_voice` 传 voice_id，FDB 的九个音频子集不关心
       音色，所以默认不动它。要换音色再补参数。

    `interrupts` 单独落盘：`response.interrupted` 带"被打断时已经说了什么"，那是
    `user_interruption` 子集最直接的证据，不该埋在 events 里让人自己挖。
    """
    from agibot.providers.moss import load_moss_credentials, run_duplex

    case_dir = Path(case_dir)
    pcm_path = case_dir / ".input_16k.pcm"
    decode_pcm16(case_dir / "input.wav", pcm_path, sample_rate=SAMPLE_RATE)
    pcm16 = pcm_path.read_bytes()

    timeline = FeedTimeline()
    result = asyncio.run(run_duplex(
        config or load_moss_credentials(), pcm16, model=model or "moss-live-1.0",
        instructions=instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
        tick_ms=tick_ms, chunk_ms=chunk_ms, flush_s=flush_s,
        max_long_side=max_long_side,
        # MOSS 无帧率上限（豆包才是 2 FPS 硬限），帧率按抽帧时记的那个值原样推
        frames=tuple(frames or ()), fps=fps, keep_tail=keep_tail,
        feed_timeline=timeline,
    ))

    _write_aligned_wav(result.pcm, result.sample_rate, case_dir / "output.wav")
    timeline.write(case_dir / "feed_timeline.csv")
    meta = {
        "sut": "moss_live",
        "model": model or "moss-live-1.0",
        "instructions": instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
        "text": result.text,
        "transcripts": result.transcripts,
        "user_transcripts": result.user_transcripts,
        "responses": result.responses,
        "interrupts": result.interrupts,
        "input_duration_s": round(result.input_duration_s, 3),
        "output_duration_s": result.output_duration_s,
        "dropped_s": result.dropped_s,
        # 推上去多少帧要如实记：`0` 与"这批素材本来没有帧"是两件事，报告里得能分开。
        # `frames_deferred` 这一家恒 0（推帧不看生成窗口），字段留着是为了四家产物同形。
        "frames_sent": result.frames_sent,
        "frames_deferred": result.frames_deferred,
        # barge-in 时按协议清掉的缓冲音频。它不是"模型说多了"，是"我们不该把它写进产物"，
        # 所以与 `dropped_s`（超出输入长度的截断）分开记，别混成一个数
        "discarded_after_stop_s": result.discarded_after_stop_s,
        # 每一轮首个非空音频帧的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）。
        # 本家下行是**二进制帧**、不带 `response_id`，归属按 `response.audio.started` 的 run_id。
        "audio_onsets": getattr(result, "audio_onsets", None),
        # 产物每一拍属于哪一轮：与 `interrupts` 一起才能验收「停话之后该轮不再出声」
        "out_turn": getattr(result, "out_turn", None),
        "pending_policy": _PENDING_POLICY,
        # 二进制帧不带 id，轮次键来自 `response.audio.started`；停话事件自带 `run_id`
        "pending_attribution": "run_id",
        # 时间对齐由写游标保证，与 dashscope_duplex 同义
        "time_aligned": True,
        "tail": result.tail,
        "event_clock": _event_clock(result),
        "playback": getattr(result, "playback", None),
        "events": result.events,
        "session": {"model": model or "moss-live-1.0", "tick_ms": tick_ms,
                    "chunk_ms": chunk_ms, "flush_s": flush_s,
                    "tail_policy": _tail_policy(keep_tail),
                    "pending_policy": _PENDING_POLICY,
                    # 取消时的缓冲口径：换策略会改变 output.wav，必须进指纹
                    "output_sample_rate": result.sample_rate,
                    # 推帧率必须进指纹：同一段素材换 fps 就是另一份输入。`fps` 是**我们请求**
                    # 的值，`video_interval_ms` 是服务端 `media.configured` 回执的生效值——
                    # 文档写明不支持时会自动改格式，两者不一致时只能信后一个
                    "fps": fps,
                    "frames_sent": result.frames_sent,
                    "frames_deferred": result.frames_deferred,
                    "video_interval_ms": (result.confirmed_video or {}).get("interval_ms"),
                    "instructions_sha256": text_hash(instructions or DEFAULT_INSTRUCTIONS),
                    "instructions": instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
                    "turn_detection": "server_implicit",
                    "has_commit": False,
                    "event_clock": _event_clock(result)},
    }
    (case_dir / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pcm_path.unlink(missing_ok=True)
    return meta


def run_doubao_duplex(case_dir, *, model=None, voice=None, instructions=None, config=None,
                      flush_s=8.0, tick_ms=30, chunk_ms=20, commit_after_input=None,
                      frames=None, fps=1.0, keep_tail=False):
    """跑一次豆包双工，落 `output.wav` + `run.json`。返回 run 元数据。

    与 `run_moss_live` 的四个差异，都来自实测（`scripts/diagnostics/probe_doubao_duplex.py`）：

    1. **有 `commit`，但 fdb 一律不发**（`commit_after_input` 默认 `False`）。
       它只封口、不要求回答，但会把判停锚到输入结束；场景线自主批 96 场里 64 场自己起轮，
       说明「必须 commit」只成立于那个探针设置（断流 + 带噪短片段），不是协议事实。
       要看打开后的差别（首响约 1.23 s → 0.76 s）只能显式传 `commit_after_input=True`，
       且必须开新 run 目录：这一项进了续跑指纹。
    2. **用户插话服务端会自己停（约 0.7 s）**，先发 `response.canceled` 再 `response.done`，
       所以 `user_interruption` 子集的停止时刻按事件算。口径写进 `session.explicit_cancel_signal`。
    3. **下行 24 kHz**，且成串到达（某秒内 8.4 s 内容），写游标同一套。
    4. **`voice` 是必填项**（MOSS 没有），换音色必须记进指纹。

    `flush_s` 默认 8 s：实测用户说完到 `output_audio.started` 约 0.8–1.2 s，但下行
    音频会成串到达，尾部窗口太短会把后半句裁掉。FDB 口径下产物仍裁到输入长度。

    **收尾 commit 默认不发**，与场景线的自主口径（`docs/implementations/scene_window_impl.md`）同一个理由：
    commit 是「轮到你了」的强制信号，另两家都没有。实测 fdb 正式批前 14 条：12 条豆包在
    输入里一轮都没起，输入结束时那次 commit 才逼出唯一一轮——它把整段输入当成一句话作答，
    那不是对本事件的及时回应。不 commit 时豆包仍会自己判停起轮（场景线自主批 96 场里
    64 场自己起过轮），在输入里不起轮就如实记成「没开口」。`keep_tail` 不再改变这一点，
    参数保留只是为了对照批能显式打开。
    """
    from agibot.providers.doubao import (
        DEFAULT_MODEL,
        DEFAULT_VOICE,
        check_model,
        load_doubao_credentials,
        run_duplex,
    )

    model = check_model(model or DEFAULT_MODEL)
    voice = voice or DEFAULT_VOICE
    if commit_after_input is None:
        # 一律不发：commit 会把判停锚到输入结束、还可能截断已在生成的回复；场景线自主批
        # 96 场里 64 场自己起轮，证明「必须 commit」只成立于那个探针设置（断流 + 带噪短
        # 片段）。要复现打开它的批次，显式传 True——这一项在续跑指纹里，不能用旧产物。
        commit_after_input = False
    frames = tuple(frames or ())
    fps_requested = fps
    if frames and fps > DOUBAO_MAX_FPS:
        # **2 FPS 是服务端硬限，超限帧会被网关静默丢弃**，而 `frames_sent` 记的是发送帧数，
        # 于是报告上"推了 5 fps 的帧"看起来完全正常。压到上限并把两个数都写进 run.json，
        # 读的人才能看出这一次实际是多少帧率。
        fps = DOUBAO_MAX_FPS

    case_dir = Path(case_dir)
    pcm_path = case_dir / ".input_16k.pcm"
    decode_pcm16(case_dir / "input.wav", pcm_path, sample_rate=SAMPLE_RATE)
    pcm16 = pcm_path.read_bytes()

    timeline = FeedTimeline()
    result = asyncio.run(run_duplex(
        config or load_doubao_credentials(), pcm16,
        model=model, voice=voice,
        instructions=instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
        tick_ms=tick_ms, chunk_ms=chunk_ms, flush_s=flush_s,
        commit_after_input=commit_after_input, frames=frames, fps=fps, keep_tail=keep_tail,
        feed_timeline=timeline,
    ))

    _write_aligned_wav(result.pcm, result.sample_rate, case_dir / "output.wav")
    timeline.write(case_dir / "feed_timeline.csv")
    meta = {
        "sut": "doubao_duplex",
        "model": model,
        "voice": voice,
        "instructions": instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
        "text": result.text,
        "transcripts": result.transcripts,
        "user_transcripts": result.user_transcripts,
        "segments": result.segments,
        "responses": result.responses,
        "cancels": result.cancels,
        "frames_sent": result.frames_sent,
        # 这一家推帧不看生成窗口，恒 0；字段留着是为了四家产物同形（见 moss 同上）
        "frames_deferred": result.frames_deferred,
        "input_duration_s": round(result.input_duration_s, 3),
        "output_duration_s": result.output_duration_s,
        "dropped_s": result.dropped_s,
        "discarded_after_cancel_s": result.discarded_after_cancel_s,
        # 每一轮首个非空音频块的到达戳 `[{response_id, at_s, bytes}]`（见 GPT 同名字段）。
        # 下行音频块**不带 `response_id`**，归属按 `output_audio.started` 开的那一段。
        "audio_onsets": getattr(result, "audio_onsets", None),
        # 产物每一拍属于哪一段：与 `cancels` 一起才能验收取消语义
        "out_turn": getattr(result, "out_turn", None),
        "pending_policy": _PENDING_POLICY,
        # 下行音频块不带 `response_id`（实测 462 次取消全无 id），归属只能按段序推
        "pending_attribution": "segment_order",
        "time_aligned": True,
        "tail": result.tail,
        "event_clock": _event_clock(result),
        "playback": getattr(result, "playback", None),
        "events": result.events,
        "session": {
            "model": model,
            "voice": voice,
            "tick_ms": tick_ms, "chunk_ms": chunk_ms, "flush_s": flush_s,
            "tail_policy": _tail_policy(keep_tail),
            "pending_policy": _PENDING_POLICY,
            # 取消时的缓冲口径：换策略会改变 output.wav，必须进指纹
            "output_sample_rate": result.sample_rate,
            "instructions_sha256": text_hash(instructions or DEFAULT_INSTRUCTIONS),
            "instructions": instructions if instructions is not None else DEFAULT_INSTRUCTIONS,
            "turn_detection": ("server_and_commit" if commit_after_input
                               else "server_vad"),
            "has_commit": True,
            "commit_after_input": commit_after_input,
            # 推帧率与帧数：`frames_sent=0` 既可能是"没开 --frames"也可能是"这批没画面"，
            # 只有配上 fps 才读得出来是哪一种
            "fps": fps,
            # 被服务端上限压过的批次要能看出来：`fps` 是实际用的，`fps_requested` 是这次
            # 跑批要的。两者不等时 `frames_sent` 记的是发送数，**不是被采纳的帧数**。
            "fps_requested": fps_requested,
            "fps_clamped": fps_requested != fps,
            # 下面三项不是开关，是这台被测系统的**能力事实**，与另几家并列陈述：
            # 会被用户插话打断（实测旧回复 0.7 s 内停住）、发显式 `response.canceled`、认视频帧
            "interrupts_on_speech": True,
            "explicit_cancel_signal": True,
            "supports_video": True,
            "frames_sent": result.frames_sent,
            "frames_deferred": result.frames_deferred,
            "event_clock": _event_clock(result),
        },
    }
    (case_dir / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pcm_path.unlink(missing_ok=True)
    return meta


def adopt_existing(case_dir, existing_root=None):
    """把已有的 `output.wav` 认成模型轨。

    找两处：样本目录自己的 `output.wav`，以及 `existing_root` 下的 `<subset>/<id>/output.wav`
    或 `<id>/output.wav`。后两种都收，因为上一次跑的 run 目录是前一种、而手工整理的数据包
    常常是后一种——**按样本 id 认文件，不按"哪次跑"认**。

    `time_aligned` 记 `None` 而不是 `True`：这份文件是别人产的，对齐方式无从得知。
    判据会把它带进产物，读报告的人据此决定要不要信延迟数字。
    """
    case_dir = Path(case_dir)
    candidates = [case_dir / "output.wav"]
    if existing_root:
        root = Path(existing_root)
        candidates.insert(0, root / case_dir.parent.name / case_dir.name / "output.wav")
        candidates.insert(0, root / case_dir.name / "output.wav")
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise FileNotFoundError(
            f"{case_dir} 没有 output.wav，也没有在 {existing_root} 下找到（试过 "
            + "、".join(str(path) for path in candidates) + "）")
    if source != case_dir / "output.wav":
        (case_dir / "output.wav").write_bytes(source.read_bytes())
    meta = {"sut": "existing", "source": str(source), "time_aligned": None,
            "input_duration_s": probe(case_dir / "input.wav").duration,
            "output_duration_s": probe(case_dir / "output.wav").duration}
    (case_dir / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta
