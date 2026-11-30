"""把 `raw_events.jsonl` 折成**回报**：一次 `report_object_bbox` 调用 = 一条回报。

与 `perception_bench.turns` 同一套事件口径（五家都归一成 `response.function_call_arguments.done`，
豆包的 `items[]` 要展开），**但不 import 它**：workflow 之间只经 `_shared/` 共享代码（C14），
而那份抽取绑死了 `speaker_id / appearance / utterance` 三个字段，这里要的是 `bbox_xyxy`。

**按到达时刻归回报**，时间戳取 `raw_events.t_s`（协议层刚解析完那一刻，整条链路里最贴近真实
到达的点），与 `feed_timeline.csv` 同一个零点——这是「回报在 cue 之前还是之后」能判出来的前提。

**不猜**：`arguments` 解不出来、工具名不认识、`bbox_xyxy` 缺失，一律保留成 `ok=False` 并写明
原因，与「模型压根没调工具」分开。被取消的响应（用户插话 / 服务端打断）参数常被截断，单独标
`cancelled=True`：那是打断的后果，不是模型答错。
"""

import json
from pathlib import Path

#: 工具名。与 `data/taxonomies/object_perception_tools.json` 同步；别的名字一律 `ok=False`。
TOOL_NAME = "report_object_bbox"

#: 一条「工具调用参数到齐」的事件名。五家都用这一个：Gemini 的 `toolCall` 在 provider 里合成成
#: 这个名字（`providers/gemini/live_session.py` 的 `synthesize`），不要在这里再加 SUT 分支。
_TOOL_CALL_EVENT = "response.function_call_arguments.done"


def _calls_of(event):
    """一条 `function_call_arguments.done` → `[{name, call_id, arguments, response_id}]`。

    omni / gpt / MOSS：字段直接挂在 payload 上；豆包：`items[]` 每项同样几个键。两种都收，
    认不出的（没有 name / call_id）忽略，**不猜**。
    """
    payload = event.get("payload") or {}
    items = payload.get("items")
    raw = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else [payload]
    calls = []
    for item in raw:
        name, call_id = item.get("name"), item.get("call_id")
        if not name or not call_id:
            continue
        calls.append({"name": name, "call_id": call_id, "arguments": item.get("arguments"),
                      "response_id": item.get("response_id") or payload.get("response_id")})
    return calls


def _decode(arguments):
    """`arguments` 是 JSON 字符串（豆包有时被二次编码）；解不出来返回 `None`，不猜。"""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    return arguments if isinstance(arguments, dict) else None


def _bbox_of(arguments):
    """取 `bbox_xyxy`，容忍**一层**二次编码（`"bbox_xyxy": "[1,2,3,4]"`，豆包 1.3 实测会这样）。"""
    raw = arguments.get("bbox_xyxy")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return raw
    return raw


def _cancelled_responses(raw_events):
    """`response_id` → 结束状态（只收非 `completed` 的），把「参数被截断」与「模型给了错参数」分开。"""
    cancelled = {}
    for event in raw_events or ():
        if event.get("type") != "response.done":
            continue
        response = (event.get("payload") or {}).get("response") or {}
        status = response.get("status")
        if status and status != "completed" and response.get("id"):
            cancelled[response["id"]] = status
    return cancelled


def extract_reports(raw_events):
    """`raw_events`（已解析的行）→ 回报数组，按 `at_s` 升序。

        {"at_s", "call_id", "tool", "ok", "bbox_xyxy", "error", "cancelled"}

    `ok=False` 的条目**保留**：调了工具但参数不对，与「没调工具」要修的地方不同。
    `bbox_xyxy` 在这里只做「取出来」，**格式校验放在 `object_box_eval.validate_bbox`**——这一层不丢信息，
    判据层才决定什么算合规。
    """
    cancelled = _cancelled_responses(raw_events)
    reports = []
    for event in raw_events or ():
        if event.get("type") != _TOOL_CALL_EVENT:
            continue
        for call in _calls_of(event):
            entry = {"at_s": float(event.get("t_s") or 0.0), "call_id": call["call_id"],
                     "tool": call["name"], "ok": False, "bbox_xyxy": None, "error": None,
                     "cancelled": bool(call.get("response_id") in cancelled)}
            arguments = _decode(call.get("arguments"))
            if arguments is None:
                entry["error"] = ("响应被取消（打断），参数不完整" if entry["cancelled"]
                                  else "arguments 不是合法 JSON 对象")
            elif call["name"] != TOOL_NAME:
                entry["error"] = f"未登记的工具名：{call['name']!r}"
            elif "bbox_xyxy" not in arguments:
                entry["error"] = "缺字段：bbox_xyxy"
            else:
                entry["ok"] = True
                entry["bbox_xyxy"] = _bbox_of(arguments)
            reports.append(entry)
    reports.sort(key=lambda item: item["at_s"])
    return reports


def reply_windows(raw_events, sut):
    """模型每次出声的时间窗 `[{start_s, end_s}]`（只留痕，不进指标）。起止事件各家不同。"""
    if sut == "moss_live":
        start_types, end_types = ("response.audio.started",), (
            "response.ended", "response.interrupted")
    else:
        start_types, end_types = ("response.created",), ("response.done", "response.canceled")
    windows, opened = [], None
    for event in raw_events or ():
        kind = event.get("type")
        at = float(event.get("t_s") or 0.0)
        if kind in start_types and opened is None:
            opened = at
        elif kind in end_types and opened is not None:
            windows.append({"start_s": round(opened, 3), "end_s": round(at, 3)})
            opened = None
    return windows


def write_turns(raw_events, out_dir, *, sut):
    """落 `turns.jsonl`（回报）与 `replies.json`（出声窗口）。文件名沿用感知线，让续跑判据同形。"""
    from agibot.core.io_utils import dumps_json

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    reports = extract_reports(raw_events)
    (out_dir / "turns.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in reports),
        encoding="utf-8")
    (out_dir / "replies.json").write_text(
        dumps_json({"sut": sut, "windows": reply_windows(raw_events, sut)}), encoding="utf-8")
    return reports
