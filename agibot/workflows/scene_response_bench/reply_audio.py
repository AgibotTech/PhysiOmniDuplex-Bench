"""把一场的 `reply_audio.wav` 按**响应**切成 `reply_audio_r<N>.wav`，并在索引里配上每次响应的文字。

输入都是已落盘的产物（不调模型、不花钱），所以对旧批次也能补跑：

- `reply_audio.wav` / `reply_audio.json`：整场下行语音（首尾相接）与每块的到达时刻 `t_s`、
  成片内偏移 `offset_s`（见 `agibot.core.raw_events.write_reply_audio`）；
- `raw_events.jsonl`：每次响应的起止事件与文字（五家事件表同 `cue_window._RESPONSES`）。

**切到「一次响应」为止，不到「一句话」**：服务端只给文字增量与音频块，两者没有逐字时间戳。
块归属按**到达时刻**：落在哪次响应的 `[起, 止]` 里就属于哪次（止之后到下一次起之前到达的
迟到块并入前一次，不丢）。**到达时刻不是播放时刻**——音频块到得比播放快，所以响应内部的
时间只能用成片内偏移（`offset_s`），不能拿 `t_s` 当「第几秒说的」。
"""

import json
import wave
from pathlib import Path

from agibot.workflows.scene_response_bench import cue_window


def _response_spans(sut, raw_events):
    """→ `[{start_s, end_s, text}]`。认不出这一家返回 `None`。"""
    spec = cue_window._RESPONSES.get(sut)
    if spec is None:
        return None
    spans, current = [], None
    for event in raw_events or ():
        kind, payload, t_s = event.get("type"), event.get("payload") or {}, event.get("t_s") or 0.0
        if kind in spec["start"]:
            current = {"start_s": t_s, "end_s": None, "done": None, "parts": []}
            spans.append(current)
        elif current is None:
            continue
        elif kind in spec["text"]:
            text = (payload.get("text") or "").strip()
            if text:
                current["done"] = text
        elif kind in spec["delta"]:
            text = (payload.get("text") if spec["snapshot"] else payload.get("delta")) or ""
            if text.strip():
                if spec["snapshot"]:
                    current["done"] = text.strip()
                else:
                    current["parts"].append(text)
        elif kind in spec["end"]:
            current["end_s"] = t_s
            current = None
    return [{"start_s": s["start_s"], "end_s": s["end_s"],
             "text": (s["done"] or "".join(s["parts"])).strip()} for s in spans]


def split_reply_audio(case_dir, sut):
    """切分并写 `reply_audio_r<N>.wav` + 在 `reply_audio.json` 里补 `responses`。

    返回响应列表；没有音频、没有 raw_events 或认不出这一家返回 `None`（不静默写空）。
    重复调用幂等（覆盖同名文件）。
    """
    case_dir = Path(case_dir)
    wav_path, index_path = case_dir / "reply_audio.wav", case_dir / "reply_audio.json"
    raw_path = case_dir / "raw_events.jsonl"
    if not (wav_path.is_file() and index_path.is_file() and raw_path.is_file()):
        return None
    spans = _response_spans(sut, [json.loads(line) for line in
                                  raw_path.read_text(encoding="utf-8").splitlines() if line.strip()])
    if not spans:
        return None
    index = json.loads(index_path.read_text(encoding="utf-8"))
    rate = index["sample_rate"]
    with wave.open(str(wav_path)) as handle:
        pcm = handle.readframes(handle.getnframes())

    groups = [[] for _ in spans]
    for chunk in index["chunks"]:
        # 最后一个「起 ≤ 到达时刻」的响应；早于第一次响应起点的块并入第一次
        owner = 0
        for i, span in enumerate(spans):
            if span["start_s"] <= chunk["t_s"] + 1e-6:
                owner = i
        groups[owner].append(chunk)

    responses = []
    for i, (span, chunks) in enumerate(zip(spans, groups), start=1):
        entry = {"index": i, "start_s": span["start_s"], "end_s": span["end_s"],
                 "text": span["text"], "file": None, "offset_s": None, "duration_s": 0.0}
        if chunks:
            lo = int(round(chunks[0]["offset_s"] * rate)) * 2
            hi = int(round((chunks[-1]["offset_s"] + chunks[-1]["duration_s"]) * rate)) * 2
            name = f"reply_audio_r{i}.wav"
            with wave.open(str(case_dir / name), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(rate)
                out.writeframes(pcm[lo:hi])
            entry.update(file=name, offset_s=chunks[0]["offset_s"],
                         duration_s=round((hi - lo) / 2 / rate, 3))
        responses.append(entry)
    index["responses"] = responses
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return responses
