"""豆包 Doubao-Seed-Realtime-1.0（模型号 `1.3.0.0`，全双工、认视频帧）的凭证与网关，从 `.env` 读。

`DOUBAO_API_KEY` 的值直接就是握手头 `X-Api-Key` 的原值；网关是 `DOUBAO_ENDPOINT`
（`wss://openspeech.bytedance.com/api/v3/seedrealtime`）。只支持这一个模型号。
"""

from dataclasses import dataclass, field

from agibot.core import env

API_KEY = "DOUBAO_API_KEY"
ENDPOINT = "DOUBAO_ENDPOINT"
#: 文档写死的模型号，不是可选项。`1.3.0.0` = Doubao-Seed-Realtime-1.0（视频帧 / 图片输入）。
DEFAULT_MODEL = "1.3.0.0"
SUPPORTED_MODELS = (DEFAULT_MODEL,)
#: 输出音色是 `session.create` 的必填项。取官方主推的 4 个之一（vivi）。
DEFAULT_VOICE = "zh_female_vv_jupiter_bigtts"
#: 输入 16 kHz、输出 24 kHz 都是协议硬约束，不能改。
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000


def check_model(model):
    """只接受 `SUPPORTED_MODELS` 里的模型号；其它号走的是另一条网关与另一套能力，不在评测范围内。"""
    if model not in SUPPORTED_MODELS:
        raise ValueError(f"豆包只支持模型号 {list(SUPPORTED_MODELS)}，收到 {model!r}")
    return model


@dataclass
class DoubaoCredentials:
    api_key: str = field(repr=False)
    endpoint: str

    def __post_init__(self):
        for name, value in ((API_KEY, self.api_key), (ENDPOINT, self.endpoint)):
            if not (value or "").strip():
                raise ValueError(f"豆包凭证缺少 {name}")

    @property
    def headers(self):
        return {"X-Api-Key": self.api_key}


def load_doubao_credentials(path=None):
    """从 `.env`（或显式给的 env 文件）读取。"""
    return DoubaoCredentials(
        api_key=env.require(API_KEY, "豆包 X-Api-Key", path=path),
        endpoint=env.require(ENDPOINT, "豆包网关", path=path),
    )
