"""按 SUT 建会话：**五条分支只此一份**。

`perception_bench` 与 `scene_response_bench` 过去各写一遍同样的 `if sut == "doubao_duplex" /
"gpt_realtime" / "moss_live" / else omni`，两份的相似度只有 0.43，但每一条分支的**理由**
（哪家只能给一次指令、哪家没有 commit、哪家的帧率要显式声明）都是同一个协议事实。
抄两遍的直接后果：加第五家要改两处，漏一处就是「某条线悄悄少了一种能力」。

## 指令通道的真值

「`instruction_channel`」记的是**任务指令从哪条通道进去**，不是「人设从哪进去」：

| | 人设 | 逐拍任务指令 | channel |
| --- | --- | --- | --- |
| omni / gpt，有任务指令 | `session.update` | `response.create(instructions=)` | `per_response` |
| omni / gpt，无任务指令 | `session.update` | — | `session` |
| 豆包 / MOSS，有 tools | 不给 | `session.create.instructions`（一次）+ `tools` | `session_tools` |
| 豆包 / MOSS，无 tools | 给 `instructions` | 同上 | `session` |
| gemini，有 tools | `setup.system_instruction` | 无（`clientContent` 只发一句「继续」） | `session_tools` |
| gemini，无 tools | `setup.system_instruction` | 同上 | `session` |

**豆包 / MOSS 只收一次指令**，所以给了 `task_instruction` 就**只发它、不发人设**——实测把
「你是服务机器人」拼在前面会让豆包退回对话模式（7 拍 0 拍有 JSON）。这条不是配置偏好，
是那两家的协议边界；调用方不需要重复表达。

**Gemini 不能记成 `per_response`**：它没有 `response.create(instructions=)`，若照 omni 的形态
记，`stream._exchange` 每拍都会调到一个不存在的能力——要么 `AttributeError`，要么（更坏）
「静默一拍都没发指令」而指纹里写着 `per_response`。它的任务与人设都在 `setup` 里一次给完，
逐拍只发一句不带任务内容的「继续」（见 `gemini_stream.py` 模块头）。

## 与 `full_duplex_bench` 的关系

全双工那条线**不用这个工厂**：它走 `providers/<家>/run_duplex()`（整段异步、一次拿回全轨），
不是逐拍驱动。两者共享的只有 `providers/` 与默认值；驱动语义不同，合并进来只会让两边都变复杂。
"""

from agibot.workflows._shared.realtime_session.doubao_stream import DoubaoStreamSession
from agibot.workflows._shared.realtime_session.gemini_stream import GeminiStreamSession
from agibot.workflows._shared.realtime_session.gpt_realtime_stream import GptRealtimeStreamSession
from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession
from agibot.workflows._shared.realtime_session.omni_stream import OmniStreamSession

__all__ = ["STREAM_SUTS", "ALL", "BOTH", "default_model", "default_fps", "open_session"]

#: 逐拍驱动能接的五家。`none` / `both` / `all` 是**跑批范围**而不是被测系统，不在这里。
STREAM_SUTS = ("dashscope_omni", "doubao_duplex", "moss_live", "gpt_realtime", "gemini_live")
#: `--sut both` / `all` 展开成哪几家。顺序即串行顺序（MOSS 并发上限 = 1，必须排在链上而不是并行）。
BOTH = ("dashscope_omni", "doubao_duplex")
ALL = STREAM_SUTS

#: 本家默认推帧率。**没列出的家一律 2.0**。
#:
#: Gemini 是唯一按 1 FPS 的：厂商文档三处写明「服务端按 1 FPS 处理，再高也没用」
#: （Gemini Live 官方文档）。推 2 fps 只是一半被服务端丢掉，
#: 白付一半 video token 与上行带宽。
DEFAULT_FPS_BY_SUT = {"gemini_live": 1.0}


def default_fps(sut):
    """该家的默认推帧率。`--fps` 没给时用这个；给了就以 CLI 为准。"""
    return DEFAULT_FPS_BY_SUT.get(sut, 2.0)


def default_model(sut):
    """该家的默认模型 id。**从 provider 读，不手抄**——抄一份就会在改默认值时漏一处。"""
    from agibot.providers.doubao import DEFAULT_MODEL as DOUBAO
    from agibot.providers.gemini import DEFAULT_MODEL as GEMINI
    from agibot.providers.gpt_realtime import DEFAULT_MODEL as GPT
    from agibot.providers.moss import DEFAULT_MODEL as MOSS
    from agibot.providers.omni import DEFAULT_MODEL as OMNI

    models = {"dashscope_omni": OMNI, "doubao_duplex": DOUBAO,
              "moss_live": MOSS, "gpt_realtime": GPT, "gemini_live": GEMINI}
    if sut not in models:
        raise ValueError(f"未知 SUT {sut!r}，可选：{list(models)}")
    return models[sut]


def open_session(sut, *, model=None, system=None, task_instruction=None, tools=None,
                 beat_ms=3000, fps=2.0, autonomous=False, vad_threshold=None,
                 silence_duration_ms=None, interrupt_response=False, truncation=None,
                 capture_audio=False, language_code="cmn"):
    """按 SUT 建一个会话。返回 `(session, instruction_channel)`。

    - `system`：会话人设。omni / gpt / gemini 用它，豆包 / MOSS 只有没给 `task_instruction` 时才用；
    - `task_instruction`：任务指令。给了就说明这条线要「每拍问一件事」；
    - `tools`：Function Calling 的 schema 列表。**五家都收**，形态差异在 provider 层收口
      （omni 要包一层 `function`、gemini 要拆成 `function_declarations`、另三家是 OpenAI 形）；
    - `language_code`：**只有 gemini 认**（它把语言写进 `speech_config` 与
      `input_audio_transcription.language_codes`）。默认 `"cmn"`（场景线历史口径）；给 `None`
      表示不下发语言，让模型自己判断——翻译线需要这个：目标语言是粤语的场次被钉成普通话
      合成，等于把题做错了一半；
    - `capture_audio`：落盘系统返回的语音（翻译线用，要听粤语等方向对不对）。omni / gpt 默认只要
      文本，开了就改成 text+audio 输出；豆包 / gemini 本来就出音频。**MOSS 不支持**（下行是不带
      字节数的二进制帧）：传了会抛，不静默丢；
    - `interrupt_response`：服务端 VAD 判到用户开口时要不要取消正在生成的回复。
      只对 omni / gpt 有可配的开关；豆包 / MOSS / gemini 是服务端自己的行为，改不了也不需要改。

    `autonomous=True` 时 omni / 豆包 / gpt / gemini 都不发邀请信号，轮次交给服务端 VAD；MOSS 本来如此。
    """
    if sut not in STREAM_SUTS:
        raise ValueError(f"未知 SUT {sut!r}，可选：{list(STREAM_SUTS)}")
    model = model or default_model(sut)

    if sut == "doubao_duplex":
        # 只收一次指令：有任务指令就只发任务指令（见模块头「指令通道的真值」）。
        return (DoubaoStreamSession(model=model,
                                    instructions=(task_instruction
                                                  if task_instruction is not None else system),
                                    tools=tuple(tools or ()), autonomous=autonomous,
                                    capture_audio=capture_audio),
                "session_tools" if tools else "session")

    if sut == "gpt_realtime":
        kwargs = {"autonomous": autonomous, "tools": tuple(tools or ()),
                  "interrupt_response": interrupt_response,
                  # 上下文超限时的裁法。长会话（多片段 session）不设会成片失败，见 driver。
                  "truncation": truncation, "capture_audio": capture_audio}
        if vad_threshold is not None:
            kwargs["vad_threshold"] = vad_threshold
        if silence_duration_ms is not None:
            kwargs["silence_duration_ms"] = silence_duration_ms
        return (GptRealtimeStreamSession(model=model, instructions=system, **kwargs),
                "session_tools" if tools else
                ("per_response" if task_instruction is not None else "session"))

    if sut == "moss_live":
        return (MossStreamSession(model=model,
                                  instructions=(task_instruction
                                                if task_instruction is not None else system),
                                  tools=tuple(tools or ()), beat_ms=beat_ms,
                                  # 服务端默认 1000 ms 一帧；不声明就等于把 fps 参数作废
                                  video_interval_ms=int(round(1000.0 / (fps or 1.0))),
                                  capture_audio=capture_audio),
                "session_tools" if tools else "session")

    if sut == "gemini_live":
        # **没有 `per_response` 这一档**：本家没有 `response.create(instructions=)`。
        # 有任务指令时也只用 `system`（调用方目前两条线都不传 `task_instruction`）。
        kwargs = {"autonomous": autonomous, "tools": tuple(tools or ()),
                  "capture_audio": capture_audio, "language_code": language_code}
        if silence_duration_ms is not None:
            kwargs["silence_duration_ms"] = silence_duration_ms
        if truncation:
            # 本家的上下文闸不按 token 裁历史，而是靠 `context_window_compression` 的滑动窗口；
            # 调用方传进来的 GPT 专用 truncation 在这里换算成触发水位（不传就下服务端默认）。
            kwargs["compression_tokens"] = int(truncation.get("token_limits", {})
                                               .get("post_instructions") or 0) or None
        return (GeminiStreamSession(model=model, instructions=system, **kwargs),
                "session_tools" if tools else "session")

    # omni：有任务指令时由 `stream.py` 的 `response.create(instructions=)` 发，不进构造函数；
    # 这里只用 `task_instruction` 判断这一条线是不是「每拍问一件」的口径。
    return (OmniStreamSession(model=model, instructions=system, autonomous=autonomous,
                              tools=tuple(tools or ()),
                              interrupt_response=interrupt_response,
                              capture_audio=capture_audio),
            "session_tools" if tools else
            ("per_response" if task_instruction is not None else "session"))
