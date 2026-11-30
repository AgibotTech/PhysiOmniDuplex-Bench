"""MOSS 开放平台的凭证与网关，从 `.env` 读（`MOSS_API_KEY` / `MOSS_API_ORIGIN`）。"""

from dataclasses import dataclass, field

from agibot.core import env

API_KEY = "MOSS_API_KEY"
#: 官方生产网关的 origin（`wss://api.mosi.cn`；不是 moss.cn 主站的 `api.moss.cn`，那个 404）。
API_ORIGIN = "MOSS_API_ORIGIN"
DEFAULT_MODEL = "moss-live-1.0"


@dataclass
class MossCredentials:
    api_key: str = field(repr=False)
    api_origin: str

    def __post_init__(self):
        if not (self.api_key or "").strip():
            raise ValueError(f"MOSS 凭证缺少 {API_KEY}")
        if not (self.api_origin or "").strip():
            raise ValueError(f"MOSS 凭证缺少 {API_ORIGIN}")

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.api_key}"}


def load_moss_credentials(path=None):
    """从 `.env`（或显式给的 env 文件）读取。"""
    return MossCredentials(api_key=env.require(API_KEY, "MOSS API key", path=path),
                           api_origin=env.require(API_ORIGIN, "MOSS 网关 origin", path=path))
