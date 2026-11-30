"""`gpt_oss` 客户端：固定参数、结构化输出、代理绕过与错误映射。

这里钉的都是「错了不会在跑批时报错」的几项：

- 固定推理参数必须**每次**都进请求体（漏一项就是悄悄换了尺子，分数照样出来）；
- 探针压 `max_tokens` 必须放行（否则每次探测按 4096 token 计费）；
- 其余固定参数被改写时必须**报错**而不是静默采用；
- 服务地址必须绕开环境代理（`trust_env=False`），否则请求会被代理挡掉，看起来像服务挂了；
- 非 2xx 与传输层失败都要变成 `ProviderError`，否则 `probe_model_access` 接不住，
  模型选择会直接崩。
"""

import json

import pytest

from agibot.providers.errors import ProviderError
from agibot.providers.gpt_oss import GptOssClient, GptOssConfig
from agibot.providers.gpt_oss.client import FIXED_PARAMS
from agibot.providers.model_selection import probe_model_access


class _Response:
    def __init__(self, payload=None, status_code=200, text=None):
        self._payload = payload
        self.status_code = status_code
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _Session:
    def __init__(self, response):
        self.trust_env = True
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response


def _client(response=None):
    session = _Session(response or _Response({"choices": [{"message": {"content": "ok"}}]}))
    client = GptOssClient(
        config=GptOssConfig(base_url="http://model.internal:8000/v1", api_key="", timeout=600),
        session=session)
    return client, session


def _payload_of(session):
    return session.calls[-1]["json"]


def test_fixed_params_are_sent_on_every_call():
    client, session = _client()
    client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}])
    payload = _payload_of(session)
    for key, value in FIXED_PARAMS.items():
        assert payload[key] == value, f"{key} 没进请求体：固定参数漏了就是换尺子"
    assert payload["model"] == "openai/gpt-oss-120b"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_probe_may_lower_max_tokens():
    """探针把 max_tokens 压到 1 是允许的；其余固定参数仍然锁死。"""
    client, session = _client()
    client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}], max_tokens=1)
    assert _payload_of(session)["max_tokens"] == 1


def test_reasoning_effort_defaults_to_medium():
    client, session = _client()
    client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}])
    assert _payload_of(session)["reasoning_effort"] == "medium"


def test_reasoning_effort_is_configurable_per_client():
    """实例级可配；配了 high 之后不能被一次「等于默认值」的入参悄悄改回 medium。"""
    session = _Session(_Response({"choices": [{"message": {"content": "ok"}}]}))
    client = GptOssClient(
        config=GptOssConfig(base_url="http://model.internal:8000/v1", api_key="", timeout=600),
        reasoning_effort="high", session=session)
    client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}])
    assert _payload_of(session)["reasoning_effort"] == "high"
    with pytest.raises(ProviderError, match="reasoning_effort"):
        client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}],
                                reasoning_effort="medium")


def test_reasoning_effort_rejects_unknown_value():
    with pytest.raises(ValueError, match="reasoning_effort"):
        GptOssClient(
            config=GptOssConfig(base_url="http://model.internal:8000/v1", api_key="", timeout=600),
            reasoning_effort="max")


@pytest.mark.parametrize("key,value", [("temperature", 0.7), ("top_p", 0.9),
                                       ("reasoning_effort", "high"), ("seed", 7)])
def test_locked_params_cannot_be_overridden(key, value):
    client, session = _client()
    with pytest.raises(ProviderError, match=key):
        client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}], **{key: value})
    assert session.calls == [], "参数冲突时不应该已经发出请求"


def test_response_format_passes_through():
    client, session = _client()
    schema = {"type": "object", "properties": {"rating": {"type": "integer"}}}
    client.chat_completions(
        "openai/gpt-oss-120b", [{"role": "user", "content": "hi"}],
        response_format={"type": "json_schema", "json_schema": {"name": "verdict", "strict": True,
                                                                "schema": schema}})
    assert _payload_of(session)["response_format"]["json_schema"]["schema"] == schema


def test_streaming_is_refused_loudly():
    client, session = _client()
    with pytest.raises(ProviderError, match="非流式"):
        client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}], stream=True)
    assert session.calls == []


def test_http_error_becomes_provider_error():
    client, _ = _client(_Response({"error": "bad"}, status_code=400, text='{"error": "bad"}'))
    with pytest.raises(ProviderError) as caught:
        client.chat_completions("openai/gpt-oss-120b", [{"role": "user", "content": "hi"}])
    assert caught.value.status_code == 400
    assert "bad" in caught.value.response_body


def test_non_json_response_becomes_provider_error():
    client, _ = _client(_Response(None, text="<html>oops</html>"))
    with pytest.raises(ProviderError):
        client.get("models")


def test_transport_failure_has_no_status_code():
    import requests

    class _Broken:
        def __init__(self):
            self.trust_env = True

        def request(self, *args, **kwargs):
            raise requests.ConnectionError("no route to host")

    client = GptOssClient(
        config=GptOssConfig(base_url="http://model.internal:8000/v1", api_key="", timeout=600),
        session=_Broken())
    with pytest.raises(ProviderError) as caught:
        client.get("models")
    assert caught.value.status_code is None, "传输层失败不是服务端回答，不该伪造成 HTTP 状态码"


def test_session_ignores_environment_proxy():
    _, session = _client()
    assert session.trust_env is False, "服务地址必须直连；走环境代理会把它挡掉"


def test_authorization_header_only_when_a_key_is_configured():
    client, session = _client()
    client.get("models")
    assert "Authorization" not in session.calls[-1]["headers"]

    client = GptOssClient(config=GptOssConfig(base_url="http://model.internal:8000/v1",
                                              api_key="secret", timeout=600),
                          session=(session := _Session(_Response({"data": []}))))
    client.get("models")
    assert session.calls[-1]["headers"]["Authorization"] == "Bearer secret"


def test_probe_model_access_treats_provider_error_as_unavailable():
    class _Unavailable:
        def chat_completions(self, **kwargs):
            raise ProviderError("HTTP 404: model not found", status_code=404)

    assert probe_model_access(_Unavailable(), "openai/gpt-oss-120b") is False
