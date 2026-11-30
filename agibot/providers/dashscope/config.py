"""阿里云百炼 workspace 配置：密钥与三个端点，全部从 `.env` 读（见 `agibot.core.env`）。

HTTP 客户端（OpenAI 兼容 / DashScope 原生 / 异步任务）、ASR 文件转写与 omni 实时会话共用这一份。
"""

from dataclasses import dataclass, field

from agibot.core import env

#: `.env` 里的变量名。改名要同步 `.env.example`。
API_KEY = "DASHSCOPE_API_KEY"
API_HOST = "DASHSCOPE_API_HOST"
OPENAI_COMPATIBLE_URL = "DASHSCOPE_OPENAI_COMPATIBLE_URL"
BASE_URL = "DASHSCOPE_BASE_URL"


@dataclass
class WorkspaceConfig:
    api_key: str = field(repr=False)
    #: 裸主机名（不带协议）。omni 实时会话拼 `wss://<host>/api-ws/v1/realtime`。
    api_host: str
    #: OpenAI 兼容模式的 base url（`…/compatible-mode/v1`）。
    openai_compatible_base_url: str
    #: DashScope 原生协议的 base url（`…/api/v1`）。
    dashscope_base_url: str


def load_workspace_config(path=None):
    """从 `.env`（或显式给的 env 文件）读取。缺任何一项都当场报错。"""
    return WorkspaceConfig(
        api_key=env.require(API_KEY, "百炼 API key", path=path),
        api_host=env.require(API_HOST, "百炼 workspace 主机名", path=path),
        openai_compatible_base_url=env.require(OPENAI_COMPATIBLE_URL, "百炼 OpenAI 兼容 base url",
                                               path=path),
        dashscope_base_url=env.require(BASE_URL, "百炼 DashScope base url", path=path),
    )
