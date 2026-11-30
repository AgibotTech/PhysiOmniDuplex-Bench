"""Azure OpenAI GPT Realtime 凭证与端点，从 `.env` 读（`GPT_REALTIME_API_KEY` / `GPT_REALTIME_BASE_URL`）。"""

from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from agibot.core import env

API_KEY = "GPT_REALTIME_API_KEY"
#: Azure 资源的 `…/openai/v1`；会话端点由它拼出 `wss://…/openai/v1/realtime?model=<deployment>`。
BASE_URL = "GPT_REALTIME_BASE_URL"
DEFAULT_MODEL = "GPT-Realtime-2.1"
DEFAULT_VOICE = "marin"
INPUT_SAMPLE_RATE = 16000
WIRE_SAMPLE_RATE = 24000
OUTPUT_SAMPLE_RATE = 24000


@dataclass
class GptRealtimeCredentials:
    api_key: str = field(repr=False)
    base_url: str

    def __post_init__(self):
        if not (self.api_key or "").strip():
            raise ValueError(f"GPT Realtime 凭证缺少 {API_KEY}")
        if not (self.base_url or "").strip():
            raise ValueError(f"GPT Realtime 凭证缺少 {BASE_URL}")

    @property
    def headers(self):
        return {"api-key": self.api_key}

    def endpoint(self, deployment=DEFAULT_MODEL):
        if not deployment:
            raise ValueError("Azure Realtime deployment name 不能为空")
        parsed = urlsplit(self.base_url.rstrip("/"))
        if parsed.scheme not in ("https", "wss") or not parsed.netloc:
            raise ValueError("GPT Realtime base URL 必须是有效的 https/wss URL")
        scheme = "wss" if parsed.scheme == "https" else parsed.scheme
        path = parsed.path.rstrip("/")
        if not path.endswith("/realtime"):
            path += "/realtime"
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["model"] = deployment
        return urlunsplit((scheme, parsed.netloc, path, urlencode(query), ""))



def load_gpt_realtime_credentials(path=None):
    """从 `.env`（或显式给的 env 文件）读取。"""
    return GptRealtimeCredentials(
        api_key=env.require(API_KEY, "Azure GPT Realtime api-key", path=path),
        base_url=env.require(BASE_URL, "Azure GPT Realtime base url", path=path))


def as_credentials(config=None):
    if config is None:
        return load_gpt_realtime_credentials()
    if isinstance(config, GptRealtimeCredentials):
        return config
    raise TypeError(f"不认识的 GPT Realtime 凭证类型: {type(config).__name__}")
