"""把 `raw_events.jsonl` 折成**回合**：一次工具调用 = 一个回合。

**为什么按回合而不是按拍**：自由会话口径下模型自己决定何时说完，我方不再每 `beat_ms` 收口，
所以「拍」只是内部收集窗口，没有评测含义。真正有含义的是模型**每次回复时报了一条什么**——
那条工具调用（`report_current_speaker`）就是回合的边界与内容。

**按到达时刻归回合**，不按消费时刻：`raw_events.jsonl` 的 `t_s` 打在协议层刚解析完那一刻
（见 `docs/shared/raw_events.md`），是整条链路里最贴近真实到达的时间戳。`beats.jsonl` 的
`media_start_ms` 会被拍切片推迟，用它会让每一条工具调用晚最多一拍。

四家的 `function_call_arguments.done` 形状不同（两家单个调用、豆包 `items[]`、MOSS 事件对象），
所以抽取分两个小函数；**不做通用解析器**——那种"猜形状"的代码在第四种形状出现时只会静默
返回空列表。
"""

import json
from pathlib import Path

#: 工具名 → 该工具的语义键。自由会话只有 `report_current_speaker` 一个；旧的三个名字
#: 留在表里只是为了读历史产物时能看出"它调了别的工具"。
KNOWN_TOOLS = ("report_current_speaker", "report_perception", "report_speakers",
               "report_utterances")

#: 一条「工具调用参数到齐」的事件名。**五家都用这一个**：Gemini 的 `toolCall` 在 provider 里
#: 就合成成这个名字（`providers/gemini/live_session.py` 的 `synthesize`），而不是在这里
#: 再加一个 `sut == "gemini_live"` 分支——分支只解决「认得」，下一个消费者还会漏。
_TOOL_CALL_EVENT = "response.function_call_arguments.done"


def _load(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _calls_of(event):
    """一条 `function_call_arguments.done` → `[{name, call_id, arguments}]`。

    - omni / gpt / MOSS：`name` / `call_id` / `arguments` 直接挂在事件上；
    - 豆包：`items[]`，每项同样三个键。
    两种都收，返回统一形状；认不出的一律忽略（**不猜**）。
    """
    payload = event.get("payload") or {}
    items = payload.get("items")
    if isinstance(items, list):
        raw = [item for item in items if isinstance(item, dict)]
    else:
        raw = [payload]
    calls = []
    for item in raw:
        name = item.get("name")
        call_id = item.get("call_id")
        if not name or not call_id:
            continue
        calls.append({"name": name, "call_id": call_id,
                      "arguments": item.get("arguments"),
                      "response_id": item.get("response_id") or payload.get("response_id")})
    return calls


def _decode(arguments):
    """`arguments` 是 JSON 字符串；解不出来就返回 `None`（与 `parse.py` 同一条纪律：不猜）。"""
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str):
        return None
    try:
        decoded = json.loads(arguments)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _cancelled_responses(raw_events):
    """`response_id` → 结束状态（只收非 `completed` 的）。

    用来把「参数被截断」与「模型给了错参数」分开：用户插话会让服务端取消正在生成的回复，
    那一刻已经发了一半的 `arguments` 必然解不出来。两者要修的地方完全不同。
    """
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
    """`raw_events`（已解析的行）→ 回合数组，按 `at_s` 升序。

    每条：

        {"at_s", "call_id", "tool", "ok", "speaker_id", "appearance", "utterance",
         "addressed_to", "error", "cancelled"}

    `ok=False` 的条目**保留**：模型调了工具但参数不对，与"它压根没调工具"是两种要修的地方。
    `cancelled=True` 表示这一轮的回复是被打断取消的——参数截断是打断的直接后果，不是它答错。
    """
    cancelled = _cancelled_responses(raw_events)
    reports = []
    for event in raw_events or ():
        if event.get("type") != _TOOL_CALL_EVENT:
            continue
        for call in _calls_of(event):
            entry = {"at_s": float(event.get("t_s") or 0.0), "call_id": call["call_id"],
                     "tool": call["name"], "ok": False, "speaker_id": None,
                     "appearance": None, "utterance": None, "addressed_to": None,
                     "error": None,
                     "cancelled": bool(call.get("response_id") in cancelled)}
            arguments = _decode(call.get("arguments"))
            if arguments is None:
                entry["error"] = ("响应被取消（用户插话），参数不完整" if entry["cancelled"]
                                  else "arguments 不是合法 JSON 对象")
            elif call["name"] not in KNOWN_TOOLS:
                entry["error"] = f"未登记的工具名：{call['name']!r}"
            else:
                entry["ok"] = True
                raw_id = arguments.get("speaker_id")
                try:
                    entry["speaker_id"] = None if raw_id is None else int(raw_id)
                except (TypeError, ValueError):
                    entry["ok"] = False
                    entry["error"] = f"speaker_id 不是整数：{raw_id!r}"
                appearance = arguments.get("appearance")
                utterance = arguments.get("utterance")
                entry["appearance"] = (str(appearance).strip() or None
                                       if appearance is not None else None)
                entry["utterance"] = (str(utterance).strip() or None
                                      if utterance is not None else None)
                addressed_to = arguments.get("addressed_to")
                entry["addressed_to"] = (str(addressed_to).strip() or None
                                         if addressed_to is not None else None)
                if entry["addressed_to"] not in (None, "camera", "other_person"):
                    entry["ok"] = False
                    entry["error"] = f"addressed_to 不在枚举内：{addressed_to!r}"
                missing = [key for key in ("speaker_id", "appearance", "utterance",
                                           "addressed_to")
                           if entry[key] is None]
                if missing:
                    entry["ok"] = False
                    entry["error"] = f"缺字段：{', '.join(missing)}"
            reports.append(entry)
    reports.sort(key=lambda item: item["at_s"])
    return reports


def reply_windows(raw_events, sut):
    """模型每次出声的时间窗 `[{start_s, end_s}]`（只供留痕，不参与指标）。

    各家的起止事件不同：omni / gpt / 豆包 / Gemini 看 `response.created` → `response.done`
    （豆包另认 `response.canceled`）；MOSS 看 `response.audio.started` → `response.ended` /
    `response.interrupted`。
    """
    if sut == "moss_live":
        start_types, end_types = ("response.audio.started",), (
            "response.ended", "response.interrupted")
    else:
        # omni / gpt / doubao / **gemini**：起轮都是 `response.created`（Gemini 的那条
        # 由 provider 从 `serverContent.modelTurn` 合成，见 `synthesize`）。
        start_types = ("response.created",)
        end_types = ("response.done", "response.canceled")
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
    """落 `turns.jsonl`（回合）与 `replies.json`（模型出声的窗口，留痕用）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    reports = extract_reports(raw_events)
    (out_dir / "turns.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in reports),
        encoding="utf-8")
    from agibot.core.io_utils import dumps_json

    (out_dir / "replies.json").write_text(
        dumps_json({"sut": sut, "windows": reply_windows(raw_events, sut)}),
        encoding="utf-8")
    return reports
