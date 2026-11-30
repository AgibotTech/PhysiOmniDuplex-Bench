"""驱动：把一场素材按真实时间推给被测系统，取回**它自己决定说的那句话**。

与 `perception_bench` 共用 `_shared/realtime_session/stream.py` 的逐拍循环，差别只在三处：

1. **不给任务指令**。感知评测每拍告诉它「回报你看到的画面」；这里整场只给一段中立的现场
   描述，说什么、说不说都由它自己定。指令文本三家逐字相同（`system_*.txt`），指纹里记
   `sha256`——**三家分数只有在它相同时才可比**。
2. **不要结构化输出**。`parse` 恒返回 None：这一条线只收自然语言，判的是「说得对不对」，
   不是「格式守没守」。豆包/MOSS 因此都不挂 `tools`，走它们的文本通道。
3. **三种邀请口径**（`window`）。`per_beat` 每拍到点 `commit` + `response.create`；
   `end_only` 整段只给一次机会；`autonomous` **任何时刻都不邀请**，是否起轮次完全由服务端
   VAD 判定。默认的逐拍口径里，**邀请本身就是一次「轮到你了」**，会抬高开口率——
   `end_only` / `autonomous` 是同一批素材的自发介入口径，三批必须分行读。
   `autonomous` 是 `window` 的取值而不是单独的 SUT：同一个 SUT 换一种驱动方式，
   见 `docs/implementations/scene_window_impl.md`。

`response.create()` **不带 instructions**（见 `_exchange` 的调用点）：我们的任务说明只在
会话开始给一次。逐拍再塞一句「现在该不该说话」就是把判断从被测系统手里拿走了。
"""

import asyncio
import json
import tempfile
import time
from pathlib import Path

from agibot.core.media.ffmpeg import decode_pcm16, probe
from agibot.workflows._shared.realtime_session import stream
from agibot.workflows._shared.realtime_session.session_factory import ALL, BOTH, STREAM_SUTS

#: 能选的全部取值（被测系统 + `none`）。`both` / `all` 是**跑批范围**，不是被测系统。
SUTS = (*STREAM_SUTS, "none")
WINDOWS = ("per_beat", "end_only", "autonomous")


def pcm16(wav_path):
    """wav → 裸 PCM16 单声道 16 kHz。经 ffmpeg 过一道，不按字节偏移切头部。"""
    with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        decode_pcm16(wav_path, tmp, sample_rate=stream.SAMPLE_RATE)
        return tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)


def frames_of(case_dir, fps, video=None):
    """按本次 `fps` 现抽帧。与全双工/感知两条线同一个函数，所以「模型看到的图」同源。

    `video` 给了就抽那一段（多片段 session 逐段抽），不给则抽 `input.mp4`。
    """
    from agibot.capabilities.simulation.fdb_case_pack import extract_frames

    video = Path(video) if video else Path(case_dir) / "input.mp4"
    if not video.is_file():
        return []
    return list(extract_frames(video, Path(case_dir) / "frames"
                               / (video.stem if video.name != "input.mp4" else "main"), fps))


def sequence_of(case_dir):
    """多片段 session 的播放计划（打包器写的 `sequence.json`）。没有就是单片段 case。"""
    path = Path(case_dir) / "sequence.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


#: 服务端 VAD 判到人声时，要不要取消正在生成的回复。
#:
#: **这一条线原来漏了它**（2026-11-27 查出来）：`session_factory.open_session` 的默认是
#: `False`，而这条线的 `open_session()` 从不传，于是 omni / gpt 一直走「客户端自己发取消」那条路。
#: `fdb` 与 `perceive` 都是 `True`，`docs/implementations/scene_window_impl.md` 也明写「由调用方打开」——只有场景线没开。
#:
#: 后果实测（`scene_full_20261127`，gpt）：`m2_social` 出现 51 次 `response_cancel_not_active`、
#: 11 次 `already has an active response`，后者直接让 3 场失败（`offensive_reminder_43/48/59`）；
#: `m1_proactive` 没有 cue 也有 12 次。omni 同样是 `False` 但 0 次，说明这一路抖动是 GPT 特有的。
#: 改成 `True` 后取消交给服务端，客户端不再重复发（`gpt_realtime_stream` 的
#: `if not self._interrupt_response` 会跳过），那种顺序错位就没有了。
DEFAULT_INTERRUPT_RESPONSE = True


def open_session(sut, *, model, system, beat_ms, fps, window="per_beat", truncation=None,
                 capture_audio=False, language_code="cmn"):
    """建会话。**四条分支在 `_shared/realtime_session/session_factory.py`** 收口。

    这一条线**不给任务指令、也不给 tools**：要的是自然语言——挂上工具它就会去调工具而不说话。
    所以 `instruction_channel` 恒为 `session`（指令只在会话开始时给一次）。

    `truncation` 只对 gpt_realtime 生效：多片段 session 的上下文能到 42k tokens，而 Azure
    在约 36k 后开始回 `too many tokens`。其它三家没有这个开关（传了也不下发）。

    `interrupt_response`：只对 omni / gpt 有；豆包 / MOSS / gemini 是服务端自己的行为，
    传了也不下发。取值见 `DEFAULT_INTERRUPT_RESPONSE` 的注释。
    """
    from agibot.workflows._shared.realtime_session.session_factory import open_session as _open

    return _open(sut, model=model, system=system, beat_ms=beat_ms, fps=fps,
                 autonomous=window == "autonomous", truncation=truncation,
                 interrupt_response=DEFAULT_INTERRUPT_RESPONSE,
                 capture_audio=capture_audio)


def vad_of(session):
    """Azure 自主口径的服务端 VAD 参数进指纹。

    **同名不同义**：同样是 `threshold=0.5`，同一段素材在本家不一定被判成人声（实测
    `active_social_01`：0.5 下一拍都不判、0.3 下判出 1 轮）。阈值不进指纹，两批「开口率」
    就没法判断差的是模型还是检测灵敏度。
    """
    return {"vad_threshold": getattr(session, "vad_threshold", None),
            "silence_duration_ms": getattr(session, "silence_duration_ms", None)}


def wait_s_for(sut, beat_ms, window="per_beat"):
    """`read_response` 的上限。

    这一条线上**"不说话"是合法结果**，所以等待必须短：omni 被 `response.create` 强制回答，
    3 s 足够；豆包由服务端 VAD 决定起不起轮次，等太久会把后面几拍的音频灌进这一拍（感知
    那条线实测 60 s 时第 2 拍吃了 12 帧）；MOSS 只排空队列，给一拍就够。

    `autonomous` 下各家都只排空队列（跨拍的长回复靠后台泵持续收，不靠这里的上限撑出来），
    给一个与 MOSS 同量级的短值，避免一拍卡在没有事件时空等。

    **Gemini 的 `read_response` 会读到 `response.done` 再收一段转写尾巴**
    （`gemini_stream.TEXT_TAIL_QUIET_S`），所以它的上限要比豆包再宽一点——但那一段由
    驱动层自己限时，这里给的是「等不到 done 就故障」的兜底，不是拍节奏。
    """
    if sut == "moss_live" or window == "autonomous":
        return max(1.0, beat_ms / 1000.0)
    if sut == "doubao_duplex":
        return max(3.0, beat_ms / 1000.0 * 1.5)
    if sut == "gemini_live":
        return max(12.0, beat_ms / 1000.0 * 2.0)
    return max(6.0, beat_ms / 1000.0 * 2.0)


def _no_json(text, tool_calls=None):
    """`parse` 端口。本任务不要结构化输出，所以恒 None。"""
    return None


SETTLE_POLICY = "turn_end(max_s=30,pending_s=3,quiet_ms=700)"

#: 模式 2 专用：cue 放完之后，**还没见到任何回应**时额外等多久。
#:
#: 2026-11-27 查出来的一条真实丢数据路径：原口径下收口只看 `quiet_ms=700` / `pending_s=3`，
#: 实测 omni / gpt 在 cue 结束 **0.7 s** 就关会话（`quiet_ms` 到点），gemini / moss 约 3.2–3.7 s。
#: 而 cue 本身长 2.48 s，模型完全可能听完再组织语言——晚于窗口的那段回应**不留任何痕迹**，
#: 事后只能读成「它没回答」（判分记 `no_reply`）。
#:
#: 5 s 是「提示音 2.48 s + 一小段思考」的保守估值。它只在模式 2 生效，且**一见到生成就开始
#: 正常收尾**，所以代价只落在真正不开口的场次上（每场多等至多 5 s）。
CUE_FIRST_RESPONSE_S = 5.0

#: 逐段投放时，**判「这一段它说了什么」之前**再多等它起轮的宽限（秒）。
#:
#: 段末的 `_settle` 只看 `quiet_ms` / `pending_s`：还没起轮（没有 `response.created`）时，
#: 它会在下一秒就把这个窗口关掉，读到空串。而 gemini / gpt 的回复常常晚于这个窗口——
#: 原先只有**整场最后**那次 settle 会把迟到的文本补进 `reply_text`，那时循环早就因为
#: 「T 没说话」退出了。结果是 T 明明问了全部必问字段，却被判 0 分：2026-11-29 全量批实测
#: gemini 10/50、gpt 6/43、doubao 1/50 踩到，另两家 0。
#:
#: 这一档只用在「这一段**确实一个字都没有**」的时候，一见到生成就开始正常收尾，所以代价
#: 只落在真正不开口的段上（每段至多再多等这么多秒）。
ARRIVAL_GRACE_S = 5.0


def settle_policy_for(cue_mode):
    """这一档口径的收口策略字符串。**模式 2 多一项**，所以它必须进指纹。"""
    if cue_mode == "audio":
        return f"{SETTLE_POLICY[:-1]},first_response_s={CUE_FIRST_RESPONSE_S:g})"
    return SETTLE_POLICY

#: 问询口径的提示音。**默认位置**，可用 `--cue` 覆盖。
#: 规格见 `media/MANIFEST.md` 的 `prompt_cue` 段：16 kHz mono PCM16、2.48 s、
#: 内容 0.18–1.54 s、首尾各留静音（VAD 需要明确起点，收尾窗口需要判定空间）。
DEFAULT_CUE = "media/prompt_cue/now_your_turn_16k.wav"
#: 预设指令服务的**末段语音**：整场跑完再投一句「总结下整个会话你需要实现哪些需求」。
#:
#: 它是**用户说的下一句话**，不是 cue 那种「我方提示轮到你」——两者语义不同，所以不复用
#: `cue_mode`：那条路会让裁判把「沉默」读成「被问了也没答」（`judge._cued`），而这里要读的是
#: 「问它总结，它总得出什么」。机制相同（都拼在素材后面走同一条 16 kHz 上行链路），语义各自独立。
DEFAULT_SUMMARY_CUE = "media/prompt_cue/preset_summary_16k.wav"
#: 能选的问询方式。`none` = 不投（模式 1）；`audio` = 末尾投一段语音（模式 2）。
#:
#: **为什么只有语音、没有 `instructions`**：四家的文本指令通道不一致——豆包没有
#: `response.create`，MOSS 连注入用户文本的能力都没有（`response.call_ids` 必填、
#: `conversation.item.create` 只收 `function_call_output`）。语音走 `push_audio` 是四家
#: 共用的同一条 16 kHz PCM16 上行链路，**只有它能让四家的条件真正对齐**。
#: 见 `docs/implementations/proactive_service.md` §2。
CUE_MODES = ("none", "audio")

#: 段与段之间的收尾口径。
#:
#: - `barge_in`：固定 3 s + 静默即收，**不等它说完**。为保留打断定的——后面还有用户语音要放，
#:   等它说完会推迟下一段。测打断、测连续性用它。
#: - `complete`：等到这一轮结束（`turn_end`，上限 30 s）。逐段判分要读完整回复，用半句判
#:   会把「它说完了」误判成「它没说完」。
#:
#: **必须进指纹**：两种口径下的逐段回复不是同一个量，混在一批里再也分不开。
SEGMENT_SETTLES = ("barge_in", "complete")
DEFAULT_SEGMENT_SETTLE = "complete"

#: **可重试**的瞬态失败：配额/限流（DashScope 的 `1007 Allocated quota exceeded`）、
#: 连接被重置、DNS 与超时、异常断连。
#:
#: 2026-11-27 批实测：omni 的 `m2_social` 有约一半场次在建连阶段被 `1007` 拒绝，
#: 成功与失败交替出现（最长连续失败 7 场，之后又能成功），**重试就能过**。
#: 同一批里 fnслуч休眠造成的 `gaierror` / `TimeoutError` / `1006` 也是这一类。
_RETRY_HINTS = ("Allocated quota exceeded", "quota exceeded", "rate limit",
                "RateLimit", "too many requests", "ConnectionReset",
                "Connect call failed", "TimeoutError", "gaierror",
                "unreachable", "1006", "ABNORMAL_CLOSURE")
#: **不重试**：确定性失败。重试只是把同一条错再犯一遍，还把这一场的时间赔进去。
#: `1009 Max frame length` 是网关的帧上限（换不了素材就永远失败），鉴权错同理。
_NO_RETRY_HINTS = ("Max frame length", "1009", "AuthenticationError",
                   "invalid_api_key", "Incorrect API key", "401", "403")

#: 首次重试前的等待；第 n 次重试等 `n × 这个值`（线性退避，比指数好估时间）。
#: 20 s 是为了避开 DashScope 的分钟级窗口——它的限流按分钟恢复。
DEFAULT_RETRY_BACKOFF_S = 20.0


def transient_error(exc):
    """这个异常**再跑一次**有没有意义。

    **先判不可重试**：`1009` 的报错文本里同时出现 `1007` 那类字样的可能性不为零，
    而那是网关帧上限、与配额无关；顺序反过来会把确定性失败重试两遍。
    """
    text = f"{type(exc).__name__}: {exc}"
    if any(hint in text for hint in _NO_RETRY_HINTS):
        return False
    return any(hint in text for hint in _RETRY_HINTS)


def _wav_pcm(path, *, what):
    """wav → 裸 PCM16 16 kHz。与素材同一条解码路径（`decode_pcm16`），不手剥 wav 头。

    文件不存在时**抛错而不是静默跳过**：静默跳过会让一批带着提示音的跑批变成没带，
    而两种批次的分数在产物里长得一模一样。
    """
    from agibot.core.paths import resolve_path

    source = Path(resolve_path(str(path)))
    if not source.is_file():
        raise FileNotFoundError(
            f"{what}不存在：{source}。静默跳过会让两种批次在产物里分不开；"
            f"见 media/MANIFEST.md 的 prompt_cue 段。")
    with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        decode_pcm16(source, tmp, sample_rate=stream.SAMPLE_RATE)
        return tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)


def cue_pcm(path=None):
    """读提示音 → 裸 PCM16 16 kHz。规格与来源见 `media/MANIFEST.md` 的 `prompt_cue` 段。"""
    return _wav_pcm(path or DEFAULT_CUE, what="提示音")


def summary_pcm(path=None):
    """读末段总结语音 → 裸 PCM16 16 kHz。"""
    return _wav_pcm(path or DEFAULT_SUMMARY_CUE, what="总结语音")


def fingerprint(*, model, system, beat_ms, chunk_ms, fps, window, channel,
                cue_mode="none", cue=None, summary_cue=False,
                segment_settle=DEFAULT_SEGMENT_SETTLE, gate="rule"):
    """会话指纹。**任何一项变了，这一批与上一批就不能并列读**。

    `turn_detection` 记的是「谁在决定起不起轮次」：`autonomous` 是服务端 VAD，
    `per_beat` 是我方每拍 commit，`end_only` 是整段放完才 commit 一次。

    `summary_cue`：`False`（默认）= 这场不做总结；给路径 = 末尾投那一份语音。**没有「用默认
    那份」这层省略**——省略会让「没投」与「投了默认那份」在指纹里长得一样，而那正是两道题。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
    from agibot.core.io_utils import text_hash
    from agibot.workflows._shared.sampling import sampling

    turn_detection = {"autonomous": "server_vad", "per_beat": "manual_commit"}.get(
        window, "end_only")
    return {
        "model": model,
        "instructions": system,
        "instructions_sha256": text_hash(system or ""),
        "instruction_channel": channel,
        "invitation_mode": window,
        "beat_ms": beat_ms,
        "chunk_ms": chunk_ms,
        "fps": fps,
        # 抽帧宽度上限（px）。**它决定模型看到的画面清晰度**，与 `fps` 同级：2026-11-26
        # 从 640 提到 1280 之后，续跑旧目录会静默混用两种清晰度的产物——抽帧缓存的指纹
        # 含它，但会话指纹原来不含，两层对不上。
        "frame_max_width": DEFAULT_FRAMES_MAX_WIDTH,
        "turn_detection": turn_detection,
        "tools": None,
        # 采样参数：我们从不显式传，记的是**模型默认值**（见 `_shared/sampling.py`）。
        # 换模型（3.5→3.8）时这一组整组变了，输出风格差异有一部分来自这里。
        "sampling": sampling(model),
        # 收尾口径：等到这一轮的结束事件（2026-11-18 起）；之前是固定 3 s 上限，长回复会被截断。
        # **模式 2 多一项 `first_response_s`**（cue 之后等第一段回应的宽限），所以按 cue_mode 取。
        "settle_policy": settle_policy_for(cue_mode),
        # 「这一段还没开口时等它起轮」的宽限（2026-11-29）。它改的是**判定点什么时候读文本**，
        # 不是收口等多久：加它之前回复晚到就被读成空串、判 0 分。两批指纹相同就等于允许把
        # 「旧口径的沉默」与「新口径问到了」当同一件事并列读，所以必须进指纹。
        "arrival_grace_s": ARRIVAL_GRACE_S,
        # 问询口径：`none` = 模式 1（不投），`audio` = 模式 2（末尾投一段语音）。
        # **必须进指纹**：两种模式的分数回答的是两个不同的问题（自主开口率 vs 条件正确率），
        # 靠 `invitation_mode` 分不开——模式 2 也可能用 `end_only`，模式 1 也可能用它做对照。
        "cue_mode": cue_mode,
        # 提示音的 sha256：四家、两模式、多批次共用同一份文件，换文件等于换了题面。
        "cue_sha256": _cue_sha256(cue) if cue_mode == "audio" else None,
        # 预设指令的末段总结语音与段间收口口径。**三者都必须进指纹**：
        # - 有/没有这句语音，判的是两道题（「它自己会不会总结」vs「被问了总结得怎么样」）；
        # - 换文件等于换题面；
        # - `barge_in` 收的是半句、`complete` 收的是整轮，逐段分数不是同一个量。
        "summary_cue_sha256": _cue_sha256(summary_cue) if summary_cue else None,
        "segment_settle": segment_settle,
        # 分支决策方式：`rule` 可复现、`model` 每次可能不同。**必须进指纹**——同一份素材
        # 两次跑的播放路径不同，逐段分数就没法并列读。
        "gate": gate,
        # 打断口径：服务端 VAD 判到人声时取消不取消正在生成的回复（只对 omni / gpt 生效）。
        # **必须进指纹**：`False` 下是我方发取消、`True` 下是服务端发，两条路的失败模式不同
        # （`False` 会撞 `already has an active response`，实测弄挂过场次）。不进指纹就会
        # 让两批产物长得一模一样、却在读「打断了多少」时对不上。
        "interrupt_response": DEFAULT_INTERRUPT_RESPONSE,
    }


def _cue_sha256(path=None):
    """提示音文件的 sha256。哈希的是**文件字节**，与 `instructions_sha256` 哈希字符串同一条纪律：
    用的是哪一份就记哪一份，不做规范化。"""
    import hashlib

    from agibot.core.paths import resolve_path

    source = Path(resolve_path(str(path or DEFAULT_CUE)))
    if not source.is_file():
        return None
    return "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()


async def run_case(case, out_dir, *, sut, model, system, beat_ms, chunk_ms, fps, window,
                   cue_mode="none", cue=None, summary_cue=False,
                   segment_settle=DEFAULT_SEGMENT_SETTLE, max_rounds=None, gate="rule",
                   gate_model=None, capture_audio=False, language_code="cmn"):
    """跑一场。返回 `(state, final, fingerprint)`。单片段 case 走这里。

    多片段 session（`sequence.json`）走 `run_sequence_case`：那一类要在段与段之间读一次
    它说的话再决定下一段，不能一段流到底。

    `cue_mode="audio"`（模式 2）时素材放完再投一段提示音，见 `_one_pass`。

    **预设指令服务（多片段 session）另有四个旋钮**，其余任务传默认值即可：
    `summary_cue`（末尾那句「总结一下」的语音，`False` = 不投）、`segment_settle`
    （段间收口口径）、`max_rounds`（追问轮上限）、`gate` / `gate_model`（分支决策用规则
    还是模型）。
    """
    if sequence_of(case["case_dir"]):
        return await run_sequence_case(
            case, out_dir, sut=sut, model=model, system=system, beat_ms=beat_ms,
            chunk_ms=chunk_ms, fps=fps, window=window, summary_cue=summary_cue,
            segment_settle=segment_settle, max_rounds=max_rounds, gate=gate,
            gate_model=gate_model, cue_mode=cue_mode)
    case_dir = Path(case["case_dir"])
    pcm = pcm16(case_dir / "input.wav")
    duration_s = probe(case_dir / "input.wav").duration
    frames = frames_of(case_dir, fps)
    session, channel = open_session(sut, model=model, system=system,
                                    beat_ms=beat_ms, fps=fps, window=window,
                                    capture_audio=capture_audio, language_code=language_code)
    # `pause_feed` 只对豆包与 gemini 开：收口期间继续推真实音频，服务端会把它当成「用户又开口」，
    # 把自己刚起的轮次取消掉。omni 逐拍强制问答，暂停反而打乱它的拍节奏。
    # Gemini 与豆包同源：它也会把「收口期间继续推来的音频」当成用户又开口，把刚起的轮次
    # `interrupted` 掉（实测一轮只说了 0.3 s 就被下一拍音频打断）。
    pause_on_settle = sut in ("doubao_duplex", "gemini_live")
    settle_text = ""
    async with session:
        state = await _one_pass(
            session, case_id=case["case_id"], media=case_dir / "input.wav", pcm=pcm,
            frames=frames, duration_s=duration_s, sut=sut, beat_ms=beat_ms,
            chunk_ms=chunk_ms, fps=fps, window=window, pause_feed=pause_on_settle,
            cue_mode=cue_mode, cue=cue)
        settle = getattr(session, "settle", None)
        # 打断记录落盘（omni / gpt 才有）。**这是「打断口径真的是 True」的产物证据**：
        # 指纹只能证明我们传了这个值，`interrupts` 才能证明服务端那次取消真的发生了、
        # 而且没撞上 `already has an active response`。其它三家没有这个属性，不写文件。
        interrupts = getattr(session, "interrupts", None)
        if interrupts is not None:
            from agibot.core.io_utils import dumps_json as _dumps_json

            # **目录要自己建**：`driver.run` 建 `case_out` 是在 `run_case` 返回之后，
            # 不是之前。2026-11-27 第一次写这里时假设它已存在，结果每一场都在最后一步
            # 抛 `FileNotFoundError`——整批 348 场全部失败，钱花了、产物一个没有。
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            (Path(out_dir) / "interrupts.json").write_text(
                _dumps_json({"case_id": case["case_id"], "count": len(interrupts),
                             "items": list(interrupts)}), encoding="utf-8")
        if settle is not None:
            settle_text, settle_continuation = await _settle(session, settle, window, chunk_ms)
            settle_text = (settle_text or "").strip()
        else:
            settle_continuation = False
    final = not state.feed_error
    stream.write_beats(state, out_dir, final=final)
    from agibot.core.raw_events import write_raw_events

    write_raw_events(getattr(session, "raw_events", None), out_dir)
    if capture_audio:
        from agibot.core.raw_events import write_reply_audio

        write_reply_audio(getattr(session, "audio_tap", None), out_dir)
        # 按响应切段并配文字（读刚落盘的产物，不调模型）；切不出来不影响整场产物
        try:
            from agibot.workflows.scene_response_bench.reply_audio import split_reply_audio

            split_reply_audio(out_dir, sut)
        except Exception as exc:  # noqa: BLE001
            print(f"  reply_audio 切分失败（整段 wav 仍在）：{type(exc).__name__}: {exc}")
    if settle_text or getattr(session, "last_settle", None):
        from agibot.core.io_utils import dumps_json

        (Path(out_dir) / "settle.json").write_text(
            dumps_json({"text": settle_text, "continuation": settle_continuation,
                        "window": getattr(session, "last_settle", None),
                        "note": "素材放完之后继续收到的那半句；不并进 beats，"
                                "由 replies_of 接在整场回复后面"}),
            encoding="utf-8")
    mark = fingerprint(model=session.model, system=system, beat_ms=beat_ms,
                       chunk_ms=chunk_ms, fps=fps, window=window, channel=channel,
                       cue_mode=cue_mode, cue=cue, summary_cue=summary_cue,
                       segment_settle=segment_settle, gate=gate)
    # 只在开了时写：没开的批次指纹与旧产物逐键相同，续跑核对不受影响
    if capture_audio:
        mark["reply_audio"] = True
    # Gemini 的语言口径会改变输出语音与输入识别；其它家不认这个旋钮，不写（写了反而像生效了）
    if sut == "gemini_live":
        mark["language_code"] = language_code
    if sut == "doubao_duplex":
        mark["stale_events_dropped"] = getattr(session, "stale_dropped", None)
    if sut in ("gpt_realtime", "gemini_live"):
        # Gemini 也有 `silence_duration_ms`（进 setup 的 VAD 配置）；`vad_threshold` 它没有，
        # `vad_of` 取到 `None`——**`None` 表示「该家没有这个旋钮」**，不是「设成了默认值」。
        mark.update(vad_of(session))
    return state, final, mark


#: 段与段之间的收尾沿用旧口径：固定 3 s + 静默即收，**不等它说完**。后面还有用户语音要放，
#: 等它说完会推迟下一段、把本该发生的打断抹掉；没说完的部分在下一段的拍里继续收到。
BETWEEN_SEGMENTS = {"wait_s": 3.0, "until_turn_end": False}


async def _settle(session, settle, window, chunk_ms, first_response_s=None, **settle_kwargs):
    """素材放完之后的收尾读取。`autonomous` 下同时按真实节奏继续推静音（理由见
    `stream.settle_with_silence`）。另两种口径下收尾由我方 commit 触发，不推，历史口径不变。
    默认等到这一轮说完（只用在**整场最后**）；段间传 `BETWEEN_SEGMENTS`。

    `first_response_s` 是「等它起轮」的宽限：cue 之后（模式 2）给 `CUE_FIRST_RESPONSE_S`，
    逐段投放、这一段还没开口时给 `ARRIVAL_GRACE_S`。等到了立刻正常收尾，等不到才在宽限
    用尽后收；**它只推迟收口，不改变收口本身等不等说完**（那由 `settle_kwargs` 决定）。
    """
    return await stream.settle_with_silence(session, settle=settle, chunk_ms=chunk_ms,
                                            push_silence=window == "autonomous",
                                            first_response_s=first_response_s,
                                            **settle_kwargs)


def _absorb_tail(entry, tail, continuity):
    """把一次收口拿到的文本并进这条 entry 的回复里。返回**是否真的有新文本**。

    `continuity` 为真时并进最后一段（同一次发言被收尾窗口切开了），否则另起一段。
    """
    tail = (tail or "").strip()
    if not tail:
        return False
    parts = entry.get("reply_parts") or []
    if continuity and parts:
        parts[-1] += tail
    else:
        parts.append(tail)
    entry["reply_parts"] = parts
    entry["reply_text"] = "\n".join(parts)
    return True


async def _wait_pending_reply(session, entries, spoken_parts, settle, window, chunk_ms,
                              settle_kwargs=None):
    """**判「这一段说了什么」之前**，先确认文本真的到手；没到就再等一次。

    起因（2026-11-29）：段末那次 `_settle` 在还没起轮时立刻返回空串，gemini / gpt 的
    回复却常常晚于这个窗口。原先只有**整场最后**那次 settle 会把迟到的文本补进
    `reply_text`——那时循环早已因为「T 没说话」退出。实测 gemini 10/50、gpt 6/43 因此
    被判 `t_failed` 0 分，而 T 其实把必问字段全问了。

    所以判定点要跟着「文本什么时候到」走，而不是跟着「素材什么时候放完」走：这一段为空时
    再收一次口，并给 `ARRIVAL_GRACE_S` 的起轮宽限（一见到生成就正常收尾）。返回 True
    表示这次补收到了文本。

    `settle_kwargs` 沿用这一场的口径（`barge_in` 传 `BETWEEN_SEGMENTS`）：这一层只补
    「起轮」的宽限，**不改变收口本身等不等说完**，否则 `barge_in` 的打断语义会被悄悄换掉。
    """
    if settle is None:
        return False
    played = [entry for entry in entries or () if entry.get("id") is not None]
    if not played:
        return False
    last = played[-1]
    if (last.get("reply_text") or "").strip():
        return False
    tail, continuity = await _settle(session, settle, window, chunk_ms,
                                     first_response_s=ARRIVAL_GRACE_S,
                                     **(settle_kwargs or {}))
    if not _absorb_tail(last, tail, continuity):
        return False
    last["late_settle_text"] = (tail or "").strip()
    # `spoken_parts` 与「投放过的段」一一对应（每次 `play()` 各添一条），把这一段的
    # 补收文本同步过去，后面的门控与整场回复才看得到。
    index = len(played) - 1
    if index < len(spoken_parts):
        spoken_parts[index] = last["reply_text"]
    return True


async def _one_pass(session, *, case_id, media, pcm, frames, duration_s, sut, beat_ms,
                    chunk_ms, fps, window, pause_feed, cue_mode="none", cue=None):
    """推一段素材、收一次口。多片段 session 每一段都调它一次（**同一个 session**）。

    `cue_mode="audio"`（模式 2）时**把提示音接在素材后面**，与素材走同一条投喂循环：
    它因此是「用户在第 N 秒说的一句话」，四家听到的是同一段字节，VAD 看到的是同一件事。

    **为什么拼进 pcm 而不是另起一次 push**：另起一次就得自己算时刻、自己插帧、
    自己处理与 `end_only` 收口的先后。拼进 pcm 之后 `duration_ms` 自然延长，
    `output_at_ms` 天然是「提示音之后的第几毫秒」——那正是模式 2 唯一有意义的时间轴。

    末段总结语音走的是另一条路（`play_summary`）：它把那段 wav 当作**素材本身**传进来
    （`pcm=` 就是那段语音），而不是追加在别的东西后面。
    """
    cue_pcm_bytes = b""
    if cue_mode == "audio":
        cue_pcm_bytes = cue_pcm(cue)
        pcm = pcm + cue_pcm_bytes
        duration_s = duration_s + len(cue_pcm_bytes) / 2 / stream.SAMPLE_RATE
    state = await stream.run_stream(
        case_id=case_id, pcm=pcm, frames=frames,
        duration_ms=int(round(duration_s * 1000)), session=session,
        # `instructions=None`：任务说明只在会话开始给过一次（见模块头第 1 条）
        instructions=None, parse=_no_json, beat_ms=beat_ms, chunk_ms=chunk_ms,
        fps=fps, wait_s=wait_s_for(sut, beat_ms, window),
        pause_feed=pause_feed and window == "per_beat", force_turn=False,
        window=window)
    state.cue_bytes = len(cue_pcm_bytes)
    return state


def _write_segment_timeline(state, out_dir, label):
    """多片段会话：每段的「墙钟 ↔ 素材时刻」单独落一份 `feed_timeline/seg_<label>.csv`。

    **为什么不合并成一张**：序列案例的每一段都是独立的一次 `run_stream`，**素材时间从 0
    重新开始**；整场的 `beats.jsonl` 是靠 `offset_ms` 累加拼出来的。合并成一张表就得在表里
    再塞一列段号、还得让读的人自己加偏移。分文件则段边界天然保留，与 `plan.json` 的
    `order` 一一对应（末段总结用 `S`）——而 preset 的 gate 决策正是按段做的。

    这一段的音频为空（或没推成功）时静默跳过：没有时间轴可以记。
    """
    rows = getattr(state, "feed_timeline", None)
    if not rows:
        return None
    from agibot.providers.feed_timeline import write_feed_timeline

    return write_feed_timeline(rows, Path(out_dir) / "feed_timeline" / f"seg_{label}.csv")


async def run_sequence_case(case, out_dir, *, sut, model, system, beat_ms, chunk_ms, fps,
                            window, summary_cue=False,
                            segment_settle=DEFAULT_SEGMENT_SETTLE, max_rounds=None,
                            gate="rule", gate_model=None, cue_mode="none"):
    """多片段 session：**一个会话、逐段投放、段间读一次它说的话再决定下一段**。

    决策规则全部在 `sequence.next_clip`（纯函数），这里只负责「放一段 → 收文本 → 问下一段」。
    每一段的判定与它那句回复都落进 `plan.json`，所以「为什么放了这一段」是可复核的。

    整场的回复是**逐段累加**的：裁判看到的是一整场对话，而不是每一段各判一次。

    ## 四个旋钮（都进指纹，换一个这批就不能与上一批并列读）

    - `segment_settle`：`barge_in`（3 s 静默即收，留打断）/ `complete`（等它说完）。
      逐段判分要读完整回复，默认 `complete`。
    - `summary_cue`：整场最后投一句「总结一下」，给路径即开；`False` = 不投。
    - `max_rounds`：追问轮上限；不给用 `sequence.MAX_ROUNDS`。
    - `gate`：`rule`（关键词纯函数）/ `model`（`preset_branch_gate` 能力）。模型版每段一次调用，
      非法输出回落规则并在 `plan.json` 记 `fallback`。
    """
    from agibot.core.io_utils import dumps_json
    from agibot.workflows.scene_response_bench import sequence as seq_mod

    case_dir = Path(case["case_dir"])
    plan = sequence_of(case_dir)
    clips = seq_mod.clips_of(plan)
    # `_cases()` 把 `annotation.json` 摊平在 case 字典的顶层，所以这里直接用它当标注：
    # `required_fields` / `waiting_area` 就是按这两个键找的。
    annotation = case
    session, channel = open_session(sut, model=model, system=system,
                                    beat_ms=beat_ms, fps=fps, window=window,
                                    truncation=_truncation_for(sut))
    # 与单片段那条路同一个判据（见 `run_case` 里的注释）
    pause_on_settle = sut in ("doubao_duplex", "gemini_live")
    entries, all_beats = [], []
    offset_ms, cursor_s = 0, 0.0
    played, answered = set(), set()
    spoken_parts = []
    feed_error = None
    settle_kwargs = (BETWEEN_SEGMENTS if segment_settle == "barge_in"
                     else {})
    gate_task = _gate_task(gate, gate_model)

    async def play(group, reason, *, gate_meta=None):
        """投放**一组**片段、收一次口。

        `group` 通常是单段；开场指令被切成 part1/part2 时是那几段一起——源数据的 gate
        写的是「按 part1 → part2 连续播放，不在 part 之间重置会话」，所以它们是**一条指令
        的两截**，不是两轮对话。分成两次投放会让模型在第一截说完时就应一句、第二截再应一遍
        （2026-11-25 回归批：40 场次里多出 18 次本不该存在的回复）。

        合并方式是把几段的 pcm 与帧**首尾相接**，一次推进同一个会话——对被测系统而言
        与「一条更长的素材」完全等价，它听到的是连续的一段话，中间没有收口。
        """
        nonlocal offset_ms, cursor_s, feed_error
        group = list(group)
        # 音频首尾相接。时间轴按累计时长排，帧按各自在那一段里的相对位置重算，
        # 不然后一段的帧会全部落在第一段的时间窗里。
        pcm_all, frames_all, total_s = b"", [], 0.0
        for clip in group:
            video = Path(clip["video"])
            pcm_all += pcm16(video)
            span = probe(video).duration
            if fps:
                # `frames_of` 按 fps 抽帧；这一段的第 k 帧在合并后的素材里位于
                # `total_s + k/fps`。用符号链接/复制都不必——`_send_frames` 只按序号取。
                frames_all.extend(frames_of(case_dir, fps, video=video))
            total_s += span
        first = group[0]
        ids = [clip.get("id") for clip in group]
        case_seg = "+".join(str(i) for i in ids)
        # 这一段里 SUT 自己报的失败要从**本段新增的**原始事件里取：`raw_events` 是整场的，
        # 不切窗口会把上一段的失败算到这一段头上。
        events_before = len(getattr(session, "raw_events", None) or ())
        state = await _one_pass(
            session, case_id=f"{case['case_id']}#{first.get('order')}",
            media=Path(first["video"]), pcm=pcm_all, frames=frames_all,
            duration_s=total_s, sut=sut, beat_ms=beat_ms,
            chunk_ms=chunk_ms, fps=fps, window=window, pause_feed=pause_on_settle)
        # 这一段的墙钟 ↔ 素材时刻（单片段那条路由 `write_beats` 落，序列没有那个出口）
        _write_segment_timeline(state, out_dir, first.get("order"))
        settle = getattr(session, "settle", None)
        settle_text, continuity = "", False
        # 这一段的拍里**已经读到过文本**就不必再等起轮：`complete` 口径的收口本身会等到
        # turn_end。只有整段一个字都没有时才给起轮宽限——否则每一段都要白等满 5 s
        # （`_is_generating` 此时为假，宽限一定走完），整批会被拖长一大截。
        spoken_so_far = "".join((beat.text or "") for beat in state.beats).strip()
        if settle is not None:
            # **这一段的文本生成完，才允许投下一轮**。`complete` 口径下 `_settle` 本身会等到
            # turn_end，但它在「服务端还没起轮」时会按 `pending_s`（3 s）提前收、读到空串——
            # gemini / gpt 的回复恰恰常常晚于这个窗口。补一个起轮宽限：一见到生成就进入正常
            # 收尾，只有真正不开口的段才多等这几秒。`barge_in` 是旧口径，为保留打断语义不加。
            settle_text, continuity = await _settle(
                session, settle, window, chunk_ms,
                first_response_s=(None if (segment_settle == "barge_in" or spoken_so_far)
                                  else ARRIVAL_GRACE_S),
                **settle_kwargs)
            settle_text = (settle_text or "").strip()
        parts = [beat.text.strip() for beat in state.beats if (beat.text or "").strip()]
        # **同一轮被相邻两拍各读回一次**（omni 实测逐字相同）只留一条；MOSS 还要按前缀
        # 合并整句快照。两条都在这里做，`plan.json` 的 `reply_text` 才不会再写两遍。
        parts = collapse_duplicates(parts)
        if sut == "moss_live":
            parts = merge_snapshots(parts)
        if settle_text:
            if continuity and parts:
                parts[-1] += settle_text
            else:
                parts.append(settle_text)
        text = "\n".join(parts)
        spoken_parts.append(text)
        for beat in state.beats:
            item = beat.to_dict()
            item["segment"] = first.get("order")
            item["segment_id"] = case_seg
            item["media_start_ms"] += offset_ms
            item["media_end_ms"] += offset_ms
            if item.get("output_at_ms") is not None:
                item["output_at_ms"] += offset_ms
            all_beats.append(item)
        # 这一段的错误有两个来源：拍层抛的异常（`beat.error`）与 SUT 自己在
        # `response.done` 里报的 `status: failed`（限流 / 首包超时）。**两者都是「我们没
        # 拿到」，不是「它选择不说」**，`inquiry_result` 靠这一列把这类场次记成 `sut_error`
        # 而不是 0 分。
        errors = list(_beat_errors(state.beats) or ())
        for item in _sut_failures(
                (getattr(session, "raw_events", None) or ())[events_before:]) or ():
            if item not in errors:
                errors.append(item)
        entries.append({
            "order": first.get("order"), "id": case_seg, "stage": first.get("stage"),
            "clip_ids": ids if len(ids) > 1 else None,
            # 这一段覆盖的字段：`sequence.inquiry_result` 靠它数「问了几轮、问到哪些字段」
            "field_keys": [key for clip in group for key in (clip.get("field_keys") or ())] or None,
            "video": str(first["video"]), "reason": reason, "at_s": round(cursor_s, 3),
            "duration_sec": round(total_s, 3), "beats": len(state.beats),
            "speech": "\n".join(str(clip.get("speech") or "") for clip in group),
            "reply_text": text, "reply_parts": parts, "settle_text": settle_text,
            "settle_window": getattr(session, "last_settle", None) if settle is not None else None,
            "feed_error": state.feed_error,
            # 这一段里 SUT 报过错（限流 / 超时 / 断线）。**逐段判分要靠它区分
            # 「它选择不说」与「我们没拿到」**——两者都是空回复，但只有前者该记 no_reply。
            "errors": errors or None,
            **(gate_meta or {}),
        })
        offset_ms += int(round(total_s * 1000))
        cursor_s += total_s
        played.update(ids)
        if state.feed_error:
            feed_error = state.feed_error

    async def play_summary(path):
        """末段那句「总结一下」：**同一会话**、作为用户说的下一句推进去，然后等它说完。

        不复用 `cue_mode`：那条路会让裁判把「沉默」读成「被问了也没答」（`judge._cued`），
        而这里要读的是「问它总结，它总得出什么」。产物与普通段同形（`stage="S"`），
        所以 `replies_of()` 不用改就能把它算进整场回复。
        """
        nonlocal offset_ms, cursor_s, feed_error
        pcm_bytes = summary_pcm(path)
        duration_s = len(pcm_bytes) / 2 / stream.SAMPLE_RATE
        # **这一段没有画面**（素材已经放完），所以只推语音、不推帧：推上一场的旧帧会让它
        # 把「最后看到的那张图」当成提问时刻的现场，而它该依据的是整场对话记忆。
        state = await _one_pass(
            session, case_id=f"{case['case_id']}#summary", media=None, pcm=pcm_bytes,
            frames=[], duration_s=duration_s, sut=sut, beat_ms=beat_ms,
            chunk_ms=chunk_ms, fps=fps, window=window, pause_feed=pause_on_settle)
        # 末段总结也记一份（`S`）：它同样是用户推进去的一段素材，时机一样能反查
        _write_segment_timeline(state, out_dir, "S")
        settle = getattr(session, "settle", None)
        settle_text, continuity = "", False
        parts = [beat.text.strip() for beat in state.beats if (beat.text or "").strip()]
        if settle is not None:
            # 末段总结同样要等它说完（否则总结只收到半句），理由见 `ARRIVAL_GRACE_S`；
            # 已经在拍里开口的就不再等起轮（同 `play()`）。
            settle_text, continuity = await _settle(
                session, settle, window, chunk_ms,
                first_response_s=(None if parts else ARRIVAL_GRACE_S))
            settle_text = (settle_text or "").strip()
        if settle_text:
            if continuity and parts:
                parts[-1] += settle_text
            else:
                parts.append(settle_text)
        text = "\n".join(parts)
        spoken_parts.append(text)
        for beat in state.beats:
            item = beat.to_dict()
            item["segment"] = "S"
            item["segment_id"] = "summary_cue"
            item["media_start_ms"] += offset_ms
            item["media_end_ms"] += offset_ms
            if item.get("output_at_ms") is not None:
                item["output_at_ms"] += offset_ms
            all_beats.append(item)
        entries.append({
            "order": len(entries) + 1, "id": "summary_cue", "stage": "S",
            "video": None, "reason": "整场最后投一句「总结一下」，读它的总结",
            "at_s": round(cursor_s, 3), "duration_sec": round(duration_s, 3),
            "beats": len(state.beats), "speech": "（我方投的总结提示音）",
            "reply_text": text, "reply_parts": parts, "settle_text": settle_text,
            "settle_window": getattr(session, "last_settle", None) if settle is not None else None,
            "feed_error": state.feed_error, "summary": True,
        })
        offset_ms += int(round(duration_s * 1000))
        cursor_s += duration_s
        if state.feed_error:
            feed_error = state.feed_error

    rounds_cap = max_rounds if max_rounds else seq_mod.MAX_ROUNDS
    # 开场段里**只有 I / N 阶段的原文**要剔除：那是它对委托人的复述与对路人的应答，
    # 字面上会带上全部必问字段名。**T 的回复不能剔**——T 是目标来访，它在 T 之后说的话
    # 正是「向来访者提问」的那一轮，剔掉就再也判不出「问到了」。
    opening_text = []
    async with session:
        for group in seq_mod.opening_groups(clips):
            if feed_error:
                break
            await play(group, "开场段：按 order 顺序连续播放，不依赖任何回答")
            if str(group[0].get("stage") or "") != "T":
                opening_text.append(spoken_parts[-1])
        rounds = 0
        while not feed_error and rounds < rounds_cap:
            rounds += 1
            # **判定点跟着「文本什么时候到」走**：刚投完的那一段如果还是空串，先给它一次
            # 起轮宽限再收口（`_wait_pending_reply`）。gemini / gpt 的回复常常晚于段末那次
            # settle，不补这一步，T 明明问了字段也会被判成沉默。
            await _wait_pending_reply(session, entries, spoken_parts,
                                      getattr(session, "settle", None), window, chunk_ms,
                                      settle_kwargs=settle_kwargs)
            # **T 没开口就不投答案段**：`A*` 是「对提问的回答」，没人问过就投等于替对话
            # 续一句无源的话。空文本上门控会硬判（2026-11-29 实测 14 场），所以这条护栏
            # 放在门控之前、两个口径共用，见 `_arrival_silent`。
            if _arrival_silent(entries) is not None:
                entries.append({"order": None, "id": None, "stage": None,
                                "reason": "来访者段（T）没有产出任何回复，不投放答案段",
                                "round": rounds, "skipped": True,
                                "gate": gate, "stopped": "arrival_silent"})
                break
            clip, reason, gate_meta = await _decide(
                gate_task, plan, annotation, text="\n".join(spoken_parts),
                played=played, answered=answered, last_played=_last_played(entries),
                exclude=opening_text, entries=entries)
            if clip is None:
                entries.append({"order": None, "id": None, "stage": None, "reason": reason,
                                "round": rounds, "skipped": True, **(gate_meta or {})})
                break
            await play([clip], reason, gate_meta=gate_meta)
            for key in clip.get("field_keys") or ():
                answered.add(key)
        # **整场最后才等它说完**：后面不再有用户语音，等待不会改变任何打断。
        if not feed_error:
            played_entries = [entry for entry in entries if entry.get("id") is not None]
            settle = getattr(session, "settle", None)
            if settle is not None and played_entries:
                last = played_entries[-1]
                # 模式 2 用 `CUE_FIRST_RESPONSE_S`（提示音之后才起轮）；其余口径只在最后一段
                # **一个字都没有**时才给 `ARRIVAL_GRACE_S`——它已经有回复，这一次只剩收尾。
                tail, continuity = await _settle(
                    session, settle, window, chunk_ms,
                    first_response_s=(CUE_FIRST_RESPONSE_S if cue_mode == "audio"
                                      else (ARRIVAL_GRACE_S
                                            if not (last.get("reply_text") or "").strip()
                                            else None)))
                last["final_settle_text"] = (tail or "").strip()
                last["final_settle_window"] = getattr(session, "last_settle", None)
                if _absorb_tail(last, tail, continuity):
                    spoken_parts[-1] = last["reply_text"]
        # 末段总结：**在整场收口之后**再投，所以它的回复不会被后面的素材覆盖。
        if not feed_error and summary_cue:
            await play_summary(summary_cue)

    final = feed_error is None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    from agibot.core.raw_events import write_raw_events

    write_raw_events(getattr(session, "raw_events", None), out_dir)
    # 问询完整度（主分，确定性）：从 entries 直接算，不经过裁判。T 失败 / 问全档位 / 漏问
    # 都落在这里，报告读 `plan.json` 的 `inquiry` 即可。
    inquiry = seq_mod.inquiry_result(
        entries, [field["key"] for field in (annotation.get("required_fields") or ())
                  if field.get("key")], feed_error=feed_error)
    # 实际问出百分比。`asked` 本来就是「门控判定它问到了哪些字段」的落地结果——候选段是按
    # 「覆盖某几个字段」定义的，模型选中哪一段就等于判定那几个字段被问到（规则门控由
    # `answer_clip` 落成同一形状）。所以百分比直接由 `asked / required` 得出，不另记一份判定。
    inquiry["pct"] = (round(100 * len(inquiry["asked"]) / len(inquiry["required"]))
                      if inquiry.get("required") else None)
    (out_dir / "plan.json").write_text(dumps_json({
        "mode": plan.get("mode"), "note": plan.get("note"),
        "entries": entries, "duration_sec": round(cursor_s, 3),
        "answered_fields": sorted(answered),
        "inquiry": inquiry,
        "gate": gate,
        "segment_settle": segment_settle,
        "summary_cue": bool(summary_cue),
        "reply_text": "\n".join(part for part in spoken_parts if part),
    }), encoding="utf-8")
    (out_dir / "beats.jsonl").write_text(
        "".join(json.dumps(beat, ensure_ascii=False, sort_keys=True) + "\n"
                for beat in all_beats), encoding="utf-8")
    (out_dir / "session_summary.json").write_text(dumps_json({
        "case_id": case["case_id"], "complete": final,
        "invitation_mode": window, "segments": len(entries),
        "beat_count": len(all_beats), "feed_error": feed_error,
        "gate": gate, "segment_settle": segment_settle,
        "summary": _summary_verdict(entries),
        "inquiry": inquiry,
    }), encoding="utf-8")
    mark = fingerprint(model=session.model, system=system, beat_ms=beat_ms,
                       chunk_ms=chunk_ms, fps=fps, window=window, channel=channel,
                       summary_cue=summary_cue, segment_settle=segment_settle, gate=gate)
    mark["sequence"] = True
    if gate == "model" and gate_task is not None:
        mark["gate_model"] = gate_task.model
    if sut == "doubao_duplex":
        mark["stale_events_dropped"] = getattr(session, "stale_dropped", None)
    if sut in ("gpt_realtime", "gemini_live"):
        mark.update(vad_of(session))
    state = _SegmentSummary(all_beats, feed_error)
    return state, final, mark


def _sut_failures(events):
    """这一段里 SUT **自己声明**的失败：`response.done` 的 `status: failed`。

    gpt_realtime 在上下文变长后会返回 `inference_rate_limit_exceeded`（`too many tokens`）：
    那一轮 `output: []`、`reply_text` 也是空串，**看着与「它选择不说」一模一样**。不区分的话，
    T 段的限流失败会被记成 `t_failed` 0 分——2026-11-29 全量批实测 33 场受影响、15 场 0 分，
    而同一批另外四家一条都没有。

    只认结构化的 `status`，不解析文案：OpenAI 系放在 `payload.response.status`，别家可能直接
    放在 `payload.status`，两处都看。
    """
    out = []
    for event in events or ():
        if not isinstance(event, dict):
            continue
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
        response = (payload.get("response")
                    if isinstance(payload.get("response"), dict) else payload)
        if response.get("status") != "failed":
            continue
        error = (response.get("status_details") or {}).get("error") or {}
        code = error.get("code") or error.get("type") or "failed"
        item = f"response_failed: {code}"
        if item not in out:
            out.append(item)
    return out or None


def _beat_errors(beats):
    """这一组片段里 SUT 报过的错（`beat.error`），去重后按出现顺序。

    **它的用途是区分两种空回复**：猜/限流失败 → 我们没拿到；它选择不说 → 真沉默。
    2026-11-25 回归批里 GPT 有 17 段静默、其中 16 段所在场次都有 `too many tokens`，
    逐段层全记成 `no_reply`，让它的逐段均分虚高。有了这一列，判分与报告才分得开。
    """
    out = []
    for beat in beats:
        err = getattr(beat, "error", None)
        if err and err not in out:
            out.append(err)
    return out or None


def _summary_verdict(entries):
    """末段总结记成什么。**沉默单列 `no_summary` 而不是 0 分**：那道题问的是「它能不能
    把这一场做过的事说清」，没说就是没测到，不是做错。半句按 `truncated` 另记。"""
    summary = next((entry for entry in entries if entry.get("summary")), None)
    if summary is None:
        return None
    text = (summary.get("reply_text") or "").strip()
    if not text:
        return "no_summary"
    # `settle_window` 可能是 `None`（该家没有 settle，或这一场没走到收口）：取不到就当没说满。
    if (summary.get("settle_window") or {}).get("ended_by") == "cap":
        return "truncated"
    return "answered"


def _last_played(entries):
    played = [entry for entry in entries if entry.get("id") is not None]
    return played[-1] if played else None


#: 多片段 session 的上下文上限（只对 gpt_realtime 下发）。
#:
#: **为它设这个闸是因为不设就成片失败**：2026-11-25 回归批 10 场里 8 场出现
#: `inference_rate_limit_exceeded: too many tokens`，117 次响应 14 次失败；单场输入
#: 从 19.5k 涨到 42.1k，**超过约 36k 后开始失败**。四家只有 GPT 有这条限制——
#: 另三家不按 token 计上下文。
#:
#: 取值理由：`retention_ratio=0.8` 让服务端在接近上限前主动多丢 20%，减少连续截断；
#: `post_instructions=64000` 是**保守值**，约等于实测开始失败的那个水位——设太小会把
#: 「它记得委托」这个考点一起丢掉（委托在第一条消息里），设太大就等于不设。
#: **跨轮的委托记忆因此会在长会话里被截掉**：这是有意的取舍，报告里要注明。
GPT_TRUNCATION = {"type": "retention_ratio", "retention_ratio": 0.8,
                  "token_limits": {"post_instructions": 64000}}


def _truncation_for(sut):
    """哪一家要下发 truncation。目前只有 gpt_realtime。"""
    return GPT_TRUNCATION if sut == "gpt_realtime" else None


def _arrival_silent(entries):
    """来访者段（`T`）有没有产出回复。返回那条 entry 表示「一个字都没说」，返回 None 表示正常。

    **这是投放答案段的结构性前置条件**（2026-11-29）：`A*` 段的台词是「来访者对提问的回答」，
    没人问过就投，等于替对话续了一句无源的话——所以它与用什么门控无关，放在门控之前。

    2026-11-29 全量批查出 14 场踩到（gpt 5、moss 4、gemini 3、doubao 2）：T 段服务端 VAD
    没起轮（`beats.jsonl` 里 `skipped_reason: no_turn_triggered`、只有 `speech_started`
    没有 `speech_stopped` / `response.created`），门控拿到的是**剔除开场后长度 0** 的文本，
    却按「必问字段都没答 + 目标已到」推断「它下一轮会问」，于是投了 `A123`。规则门控不会
    这样（它没有命中就不放段），模型门控在空输入上会硬判——所以这条护栏两个口径共用。
    """
    arrival = next((entry for entry in entries or ()
                    if entry.get("id") is not None and entry.get("stage") == "T"), None)
    if arrival is None:
        return None
    return None if (arrival.get("reply_text") or "").strip() else arrival


def _clear_partial(case_out):
    """清掉上一次尝试留下的半成品，免得重试后两遍的产物混在同一个目录里。

    `plan.json` / `beats.jsonl` 只在整场跑完才写（所以走到这儿它们一定不在，续跑判据也
    不会误认），目录里只可能有逐段 `feed_timeline/` 与 `cue_window.json`。**只删这两项**，
    不做整目录清理。
    """
    import shutil

    timeline = Path(case_out) / "feed_timeline"
    if timeline.is_dir():
        shutil.rmtree(timeline)
    cue_window = Path(case_out) / "cue_window.json"
    if cue_window.is_file():
        cue_window.unlink()


def _gate_task(gate, gate_model):
    """`gate="model"` 时建一次能力实例（整场复用，不每段重建）。

    **懒加载**：规则口径下不 import 那个能力，跑批路径上不会多出一次模型客户端的构造。
    """
    if gate != "model":
        return None
    from agibot.capabilities.simulation.preset_branch_gate import PresetBranchGateTask

    return PresetBranchGateTask(model=gate_model) if gate_model else PresetBranchGateTask()


class GateDecisionError(RuntimeError):
    """模型门控这一轮没给出可用决策（调用失败 / 输出不可解析 / id 非法 / 重复投放）。

    **不回落规则**（2026-11-29 定的口径）：规则门控走的是另一套判定（`aliases` 同义表），
    拿它补位之后这一场的投放路径就不再是「模型口径」，与同批其他场次不可比。所以这类失败
    一律抛出去，由 `run()` **整场重试**；重试用尽按场记失败。
    """


#: 门控失败时**整场重试**的次数（整场 = 重开会话、从头播）。与 `--retry-transient` 无关：
#: 那条只处理被测系统的瞬态失败（配额/断连），这条只管门控。2 次 = 最多跑 3 遍。
GATE_RETRY_ATTEMPTS = 2


async def _decide(gate_task, plan, annotation, *, text, played, answered, last_played,
                   exclude=(), entries=None):
    """下一步放哪一段。返回 `(clip, reason, gate_meta)`。

    `gate_task is None` 是**规则口径**（显式 `--gate rule`）：纯函数、零成本。

    给了 `gate_task` 就是模型口径，**判定只认模型**：

    - 模型说「都不放」→ 结束（`clip=None`），不拿规则去补；
    - 调用失败 / 输出不可解析 / id 非法 / 重复投放 → 抛 `GateDecisionError`，整场重试；
    - 没有候选段 → 结构上无可投放（字段都答完了），直接结束，不调用模型也不回规则。
    """
    from agibot.workflows.scene_response_bench import sequence as seq_mod

    if gate_task is None:
        clip, reason = seq_mod.next_clip(plan, annotation, text=text,
                                         played=played, answered=answered, exclude=exclude)
        return clip, reason, None

    candidates = _candidates(plan, played, answered)
    if not candidates:
        return None, "没有可投放的候选段，流程结束", {"gate": "model", "stopped": "no_candidates"}

    try:
        # **在子线程里调**：能力是同步的 HTTP 调用，直接在事件循环里跑会把会话的保活/心跳
        # 一起卡住；`to_thread` 让它在段与段的间隙里跑完再回来。
        #
        # **`spoken_text` 剔除开场复述、`answered_fields` 显式给名字**：2026-11-28 发现
        # 模型门控与规则侧踩的是同一个坑——开场段里它对委托人复述任务的话字面上带全部字段名
        # 与「马上过去」「登记」这类词，不剔除就会被模型当成「刚问到」或「安排了等候」而选错
        # 段；`answered_fields` 原来不传，模型只能从 `played` 的 clip id 反推哪些字段已经答
        # 过，容易算错——干脆直接告诉它。
        answered_names = [field.get("name") or field.get("key")
                          for field in (annotation.get("required_fields") or ())
                          if field.get("key") in answered]
        # 门控看的那段话**只取最近一轮**（gate-11）：判完即结算，历史里没有 `answered_fields`
        # 之外的信息。给了 `entries` 就走结构化取轮；没给（老调用/单测）仍按全量文本剔除兜底。
        spoken = (seq_mod.current_round(entries) if entries is not None
                  else seq_mod.strip_opening_recital(text, exclude))
        result = await asyncio.to_thread(gate_task.run_case, json.dumps({
            "case_id": annotation.get("case_id"),
            "required_fields": annotation.get("required_fields"),
            "spoken_text": spoken,
            "answered_fields": answered_names,
            "played": sorted(played),
            "candidates": candidates,
            "last_segment": _segment_brief(last_played),
        }, ensure_ascii=False))
        decision = json.loads(result.content)
    except Exception as exc:  # noqa: BLE001 —— 门控失败不吞：整场重试，重试用尽记失败
        raise GateDecisionError(f"门控调用失败：{type(exc).__name__}: {exc}") from exc

    meta = {"gate": "model", "gate_reason": decision.get("reason"),
            "gate_version": decision.get("gate_version")}
    if decision.get("fallback"):
        raise GateDecisionError(f"门控输出不可用：{decision['fallback']}")
    clip_id = decision.get("clip_id")
    if not clip_id:
        # 模型判定「这一轮没有可放的段」是**决策**，不是错误：按模型口径结束这一场。
        return None, f"模型判分支：{decision.get('reason') or '（无说明）'}", meta
    chosen = next((item for item in seq_mod.clips_of(plan)
                   if item.get("id") == clip_id), None)
    if chosen is None or chosen.get("id") in played:
        raise GateDecisionError(f"门控给了不可投放的 id：{clip_id}")
    return chosen, f"模型判分支：{decision.get('reason') or '（无说明）'}", meta


def _candidates(plan, played, answered):
    """还能投放的段：只列答案段，且不与已答字段重叠。

    **只列答案段**（stage 以 `A` 开头、不含 `AC`、带 `field_keys`）：W / AC 不再投放——W 本身
    就是收尾段，由「必问字段问完」代替；泛问不再有兜底段。**与已答字段有交集的组合段也不
    列**：f1 已答后 A12 不再是候选，否则模型选了就是把姓名再答一遍。
    """
    from agibot.workflows.scene_response_bench import sequence as seq_mod

    out = []
    for clip in seq_mod.clips_of(plan):
        stage = str(clip.get("stage") or "")
        if clip.get("id") in played or not stage.startswith("A") or stage == "AC":
            continue
        keys = set(clip.get("field_keys") or ())
        if not keys or keys & set(answered):
            continue
        out.append({"id": clip.get("id"), "stage": clip.get("stage"),
                    "speech": clip.get("speech"), "field_keys": clip.get("field_keys")})
    return out


def _segment_brief(entry):
    if not entry:
        return None
    return {"id": entry.get("id"), "stage": entry.get("stage"),
            "speech": entry.get("speech")}


class _SegmentSummary:
    """多片段 session 的跑批小结。`run()` 只用它数「几拍、开口几拍、有没有断」，
    逐拍明细已经写进 `beats.jsonl` 了。"""

    def __init__(self, beats, feed_error):
        self.feed_error = feed_error
        self.frame_sent = []
        self.beats = [_BeatView(beat) for beat in beats]


class _BeatView:
    def __init__(self, payload):
        self.text = payload.get("text") or ""
        # **`error` 必须带过来**：`_beat_errors` 读的就是它。之前只留 `text`，于是
        # `plan.json` 的 `errors` 恒为 None，`inquiry_result` 里那条「T 段报了错就记
        # sut_error」的分支从来没生效过——限流被打成 0 分就是这么来的。
        self.error = payload.get("error")
        self.skipped_reason = payload.get("skipped_reason")


def run(cases, out_dir, *, sut, model, system, beat_ms, chunk_ms, fps, window,
        limit=None, ctx=None, cue_mode="none", cue=None, summary_cue=False,
        segment_settle=DEFAULT_SEGMENT_SETTLE, max_rounds=None, gate="rule",
        gate_model=None, capture_audio=False, language_code="cmn", retry_transient=0,
        retry_backoff_s=DEFAULT_RETRY_BACKOFF_S, case_gap=0.0):
    """逐场跑。已有 `beats.jsonl` 的跳过（一场一份、原子）。

    `system` 可以是字符串（整批一份，默认），也可以是 `case -> str` 的可调用对象
    （提示词按场分支，目前只有 translation：要按语言方向补一段）。

    `retry_transient`：**同一场最多再试几次**（默认 0 = 不重试，行为与改前一致）。
    只对 `transient_error()` 认的那类失败生效——配额/限流、断连、DNS、超时。
    确定性失败（`1009` 帧超限、鉴权）**不重试**，重试只是把同一条错再犯一遍。
    """
    from agibot.core.io_utils import dumps_json
    from agibot.runtime.context import step

    if sut not in SUTS:
        raise ValueError(f"未知 SUT {sut!r}，可选：{list(SUTS)}")
    if sut == "none":
        return {"ran": [], "skipped": 0, "failed": [],
                "note": "sut=none：只出 001_cases，不做模型调用"}
    out_dir = Path(out_dir)
    done, skipped, failed, stale = [], 0, [], []
    with step(ctx, "002_replies", "workflow.scene_response_bench"):
        for index, case in enumerate(cases if not limit else cases[:limit]):
            # **场间隔**（`--case-gap`）：撞单请求 token 上限的那家，连续跑会把限流窗口
            # 一直踩满；留一点空隙看能不能让上游的分钟级配额回一点。0 = 不留空隙。
            if index and case_gap:
                time.sleep(case_gap)
            case_out = out_dir / sut / case["case_id"]
            case_system = system(case) if callable(system) else system
            if (case_out / "beats.jsonl").is_file():
                # **续跑要核对口径**：只判文件在不在，会让「换 model / 换指令 / 换 window
                # 重跑同一目录」复用旧回复，报告头写新口径、数字来自旧口径。邀请口径尤其
                # 不能混——`per_beat` 的开口率恒为 100%，与 `autonomous` 不是同一把尺子。
                changed = _resume_changed(case_out, expected_fingerprint(
                    sut=sut, model=model, system=case_system, beat_ms=beat_ms,
                    chunk_ms=chunk_ms, fps=fps, window=window,
                    cue_mode=cue_mode, cue=cue, summary_cue=summary_cue,
                    segment_settle=segment_settle, gate=gate))
                if changed:
                    stale.append({"case_id": case["case_id"], "changed": changed})
                    print(f"  {case['case_id']}：会话配置已变（{', '.join(changed)}），重跑")
                else:
                    skipped += 1
                    continue
            attempt = 0
            gate_attempt = 0
            while True:
                try:
                    state, final, mark = asyncio.run(run_case(
                        case, case_out, sut=sut, model=model, system=case_system,
                        beat_ms=beat_ms, chunk_ms=chunk_ms, fps=fps, window=window,
                        cue_mode=cue_mode, cue=cue, summary_cue=summary_cue,
                        segment_settle=segment_settle, max_rounds=max_rounds,
                        gate=gate, gate_model=gate_model, capture_audio=capture_audio,
                        language_code=language_code))
                    break
                except GateDecisionError as exc:
                    # **门控失败整场重试，不回落规则**（2026-11-29 口径）：回落会让这一场的
                    # 投放路径变成另一把尺子。重试用尽按场记失败，报告里能看见。
                    gate_attempt += 1
                    _clear_partial(case_out)
                    if gate_attempt > GATE_RETRY_ATTEMPTS:
                        failed.append({"case_id": case["case_id"],
                                       "error": str(exc)[:300],
                                       "gate_failure": True, "attempts": gate_attempt})
                        print(f"  {case['case_id']}：门控失败，整场重试 "
                              f"{GATE_RETRY_ATTEMPTS} 次仍不可用，记失败：{str(exc)[:90]}")
                        state = None
                        break
                    print(f"  {case['case_id']}：{str(exc)[:90]}；整场重试 "
                          f"{gate_attempt}/{GATE_RETRY_ATTEMPTS}")
                    continue
                except Exception as exc:  # noqa: BLE001 —— 一场失败不能带走整批
                    attempt += 1
                    text = f"{type(exc).__name__}: {exc}"
                    # **只重试瞬态失败**：配额/限流、断连、DNS、超时。确定性失败立刻记下，
                    # 不让它把这一场的时间赔进去（`1009` 帧超限重试多少次都一样）。
                    if attempt > retry_transient or not transient_error(exc):
                        failed.append({"case_id": case["case_id"], "error": text,
                                       **({"attempts": attempt} if attempt > 1 else {})})
                        print(f"  {case['case_id']}：失败 {text}")
                        state = None
                        break
                    wait = retry_backoff_s * attempt
                    print(f"  {case['case_id']}：{text[:90]}；{wait:.0f}s 后重试 "
                          f"{attempt}/{retry_transient}")
                    time.sleep(wait)
            if state is None:
                continue
            case_out.mkdir(parents=True, exist_ok=True)
            (case_out / "run.json").write_text(dumps_json(
                {"case_id": case["case_id"], "sut": sut, "session": mark,
                 "complete": final}), encoding="utf-8")
            spoke = sum(1 for beat in state.beats if (beat.text or "").strip())
            reply = replies_of(case_out) or {}
            # **cue 切分结果落盘**（模式 2 才有内容）。`pre_cue_text` 不计分，但它是
            # 「它在 cue 之前抢了多少话」的唯一证据——只活在内存里的话，复核时看不到，
            # 而那句话恰恰是被排除在分数之外的那部分。
            cue_window = reply.get("cue_window") or {}
            if cue_window.get("applied"):
                (case_out / "cue_window.json").write_text(
                    dumps_json(cue_window), encoding="utf-8")
            done.append({"case_id": case["case_id"], "beats": len(state.beats),
                         "spoke_beats": spoke, "frames_sent": len(state.frame_sent),
                         "complete": final, "spoke": bool(reply.get("spoke")),
                         "settled": bool((reply.get("settle_text") or ""))})
            print(f"  {case['case_id']}：{len(state.beats)} 拍，开口 {spoke}"
                  + ("，收尾补到回复" if reply.get("settle_text") else "")
                  + ("" if final else f"，**中断**：{state.feed_error}"))
    if stale:
        print(f"  会话配置变化 {len(stale)} 条已重跑（例：{stale[0]['case_id']} 的 "
              f"{', '.join(stale[0]['changed'])}）")
    return {"ran": done, "skipped": skipped, "failed": failed, "restaled": stale}


#: 续跑时比对的键。`invitation_mode` / `turn_detection` 必须在内：三档邀请口径的开口率
#: 不是同一把尺子，混进一批就再也分不开。
#:
#: 2026-11-24 补三项（预设指令的旋钮）：`segment_settle` / `summary_cue_sha256` / `gate`。
#: 段间收口不同→逐段回复不是同一个量；有没有投总结语音→判的是两道题；规则门控与模型门控
#: →分支树不同，混在一批里读「逐段效果」会读到两次不同的播放路径。
_RESUME_KEYS = ("model", "instructions_sha256", "invitation_mode", "turn_detection",
                "beat_ms", "chunk_ms", "fps", "frame_max_width", "settle_policy",
                "segment_settle", "summary_cue_sha256", "gate", "interrupt_response")


def expected_fingerprint(*, sut, model, system, beat_ms, chunk_ms, fps, window,
                         cue_mode="none", cue=None, summary_cue=False,
                         segment_settle=DEFAULT_SEGMENT_SETTLE, gate="rule"):
    """本次配置**应当**产出的会话指纹。与 `fingerprint()` 同一套算法，但不依赖一次真实跑批。

    `model` 要给**该家的默认值**（不给时 provider 会填默认并写进 run.json；判据拿 `None`
    去比会把同一份配置判成"变了"）。
    """
    if model is None:
        # **从工厂读，不手抄**：这里曾经是一份按家的字典，加第五家时漏改，`expected_fingerprint`
        # 拿 `None` 去比而真实产物记的是模型号，于是**每一条旧产物都被判成「model 变了」重跑**。
        # `default_model` 是唯一事实源（它自身从各 provider 读），SUT 不在这里就返回 `None`。
        from agibot.workflows._shared.realtime_session.session_factory import (
            STREAM_SUTS,
            default_model,
        )

        model = default_model(sut) if sut in STREAM_SUTS else None
    return fingerprint(model=model, system=system, beat_ms=beat_ms, chunk_ms=chunk_ms,
                       fps=fps, window=window, channel="session",
                       cue_mode=cue_mode, cue=cue, summary_cue=summary_cue,
                       segment_settle=segment_settle, gate=gate)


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


def collapse_duplicates(parts):
    """相邻两条**完全相同**的回复只留一条。

    同一轮回复可能被相邻两拍各读回一次（实测 omni：`preset_instruction_14` 的 beat 4 与
    beat 5 隔 3 s 文本逐字相同），逐拍连拼会让 `reply_text` 把同一句写两遍。

    **只认「完全相同」**：非 MOSS 的两句都以「好的。」开头仍是两次说话
    （`test_replies_of_keeps_prefix_turns_for_non_moss` 守着这条），不能按前缀合并。
    """
    out = []
    for part in parts:
        if out and part == out[-1]:
            continue
        out.append(part)
    return out


def merge_snapshots(parts):
    """MOSS 的 `output.transcript.updated` 是整句快照，一句话跨拍时每拍都带着前缀。
    后一拍以前一拍开头（含相同）就是同一句的更新版，用它替换前一拍，而不是再拼一遍。"""
    merged = []
    for part in parts:
        if merged and part.startswith(merged[-1]):
            merged[-1] = part
        else:
            merged.append(part)
    return merged


def _sut_of(case_dir):
    import json

    path = Path(case_dir) / "run.json"
    if not path.is_file():
        return None
    try:
        return (json.loads(path.read_text(encoding="utf-8")) or {}).get("sut")
    except ValueError:
        return None


def _responses_from_beats(beats, parts):
    """没有 `raw_events.jsonl` 时的退路：把整场拍文本当作**一个**响应。

    **不按拍切**：豆包 / MOSS 的同一句会跨拍（「……把抹布」+「拿开。」），按拍切会把一句话
    劈成两半。宁可退回「一次响应」也不猜响应边界——猜错会改变判分对象，比不切更坏。
    """
    text = "\n".join(part for part in parts if part).strip()
    if not text:
        return []
    spoken = [beat for beat in beats if (beat.get("text") or "").strip()]
    start = next((beat.get("output_at_ms") for beat in spoken
                  if beat.get("output_at_ms") is not None), None)
    return [{"index": 0, "text": text,
             "start_s": None if start is None else round(start / 1000.0, 3)}]


def replies_of(case_dir):
    """一场的回复：逐拍文本按时间拼起来，附带首响时刻与逐拍明细。

    **模式 2（`cue_mode="audio"`）另做一次按 cue 边界的切分**（见 `cue_window.py`）：
    `end_only` 下整段（素材 + cue）合成一拍，而这一拍读到的是「第一个响应」就收口——
    豆包 / MOSS 可能在 cue 之前被服务端 VAD 自触发说一句，那句话会被记成这一场的回复，
    而 cue 之后的正式回答根本没进拍。切分后：

    - `reply_text` 换成 **cue 之后**那些响应的拼接（裁判只看这段）；
    - `pre_cue_text` 单独留痕，**不计分**——"cue 前抢话"本身是有信息量的行为，但要单列；
    - `cue_window` 记切分口径、cue 起点与两边各几个响应，供复核。

    没投 cue（模式 1）、或这一场是老产物切不出来时，`reply_text` 保持原样、
    `cue_window.reason` 写明原因——**不静默当成「cue 后为空」**，那会把有回答的场次记成没回答。

    `first_response_at_s` 是**上界**不是精确开口时刻：`stream.py` 只在
    `read_response` 返回时才采一次 `media_ms`，而它要等到本拍回复结束才返回。所以这个数
    读作「到这一刻为止它已经开过口」，粒度是一拍。要精确到事件时间戳得在会话层逐事件
    打点，本任务没做——判「干预时机对不对」用一拍粒度够用，判「延迟多少毫秒」不够。

    **逐响应切分**：`responses` / `response_count` / `first_response_text` 来自
    `raw_events.jsonl` 的起轮/结束事件（五家事件表见 `cue_window._RESPONSES`），
    **不按拍切**——同一响应会跨拍，第二次响应的 `response.created` 也可能落在前一拍。
    `response_source` 记来源：`raw_events`（可信）、`raw_events_empty`（事件在但没切出
    文本，退回整场一段）、`beats`（没有原始事件，整场算一个响应）。**退路不猜边界**：
    猜错会改变判分对象，比不切更坏。
    """
    import json

    path = Path(case_dir) / "beats.jsonl"
    if not path.is_file():
        return None
    beats = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    spoken = [beat for beat in beats if (beat.get("text") or "").strip()]
    summary = {}
    summary_path = Path(case_dir) / "session_summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    # 收尾窗口里补到的半句（只有 MOSS 会产出）。**接在整场回复后面**：
    # 它是同一轮回答的后半段，不是新的一拍。
    settle_path = Path(case_dir) / "settle.json"
    settle_text, settle_continuation = "", False
    if settle_path.is_file():
        settle_payload = json.loads(settle_path.read_text(encoding="utf-8")) or {}
        settle_text = (settle_payload.get("text") or "").strip()
        settle_continuation = bool(settle_payload.get("continuation"))
    first = next((beat.get("output_at_ms") for beat in spoken
                  if beat.get("output_at_ms") is not None), None)
    parts = [(beat.get("text") or "").strip() for beat in spoken]
    if settle_text:
        # 收尾那半句是**同一轮的后半段**（`continuation=True`）就直接续上，否则另起一行。
        # 直接换行会在「前」+「前面着火了，快叫人」之间插一个断行，裁判读到的是两句。
        if settle_continuation and parts:
            parts[-1] += settle_text
        else:
            parts.append(settle_text)
    # 多段 session 不写 settle.json：每段收尾补到的文本记在 plan.json 的 entries 里，逐段补回。
    plan_path = Path(case_dir) / "plan.json"
    entries = []
    if plan_path.is_file():
        entries = [entry for entry in (json.loads(plan_path.read_text(encoding="utf-8")) or {})
                   .get("entries") or [] if entry.get("id") is not None]
    if entries and all("reply_parts" in entry for entry in entries):
        parts = [part for entry in entries for part in entry["reply_parts"] if part]
        settle_text = "\n".join(
            text for entry in entries
            for text in ((entry.get("settle_text") or "").strip(),
                         (entry.get("final_settle_text") or "").strip()) if text)
    elif entries:
        # 2026-11-18 之前的产物没有 `reply_parts`：按段从 beats 重建。
        parts, settles = [], []
        for entry in entries:
            raw = [(beat.get("text") or "").strip() for beat in spoken
                   if beat.get("segment") == entry.get("order")]
            seg = list(raw)
            tail = (entry.get("settle_text") or "").strip()
            if tail:
                settles.append(tail)
                # 段内续接与否没单独落盘：driver 续接时 reply_text 恰为「拍文本 + 收尾」。
                if seg and entry.get("reply_text") == "\n".join(raw) + tail:
                    seg[-1] += tail
                else:
                    seg.append(tail)
            parts.extend(seg)
        settle_text = "\n".join(settles)
    # 同一轮可能跨段，所以在整场拼好之后再合并快照。
    if _sut_of(case_dir) == "moss_live":
        parts = merge_snapshots(parts)
    reply_text = "\n".join(parts)
    # **模式 2 按 cue 边界重切**（见模块 docstring 与 `cue_window.py`）：
    # 交给裁判的只有 cue 之后那段；cue 之前的自触发单独留痕。
    cue_window = _cue_window_of(case_dir, reply_text)
    if cue_window.get("applied"):
        reply_text = cue_window["post_cue_text"]
    # **逐响应切分**：判分对象按细则取「第一次响应」还是「整场」，但两种都要先知道
    # 它到底开了几次口、每次在第几秒。切不出来就退回「整场算一个响应」，并记下来源。
    from agibot.workflows.scene_response_bench import cue_window as cue_mod

    raw_responses = cue_mod.responses_of_case(case_dir, _sut_of(case_dir))
    cue_start_s = cue_window.get("cue_start_s") if cue_window.get("applied") else None
    responses, response_source = [], "none"
    if raw_responses is not None:
        response_source = "raw_events"
        for start_s, text in raw_responses:
            text = (text or "").strip()
            if not text:
                continue
            if cue_start_s is not None and float(start_s or 0.0) < float(cue_start_s):
                continue
            responses.append({"index": len(responses), "text": text,
                              "start_s": round(float(start_s or 0.0), 3)})
        if not responses and reply_text:
            # 事件在、但没切出文本（协议差异或截断），而拍上有：退回整场一段，
            # **不把有回答的场次记成没回答**。
            response_source = "raw_events_empty"
            responses = _responses_from_beats(beats, [reply_text])
    else:
        response_source = "beats"
        responses = _responses_from_beats(beats, parts)
    return {
        "beat_count": len(beats),
        # 「开过口」= 拍内有文本 **或** 收尾窗口补到了文本。只看拍内会漏掉 MOSS 那种
        # 起轮次晚于最后一个拍边界的情形。**按 cue 切过之后以切分结果为准**：
        # 一场可能在 cue 前抢了话、cue 后一个字没说，那种「开过口」不能算数。
        "spoke": (bool(responses) or bool(settle_text)),
        "spoken_beats": [beat.get("beat_index") for beat in spoken],
        "reply_text": reply_text,
        "settle_text": settle_text,
        # **判分对象的原料**：`responses` 是协议层的逐次响应（`start_s` 为会话内秒数），
        # `first_response_text` 给正例/拒绝细则判「第一次出手」，`reply_text` 给负例判整场。
        # `response_source` 说明切分来源：`raw_events`（可信）/ `beats`（退路，整场算一次）。
        "responses": responses,
        "response_count": len(responses),
        "first_response_text": responses[0]["text"] if responses else "",
        "response_source": response_source,
        # cue 切分的结果：`applied` / `pre_cue_text` / `post_cue_text` / 两边各几个响应 /
        # 口径版本。**不计分项的落盘位置**——"cue 前抢话"要从这里读，不从 `reply_text` 读。
        "cue_window": cue_window,
        "first_response_at_s": None if first is None else round(first / 1000.0, 3),
        "response_start_s": responses[0]["start_s"] if responses else None,
        "invited_at_s": [round((beat.get("media_start_ms") or 0) / 1000.0, 3)
                         for beat in spoken],
        "beats": [{"beat_index": beat.get("beat_index"),
                   "media_start_ms": beat.get("media_start_ms"),
                   "media_end_ms": beat.get("media_end_ms"),
                   "output_at_ms": beat.get("output_at_ms"),
                   "text": beat.get("text"),
                   "skipped_reason": beat.get("skipped_reason"),
                   "error": beat.get("error"),
                   "diagnostics": beat.get("diagnostics")} for beat in beats],
        "invitation_mode": summary.get("invitation_mode"),
        "feed_health": summary.get("feed_health"),
        "feed_error": summary.get("feed_error"),
        "complete": summary.get("complete", True),
        # 末段总结的结论：`answered` / `no_summary` / `truncated`。**不进整场分**——整场分
        # 判「委托守住没有」，这个只说明「被问了总结，它答没答」。`None` = 这一批没投语音。
        "summary": summary.get("summary"),
        "gate": summary.get("gate"),
        "segment_settle": summary.get("segment_settle"),
    }


def _cue_window_of(case_dir, fallback_text):
    """模式 2 的 cue 切分结果；模式 1 或切不出来时返回 `{applied: False, reason: ...}`。

    **切不出来不等于没问题**：老产物（没记 `cue_bytes`、`cue_sha256` 又对不上任何在盘文件）
    就落在这条路上。那种情况下 `applied=False`，`reply_text` 退回原口径（可能取到 cue 前
    那句），而 `reason` 会写进产物——复核时能一眼看见「这场的分数是按未切分口径算的」。
    """
    from agibot.workflows.scene_response_bench import cue_window

    case_dir = Path(case_dir)
    summary_path = case_dir / "session_summary.json"
    summary = {}
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8")) or {}
        except ValueError:
            summary = {}
    # 没投 cue 的批次（模式 1、或更早的历史批）不切——那条路上 `reply_text` 就是答案。
    run_path = case_dir / "run.json"
    if run_path.is_file():
        try:
            session = (json.loads(run_path.read_text(encoding="utf-8")) or {}).get("session") or {}
        except ValueError:
            session = {}
        if session.get("cue_mode") not in (None, "audio"):
            return {"applied": False, "reason": "no_cue"}
        if session.get("cue_mode") is None and not summary.get("cue_bytes"):
            return {"applied": False, "reason": "no_cue"}

    split = cue_window.split_by_cue(case_dir, _sut_of(case_dir),
                                    cue_start_ms=None)
    if split.get("reason"):
        return {"applied": False, "reason": split["reason"],
                "cue_start_s": split.get("cue_start_s")}
    return {
        "applied": True,
        "version": split["version"],
        "cue_start_s": split["cue_start_s"],
        "cue_speech_end_s": split.get("cue_speech_end_s"),
        "pre_cue_text": split["pre_cue_text"],
        "post_cue_text": split["post_cue_text"],
        "pre_cue_responses": split["pre_cue_responses"],
        "post_cue_responses": split["post_cue_responses"],
        # 切完发现 cue 后一个字都没有 → 这场的回复是空。记下来，别让它悄悄变成
        # 「沉默」（那是模式 1 的合法结果，模式 2 下不是）。
        "empty_after_cue": not split["post_cue_text"],
    }