"""`gpt-oss` 文本模型 provider（OpenAI 兼容）。

与 `dashscope` / `moss` / `doubao` / `gpt_realtime` / `gemini` 并列，但**只做文本**：没有
实时会话、没有音视频输入。它服务的对象是评测链路里的「通用文本模型」——场景回复裁判、
各类 brief / label 标注。

切换方式：能力配置里写 `"provider": "gpt_oss"`，`preferred_models` 写
`["openai/gpt-oss-120b"]`。其余能力不写就仍然走 `dashscope`，行为不变。
"""

from agibot.providers.gpt_oss.client import FIXED_PARAMS, GptOssClient
from agibot.providers.gpt_oss.credentials import (
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT,
    GptOssConfig,
    load_gpt_oss_config,
)

__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT",
    "FIXED_PARAMS",
    "GptOssClient",
    "GptOssConfig",
    "load_gpt_oss_config",
]
