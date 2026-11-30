from agibot.providers.dashscope.config import WorkspaceConfig, load_workspace_config
from agibot.providers.dashscope.exceptions import AliyunAPIError
from agibot.providers.dashscope.openai_compatible import OpenAICompatibleClient

__all__ = [
    "WorkspaceConfig",
    "load_workspace_config",
    "OpenAICompatibleClient",
    "AliyunAPIError",
    "create_openai_client",
    "set_default_rate_limiter",
    "get_default_rate_limiter",
    "set_default_retry_ledger",
    "get_default_retry_ledger",
]

# 进程级的默认限速器（任务 #68）。**模块级可变状态是有意的**：限速桶要跟着*配额*走，而配额
# 跟着 api key 走，一个进程只有一把 key。若让每个调用方各自传一份，同一个进程里 `BaseTask`、
# 三条核验、TTS 各建一个 client，用同一个模型时实际速率就是配置值的好几倍——这种错只在跑批
# 中途以 429 现形，看起来像「限速值配大了」而不是「限速被绕过了」，会引着人去调错的旋钮。
#
# 代价说清楚：跨测试用例会残留。`set_default_rate_limiter` 返回旧值，用完请还原（测试里用
# try/finally 或 fixture）。
_default_rate_limiter = None


def set_default_rate_limiter(limiter):
    """装上进程级默认限速器，返回**原来那个**（便于用完还原）。传 None 即卸掉。"""
    global _default_rate_limiter
    previous = _default_rate_limiter
    _default_rate_limiter = limiter
    return previous


def get_default_rate_limiter():
    return _default_rate_limiter


# 进程级的默认重试观测账本（任务 #75）。跟限速器同一套理由与同一套代价：钩子要覆盖进程里
# 所有 client，而 client 创建点有十来处。它记的是**被动**那一侧——撞了几次 429、重试后成没成。
_default_retry_ledger = None


def set_default_retry_ledger(ledger):
    """装上进程级默认重试观测账本，返回**原来那个**（便于用完还原）。传 None 即卸掉。"""
    global _default_retry_ledger
    previous = _default_retry_ledger
    _default_retry_ledger = ledger
    return previous


def get_default_retry_ledger():
    return _default_retry_ledger


def create_openai_client(config=None, config_path=None, **client_kwargs):
    """创建 OpenAI 兼容协议客户端。未提供 config 时自动从配置文件加载。"""
    workspace_config = config or load_workspace_config(config_path)
    # `setdefault`：显式传进来的（含显式 None）优先，没传才用进程默认。这样每个建 client 的
    # 地方都自动接上限速，不必逐处改——client 创建点有十来处，漏一处就等于那条链路无限速
    client_kwargs.setdefault("rate_limiter", _default_rate_limiter)
    client_kwargs.setdefault("retry_ledger", _default_retry_ledger)
    return OpenAICompatibleClient(workspace_config, **client_kwargs)
