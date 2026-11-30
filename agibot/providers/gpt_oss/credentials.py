"""`gpt-oss` 服务的地址与凭据。

服务是 OpenAI 兼容端点（`/v1/chat/completions`），**默认不需要鉴权**，所以 `api_key` 默认是
空串，只有服务端启用鉴权时才补上——不能因为「别的 provider 都有 key」就编一个出来。

地址、密钥与超时都从 `.env` 读（`GPT_OSS_BASE_URL` 必填；`GPT_OSS_API_KEY` 可空；
`GPT_OSS_TIMEOUT` 可空，空则用下面的默认值）。
"""

from dataclasses import dataclass

from agibot.core import env

#: 服务端 `/v1/models` 里登记的模型 id。带 `openai/` 前缀，不是笔误。
DEFAULT_MODEL = "openai/gpt-oss-120b"
BASE_URL = "GPT_OSS_BASE_URL"
API_KEY = "GPT_OSS_API_KEY"
TIMEOUT = "GPT_OSS_TIMEOUT"
#: 推理模型的单次调用可能很久（`reasoning_effort=medium` 下实测 60 s 量级），参考代码给的是
#: 600 s。比其余 provider 的 60 s 宽，因为这边没有网关层的重试兜底。
DEFAULT_TIMEOUT = 600.0


@dataclass(frozen=True)
class GptOssConfig:
    base_url: str
    api_key: str
    timeout: float


def load_gpt_oss_config(base_url=None, api_key=None, timeout=None, *, path=None):
    """显式参数 > `.env`。`api_key` 允许是空串（无鉴权部署）；`base_url` 必填。"""
    return GptOssConfig(
        base_url=base_url or env.require(BASE_URL, "gpt-oss base url", path=path),
        api_key=api_key if api_key is not None else env.get(API_KEY, "", path=path),
        timeout=float(timeout or env.get(TIMEOUT, path=path) or DEFAULT_TIMEOUT),
    )
