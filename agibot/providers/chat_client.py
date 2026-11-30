"""通用层的对话客户端工厂：按配置里的 provider 名建客户端。

**为什么要有这一层**：`BaseTask.__init__` 原来写死 `create_openai_client()`（阿里云兼容
协议）。加第二个 provider 后，能力侧不该各写一遍「先判断 provider 再建 client」——那会
让「新能力忘了判断」变成一类静默错误：它照样能跑，只是永远打到阿里云。

调用方（能力配置）只声明一个键：

```json
{"provider": "gpt_oss", "preferred_models": ["openai/gpt-oss-120b"]}
```

不写或写 `"dashscope"` 时行为与改动前逐字相同（同一份 workspace 配置、同一套限流与重试
账本），所以存量能力不受影响。
"""

from agibot.providers.dashscope import create_openai_client
from agibot.providers.gpt_oss import GptOssClient

#: 可选的 provider 名。新增 provider 时加在这里，`create_chat_client` 就会报错而不是
#: 静默退回阿里云——「配置写错一个字母就打错服务」是这里最该防的事。
PROVIDERS = ("dashscope", "gpt_oss")


def create_chat_client(provider=None, reasoning_effort=None, **client_kwargs):
    """按 provider 建一个支持 `chat_completions` 的客户端。

    `provider=None` 等价于 `"dashscope"`：存量配置没有这个键，行为必须保持不变。
    `client_kwargs` 原样透传（主要用 `timeout`）。

    `reasoning_effort` 只对 `gpt_oss` 有意义（默认 `medium`，见
    `GptOssClient.REASONING_EFFORTS`）。给了别的 provider 直接报错，不静默丢掉——
    「配置里写了却没生效」会让两批数据在没有任何痕迹的情况下用了不同的尺子。
    """
    name = provider or "dashscope"
    if name == "dashscope":
        if reasoning_effort is not None:
            raise ValueError(
                f"reasoning_effort={reasoning_effort!r} 只对 gpt_oss 生效，provider=dashscope 不支持")
        return create_openai_client(**client_kwargs)
    if name == "gpt_oss":
        if reasoning_effort is not None:
            client_kwargs["reasoning_effort"] = reasoning_effort
        return GptOssClient(**client_kwargs)
    raise ValueError(f"未知 provider {provider!r}，可选 {list(PROVIDERS)}")


__all__ = ["PROVIDERS", "create_chat_client"]
