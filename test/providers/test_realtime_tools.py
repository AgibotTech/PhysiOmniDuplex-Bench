"""两家 provider 的 Function Calling 接线：报文形状、事件收集、回填。

两家的报文形态**不一样**，写错了不会报错、只会永远不调用，所以逐条断言：

- omni（DashScope Qwen-Omni-Realtime）：`tools[].function.{name,description,parameters}`，
  **比 OpenAI 多一层 `function`**；**没有 `tool_choice`**；
- gpt_realtime（Azure GA v1）：顶层 `tools[]` + `tool_choice`，`audio` 与它们是兄弟节点。

两侧都不碰网络：`_send` 被替换成记账函数。
"""

import json

import pytest

from agibot.providers.gpt_realtime.credentials import GptRealtimeCredentials
from agibot.providers.gpt_realtime.live_session import GptRealtimeLiveSession
from agibot.providers.omni.credentials import OmniCredentials
from agibot.providers.omni.live_session import OmniLiveSession

_TOOL = {"type": "function", "name": "report_current_speaker",
         "description": "报告主说话人。",
         "parameters": {"type": "object", "required": ["speaker_id"],
                        "properties": {"speaker_id": {"type": "integer"}}}}


class _Recorder:
    def __init__(self):
        self.sent = []

    async def __call__(self, payload):
        self.sent.append(payload)


def _omni(tools=(), interrupt_response=True):
    session = OmniLiveSession.__new__(OmniLiveSession)
    OmniLiveSession.__init__(session, credentials=_OmniCreds(), instructions="S",
                             modalities=("text",), turn_detection="server_vad",
                             interrupt_response=interrupt_response, tools=tools)
    return session


def _gpt(tools=(), interrupt_response=True):
    return GptRealtimeLiveSession(_GptCreds(), instructions="S", modalities=("text",),
                                  turn_detection="server_vad",
                                  interrupt_response=interrupt_response, tools=tools)


class _OmniCreds(OmniCredentials):
    def __init__(self):
        super().__init__(api_key="k", api_host="example.invalid")


class _GptCreds(GptRealtimeCredentials):
    def __init__(self):
        super().__init__(api_key="k", base_url="https://example.invalid/openai/v1")


def test_omni_tools_are_nested_under_function():
    """本家多一层 `function`。直接给 OpenAI 形不会报错，只会永远不调用。"""
    payload = _omni(tools=[_TOOL])._session_payload()
    tool = payload["tools"][0]
    assert set(tool) >= {"type", "function"}
    assert set(tool) == {"type", "function"}     # 不许同时留扁平键
    assert tool["function"]["name"] == "report_current_speaker"
    assert "tool_choice" not in payload


def test_gpt_tools_are_top_level_with_tool_choice():
    payload = _gpt(tools=[_TOOL])._session_payload()
    assert payload["tools"][0]["name"] == "report_current_speaker"
    assert payload["tool_choice"] == "auto"
    assert "tools" not in payload["audio"]


def test_no_tools_means_no_tools_key_at_all():
    """空数组与不传在服务端是不是一回事没有文档——干脆不传。"""
    assert "tools" not in _omni()._session_payload()
    assert "tools" not in _gpt()._session_payload()


def test_interrupt_response_is_configurable_on_both():
    assert _omni(interrupt_response=True)._session_payload()["turn_detection"][
        "interrupt_response"] is True
    assert _omni(interrupt_response=False)._session_payload()["turn_detection"][
        "interrupt_response"] is False
    gpt_payload = _gpt(interrupt_response=True)._session_payload()
    assert gpt_payload["audio"]["input"]["turn_detection"]["interrupt_response"] is True


@pytest.mark.parametrize("factory", [_omni, _gpt])
def test_tool_result_does_not_start_another_response_by_default(factory):
    """回填只为了让这一轮闭合；多发一次 `response.create` 会让一次发言算成两个回合。"""
    import asyncio

    session = factory()
    recorder = _Recorder()
    session._send = recorder
    asyncio.run(session.push_tool_result("call_1", '{"ok": true}'))
    types = [payload["type"] for payload in recorder.sent]
    assert types == ["conversation.item.create"]
    assert recorder.sent[0]["item"]["type"] == "function_call_output"
    assert recorder.sent[0]["item"]["call_id"] == "call_1"


@pytest.mark.parametrize("factory", [_omni, _gpt])
def test_tool_result_can_continue_when_asked(factory):
    import asyncio

    session = factory()
    recorder = _Recorder()
    session._send = recorder
    asyncio.run(session.push_tool_result("call_1", "{}", continue_response=True))
    assert [payload["type"] for payload in recorder.sent] == [
        "conversation.item.create", "response.create"]


@pytest.mark.parametrize("factory", [_omni, _gpt])
def test_cancel_response_sends_the_protocol_event(factory):
    import asyncio

    session = factory()
    recorder = _Recorder()
    session._send = recorder
    asyncio.run(session.cancel_response())
    assert [payload["type"] for payload in recorder.sent] == ["response.cancel"]
