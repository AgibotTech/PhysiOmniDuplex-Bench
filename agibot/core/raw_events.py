"""`raw_events.jsonl`：不经拍切片聚合的原始协议事件留痕，供复核用。

设计背景、打点位置的取舍、与 `beats.jsonl` 的关系见 [`docs/shared/raw_events.md`](../../docs/shared/raw_events.md)
——**改这个模块前先看那份文档**，里面记录了为什么时间戳不能打在 `read_response`/`_collect`
这类被拍切片推迟的消费点上，而要打在事件生产的那一刻。

本模块只做两件事，不碰任何会话协议，也不依赖任何 workflow（被 `providers/` 与
`workflows/_shared/` 两侧共用，放在 `core/` 才不违反分层——`providers/` 不能依赖
`workflows/`，见 `docs/principles/ARCHITECTURE.md` §2）：

- `redact_payload`：把已知的音频 base64 字段换成 `{"bytes": N}`，避免证据文件因为完整音频块
  膨胀；
- `write_raw_events`：落盘，`events` 为空时不写文件（没有证据不是"空证据"）。

落盘格式不进评分链路，字段只有三个：`t_s`（相对会话起始的墙钟秒数）、`type`（事件类型）、
`payload`（原始字段，音频已裁剪）。
"""

import base64
import json
from pathlib import Path

#: 事件类型 -> 该事件 payload 里存音频 base64 的字段名。三家协议里**服务端下行**带音频
#: base64 的事件只有这两种（omni 目前这条线 `modalities: ["text"]`，不会真的触发，但保留
#: 规则的通用性以防将来开音频输出；MOSS 的音频是二进制帧，走的是另一条路径，见
#: `on_event` 回调里 `kind == "binary"` 的分支，本就不含音频字节，不需要这张表处理）。
AUDIO_B64_FIELDS = {
    "response.audio.delta": "delta",
    "response.output_audio.delta": "delta",
}

_SECRET_FIELDS = {"apikey", "api_key", "api-key", "authorization", "token", "access_token"}


def _redact_secrets(value):
    """递归清掉敏感字段；没有命中时保留原对象，兼容既有纯事件的零拷贝口径。"""
    if isinstance(value, dict):
        changed = False
        redacted = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_FIELDS:
                clean = "[REDACTED]"
            else:
                clean = _redact_secrets(item)
            redacted[key] = clean
            changed = changed or clean is not item
        return redacted if changed else value
    if isinstance(value, list):
        redacted = [_redact_secrets(item) for item in value]
        return redacted if any(a is not b for a, b in zip(redacted, value)) else value
    if isinstance(value, tuple):
        redacted = tuple(_redact_secrets(item) for item in value)
        return redacted if any(a is not b for a, b in zip(redacted, value)) else value
    return value


def redact_payload(event_type, payload):
    """把已知的音频 base64 字段换成 `{"bytes": N}`（解码后的真实字节数），其余字段原样返回。

    `N` 按 base64 解码失败就退回字符串长度——那种情况本身已经是异常数据，留一个近似值
    比抛错更有用（这是证据文件，不是协议校验）。
    """
    redacted = _redact_secrets(payload)
    field = AUDIO_B64_FIELDS.get(event_type)
    if not field or not isinstance(redacted, dict):
        return redacted
    value = redacted.get(field)
    if not isinstance(value, str):
        return redacted
    # 即使递归清洗没有命中也不能改原 payload；已有调用方依赖这个纯函数契约。
    redacted = dict(redacted)
    try:
        size = len(base64.b64decode(value, validate=False))
    except (ValueError, TypeError):
        size = len(value)
    redacted[field] = {"bytes": size}
    return redacted


#: 下行音频都是 s16le 单声道：omni / gpt / gemini / 豆包 24 kHz（omni 见 `OUTPUT_SAMPLE_RATE`，
#: 豆包见 `providers/doubao/live_session.py` 模块头），**MOSS 48 kHz**（`run_duplex` 的
#: `sample_rate=48000`）。MOSS 的下行是裸 PCM 二进制帧，`on_event("binary", None)` 里没有字节，
#: 要从 provider 的 `on_binary` 钩子拿，走 `AudioTap.feed_pcm`。
REPLY_AUDIO_RATE = 24000
MOSS_REPLY_AUDIO_RATE = 48000


class AudioTap:
    """把下行音频 base64 块**在被 `redact_payload` 裁成字节数之前**截下来。

    `feed` 在各家 `_record_raw_event` 里、与 raw_events 同一个点调用，`t_s` 与 `raw_events.jsonl`
    同源，所以音频块能和事件、`beats.jsonl` 并读。只解码 `AUDIO_B64_FIELDS` 登记的事件类型。
    """

    def __init__(self, sample_rate=REPLY_AUDIO_RATE):
        self.chunks = []  # [(t_s, bytes)]
        self.sample_rate = sample_rate

    def feed_pcm(self, data, t_s):
        """直接收裸 PCM 块（MOSS 的二进制帧）。空块忽略。"""
        if data:
            self.chunks.append((float(t_s), bytes(data)))

    def feed(self, event_type, payload, t_s):
        field = AUDIO_B64_FIELDS.get(event_type)
        if not field or not isinstance(payload, dict):
            return
        value = payload.get(field)
        if not isinstance(value, str):
            return
        try:
            self.chunks.append((float(t_s), base64.b64decode(value, validate=False)))
        except (ValueError, TypeError):
            pass


def write_reply_audio(tap, out_dir):
    """落 `reply_audio.wav`（把各块首尾相接）与 `reply_audio.json`（每块的到达时刻与成片内偏移）。

    **成片是拼接，不是按墙钟摆放**：块之间的静默不补，所以成片时长 ≤ 实际说话跨度；
    要对齐到会话时间，用 json 里每块的 `t_s`（与 `raw_events.jsonl` 同零点）。没有块不写文件。
    """
    if tap is None or not tap.chunks:
        return None
    import wave

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rate = tap.sample_rate
    pcm = b"".join(chunk for _, chunk in tap.chunks)
    with wave.open(str(out_dir / "reply_audio.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    index, offset = [], 0
    for t_s, chunk in tap.chunks:
        index.append({"t_s": round(t_s, 3), "offset_s": round(offset / 2 / rate, 3),
                      "duration_s": round(len(chunk) / 2 / rate, 3)})
        offset += len(chunk)
    (out_dir / "reply_audio.json").write_text(
        json.dumps({"sample_rate": rate, "format": "s16le mono",
                    "duration_s": round(offset / 2 / rate, 3), "chunks": index},
                   ensure_ascii=False), encoding="utf-8")
    return out_dir / "reply_audio.wav"


def write_raw_events(events, out_dir):
    """落 `raw_events.jsonl`。`events` 是 `[{"t_s": float, "type": str, "payload": ...}, ...]`。

    没有事件（会话没打开成功、或这一家还没接上这套记录）时不写文件，不写一个空文件占位。
    """
    if not events:
        return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "raw_events.jsonl"
    path.write_text(
        "".join(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
                for event in events),
        encoding="utf-8")
    return path
