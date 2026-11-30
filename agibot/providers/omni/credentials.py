"""阿里云百炼 Qwen-Omni-Realtime 的凭证与协议常量。

omni 不单独配密钥：它用的是整个仓库共用的阿里云 workspace 配置
（`agibot.providers.dashscope.config`，读 `.env` 的 `DASHSCOPE_*`；HTTP 客户端、ASR 读的是
同一份）。这里只把实时会话要用的两个字段（`api_key`、`api_host`）摘出来。
"""

from dataclasses import dataclass

from agibot.providers.dashscope.config import WorkspaceConfig, load_workspace_config

DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"
#: 输出音色。只在开了音频输出（`modalities` 含 `audio`）时才进 `session.update`。
#:
#: **3.8 与 3.5 的音色表不是同一套**（2026-11-25 实测）：`Ethan`（原来的默认）、`Cherry`、
#: `Harvey` 在 3.8 上会回 `Voice 'xxx' is not supported.`；`Tina` 是 3.8 的模型默认音色，
#: `Zane` / `Cici` 是 3.8 新增。`session.update` **不校验音色**（照样回 `session.updated`），
#: 报错要到 `response.create` 才出现——所以这里必须换，不能沿用 3.5 的默认值。
DEFAULT_VOICE = "Tina"
#: 输入 16 kHz（3.8 的 `audio.input.format.sample_rate`；多通道强制这一档），
#: 输出模型原生 24 kHz。
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000


@dataclass
class OmniCredentials:
    api_key: str
    api_host: str

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.api_key}"}

    def endpoint(self, model):
        # `model=None` 会拼出 `?model=None`，握手后立刻断链（看起来像网络问题）——所以不接受空值
        if not model:
            raise ValueError("model 不能为空")
        return f"wss://{self.api_host}/api-ws/v1/realtime?model={model}"

    @classmethod
    def from_workspace(cls, config):
        return cls(api_key=config.api_key, api_host=config.api_host)


def load_omni_credentials(path=None):
    """从 `.env` 的百炼配置读取；`path` 可指定另一个 env 文件。"""
    return OmniCredentials.from_workspace(load_workspace_config(path))


def as_credentials(config=None):
    """把调用方手里可能的几种形态收成 `OmniCredentials`：`None`→读 `.env`，
    `WorkspaceConfig`（HTTP 客户端用的那份）→摘字段，`OmniCredentials`→原样。"""
    if config is None:
        return load_omni_credentials()
    if isinstance(config, OmniCredentials):
        return config
    if isinstance(config, WorkspaceConfig):
        return OmniCredentials.from_workspace(config)
    raise TypeError(f"不认识的凭证类型: {type(config).__name__}")
