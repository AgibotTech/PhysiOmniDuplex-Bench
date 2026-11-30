"""Gemini 3.8 Live 的凭证与端点，从 `.env` 读（`GEMINI_API_KEY` / `GEMINI_API_HOST`）。

**走的是 Developer API（API key），不是 Vertex AI（ADC）**。这条选择是实测定的：
配置里那把 key 在 Developer API 全球端点上零音频 `setup` 即握手成功
（返回 `{"setupComplete":{}}`），而 Vertex 那条路要 gcloud / 服务账号。
协议事实见 `docs/principles/PROTOCOL_FACTS.md` F31。

**鉴权头用 `x-goog-api-key` 而不是 `?key=`**：两种都被服务端接受（实测），
但 query string 会进 URL 日志与异常栈，header 不会。`endpoint()` 因此只拼 path。

**输入采样率是 16 kHz，与仓库统一采样率一致**，所以本家（与 gpt_realtime 不同）
在上行边界**不需要重采样**；输出 24 kHz。
"""

from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from agibot.core import env

API_KEY = "GEMINI_API_KEY"
#: 裸主机名或 `https://` / `wss://` URL。Developer API 全球端点区域无关；
#: 换成 Vertex 的 `{location}-aiplatform.googleapis.com` 只改这一项。
API_HOST = "GEMINI_API_HOST"
BILLING_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
DEFAULT_MODEL = "gemini-3.8-live"
#: 预构建语音。中文客服/助理常选的三个里取第一个（见 Gemini Live 官方文档的语音列表）。
DEFAULT_VOICE = "Aoede"
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000


@dataclass
class GeminiCredentials:
    api_key: str = field(repr=False)
    api_host: str

    def __post_init__(self):
        if not (self.api_key or "").strip():
            raise ValueError(f"Gemini 凭证缺少 {API_KEY}")
        if not (self.api_host or "").strip():
            raise ValueError(f"Gemini 凭证缺少 {API_HOST}")

    @property
    def headers(self):
        return {"x-goog-api-key": self.api_key}

    def endpoint(self):
        """`wss://<host>/ws/...BidiGenerateContent`。**不带 query**（见模块头）。"""
        parsed = urlsplit(self.api_host.strip())
        if parsed.scheme in ("https", "wss"):
            scheme, netloc, path = "wss", parsed.netloc, parsed.path
        elif parsed.scheme:
            raise ValueError(f"Gemini apiHost 必须是 https/wss 或裸主机名，收到 {self.api_host!r}")
        else:
            scheme, netloc, path = "wss", self.api_host.strip(), ""
        if not netloc:
            raise ValueError("Gemini apiHost 解析不出主机名")
        if not path.rstrip("/").endswith("BidiGenerateContent"):
            path = path.rstrip("/") + BILLING_PATH
        return urlunsplit((scheme, netloc, path, "", ""))



def load_gemini_credentials(path=None):
    """从 `.env`（或显式给的 env 文件）读取。"""
    return GeminiCredentials(api_key=env.require(API_KEY, "Gemini API key", path=path),
                             api_host=env.require(API_HOST, "Gemini API host", path=path))


def as_credentials(config=None):
    """`None` → 读 `.env`；已是 `GeminiCredentials` → 原样返回。"""
    if config is None:
        return load_gemini_credentials()
    if isinstance(config, GeminiCredentials):
        return config
    raise TypeError(f"不认识的 Gemini 凭证类型: {type(config).__name__}")


__all__ = [
    "BILLING_PATH",
    "API_HOST",
    "API_KEY",
    "DEFAULT_MODEL",
    "DEFAULT_VOICE",
    "INPUT_SAMPLE_RATE",
    "OUTPUT_SAMPLE_RATE",
    "GeminiCredentials",
    "as_credentials",
    "load_gemini_credentials",
]
