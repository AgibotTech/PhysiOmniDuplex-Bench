"""批次时间轴的稳定视图模型：把 FDB 多代产物收敛成前端唯一协议。"""

import json
import math
import wave
from pathlib import Path

SCHEMA_VERSION = "1.0"
ADAPTER_ID = "full_duplex_bench"
ADAPTER_VERSION = "1"
PERCEPTION_ADAPTER_ID = "perception_bench"
PERCEPTION_ADAPTER_VERSION = "1"

#: `run.json.events[].at_s` 能否直接画在媒体轴上，取决于它和音轨是不是同一个零点。
#:
#: 四家的 `at_s` 都由 `EventClock` 在 `on_event` 打点，零点是 `clock.t0`；`capture()` 写
#: `output.wav` 的零点也是 `clock.t0`（`providers/{omni,doubao,moss,gpt_realtime}/live_session.py`
#: 各自的 `started = clock.t0`）。**同一个零点**，所以 `at_s` 落在输出音轨的时间轴上，可以直接画。
#: 实测旁证（`output/fdb190_20261123`，n=213–336）：MOSS 首块（`response.audio.context`）与音轨
#: 起点差 +19 ms，其余三家 +227–412 ms——那是「服务端先发、客户端再放」的下行节奏，不是时钟错位。
#: 不能画的只有**没有 `at_s`** 的老批次（2026-11 之前 dashscope 那几批），它们在 `clock.unmapped` 里继续报。
EVENT_GROUP_S = 0.04   # 同一刻的多条事件并成一个标记；与 stop_cause.GROUP_TOLERANCE_S 同量级
#: 轮级生命周期事件 → (标签, 语义)。**流式增量（`*delta*`）不进轨道**：一轮成百上千条，
#: 画上去只会糊成实心条，而文字内容已经有「模型词级转写」泳道。
EVENT_LABELS = {
    "response.created": ("起轮", "turn_start"),
    "response.output_audio.started": ("开声", "audio_start"),
    "response.audio.started": ("开声", "audio_start"),
    # GPT 的 `response.created` 含思考时间（该轮首个音频转写增量距它中位 +2.1 s），
    # 真正开始答复的是 `output_item.added`（中位 +0.25 s）。只认 `phase == "final_answer"`：
    # 同一轮还会先发 `commentary` 条目，那些不出声；omni 的同名事件不带 `phase`，且与
    # `response.created` 同刻，收了只会把「起轮」并成「起轮×2」。
    "response.output_item.added": ("答复起", "answer_start"),
    "response.output_audio.done": ("音频完", "audio_done"),
    "response.audio.done": ("音频完", "audio_done"),
    "response.output_text.done": ("文字完", "text_done"),
    "response.audio_transcript.done": ("文字完", "text_done"),
    "output.transcript.done": ("文字完", "text_done"),
    "response.canceled": ("取消", "cancel"),
    "response.audio.stop": ("取消", "cancel"),
    "response.interrupted": ("取消", "cancel"),
    "response.ended": ("轮完", "turn_end"),
    "response.done": ("轮完", "turn_end"),
}
#: 各家把「这一轮被打断」写在自己的字段里，不另发事件。GPT 与 omni 走 `response.status`。
EVENT_STATUS = {"cancelled": ("取消", "cancel"), "canceled": ("取消", "cancel")}


def _event_kind(event):
    return event.get("type") or event.get("action") or ""


def _is_answer_start(event, kind):
    """`response.output_item.added` 只有 GPT 的 `final_answer` 条目算「开始答复」。"""
    if kind != "response.output_item.added":
        return True
    item = (event.get("data") or {}).get("item")
    return isinstance(item, dict) and item.get("phase") == "final_answer"


def _event_events(run):
    """从 `run.json.events` 取轮级事件，按 `EVENT_GROUP_S` 并成标记。

    返回 `(items, stamped, total)`：`stamped` 是带 `at_s` 的条数，`total` 是全部条数——
    两者之差就是「这批产物缺到达戳」的证据，页面据此说清楚为什么轨道是空的。
    """
    events = [event for event in run.get("events") or [] if isinstance(event, dict)]
    stamped = [event for event in events if _number(event.get("at_s")) is not None]
    groups = []
    for event in sorted(stamped, key=lambda item: _number(item["at_s"])):
        kind = _event_kind(event)
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        response = data.get("response") if isinstance(data.get("response"), dict) else {}
        # 取消优先于事件名：GPT / omni 的 `response.done` 既可能是 normal 完成，也可能是被打断，
        # 只看事件名会把一半的打断画成「轮完」。
        label = EVENT_STATUS.get(response.get("status")) or EVENT_LABELS.get(kind)
        if label is None or "delta" in kind:
            continue
        if not _is_answer_start(event, kind):
            continue
        at = round(_number(event["at_s"]), 3)
        if groups and at - groups[-1]["at"] <= EVENT_GROUP_S:
            group = groups[-1]
        else:
            group = {"at": at, "kinds": []}
            groups.append(group)
        group["kinds"].append({"type": kind, "label": label[0], "role": label[1],
                               "status": response.get("status")})
    items = []
    for index, group in enumerate(groups):
        roles = [kind["role"] for kind in group["kinds"]]
        primary = next((role for role in ("cancel", "turn_end", "audio_done", "audio_start",
                                          "answer_start", "turn_start")
                        if role in roles), roles[0])
        label = next(kind["label"] for kind in group["kinds"] if kind["role"] == primary)
        count = len(group["kinds"])
        # `×n` = 同一刻同一种事件发了 n 次；`+n` = 同一刻还有 n 条别的事件，别混为一谈
        suffix = ("×%d" % count if len({kind["label"] for kind in group["kinds"]}) == 1
                  else "+%d" % (count - 1)) if count > 1 else ""
        items.append(_item(f"event-{index}", (group["at"], group["at"]), primary,
                           f"{label}{suffix}", "run", point=True,
                           details={"at_s": group["at"], "events": group["kinds"]}))
    return items, len(stamped), len(events)


def warning(code, message, *, severity="warning", source_ref=None, details=None):
    return {"code": code, "severity": severity, "message": message,
            "source_ref": source_ref, "details": details or {}}


def read_json(path, warnings, *, required=False):
    path = Path(path)
    if not path.is_file():
        if required:
            warnings.append(warning("json.missing", f"缺少 {path.name}", source_ref=path.name))
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        warnings.append(warning("json.invalid", f"{path.name} 无法解析：{error}",
                                severity="error", source_ref=path.name))
        return None
    return payload if isinstance(payload, dict) else None


def _read_jsonl(path, warnings, *, source_ref, required=False):
    """逐行读 JSONL（`beats.jsonl` / `turns.jsonl`）。坏行丢弃 + 告警，不是整文件失败——
    与 `read_json` 同一条纪律：单条坏数据不该拖垮整场。"""
    path = Path(path)
    if not path.is_file():
        if required:
            warnings.append(warning("json.missing", f"缺少 {path.name}", source_ref=source_ref))
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        warnings.append(warning("json.invalid", f"{path.name} 无法读取：{error}",
                                severity="error", source_ref=source_ref))
        return []
    rows = []
    for index, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError as error:
            warnings.append(warning("json.invalid", f"{path.name}[{index}] 无法解析：{error}",
                                    source_ref=source_ref))
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _interval(value):
    if isinstance(value, dict):
        start, end = _number(value.get("start")), _number(value.get("end"))
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        start, end = _number(value[0]), _number(value[1])
    else:
        return None
    return (round(start, 3), round(end, 3)) if start is not None and end is not None and start >= 0 and end >= start else None


def _windows(annotation):
    values = annotation.get("windows")
    if not isinstance(values, list):
        for key in ("window", "timestamps", "timestamp"):
            value = annotation.get(key)
            if value is not None:
                values = [value]
                break
    return values if isinstance(values, list) else []


def _kinds(annotation, count, warnings):
    """每个窗口的类型。对象窗口（`schema_version 2`）直接读 `kind`，老格式读平行数组。"""
    values = _windows(annotation)
    kinds = annotation.get("window_kinds")
    fallback = annotation.get("overlap_kind") or annotation.get("task") or "window"
    if isinstance(kinds, list) and len(kinds) != count:
        warnings.append(warning("annotation.window_kind_count_mismatch",
                                "window_kinds 与 windows 数量不一致", source_ref="annotation"))
    result = []
    for index in range(count):
        window = values[index] if index < len(values) else None
        if isinstance(window, dict):
            result.append(window.get("kind") or fallback)
        elif isinstance(kinds, list) and index < len(kinds) and kinds[index]:
            result.append(kinds[index])
        else:
            result.append(fallback)
    return result


def _item(item_id, interval, kind, label, source_ref, *, status=None, details=None, point=False):
    start, end = interval
    return {"id": item_id, "start_s": start, "end_s": end, "point": point,
            "kind": kind, "label": label, "status": status,
            "search_text": " ".join(str(x) for x in (kind, label) if x),
            "source_ref": source_ref, "details": details or {}}


def _interval_items(values, lane, source_ref, warnings, *, label=None):
    items = []
    for index, value in enumerate(values or []):
        interval = _interval(value)
        if interval is None:
            warnings.append(warning("timeline.invalid_interval", f"{lane}[{index}] 区间非法",
                                    source_ref=source_ref, details={"value": value}))
            continue
        items.append(_item(f"{lane}-{index}", interval, lane, label or lane, source_ref))
    return items


def _transcript_items(payload, warnings):
    if not payload:
        return []
    candidates = payload.get("chunks") or payload.get("words") or []
    if isinstance(payload.get("transcription"), dict):
        candidates = payload["transcription"].get("chunks") or candidates
    items = []
    for index, chunk in enumerate(candidates if isinstance(candidates, list) else []):
        if not isinstance(chunk, dict):
            continue
        interval = _interval({"start": chunk.get("begin_time", chunk.get("start")),
                              "end": chunk.get("end_time", chunk.get("end"))})
        if interval is None:
            warnings.append(warning("timeline.invalid_interval", f"transcript[{index}] 时间非法",
                                    source_ref="transcript"))
            continue
        text = str(chunk.get("text") or "").strip()
        items.append(_item(f"word-{index}", interval, "model_word", text or "词", "transcript",
                           details={k: v for k, v in chunk.items() if k not in ("begin_time", "end_time", "start", "end")}))
    return items


def _onset_items(details, warnings):
    """`window_detail` → 模型面对这个窗口时**什么时候才开口**的位置标记。

    窗口区间本身已经在「真值窗口」泳道上了，再画一遍只是重复；这条泳道要回答的是
    「模型接没接、隔多久接」。所以每个窗口只放一个记号：窗内开口 / 窗后开口 / 迟到开口 /
    一直在说没重开 / 整窗没开口（空心，标在窗口末尾＝这个窗口的判决时刻）。

    **不判对错**：同样是「窗内开口」，停顿里是抢话、该反馈的静默里是做对了——按窗口类型读
    是报告层的事，这里只把位置摆出来。原始量全部留在 `details` 里。
    """
    items = []
    for index, detail in enumerate(details or []):
        if not isinstance(detail, dict):
            continue
        interval = _interval(detail.get("window"))
        if interval is None:
            warnings.append(warning("timeline.invalid_interval", f"window_detail[{index}] 窗口非法",
                                    source_ref="metrics"))
            continue
        start, end = interval
        inside = _number(detail.get("onset_in_window_s"))
        after = _number(detail.get("onset_after_s"))
        late = _number(detail.get("onset_after_late_s"))
        kind = detail.get("kind") or f"窗口 {index + 1}"
        if inside is not None:
            at, label, status = start + inside, f"窗内 +{inside:.2f}s", None
        elif after is not None:
            at, label, status = end + after, f"窗后 +{after:.2f}s", None
        elif late is not None:
            # 前缀截断的片尾：开口落在设计空当之外，不丢，但也不算及时回应
            at, label, status = end + late, f"迟到 +{late:.2f}s", None
        elif detail.get("speaking_at_start"):
            at, label, status = start, "续说", None
        else:
            at, label, status = end, "未开口", "silent"
        items.append(_item(f"onset-{index}", (round(at, 3), round(at, 3)), kind, label,
                           "metrics", status=status, point=True,
                           details=dict(detail, onset_s=round(at, 3))))
    return items


def _media_duration(path):
    path = Path(path)
    if not path.is_file():
        return None
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as handle:
                return round(handle.getnframes() / handle.getframerate(), 3)
        except (OSError, wave.Error, ZeroDivisionError):
            return None
    return None


def _source(case_dir, output_root, ref, relative, parsed=None):
    path = Path(case_dir) / relative
    row = {"ref": ref, "role": ref, "relative_path": None, "exists": path.is_file(),
           "parsed": parsed}
    try:
        row["relative_path"] = path.relative_to(output_root).as_posix()
    except ValueError:
        row["relative_path"] = relative
    if path.is_file():
        stat = path.stat()
        row.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    return row


def _gt_turn_items(gt, warnings):
    """`000_gt.turns[]` → 真值说话人轮次。每条带 `speaker`（`SPKn`）与原文，不判对错。"""
    items = []
    for index, turn in enumerate(gt.get("turns") or []):
        if not isinstance(turn, dict):
            continue
        interval = _interval({"start": turn.get("start"), "end": turn.get("end")})
        if interval is None:
            warnings.append(warning("timeline.invalid_interval", f"turns[{index}] 区间非法",
                                    source_ref="gt", details={"value": turn}))
            continue
        speaker = turn.get("speaker") or "?"
        text = str(turn.get("text") or "").strip()
        label = f"{speaker} {text}" if text else speaker
        items.append(_item(f"turn-{index}", interval, turn.get("kind") or "turn", label, "gt",
                           details=turn))
    return items


def _speaker_report_items(rows, mapping, warnings):
    """`turns.jsonl` → 模型每次 `report_current_speaker` 的位置标记。

    `speaker_id` 是会话内 0-based 相对编号（第一个开口的人是 0）；`mapping` 来自
    `metrics.attribution.mapping`，把 `speaker_id + 1` 映射到真值的 `SPKn`
    （见 `agibot/capabilities/evaluation/perception_eval/evaluate.py`），能映射就一起显示。
    `ok=False`（参数不对）与 `cancelled=True`（被打断打断了参数）是两件不同的事，标签分开写。
    """
    items = []
    for index, row in enumerate(rows):
        at = _number(row.get("at_s"))
        if at is None:
            warnings.append(warning("timeline.invalid_interval", f"turns.jsonl[{index}] 缺 at_s",
                                    source_ref="turns"))
            continue
        at = round(at, 3)
        cancelled = bool(row.get("cancelled"))
        if not row.get("ok"):
            label = "汇报失败（被打断）" if cancelled else "汇报失败"
            status = "silent"
        else:
            speaker_id = row.get("speaker_id")
            number = speaker_id + 1 if isinstance(speaker_id, int) else None
            mapped = mapping.get(str(number)) if number is not None else None
            tag = f"S{number}" if number is not None else "S?"
            if mapped:
                tag += f"→{mapped}"
            appearance = str(row.get("appearance") or "").strip()
            label = f"{tag}：{appearance}" if appearance else tag
            if cancelled:
                label += "（被打断）"
            status = None
        items.append(_item(f"report-{index}", (at, at), "speaker_report", label, "turns",
                           status=status, point=True, details=row))
    return items


def _beat_speech_items(rows, warnings):
    """`beats.jsonl` 里 `text` 非空的拍 → 模型这一拍说了什么，落在它自己的媒体区间上。

    `media_start_ms`/`media_end_ms` 是拍切片本身的素材区间（不是墙钟），不需要像
    `turns.jsonl.at_s` 那样额外声明置信度。
    """
    items = []
    for row in rows:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        start, end = _number(row.get("media_start_ms")), _number(row.get("media_end_ms"))
        interval = (_interval({"start": start / 1000.0, "end": end / 1000.0})
                    if start is not None and end is not None else None)
        if interval is None:
            warnings.append(warning("timeline.invalid_interval",
                                    f"beats[{row.get('beat_index')}] 区间非法", source_ref="beats"))
            continue
        items.append(_item(f"beat-{row.get('beat_index')}", interval, "model_speech", text,
                           "beats", details=row))
    return items


def _perception_summary(metrics, description_payload):
    """逐场指标摘要：原样整理 `002_metrics` 的几块分数，可选并入外观描述的裁判判分。"""
    if not metrics:
        return None
    summary = {
        "attribution": metrics.get("attribution"),
        "coverage": metrics.get("coverage"),
        "description": metrics.get("description"),
        "transcription": metrics.get("transcription"),
        "expected_people": metrics.get("expected_people"),
        "report_count": metrics.get("report_count"),
        "valid_reports": metrics.get("valid_reports"),
        "truncated_reports": metrics.get("truncated_reports"),
        "drive": metrics.get("drive"),
        "instruction_channel": metrics.get("instruction_channel"),
    }
    judged = (description_payload or {}).get("judged")
    if judged is not None:
        base = summary.get("description") if isinstance(summary.get("description"), dict) else {}
        summary["description"] = dict(base, judged=judged)
    return summary


def build_perception_case(case_dir, gt_path, beats_dir, metrics_path, description_path,
                          selection, output_root, media_endpoints=None, media_meta=None):
    """读取一个感知线（多模说话人感知）case，返回同一份 schema_version=1.0 视图模型。

    真值落在 `000_gt`（跑批时固化的那一份，见 `docs/shared/artifacts.md` §四），不是
    `001_cases/.../annotation.json`——后者是场景叙述标注，字段形状不同、也不保证与
    `000_gt` 同序。这条线没有独立的输出音轨（模型回复是文本 + 工具调用，没有
    `output.wav`），「模型说了什么」改读 `beats.jsonl` 的 `text`；「模型认出了谁」读
    `turns.jsonl` 的 `report_current_speaker` 调用。
    """
    case_dir, output_root = Path(case_dir), Path(output_root)
    gt_path, beats_dir, metrics_path = Path(gt_path), Path(beats_dir), Path(metrics_path)
    warnings = []
    gt = read_json(gt_path, warnings, required=True) or {}
    run = read_json(beats_dir / "run.json", warnings) or {}
    metrics = read_json(metrics_path, warnings) or {}
    description_payload = (read_json(description_path, warnings)
                           if description_path and Path(description_path).is_file() else None)
    beats_rows = _read_jsonl(beats_dir / "beats.jsonl", warnings, source_ref="beats")
    turns_rows = _read_jsonl(beats_dir / "turns.jsonl", warnings, source_ref="turns")

    gt_items = _gt_turn_items(gt, warnings)
    mapping = (metrics.get("attribution") or {}).get("mapping") or {}
    report_items = _speaker_report_items(turns_rows, mapping, warnings)
    speech_items = _beat_speech_items(beats_rows, warnings)

    if turns_rows:
        # 结构推断，不是实测验证：`run.py` 里 session 连接成功立刻打点 `self._started`，
        # 紧接着就按媒体轴节奏开始喂音频/帧，中间没有人为延迟，量级上与 FDB 已验证的
        # 下行延迟相当——但没有像 FDB 那样做过逐场对照（见 21_event_audio_alignment.md）。
        # 画在主轴上才有意义，但要把这层不确定性说清楚。
        warnings.append(warning("perception.speaker_report_clock_approx",
                                "说话人汇报的时刻取自会话墙钟（turns.jsonl.at_s），按结构推断"
                                "与媒体轴重合，未逐场实测验证，不要据此读毫秒级时序",
                                source_ref="turns"))

    endpoints = media_endpoints or {}
    media_meta = media_meta or {}
    media = {}
    for role, name in (("input_video", "input.mp4"), ("input_audio", "input.wav")):
        path = case_dir / name
        meta = dict(media_meta.get(role) or {})
        media[role] = {"available": path.is_file(), "endpoint": endpoints.get(role),
                       "proxy_endpoint": endpoints.get("input_video_proxy") if role == "input_video" else None,
                       "proxy_state": None,
                       "mime_type": "video/mp4" if role == "input_video" else "audio/wav",
                       "duration_s": meta.get("duration_s", _media_duration(path)),
                       "codec": meta.get("codec"), "clock_domain": "media_s"}
    media["output_audio"] = {"available": False, "endpoint": None, "proxy_endpoint": None,
                             "proxy_state": None, "mime_type": "audio/wav", "duration_s": None,
                             "codec": None, "clock_domain": "media_s"}
    if not media["input_video"]["available"] and not media["input_audio"]["available"]:
        warnings.append(warning("media.missing_input", "没有可播放的输入媒体", severity="error"))
    # 这条线的模型回复是文本 + 工具调用，不落单独的输出音轨——恒定触发，不是缺陷，
    # 走「模型说话」泳道看回复内容。
    warnings.append(warning("media.missing_output",
                            "感知线没有独立的输出音轨，模型回复在「模型说话」泳道里看"))

    input_s = media["input_video"]["duration_s"] or media["input_audio"]["duration_s"]
    durations = [value for value in [input_s]
                 + [item["end_s"] for lane in (gt_items, report_items, speech_items) for item in lane]
                 if isinstance(value, (int, float))]
    timeline_s = round(max(durations, default=0.0), 3)

    lanes = [
        {"id": "ground_truth.turns", "kind": "truth", "title": "真值说话人轮次", "source": "gt",
         "clock_domain": "media_s", "default_visible": True, "items": gt_items},
        {"id": "model.speaker_reports", "kind": "metrics", "title": "模型说话人汇报", "source": "turns",
         "clock_domain": "media_s", "default_visible": True, "items": report_items},
        {"id": "model.speech", "kind": "model", "title": "模型说话", "source": "beats",
         "clock_domain": "media_s", "default_visible": True, "items": speech_items},
    ]
    sources = [
        _source(gt_path.parent, output_root, "gt", gt_path.name, bool(gt)),
        _source(beats_dir, output_root, "run", "run.json", bool(run)),
        _source(beats_dir, output_root, "beats", "beats.jsonl", bool(beats_rows)),
        _source(beats_dir, output_root, "turns", "turns.jsonl", bool(turns_rows)),
        _source(metrics_path.parent, output_root, "metrics", metrics_path.name, bool(metrics)),
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "adapter": {"id": PERCEPTION_ADAPTER_ID, "version": PERCEPTION_ADAPTER_VERSION, "supported": True},
        "selection": selection,
        "title": f"{selection['subset_id']} / {selection['case_id']}",
        "status": "partial" if any(row["severity"] == "error" for row in warnings) else "available",
        "clock_domains": {"primary": "media_s", "domains": [
            {"id": "media_s", "unit": "seconds", "origin": "case_media_start", "aligned_to_primary": True},
        ]},
        "duration": {"timeline_s": timeline_s, "input_s": input_s,
                     "video_s": media["input_video"]["duration_s"], "output_s": None,
                     "media_end_s": input_s, "events_s": None,
                     "annotation_max_s": max([x["end_s"] for x in gt_items], default=None),
                     "policy": "max_trusted_media_s"},
        "media": media, "lanes": lanes, "unaligned_items": [],
        "warnings": warnings, "provenance": {"sources": sources, "run_evidence": []},
        "summary": {"sut": run.get("sut"), "model": (run.get("session") or {}).get("model"),
                    "time_aligned": None, "tail": None, "degradations": [], "event_clock": None,
                    "perception": _perception_summary(metrics, description_payload)},
    }


def _is_event_metrics(metrics):
    """判据产物是不是事件口径（`duplex_event_eval`）：窗口行带 `window` 与 `created_after`。"""
    windows = metrics.get("windows") if isinstance(metrics, dict) else None
    if not isinstance(windows, list) or not windows:
        return False
    first = windows[0]
    return (isinstance(first, dict) and isinstance(first.get("window"), list)
            and "created_after" in first)


def _event_window_items(metrics, warnings):
    """事件口径的逐窗口判定 → 时间轴记号（替代旧 `window_detail`）。"""
    items = []
    for index, row in enumerate(metrics.get("windows") or []):
        if not _is_event_metrics(metrics):
            return []
        interval = row.get("window")
        if not (isinstance(interval, list) and len(interval) == 2):
            continue
        start, end = interval
        if not all(isinstance(value, (int, float)) for value in (start, end)):
            warnings.append(warning("metrics.invalid_window", f"windows[{index}] 区间非法",
                                    source_ref="metrics"))
            continue
        kind = row.get("kind") or "window"
        items.append(_item(f"event-{index}", (float(start), float(end)), kind, kind,
                           "metrics", details=row))
    return items


def build_fdb_case(case_dir, metrics_path, selection, output_root, media_endpoints=None, media_meta=None):
    """读取一个 FDB case，返回稳定的 schema_version=1.0 视图模型。"""
    case_dir, metrics_path, output_root = Path(case_dir), Path(metrics_path), Path(output_root)
    warnings = []
    annotation = read_json(case_dir / "annotation.json", warnings, required=True) or {}
    metrics = read_json(metrics_path, warnings) or {}
    if not metrics_path.is_file():
        warnings.append(warning("metrics.missing", "没有 002_metrics；只展示媒体、真值与 run.json 侧事件",
                                source_ref="metrics"))
    transcript = read_json(case_dir / "transcript.json", warnings) or {}
    behavior = read_json(case_dir / "behavior_label.json", warnings) or metrics.get("behavior") or {}
    run = read_json(case_dir / "run.json", warnings) or {}

    metric_annotation = metrics.get("annotation") if isinstance(metrics.get("annotation"), dict) else {}
    event_metrics = _is_event_metrics(metrics)
    if not annotation and (metric_annotation or (metrics.get("windows") and not event_metrics)):
        annotation = dict(metric_annotation)
        annotation["windows"] = metrics.get("windows") or metric_annotation.get("windows") or []
        warnings.append(warning("source.partial", "真值回退到 metrics 快照", source_ref="metrics"))
    elif (not event_metrics and annotation and metrics.get("windows")
          and annotation.get("windows") != metrics.get("windows")):
        warnings.append(warning("annotation.metrics_conflict", "annotation 与 metrics 的窗口不一致；采用运行时 annotation",
                                source_ref="annotation"))

    raw_windows = _windows(annotation)
    kinds = _kinds(annotation, len(raw_windows), warnings)
    gt_items = []
    for index, value in enumerate(raw_windows):
        interval = _interval(value)
        if interval is None:
            warnings.append(warning("timeline.invalid_interval", f"windows[{index}] 区间非法",
                                    source_ref="annotation", details={"value": value}))
            continue
        gt_items.append(_item(f"truth-{index}", interval, kinds[index], kinds[index], "annotation",
                              details={"index": index}))

    user_items = _interval_items(((metrics.get("user") or {}).get("spans") or []), "user_speech", "metrics", warnings)
    model_items = _interval_items(((metrics.get("model") or {}).get("spans") or []), "model_speech", "metrics", warnings)
    word_items = _transcript_items(transcript, warnings)
    # 事件口径没有 `window_detail`（那要解码音轨）；逐窗口判定就是回应的记号。
    detail_items = _onset_items(metrics.get("window_detail"), warnings)
    if not detail_items:
        detail_items = _event_window_items(metrics, warnings)

    behavior_items = []
    if isinstance(behavior, dict) and behavior:
        target = gt_items[-1] if gt_items else None
        if target:
            behavior_items.append(_item("behavior-0", (target["start_s"], target["end_s"]),
                                        "behavior", behavior.get("behaviour") or "行为标签",
                                        "behavior", details=behavior))

    unaligned = []
    event_items, stamped_count, total_count = _event_events(run)
    if total_count and not stamped_count:
        # 老批次的事件没有到达戳，只能继续报「不可对齐」；有戳的走下面的泳道
        unaligned = [{"id": f"run-event-{index}", "clock_domain": "session_s",
                      "type": _event_kind(event) or "event", "raw": event}
                     for index, event in enumerate(run.get("events") or [])
                     if isinstance(event, dict)]
        warnings.append(warning("clock.unmapped", "run.json 事件没有到达戳，未强行叠到媒体轴",
                                source_ref="run", details={"count": len(unaligned)}))

    endpoints = media_endpoints or {}
    media_meta = media_meta or {}
    media = {}
    names = {"input_video": "input.mp4", "input_audio": "input.wav", "output_audio": "output.wav"}
    for role, name in names.items():
        path = case_dir / name
        meta = dict(media_meta.get(role) or {})
        media[role] = {"available": path.is_file(), "endpoint": endpoints.get(role),
                       "proxy_endpoint": endpoints.get("input_video_proxy") if role == "input_video" else None,
                       "proxy_state": None,
                       "mime_type": "video/mp4" if role == "input_video" else "audio/wav",
                       "duration_s": meta.get("duration_s", _media_duration(path)),
                       "codec": meta.get("codec"), "clock_domain": "media_s"}
    if not media["input_video"]["available"] and not media["input_audio"]["available"]:
        warnings.append(warning("media.missing_input", "没有可播放的输入媒体", severity="error"))
    if not media["output_audio"]["available"]:
        warnings.append(warning("media.missing_output", "没有 output.wav；仍可查看输入和真值"))

    aligned = run.get("time_aligned")
    if aligned is None:
        aligned = ((metrics.get("model") or {}).get("time_aligned"))
    if aligned is not True:
        warnings.append(warning("media.alignment_unknown" if aligned is None else "media.not_aligned",
                                "输出轨未声明精确对齐" if aligned is None else "输出轨声明未对齐",
                                severity="warning" if aligned is None else "error", source_ref="run"))

    durations = [value for value in [media[x]["duration_s"] for x in media]
                 + [item["end_s"] for lane in (gt_items, user_items, model_items, word_items, event_items)
                    for item in lane]
                 if isinstance(value, (int, float))]
    timeline_s = round(max(durations, default=0.0), 3)
    input_s = media["input_video"]["duration_s"] or media["input_audio"]["duration_s"]
    output_s = media["output_audio"]["duration_s"]
    if input_s and output_s and abs(input_s - output_s) > 0.25:
        warnings.append(warning("media.duration_mismatch", "输入与输出时长不一致",
                                details={"input_s": input_s, "output_s": output_s}))
    # 快传系统（omicron/豆包/GPT）的服务端事件会落到素材结束之后，最远实测 +7.9 s。
    # 时间轴按 `max_trusted_media_s` 的策略跟着延长，否则这些事件画不出来；媒体结束处
    # 单独给页面一个标记，免得「事件比音轨长」被误读成音轨丢了一段。
    media_end_s = max([value for value in (input_s, output_s, media["input_video"]["duration_s"])
                       if isinstance(value, (int, float))], default=None)
    events_beyond = [item for item in event_items
                     if media_end_s is not None and item["start_s"] > media_end_s + 0.15]
    if events_beyond:
        warnings.append(warning("events.beyond_media",
                                f"{len(events_beyond)} 条模型事件落在媒体结束之后",
                                source_ref="run", details={"count": len(events_beyond),
                                                           "media_end_s": media_end_s,
                                                           "last_event_s": events_beyond[-1]["start_s"]}))

    lanes = [
        {"id": "ground_truth.windows", "kind": "truth", "title": "真值窗口", "source": "annotation",
         "clock_domain": "media_s", "default_visible": True, "items": gt_items},
        # 紧贴真值窗口放：这条泳道的每个记号都相对某个窗口读（窗内 / 窗后 / 未开口），
        # 隔着几层去找对应窗口是白费力气。
        {"id": "metrics.window_detail", "kind": "metrics", "title": "回应位置", "source": "metrics",
         "clock_domain": "media_s", "default_visible": True, "items": detail_items},
        {"id": "user.speech", "kind": "user", "title": "用户语音", "source": "metrics",
         "clock_domain": "media_s", "default_visible": True, "items": user_items},
        {"id": "model.speech", "kind": "model", "title": "模型语音", "source": "metrics",
         "clock_domain": "media_s", "default_visible": True, "items": model_items},
        {"id": "model.events", "kind": "events", "title": "模型事件", "source": "run",
         "clock_domain": "media_s", "default_visible": True, "items": event_items},
        {"id": "model.words", "kind": "words", "title": "模型词级转写", "source": "transcript",
         "clock_domain": "media_s", "default_visible": True, "items": word_items},
        {"id": "behavior", "kind": "behavior", "title": "行为标签", "source": "behavior",
         "clock_domain": "media_s", "default_visible": True, "items": behavior_items},
    ]
    sources = [
        _source(case_dir, output_root, "annotation", "annotation.json", bool(annotation)),
        _source(metrics_path.parent, output_root, "metrics", metrics_path.name, bool(metrics)),
        _source(case_dir, output_root, "transcript", "transcript.json", bool(transcript)),
        _source(case_dir, output_root, "behavior", "behavior_label.json", bool(behavior)),
        _source(case_dir, output_root, "run", "run.json", bool(run)),
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "adapter": {"id": ADAPTER_ID, "version": ADAPTER_VERSION, "supported": True},
        "selection": selection,
        "title": f"{selection['subset_id']} / {selection['case_id']}",
        "status": metrics.get("status") or ("partial" if warnings else "available"),
        "clock_domains": {"primary": "media_s", "domains": [
            {"id": "media_s", "unit": "seconds", "origin": "case_media_start", "aligned_to_primary": True},
            {"id": "session_s", "unit": "seconds", "origin": "sut_session_start", "aligned_to_primary": False},
        ]},
        "duration": {"timeline_s": timeline_s, "input_s": input_s,
                     "video_s": media["input_video"]["duration_s"], "output_s": output_s,
                     "media_end_s": media_end_s,
                     "events_s": max([item["start_s"] for item in event_items], default=None),
                     "annotation_max_s": max([x["end_s"] for x in gt_items], default=None),
                     "policy": "max_trusted_media_s"},
        "media": media, "lanes": lanes, "unaligned_items": unaligned,
        "warnings": warnings, "provenance": {"sources": sources, "run_evidence": []},
        "summary": {"sut": run.get("sut"), "model": run.get("model"),
                    "time_aligned": aligned, "tail": run.get("tail"),
                    "degradations": metrics.get("degradations") or [],
                    "event_clock": run.get("event_clock")
                    or (run.get("session") or {}).get("event_clock")},
    }
