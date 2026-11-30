"""`agibot.core.raw_events`：音频字段裁剪 + 落盘，纯函数，零网络。"""

import base64
import json

from agibot.core.raw_events import redact_payload, write_raw_events


def test_redact_payload_replaces_known_audio_fields_with_byte_count():
    raw = b"ABC"
    payload = {"delta": base64.b64encode(raw).decode("ascii"), "response_id": "r1"}
    redacted = redact_payload("response.audio.delta", payload)
    assert redacted["delta"] == {"bytes": len(raw)}, "记解码后的真实字节数，不是 base64 字符串长度"
    assert redacted["response_id"] == "r1"
    assert isinstance(payload["delta"], str), "不改原对象"


def test_redact_payload_leaves_other_event_types_untouched():
    payload = {"delta": "纯文本增量"}
    assert redact_payload("response.text.delta", payload) is payload


def test_redact_payload_handles_doubao_output_audio_delta():
    raw = b"abcd"
    payload = {"delta": base64.b64encode(raw).decode("ascii"), "event_id": "e1"}
    redacted = redact_payload("response.output_audio.delta", payload)
    assert redacted["delta"] == {"bytes": len(raw)}
    assert redacted["event_id"] == "e1"


def test_redact_payload_tolerates_non_dict_and_non_string_payload():
    assert redact_payload("response.audio.delta", None) is None
    assert redact_payload("response.audio.delta", {"delta": None}) == {"delta": None}


def test_redact_payload_falls_back_to_string_length_on_invalid_base64():
    payload = {"delta": "not-valid-base64!!"}
    redacted = redact_payload("response.audio.delta", payload)
    assert redacted["delta"] == {"bytes": len(payload["delta"])}


def test_write_raw_events_returns_none_and_writes_nothing_when_empty(tmp_path):
    assert write_raw_events([], tmp_path) is None
    assert write_raw_events(None, tmp_path) is None
    assert not (tmp_path / "raw_events.jsonl").exists()


def test_write_raw_events_writes_one_json_line_per_event(tmp_path):
    events = [
        {"t_s": 0.1, "type": "response.created", "payload": {}},
        {"t_s": 0.5, "type": "response.text.delta", "payload": {"delta": "你好"}},
    ]
    path = write_raw_events(events, tmp_path)
    assert path == tmp_path / "raw_events.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["type"] == "response.created"
    assert json.loads(lines[1])["payload"]["delta"] == "你好"

