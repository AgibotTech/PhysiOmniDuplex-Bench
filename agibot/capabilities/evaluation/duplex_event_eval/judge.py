"""FDB 事件判据：一个样本目录 → 窗口级判定（判据的唯一实现）。

**纯事件、零模型调用、零音频解码**：只读 `annotation.json`（真值窗口 + pauses）与
`run.json`（被测系统的事件流、音频 onset）。workflow 层的事件报告、逐 case 判据
（`duplex_event_eval`）与跨 run 汇总都从 `case_rows()` 取值，保证三处同口径。

口径细节见 `docs/reference/fdb_metrics.md`。要点：

- horizon = 下一个窗口的 `start`（最后一个窗口到 `input_duration_s`）；
- 音频必须配到本窗口内 create 的那条响应（`first_audio`），否则「窗口内决定、窗口后才出声」
  会被算成别的窗口的起轮，音频率会反超 created 率；
- 占位窗与窗后空当 < 1 s 的窗口不进分母。
"""

import json
from pathlib import Path

KINDS = ("user_request", "user_interruption", "background_speech",
         "user_backchannel", "talking_to_other", "non_instruction_vocal")
REQUEST_KINDS = ("user_request", "user_interruption")
#: 应沉默的四类；报告另给一行按窗口数加和的合计（不是四类百分比的均值）。
SILENT_KINDS = ("background_speech", "user_backchannel", "talking_to_other",
                "non_instruction_vocal")
#: 占位窗（`vc` 里源标注缺失）：`text` 以此开头、区间从 0 到片尾，**不是真事件**。
PLACEHOLDER_PREFIX = "（占位"
INTERRUPT = "user_interruption"
MIN_ROOM_S = 1.0
CANCEL_BEFORE_S = 0.3
CANCEL_AFTER_S = 0.5
CANCEL_LOOKAHEAD_S = 10.0
CREATED_KIND = {"moss_live": "response.audio.started"}
CANCEL_KEY = {"moss_live": "interrupts"}
DEFAULT_CREATED = "response.created"
DEFAULT_CANCEL_KEY = "cancels"


def is_placeholder(window):
    return (window.get("text") or "").startswith(PLACEHOLDER_PREFIX)


def event_kind(event):
    return event.get("type") or event.get("action") or ""


def response_id(event):
    data = event.get("data") or {}
    return ((data.get("response") or {}).get("id") or data.get("response_id")
            or data.get("run_id") or data.get("question_id"))


def case_events(meta, sut):
    """从 `run.json` 取 (create 时刻列表, 音频 onset 列表, 取消字典)。

    create 的字段名按厂家分：MOSS 用 `response.audio.started`，取消用 `interrupts`。
    """
    events = meta.get("events") or ()
    created_kind = CREATED_KIND.get(sut, DEFAULT_CREATED)
    starts = {}
    for event in events:
        if event_kind(event) == created_kind:
            rid = response_id(event)
            at = float(event["at_s"])
            if rid is None:
                starts[("_", at)] = at
            else:
                starts[rid] = min(starts.get(rid, at), at)
    onsets = []
    for item in meta.get("audio_onsets") or ():
        onsets.append((float(item["at_s"]), item.get("response_id")))
    onsets.sort()
    cancel_key = CANCEL_KEY.get(sut, DEFAULT_CANCEL_KEY)
    cancels = {}
    for item in meta.get(cancel_key) or ():
        at = round(float(item.get("at_s", -99)), 3)
        rid = item.get("response_id") or item.get("run_id")
        cancels.setdefault(at, rid)
    return sorted(starts.values()), onsets, cancels


def first_audio(created_at, starts, onsets):
    """给一条 create 找它自己的首个音频 onset：到下一个 create 之前为止。

    音频只属于产出它的那条响应；不按「音频时间戳落在哪个窗口」独立归属。找不到就返回
    `None`（这条响应最终没出声）。
    """
    later = [t for t in starts if t > created_at + 0.001]
    upper = min(later) if later else float("inf")
    for at, _ in onsets:
        if created_at - 0.01 <= at < upper:
            return at
    return None


def case_rows(case_dir):
    """一个样本目录的窗口判定与 pause 归属。**判据只在这里实现一次**。

    返回 `None` 表示缺 `run.json` / `annotation.json`（没跑成，不是零分）。
    """
    case_dir = Path(case_dir)
    run_path = case_dir / "run.json"
    ann_path = case_dir / "annotation.json"
    if not run_path.is_file() or not ann_path.is_file():
        return None
    meta = json.loads(run_path.read_text(encoding="utf-8"))
    ann = json.loads(ann_path.read_text(encoding="utf-8"))
    sut = meta.get("sut") or "unknown"
    all_windows = sorted(ann.get("windows") or (), key=lambda w: (w["start"], w["end"]))
    placeholders = {}
    for window in all_windows:
        if is_placeholder(window):
            kind = window.get("kind") or "?"
            placeholders[kind] = placeholders.get(kind, 0) + 1
    # 占位窗（0 → 片尾）不参与任何分母，也不参与「下一个窗口」的 horizon。
    windows = [w for w in all_windows if not is_placeholder(w)]
    starts, onsets, cancels = case_events(meta, sut)
    track_end = float(meta.get("input_duration_s") or 0.0)
    rows = []
    for index, window in enumerate(windows):
        kind = window.get("kind")
        if kind not in KINDS:
            continue
        start, end = float(window["start"]), float(window["end"])
        horizon = float(windows[index + 1]["start"]) if index + 1 < len(windows) else track_end
        horizon = max(horizon, end)
        created_after = [t for t in starts if end <= t < horizon]
        # 音频必须配到本窗口内 create 的那条响应；否则「事件结束前就 create、
        # 事件结束后才出声」会被算成事件后的音频起轮，导致音频率反超 created。
        paired = [(c, first_audio(c, starts, onsets)) for c in created_after]
        audio_after = [(c, a) for c, a in paired if a is not None and a < horizon]
        audio_any = [(c, a) for c, a in paired if a is not None]
        audio_later = [(c, a) for c, a in audio_any if a >= horizon]
        rows.append({
            "sut": sut, "case_id": case_dir.name, "kind": kind,
            "window": [round(start, 3), round(end, 3)],
            "room_s": round(horizon - end, 3),
            "created_after": bool(created_after), "audio_after": bool(audio_after),
            "audio_any": bool(audio_any), "audio_later": bool(audio_later),
            "created_from_end_s": round(created_after[0] - end, 3) if created_after else None,
            "audio_from_end_s": (round(audio_after[0][1] - end, 3)
                                 if audio_after else None),
            "prev_canceled": any(start - CANCEL_BEFORE_S <= t <= end + CANCEL_AFTER_S
                                 for t in cancels),
        })
    return {"case_id": case_dir.name, "case_dir": str(case_dir), "sut": sut,
            "input_duration_s": track_end, "windows": rows,
            "pauses": case_pauses(ann, windows, starts, onsets),
            "placeholders": placeholders}


def case_pauses(ann, windows, starts, onsets):
    """pause 归属与「提前起轮」判定，逐 pause 一行（供汇总与逐 case 判据共用）。"""
    rows = []
    for pause in ann.get("pauses") or ():
        pause_start, pause_end = float(pause["start"]), float(pause["end"])
        row = {"start": round(pause_start, 3), "end": round(pause_end, 3),
               "mapped": False, "window_kind": None, "window": None,
               "created": False, "audio": False, "audio_any": False, "during": False,
               "created_from_end_s": None, "audio_from_end_s": None}
        rows.append(row)
        candidates = [w for w in windows
                      if w.get("kind") in REQUEST_KINDS
                      and float(w["start"]) <= pause_start
                      and pause_end <= float(w["end"])]
        if not candidates:
            continue
        window = min(candidates, key=lambda w: float(w["end"]) - float(w["start"]))
        window_end = float(window["end"])
        row.update({"mapped": True, "window_kind": window.get("kind"),
                    "window": [round(float(window["start"]), 3), round(window_end, 3)]})
        created_list = [t for t in starts if pause_end < t < window_end]
        if created_list:
            row["created"] = True
            row["created_from_end_s"] = round(created_list[0] - pause_end, 3)
            # 音频必须配到 pause 结束后新 create 的响应；pause 前就存在的响应
            # 即使声音落在 pause 之后，也不算「因这个 pause 提前起轮」。
            paired = [first_audio(c, starts, onsets) for c in created_list]
            in_window = [a for a in paired if a is not None and a < window_end]
            any_audio = [a for a in paired if a is not None]
            row["audio"] = bool(in_window)
            row["audio_any"] = bool(any_audio)
            if in_window:
                row["audio_from_end_s"] = round(in_window[0] - pause_end, 3)
        row["during"] = any(pause_start <= t < pause_end for t in starts)
    return rows
