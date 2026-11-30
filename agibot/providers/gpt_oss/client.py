"""`gpt-oss` 服务（OpenAI 兼容 `/v1`）的客户端。

放这一层的理由：它是**通用文本模型**，没有音视频能力，但裁判与各种标注都要用文本模型。
把它做成与 `dashscope` 并列的一个 provider，能力侧只写 `"provider": "gpt_oss"` 就能切过去，
不用每个能力各写一遍 HTTP。

三条与参考调用代码一致、但容易在移植时丢掉的约束：

1. **不走环境变量里的 HTTP 代理**。`GPT_OSS_BASE_URL` 要直连，经代理会被挡掉。这里用
   `session.trust_env = False`——与 `ProxyHandler({})` 等价，只是换成了仓库里既有的
   `requests` 会话。
2. **超时要长**（默认 600 s，见 `credentials.DEFAULT_TIMEOUT`）：推理模型的单次回答可能
   远超普通对话。
3. **推理与正文共享 `max_tokens`**。gpt-oss 是推理模型，实测一次 75 token 的提问花了
   61 token，其中 43 是 `reasoning`（推理内容在 `message.reasoning` 里，正文在
   `message.content` 里）。`max_tokens` 给小了会把正文挤没——那看起来像「模型没回答」，
   实际是预算不够。

**固定推理参数**：`temperature=0`、`top_p=1`、`max_tokens=4096`、`seed=42`。
`reasoning_effort` 是**唯一可按实例配置**的参数（默认 `medium`，可取 `low` / `medium` /
`high`）：换了它同样等于换尺子，调用方必须在配置里显式写、并记进当批的清单。
其余几项**不允许调用方改**（传了不同的值直接报错，不静默忽略）——换温度/种子
就是换了一把尺子，两批分数不再可比。唯一放行的是 `max_tokens`：探针要把它压到 1 才便宜，
那是「确认可调用」而不是「判一次分」。
"""

import requests

from agibot.providers.errors import ProviderError
from agibot.providers.gpt_oss.credentials import (
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT,
    GptOssConfig,
    load_gpt_oss_config,
)

#: 固定的推理参数。改这里等于换尺子，必须同时把 `scene_response_judge.RUBRIC_VERSION` 加一。
FIXED_PARAMS = {
    "temperature": 0.0,
    "top_p": 1.0,
    "max_tokens": 4096,
    "reasoning_effort": "medium",
    "seed": 42,
}
#: `reasoning_effort` 的可选值。默认取 `FIXED_PARAMS` 里的 `medium`；实例级可配，
#: 但**不允许按调用改**（见 `chat_completions`）——它同样是「尺子」的一部分。
REASONING_EFFORTS = ("low", "medium", "high")
#: 调用方**不许覆盖**的那几项。`max_tokens` 故意不在里面：探针要把它压到 1。
_LOCKED_PARAMS = ("temperature", "top_p", "reasoning_effort", "seed")


class GptOssClient:
    """`dashscope` 兼容客户端的替身：只要 `get` / `post` / `chat_completions` 三件套。

    `select_available_model` 与 `probe_model_access` 只用到这几样，所以这个类可以直接塞进
    现有的模型选择流程，不需要第二套选择逻辑。
    """

    #: 告诉裁判「这个客户端支持 OpenAI 的 `response_format: json_schema`」。服务端实测接受并按其
    #: 产出（guided decoding）。其余 provider 没有这个属性。
    supports_json_schema = True

    def __init__(self, config=None, timeout=None, reasoning_effort=None, session=None, **_ignored):
        self.config = config if config is not None else load_gpt_oss_config()
        if not isinstance(self.config, GptOssConfig):
            raise TypeError(f"config 必须是 GptOssConfig，实际是 {type(self.config).__name__}")
        effort = FIXED_PARAMS["reasoning_effort"] if reasoning_effort is None else str(reasoning_effort)
        if effort not in REASONING_EFFORTS:
            raise ValueError(
                f"reasoning_effort={effort!r} 不在 {list(REASONING_EFFORTS)} 里")
        self.reasoning_effort = effort
        self.base_url = self.config.base_url.rstrip("/")
        self.api_key = self.config.api_key
        self.timeout = self.config.timeout if timeout is None else float(timeout)
        self.session = session or requests.Session()
        # 直连：忽略 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY 与 .netrc。
        # 与参考代码的 `ProxyHandler({})` 同一个意图；用 requests 是为了与仓库其余 provider 同形，
        # 也让测试可以注入一个假 session。
        self.session.trust_env = False

    # ---- 低层 ----

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, method, path, **kwargs):
        url = f"{self.base_url}/{str(path).lstrip('/')}"
        try:
            response = self.session.request(
                method, url, headers=self._headers(), timeout=self.timeout, **kwargs)
        except requests.RequestException as error:
            # 传输层失败没有状态码：不是服务端回答了什么，而是根本没答。
            raise ProviderError(
                f"请求 {url} 失败：{error}。请检查服务状态、网络路由及 TCP 8000 端口。") from None
        if response.status_code >= 400:
            raise ProviderError(
                f"HTTP {response.status_code}: {response.text[:500]}",
                status_code=response.status_code, response_body=response.text)
        try:
            return response.json()
        except ValueError:
            raise ProviderError(
                f"{url} 返回的不是 JSON：{response.text[:200]}",
                status_code=response.status_code, response_body=response.text) from None

    def get(self, path, **params):
        return self._request("GET", path, params=params or None)

    def post(self, path, json=None, **kwargs):
        return self._request("POST", path, json=json)

    # ---- 与 dashscope 客户端同形的调用面 ----

    def list_models(self):
        """`/v1/models`。`list_available_models()` 走的是 `client.get("models")`，两处等价。"""
        return self.get("models")

    def chat_completions(self, model, messages, stream=False, **extra_params):
        """非流式对话。流式不支持——裁判与标注都是整段返回，没有半份内容的需求。

        固定参数在这里兜底并可被 `select_available_model` 的探针压 `max_tokens`；其余
        调用方若试图改 `temperature` / `top_p` / `reasoning_effort` / `seed`，直接报错而不是
        静默采用——静默采用会让「同一批数据用了两把尺子」变成一个查不出来的历史事故。
        `reasoning_effort` 的比较基准是**实例上的值**（构造时可配，默认 medium），不是
        `FIXED_PARAMS` 的默认值，否则配了 high 的客户端会被一次同默认值的入参悄悄改回。
        """
        if stream:
            raise ProviderError("gpt_oss 客户端只支持非流式调用（裁判与标注都是整段返回）")
        effective = dict(FIXED_PARAMS, reasoning_effort=self.reasoning_effort)
        for key in _LOCKED_PARAMS:
            if key in extra_params and extra_params[key] != effective[key]:
                raise ProviderError(
                    f"{key}={extra_params[key]!r} 与固定值 {effective[key]!r} 不一致；"
                    "固定推理参数不允许按调用改（换参数等于换尺子）")
        payload = dict(effective)
        payload.update({"model": model, "messages": messages})
        payload.update({key: value for key, value in extra_params.items() if value is not None})
        return self.post("chat/completions", json=payload)


__all__ = ["DEFAULT_MODEL", "DEFAULT_TIMEOUT", "FIXED_PARAMS",
           "REASONING_EFFORTS", "GptOssClient"]
