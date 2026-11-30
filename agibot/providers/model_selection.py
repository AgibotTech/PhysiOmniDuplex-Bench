from dataclasses import dataclass

from agibot.providers.dashscope.exceptions import AliyunAPIError
from agibot.providers.errors import ProviderError

__all__ = [
    "known_unavailable_models",
    "list_available_models",
    "probe_embedding_model_access",
    "probe_model_access",
    "probe_tool_calling_support",
    "select_available_embedding_model",
    "select_available_model",
    "collect_fallback_chains",
    "fallback_chain_health",
    "ToolCallingProbeResult",
]

_PROBE_MESSAGES = [{"role": "user", "content": "hi"}]
_PROBE_EMBEDDING_TEXT = "hi"


def list_available_models(client):
    """调用 /models 接口，返回当前 workspace 可见的模型 id 集合。"""
    response = client.get("models")
    return {item["id"] for item in response.get("data", [])}


def probe_model_access(client, model):
    """通过一次最小成本的 chat completion 请求探测模型是否真正可调用（可见 != 有权限）。

    仅适用于支持 messages 协议的对话式模型。
    """
    try:
        client.chat_completions(model=model, messages=_PROBE_MESSAGES, max_tokens=1)
        return True
    except (AliyunAPIError, ProviderError):
        return False


_PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询指定城市的当前天气",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "城市名"}},
            "required": ["city"],
        },
    },
}

_PROBE_TOOL_PROMPT = "北京今天天气怎么样？"


@dataclass(frozen=True)
class ToolCallingProbeResult:
    """`probe_tool_calling_support` 的完整观测。

    只回一个 bool 会把两种性质不同的事情揉成同一个返回值：「这次探针请求的参数形状不被接受」
    和「这个模型确实没有这个能力」。例如推理模型在 thinking mode 下会拒绝强制形状的
    `tool_choice`（HTTP 400），而同一个模型在 `tool_choice="auto"` 下正常返回 `tool_calls`。

    `status_code`/`error` 是探针撞到的**原始证据**：调用方据此如实转述「探针撞到了什么」，
    而不是替它下「模型不支持」这个未经证实的结论。

    `__bool__` 落到 `supported`：`bool(protocol_probe(...))` 与直接判真值的用法不用改。
    """

    supported: bool
    status_code: int = None
    error: str = None

    def __bool__(self):
        return self.supported


def probe_tool_calling_support(client, model):
    """探测模型是否真的支持原生 function calling。

    不能只看请求有没有报错：部分网关对不支持的模型是**静默忽略** `tools` 参数，
    请求照样 200，但永远不会回 `tool_calls`。所以只有响应里真的出现 `tool_calls` 才算支持。

    `tool_choice` 用 `"auto"` 而不是强制指定：推理模型在 thinking mode 下会拒绝强制形状的
    `tool_choice`（HTTP 400），而 `"auto"` 下正常返回 `tool_calls`。

    探针工具与提问必须**语义自洽**（问天气 → 给查天气的工具），不能用 `ping` 这类空工具：
    推理模型会「想明白」空工具没有意义而直接作答，空工具探针因此会报假阴性。

    返回 `ToolCallingProbeResult`，不是裸 bool：探针请求被拒与「模型没有这个能力」在 API 层面
    都表现为错误，探针分不出来，所以只把 `status_code`/错误原文原样带出去。
    """
    try:
        response = client.chat_completions(
            model=model,
            messages=[{"role": "user", "content": _PROBE_TOOL_PROMPT}],
            tools=[_PROBE_TOOL],
            tool_choice="auto",
            max_tokens=64,
        )
    except (AliyunAPIError, ProviderError) as error:
        return ToolCallingProbeResult(supported=False, status_code=error.status_code, error=str(error))
    choices = (response or {}).get("choices") or [{}]
    supported = bool((choices[0].get("message") or {}).get("tool_calls"))
    return ToolCallingProbeResult(supported=supported)


def probe_embedding_model_access(client, model):
    """探测 embedding 模型是否真正可调用。

    不能复用 `probe_model_access`：那条走 `/chat/completions`，embedding 模型不说
    messages 协议，无论有没有权限都会报错，一律被误判为「无权限」。这里改走 `/embeddings`，
    并且要求响应里真的带回一条非空向量——网关对不支持的模型有可能回 200 空 data。
    """
    try:
        response = client.embeddings(model=model, input_text=_PROBE_EMBEDDING_TEXT)
    except AliyunAPIError:
        return False
    data = (response or {}).get("data") or []
    return bool(data and data[0].get("embedding"))


def _select_available_model(list_client, probe_client, preferred_models, probe_fn, probe, on_probe=None):
    if not preferred_models:
        raise ValueError("preferred_models 不能为空")

    visible_models = list_available_models(list_client)
    for model in preferred_models:
        if model not in visible_models:
            continue
        if not probe:
            return model
        # 探针是一次**真实计费请求**，而且候选列表里第一个模型没权限时会连探几次。
        # on_probe 在请求发出前调用，失败的那次也算进去——钱已经花了。
        if on_probe is not None:
            on_probe()
        if probe_fn(probe_client, model):
            return model

    raise RuntimeError(
        f"未找到可用模型，候选列表: {preferred_models}"
    )


def select_available_model(client, preferred_models, probe=True, on_probe=None):
    """按优先级顺序从 preferred_models 中选出第一个可用的模型。

    probe=True 时会对候选模型逐个发起最小探测请求以确认真实调用权限
    （模型出现在 /models 列表中不代表当前 workspace 已开通调用权限）。
    仅适用于支持 messages 协议的对话式模型。

    `on_probe` 是一个无参回调，每发出一次探针请求前调用一次，供调用方把这笔花费记进账本。
    这里刻意收一个**回调**而不是计数器对象，模型选择层不必认识账本。
    注意 `/models` 那次 GET 不是模型调用、不计费，因此不触发回调。
    """
    return _select_available_model(client, client, preferred_models, probe_model_access, probe, on_probe)


def select_available_embedding_model(client, preferred_models, probe=True, on_probe=None):
    """按优先级顺序从 preferred_models 中选出第一个可用的 embedding 模型。

    与 select_available_model 的唯一区别是探针走 /embeddings 而不是 /chat/completions。

    `on_probe` 见 `select_available_model`。
    """
    return _select_available_model(
        client, client, preferred_models, probe_embedding_model_access, probe, on_probe
    )


def known_unavailable_models(config):
    """从配置里的 `known_unavailable` 块读出「已实测不可调用」的模型名集合。

    这是一份记录，不是当前真相：权限可能后来开通、也可能后来收回。所以它只用来算「链有多深」
    这种给人看的告警，**绝不用来跳过探针**——`select_available_model` 那一侧照旧真探一次
    再判，否则一条过期记录就会把一个已经开通的模型永久排除在外。

    `$` 开头的键是本仓库的注释惯例，按前缀跳过。
    """
    block = (config or {}).get("known_unavailable") or {}
    return {model for model in block if not str(model).startswith("$")}


def collect_fallback_chains(config, source=""):
    """把一份配置里每一条 `preferred_models` **分别**收出来，返回 `{位置: [模型, ...]}`。

    **不合并**：两条各 2 深的链压成一个 4 元列表，就把两条浅链看成一条深链了。

    `source`（通常是文件名）只用来拼可读的键：顶层那条就是 `source` 本身，嵌套的那些拼成
    `source::a.b`，好让告警一行就指得出是哪份配置的哪个位置。
    """
    chains = {}

    def label(path):
        if not source:
            return path or "(顶层)"
        return "{}::{}".format(source, path) if path else source

    def walk(node, path):
        if isinstance(node, dict):
            for name, value in node.items():
                if name == "preferred_models" and isinstance(value, list):
                    chains[label(path)] = list(value)
                else:
                    walk(value, "{}.{}".format(path, name) if path else name)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, "{}[{}]".format(path, index))

    walk(config, "")
    return chains


def fallback_chain_health(chains, unavailable, min_depth=2):
    """逐条降级链算**有效深度**，返回有问题的那些：`[(来源, 严重度, 有效候选, 死候选)]`。

    **光看配置文件看不出问题**：一份配置列了 4 个候选，读起来像有三层退路；但其中可能有
    几个已实测不可调用，剩下的又是同一族——一次家族级故障就能打断整条链。「链长」与
    「有效深度」之间这个差，是这个函数唯一要说出来的事。

    **有死候选就报，哪怕深度还够**（严重度 `reduced`）：这一条不是「快挂了」，是「你以为的
    深度不是真实深度」。

    严重度三档，按坏的程度排：
    - `broken`：一个活的都没有，真降级到这条链上就是硬失败。
    - `thin`：活的少于 `min_depth`（默认 2 = 首选之外至少还得有一个能顶上）。
    - `reduced`：深度还够，但比配置看起来的浅。

    这里**不做家族判定**：从模型名猜家族是启发式，猜错的方向是「安静地不告警」。
    """
    findings = []
    unavailable = set(unavailable or ())
    for source in sorted(chains or {}):
        models = list((chains or {})[source] or ())
        if not models:
            continue
        dead = [model for model in models if model in unavailable]
        alive = [model for model in models if model not in unavailable]
        if not alive:
            severity = "broken"
        elif len(alive) < min_depth:
            severity = "thin"
        elif dead:
            severity = "reduced"
        else:
            continue
        findings.append((source, severity, alive, dead))
    return findings
