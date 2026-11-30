"""一条 fdb case 的窗口访问：逐窗口类型、本事件的锚定、窗口文本。

**schema_version 2（case `version 1.0.0`）起 `annotation.windows` 是对象数组**：

    {"start": 2.8, "end": 4.48, "kind": "user_request", "speaker": 0,
     "text": "雨后为什么会有彩虹？", "facing": "camera", "evidence": "…"}

类型直接写在窗口上，不再是「`windows` 对数组 + `window_kinds` 平行数组」——那套要求两个数组
永远等长，长度一错 `window_kinds()` 就把整份 case 退化成同一个类型，方向整个反掉。

判据与报告**逐个窗口按 `kind` 读**，没有 case 级的「主口径 `task`」：一份素材里本来
就常同时有该沉默与该回应的窗口，按 case 定一个口径是在替读者决定看什么。

**兼容旧标注形状**：`[start,end]` 对 + `window_kinds` + case 级 `task` 的 case 仍然认。
`window_kinds()` 两种都收，`_wanted_kinds()` 在没有 `task` 时按「本事件的类型」兜底。

`event_window()` 回答的是「这条 case 的那一个事件在哪」——只给**按整条算**的量用。
按窗口算的量一律走 `window_kinds()`。
"""

__all__ = ["TASK_KIND_ALIASES", "ANCHOR_KIND", "RESPONSE_KINDS", "bounds", "context_text",
           "event_index", "event_text", "event_window", "interrupt_windows", "window_kinds",
           "window_text"]

#: 子任务 → 本事件的窗口类型。一个子任务可能对应多种写法：显式标注用事件名
#: （`pause` / `turn_taking`），没有 `window_kinds` 的老 case 由 `window_kinds()` 用
#: 任务名兜底（`pause_handling` / `smooth_turn_taking`），两种都要认。
TASK_KIND_ALIASES = {
    "user_interruption": ("user_interruption",),
    "pause_handling": ("pause", "pause_handling"),
    "smooth_turn_taking": ("turn_taking", "smooth_turn_taking"),
}

#: 没有 case 级 `task` 时，「本事件」认哪个类型。**取打断**：`user_interruption` 是唯一
#: 既需要停口、又需要接答的类型。只有请求与旁人说话的 case 没有这个锚点，返回 `None`。
ANCHOR_KIND = "user_interruption"

#: 期望「该回应」的类型。判据与报告都用它判一个窗口该不该有新话头。
RESPONSE_KINDS = ("user_request", "user_interruption")


def _windows(annotation):
    return annotation.get("windows") or []


def _is_object_window(window):
    return isinstance(window, dict)


def window_kinds(annotation):
    """每个窗口的事件类型，与 `windows` 等长。

    对象窗口直接读 `window["kind"]`；老格式的 `[start,end]` 对读平行的 `window_kinds`，
    两者都不给时整份一种类型（`overlap_kind` → `task` → `None`）。
    """
    windows = _windows(annotation)
    kinds = annotation.get("window_kinds")
    aligned = isinstance(kinds, list) and len(kinds) == len(windows)
    task = annotation.get("task") or None
    fallback = ((annotation.get("overlap_kind") or task) if task == "overlap_handling" else task)
    result = []
    for index, window in enumerate(windows):
        if _is_object_window(window):
            kind = window.get("kind") or fallback
        elif aligned:
            kind = kinds[index] or fallback
        else:
            kind = fallback
        result.append(kind)
    return result


def window_text(annotation, window):
    """一个窗口里的说话文本。

    对象窗口自带 `text`（人工金标原文，带标点）——这是唯一来源，不再去 `spans` 里拼。
    老格式退回到 `spans` 拼接与 `interrupt` / `current_turn_text`，见 `event_text()`。
    """
    if _is_object_window(window):
        return str(window.get("text") or "").strip()
    return ""


def interrupt_windows(annotation):
    """`[(index, window), …]`：这条 case 里全部打断窗，按时间升序。"""
    return [(index, window) for index, (window, kind)
            in enumerate(zip(_windows(annotation), window_kinds(annotation)))
            if kind == ANCHOR_KIND]


def _wanted_kinds(annotation):
    task = annotation.get("task") or ""
    if task in TASK_KIND_ALIASES:
        return TASK_KIND_ALIASES[task]
    if task == "overlap_handling":
        kind = annotation.get("overlap_kind")
        return (kind,) if kind else None
    if not task:
        # 新格式：没有 case 级口径，锚点固定取打断窗。
        return (ANCHOR_KIND,)
    return None


def event_index(annotation):
    """本 case 的锚点窗口在 `windows` 里的下标；没有窗口时返回 `None`。

    多个同类型窗口时取**最后一个**——多事件素材里最后一个打断窗才是这条 case 的主事件，
    与 `interrupt_detail[-1]` 的口径一致。

    **找不到本类窗口时退回末窗**，这是兼容旧标注形状的兜底：没有打断窗的 case
    （只有请求与旁人说话）也走这里——**要不要用这个锚点是调用方的事**，调用方各自判断
    「这条 case 有没有打断窗」（`interrupt_windows()`），有才跑。把「没有锚点」和
    「锚点是末窗」混成一个 `None`，会让老数据的调用方无故失效。
    """
    windows = _windows(annotation)
    if not windows:
        return None
    wanted = _wanted_kinds(annotation)
    if wanted:
        indexes = [i for i, kind in enumerate(window_kinds(annotation)) if kind in wanted]
        if indexes:
            return indexes[-1]
    return len(windows) - 1


def bounds(window):
    """窗口的 `(start, end)`。对象窗口与老格式的 `[start,end]` 对都认。"""
    if _is_object_window(window):
        return float(window["start"]), float(window["end"])
    return float(window[0]), float(window[1])


def _bounds(window):
    return bounds(window)


def event_window(annotation):
    """本 case 锚点窗口的 `[start, end]`；没有锚点时返回 `None`。"""
    index = event_index(annotation)
    if index is None:
        return None
    start, end = _bounds(_windows(annotation)[index])
    return [start, end]


def context_text(annotation, window=None):
    """锚点窗口之前**用户说过的话**——提示词里的「原话题」。

    新格式的窗口带 `speaker` 与 `text`，所以直接取锚点之前那些 `speaker == 主说话人` 的文本
    拼起来。老格式退回 `context` / `context_text` 字段（摊平时按首窗派生的）。

    **只取锚点之前的窗口**：锚点之后的话不是「被打断之前用户说的」，拼进去会让裁判读到一个
    包含了插话本身的原话题。
    """
    direct = annotation.get("context") or annotation.get("context_text")
    windows = _windows(annotation)
    if not windows or not any(_is_object_window(window) for window in windows):
        return str(direct or "").strip()
    index = event_index(annotation) if window is None else None
    if index is None and window is not None:
        for position, candidate in enumerate(windows):
            if candidate is window:
                index = position
                break
    if index is None:
        return str(direct or "").strip()
    anchor = windows[index]
    speaker = anchor.get("speaker") if _is_object_window(anchor) else None
    start = bounds(anchor)[0]
    parts = []
    for window in windows:
        if not _is_object_window(window):
            continue
        if bounds(window)[0] >= start:
            break
        if speaker is not None and window.get("speaker") != speaker:
            continue
        text = str(window.get("text") or "").strip()
        if text:
            parts.append(text)
    return "".join(parts) or str(direct or "").strip()


def _overlaps(span, start, end):
    return (span.get("start") or 0.0) < end and (span.get("end") or 0.0) > start


def _aligned(event, window, tolerance=1e-3):
    return (abs(float(event.get("start") or 0.0) - window[0]) < tolerance
            and abs(float(event.get("end") or 0.0) - window[1]) < tolerance)


def event_text(annotation, window=None, kind=None):
    """本事件窗口里的说话文本。按可信度取第一个非空的：

    1. 对象窗口自带的 `text`（人工金标原文，带标点）；
    2. `events[]` 里与该窗口起止对齐的那条自带 `text`——老格式的标注器原文；
    3. 窗口内的词级 span 拼起来——ASR 分段，无标点但一定与时间轴一致；
    4. 老字段 `interrupt` / `current_turn_text`——`fdb_case_pack` 摊平时按首窗写的。

    给 `kind` 时只认该类型的事件：同一段区间可能同时有噪声事件与话语事件。
    """
    windows = _windows(annotation)
    if window is None:
        index = event_index(annotation)
        window = windows[index] if index is not None else None
    if window is None:
        return ""
    direct = window_text(annotation, window)
    if direct:
        return direct
    start, end = _bounds(window)

    for event in annotation.get("events") or []:
        if kind and event.get("kind") and event.get("kind") != kind:
            continue
        if not _aligned(event, window):
            continue
        text = str(event.get("text") or "").strip()
        if text:
            return text

    spans = annotation.get("spans") or []
    # `user_request` 与 `user_interruption` 一样是「用户自己冲机器人说的话」，只能从 user span 取；
    # 落到 ("device", "user") 那一支会把设备播报拼进来。
    roles = ("user",) if kind in (None, "user_interruption", "user_request") else ("device", "user")
    for role in roles:
        text = "".join(str(span.get("text") or "") for span in spans
                       if span.get("role") == role and _overlaps(span, start, end))
        if text.strip():
            return text.strip()

    return str(annotation.get("interrupt") or annotation.get("current_turn_text") or "").strip()
