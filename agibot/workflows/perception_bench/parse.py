"""模型输出的解析：两条路——自由文本里的 JSON，和 Function Calling 的参数。

**解析失败不算错**。模型可能回一段解释、半截 JSON、或者干脆只说话了——那都是这条链路的
真实观测结果。把"没按格式回答"记成 0 分会与"按格式答错"混成一个数，而两者要修的地方
完全不同（一个是 instruction following，一个是感知能力）。

文本那条与 `multimodal_benchmark/harness/tasks.py:parse_output` 同一套宽容度（去代码块标记
→ 直解 → 正则抓一个 `{...}` 块），但不 import 那条 workflow 的模块（C14）；只有二十行，
复制过来比把它挪进 `_shared/` 更省事——挪动会让那条已经上线的链路跟着改 import。

工具那条（`parse_tool_calls`）是豆包 1.3.0.0 的 `response.function_call_arguments.done`：
`items` 是数组（一轮可并行多个），每项 `arguments` 是 **JSON 字符串**，要再解一层。
"""

import json
import re

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

#: 工具名 → 它填的是合并结果里的哪个键。两个窄工具的字段互不重叠，可以直接摊平。
#: `report_perception` 是 **MOSS 用的合并工具**（它在一次回答里就填全两个字段）；
#: 豆包那条路的同名工具**不可用**（真实素材上调用率 2/15，逐拍三通道口径的实测结论），
#: 留在这里只是为了让解析层认得这个形状，不影响豆包的会话配置。
#:
#: `report_scene` / `report_speakers` / `report_utterances` / `report_perception` 都是
#: **legacy 形状**（逐拍三通道口径，2026-11-26 退役）：留着这一项是为了让 `parse` 还能读历史
#: `beats.jsonl`。自由会话口径的工具是 `report_current_speaker`，它**不走这里**——那个走
#: `turns.py` 从 `raw_events.jsonl` 按到达时刻抽回合。
_TOOL_FIELDS = {
    "report_speakers": ("speakers",),
    "report_utterances": ("utterances",),
    "report_scene": ("scene",),
    "report_perception": ("speakers", "utterances"),
}


def parse_tool_calls(items):
    """`response.function_call_arguments.done` 的 `items` → `(parsed, details)`。

    `parsed` 摊平成与 `parse_perception` 同形的 dict（`speakers` / `utterances`），
    下游 `perception_eval` 不必知道输出是走工具还是走自由文本。**认不出的工具名不摊平**，
    但会出现在 `details` 里——静默丢掉会让"它调了个别的工具"与"它没调工具"变成同一件事。

    `details` 逐项记 `{name, call_id, ok, error, double_encoded}`，供 `beats.jsonl` 留存证据。

    **值可能被二次编码**。实测 1.3.0.0 回的是
    `{"speakers": "[{\\"id\\": \\"0\\", ...}]"}`：外层解开之后 `speakers` 的值仍是一串
    JSON 文本。不展开的话 `model_boxes()` 拿到 `str` 会直接返回空——把"模型给了框"
    记成"没给框"。所以每个值都再试一次，`details` 里标 `double_encoded`。
    """
    merged, details = {}, []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        raw = item.get("arguments")
        entry = {"name": name, "call_id": item.get("call_id"), "ok": False, "error": None,
                 "double_encoded": False}
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            entry["error"] = f"arguments 不是合法 JSON：{exc}"
            details.append(entry)
            continue
        if not isinstance(arguments, dict):
            entry["error"] = f"arguments 不是对象：{type(arguments).__name__}"
            details.append(entry)
            continue
        fields = _TOOL_FIELDS.get(name)
        if fields is None:
            entry["error"] = f"未登记的工具名：{name!r}（参数保留在 details 里）"
            entry["arguments"] = arguments
            details.append(entry)
            continue
        for field in fields:
            if field not in arguments:
                continue
            value, decoded = _decode_nested(arguments[field])
            entry["double_encoded"] = entry["double_encoded"] or decoded
            merged[field] = value
        entry["ok"] = True
        details.append(entry)
    return (merged or None), details


def _decode_nested(value):
    """值是 JSON 文本时再解一层。`(值, 是否发生过二次解码)`。

    只在解出来是 list/dict 时才替换——解成一个字符串说明模型真的给了字符串，不是编码问题。
    """
    if isinstance(value, str) and value[:1] in "[{":
        try:
            decoded = json.loads(value)
        except ValueError:
            return value, False
        if isinstance(decoded, (list, dict)):
            return decoded, True
    return value, False


def parse_perception(text, tool_calls=None):
    """模型文本 → dict，解析不了返回 None。

    `tool_calls` 非空时改走工具通道：文本通常为空，结果在 `arguments` 里。
    两条路的产出同形，所以 `perception_eval` 只看 `parsed` 就够。
    """
    if tool_calls:
        merged, _details = parse_tool_calls(tool_calls)
        if merged is not None:
            return merged
    if not text:
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[a-zA-Z]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        parsed = json.loads(candidate)
    except ValueError:
        match = _JSON_BLOCK.search(candidate)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
        except ValueError:
            return None
    return parsed if isinstance(parsed, dict) else None
