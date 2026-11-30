"""Gemini Live 的裸协议层：凭证、setup 载荷、kind 合成、音频裁剪、工具归一。

**零网络**：这里只测纯函数与消息组装，`run_duplex` 的时序由 `test_gemini_parity.py` 用
脚本化假会话覆盖。

本文件里每一条断言都对着 `docs/principles/PROTOCOL_FACTS.md` 的某条协议事实（F31 起）——理由写在用例
docstring 里，不在断言旁边重复。
"""

import json

import pytest

from agibot.providers.gemini import credentials as creds
from agibot.providers.gemini.credentials import GeminiCredentials
from agibot.providers.gemini.live_session import (
    GeminiLiveSession,
    _redact_gemini_payload,
    _tool_declarations,
    new_turn_state,
    synthesize,
)


# --- 凭证 -------------------------------------------------------------------

def test_credentials_read_from_env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("﻿GEMINI_API_KEY=sentinel-secret\n"
                    "GEMINI_API_HOST=generativelanguage.googleapis.com\n", encoding="utf-8")
    loaded = creds.load_gemini_credentials(path)
    assert loaded.api_key == "sentinel-secret"
    assert loaded.api_host == "generativelanguage.googleapis.com"
    # **key 不进 repr**：产物与异常栈里出现一份密钥就等于泄漏一份
    assert "sentinel-secret" not in repr(loaded)


def test_credentials_reject_empty_key(tmp_path):
    path = tmp_path / ".env"
    path.write_text("GEMINI_API_KEY=\nGEMINI_API_HOST=generativelanguage.googleapis.com\n",
                    encoding="utf-8")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        creds.load_gemini_credentials(path)


def test_missing_file_is_an_explicit_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="未找到配置文件"):
        creds.load_gemini_credentials(tmp_path / "nope.env")


def test_endpoint_has_no_query_string():
    """**key 走 header**：query string 会进 URL 日志与异常栈（实测两种方式服务端都接受）。"""
    url = GeminiCredentials(api_key="k", api_host="generativelanguage.googleapis.com").endpoint()
    assert url.startswith("wss://generativelanguage.googleapis.com/ws/")
    assert url.endswith("BidiGenerateContent")
    assert "?" not in url
    assert "key=" not in url


def test_endpoint_accepts_a_vertex_style_host():
    """`GEMINI_API_HOST` 可换成区域端点：换云不换代码，只改 `.env`。"""
    url = GeminiCredentials(api_key="k", api_host="asia-southeast1-aiplatform.googleapis.com").endpoint()
    assert url == ("wss://asia-southeast1-aiplatform.googleapis.com/ws/"
                   "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")


def test_as_credentials_passes_instances_through_and_rejects_others():
    instance = GeminiCredentials(api_key="k", api_host="generativelanguage.googleapis.com")
    assert creds.as_credentials(instance) is instance
    with pytest.raises(TypeError):
        creds.as_credentials({"apiKey": "k"})


# --- setup 载荷 -------------------------------------------------------------

def _session(**kwargs):
    return GeminiLiveSession(GeminiCredentials(api_key="k", api_host="generativelanguage.googleapis.com"), **kwargs)


def test_setup_uses_the_full_model_name():
    """WebSocket 上 `model` 必须是 `models/<id>`：写短名会 404（F31）。"""
    setup = _session(model="gemini-3.8-live")._setup_payload()["setup"]
    assert setup["model"] == "models/gemini-3.8-live"
    assert _session(model="models/x")._setup_payload()["setup"]["model"] == "models/x"


def test_setup_carries_persona_tools_and_vad():
    session = _session(
        instructions="你是服务机器人。", voice="Aoede", language_code="cmn",
        tools=[{"type": "function", "name": "t", "description": "d",
                "parameters": {"type": "object", "properties": {}}}],
        silence_duration_ms=500)
    setup = session._setup_payload()["setup"]
    assert setup["system_instruction"] == {"parts": [{"text": "你是服务机器人。"}]}
    assert setup["tools"][0]["function_declarations"][0]["name"] == "t"
    assert setup["generation_config"]["speech_config"]["language_code"] == "cmn"
    assert setup["realtime_input_config"]["automatic_activity_detection"] == {
        "disabled": False, "silence_duration_ms": 500, "prefix_padding_ms": 20}
    assert setup["input_audio_transcription"] == {"language_codes": ["cmn"]}


def test_manual_vad_disables_automatic_detection():
    """强制口径靠我方 `clientContent` 邀请：自动 VAD 必须关掉，否则服务端自己起轮次。"""
    setup = _session(turn_detection="manual")._setup_payload()["setup"]
    assert setup["realtime_input_config"]["automatic_activity_detection"] == {"disabled": True}


def test_setup_never_sends_fields_the_api_rejects():
    """`explicit_vad_signal` / `session_resumption.transparent` / `avatar_config.avatar_name`
    在 Developer API 上会回 1007 `Unknown name`（F32–F34）。这三个字段一个都不能出现在载荷里。"""
    payload = json.dumps(_session(instructions="x", resumption=True)._setup_payload())
    assert "explicit_vad_signal" not in payload
    assert "transparent" not in payload
    assert "avatar_name" not in payload
    # `session_resumption` 本身可以发，但只能是空对象
    assert _session(resumption=True)._setup_payload()["setup"]["session_resumption"] == {}


def test_compression_is_optional_and_shape_is_fixed():
    assert "context_window_compression" not in _session()._setup_payload()["setup"]
    block = _session(compression_tokens=60000)._setup_payload()["setup"]["context_window_compression"]
    assert block == {"trigger_tokens": 60000, "sliding_window": {"target_tokens": 7500}}


def test_audio_modalities_control_the_voice_block():
    silent = _session(modalities=("TEXT",))._setup_payload()["setup"]
    assert "speech_config" not in silent["generation_config"]
    spoken = _session(modalities=("AUDIO",), voice="Puck")._setup_payload()["setup"]
    voice = spoken["generation_config"]["speech_config"]["voice_config"]["prebuilt_voice_config"]
    assert voice["voice_name"] == "Puck"


# --- kind 合成 --------------------------------------------------------------

def test_synthesize_splits_server_content_into_named_events():
    """`serverContent` 一条里混着音频、转写与轮次结束；不拆的话
    `cue_window` / `stop_cause` / `turns.py` 三处都读不出东西（F35）。"""
    state = new_turn_state()
    audio = synthesize({"serverContent": {"modelTurn": {"parts": [
        {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": "AAA="}}]}}}, state)
    assert [kind for kind, _ in audio] == ["response.created", "response.audio.delta"]
    assert audio[0][1]["response_id"] == audio[1][1]["response_id"] == "g1"

    done = synthesize({"serverContent": {"turnComplete": True}}, state)
    assert done == [("response.done", {"response_id": "g1",
                                       "response": {"id": "g1", "status": "completed"}})]

    # 第二条回复必须是**新的**轮次编号，否则两轮会被 `cue_window` 拼成一句
    again = synthesize({"serverContent": {"modelTurn": {"parts": [{"text": "再来"}]}}}, state)
    assert again[0][1]["response_id"] == "g2"


def test_interrupted_closes_the_turn_and_reports_a_cancelled_done():
    """打断会发两条：`response.interrupted`（自证 barge-in）+ `response.done{status=cancelled}`
    ——后者是 `perception_bench/turns.py` 的 `_cancelled_responses` 唯一认的形状。"""
    state = new_turn_state()
    synthesize({"serverContent": {"modelTurn": {"parts": [{"text": "说到一半"}]}}}, state)
    out = synthesize({"serverContent": {"interrupted": True}}, state)
    kinds = [kind for kind, _ in out]
    assert kinds == ["response.interrupted", "response.done"]
    assert out[1][1]["response"]["status"] == "cancelled"


def test_voice_activity_becomes_a_speech_boundary_with_media_time():
    """**实测（2026-11-25，真实语音）**：自动 VAD 下服务端自己发 `voiceActivity`，带
    `audioOffset`（素材位置）。这与零音频握手时看到的「回显我方 activityStart」不是一回事。"""
    state = new_turn_state()
    assert synthesize({"voiceActivity": {"type": "ACTIVITY_START",
                                         "audioOffset": "2.080s"}}, state) == [
        ("input.speech.started", {"state": "ACTIVITY_START", "media_s": 2.08})]
    assert synthesize({"voiceActivity": {"type": "ACTIVITY_END",
                                         "audioOffset": "3.320s"}}, state) == [
        ("input.speech.stopped", {"state": "ACTIVITY_END", "media_s": 3.32})]


def test_unknown_voice_activity_type_is_not_guessed_into_a_boundary():
    """认不出的 `type` 留痕，**不猜**成语音边界——猜错会把噪声记成「用户开口了」。"""
    assert synthesize({"voiceActivity": {"type": "SOMETHING"}}, new_turn_state()) == [
        ("voice.activity", {"state": "SOMETHING", "media_s": None})]


def test_a_late_turn_complete_after_interrupt_does_not_emit_a_second_done():
    """实测打断之后服务端还会补一条 `turnComplete`。再发一次 `response.done` 会让停口归因
    在同一窗里看到两组事件、整条落 `ambiguous`——把一次清楚的打断变成不可判。"""
    state = new_turn_state()
    synthesize({"serverContent": {"modelTurn": {"parts": [{"text": "半句"}]}}}, state)
    kinds = [kind for kind, _ in synthesize({"serverContent": {"interrupted": True}}, state)]
    assert kinds == ["response.interrupted", "response.done"]
    assert synthesize({"serverContent": {"turnComplete": True}}, state) == []


def test_generation_complete_and_turn_complete_are_not_mutually_exclusive():
    """三个「结束」的语义不同，写成 elif 链会在
    同一条消息里同时带两者时永远关不掉轮次。"""
    state = new_turn_state()
    synthesize({"serverContent": {"modelTurn": {"parts": [{"text": "a"}]}}}, state)
    kinds = [kind for kind, _ in synthesize(
        {"serverContent": {"generationComplete": True, "turnComplete": True}}, state)]
    assert kinds == ["response.generation_complete", "response.done"]


def test_speech_state_only_maps_known_enum_values():
    """认不出的枚举**不许猜成语音边界**——猜错的代价是把噪声记成「用户开口了」。"""
    state = new_turn_state()
    assert synthesize({"serverContent": {"speechState": "START_OF_SPEECH"}}, state) == [
        ("input.speech.started", {"state": "START_OF_SPEECH"})]
    assert synthesize({"serverContent": {"speechState": "SOMETHING_NEW"}}, state) == [
        ("speech.state", {"state": "SOMETHING_NEW"})]


def test_tool_call_is_normalized_to_the_doubao_items_shape():
    """归成豆包形（`items[]` + JSON 字符串 `arguments`），`turns.py` 的 `_calls_of` 一行不用改。"""
    state = new_turn_state()
    out = synthesize({"toolCall": {"functionCalls": [
        {"id": "c1", "name": "report_current_speaker", "args": {"speaker_id": 0}}]}}, state)
    kind, payload = out[0]
    assert kind == "response.function_call_arguments.done"
    assert payload["items"] == [{
        "name": "report_current_speaker", "call_id": "c1",
        "arguments": json.dumps({"speaker_id": 0}), "response_id": None}]


def test_transcription_does_not_open_a_turn():
    """转写不是「模型开口了」：它不分配轮次编号，否则每句 ASR 都会凭空多一轮。"""
    state = new_turn_state()
    out = synthesize({"serverContent": {"inputTranscription": {"text": "你好"}}}, state)
    assert [kind for kind, _ in out] == ["input.transcript"]
    assert state["seq"] == 0


def test_resumption_and_usage_are_passthrough():
    state = new_turn_state()
    assert synthesize({"sessionResumptionUpdate": {"newHandle": "h"}}, state) == [
        ("session.resumption", {"newHandle": "h"})]
    assert synthesize({"usageMetadata": {"promptTokenCount": 1}}, state) == [
        ("usage", {"promptTokenCount": 1})]


def test_empty_message_is_a_keepalive_and_produces_nothing():
    """裸 `{}` 是保活帧（实测一场 20~30 条）。记成 `unparsed` 会污染证据文件，
    记进 `events` 会让停口归因多出一堆同时刻的空事件。"""
    assert synthesize({}, new_turn_state()) == []


def test_unknown_message_is_kept_not_dropped():
    """认不出的消息**留痕**：静默吞掉会让「协议变了」看起来像「模型没说话」。"""
    assert synthesize({"brandNewThing": {}}, new_turn_state())[0][0] == "unparsed"


# --- 音频裁剪 ---------------------------------------------------------------

def test_audio_is_hoisted_to_delta_so_the_public_redactor_applies():
    """音频提到顶层 `delta` 之后，公共的 `AUDIO_B64_FIELDS` 直接生效——**不加第二张表**。"""
    state = new_turn_state()
    payload = synthesize({"serverContent": {"modelTurn": {"parts": [
        {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": "AAAA"}}]}}}, state)[1][1]
    redacted = _redact_gemini_payload("response.audio.delta", payload)
    assert redacted["delta"] == {"bytes": 3}
    assert payload["delta"] == "AAAA"      # 不改原对象（与公共 redact_payload 同一条契约）


def test_redact_also_strips_secrets():
    redacted = _redact_gemini_payload("session.resumption", {"newHandle": "h", "apiKey": "secret"})
    assert redacted["apiKey"] == "[REDACTED]"


# --- 工具 schema 转换 -------------------------------------------------------

def test_tool_declarations_read_both_flat_and_nested_shapes():
    flat = _tool_declarations([{"type": "function", "name": "a",
                                "description": "d", "parameters": {"type": "object"}}])
    nested = _tool_declarations([{"type": "function", "function": {
        "name": "a", "description": "d", "parameters": {"type": "object"}}}])
    assert flat == nested == [{"name": "a", "description": "d",
                               "parameters": {"type": "object"}}]


def test_tool_declarations_skip_entries_without_a_name():
    assert _tool_declarations([{"description": "无名字"}, {}]) == []


def test_parameters_are_passed_through_without_case_conversion():
    """实测大小写两种 `type` 都被接受，所以不做枚举转换——少一层转换少一处静默错。"""
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
    assert _tool_declarations([{"name": "f", "parameters": schema}])[0]["parameters"] == schema
