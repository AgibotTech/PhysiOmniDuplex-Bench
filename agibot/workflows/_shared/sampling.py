"""模型默认采样参数的留痕表。

**我们从不显式传采样参数**，所以「这一批用的 temperature 是多少」在产物里本来是查不到的。
不同模型的默认采样参数不同，批次之间的风格差异有一部分来自这里，而不是模型能力本身——
产物里没有这一项，就只能猜。

**只记、不传**：`sampling()` 返回的是「服务端会用的值」，`source` 写明它是模型默认；
不认识的模型返回 `None`，表示「这一批的采样参数未知」，与「确实是模型默认」分得开。

这些数字来自**厂商官方文档**的默认值表（Qwen Omni Realtime
的会话参数速查），不是从 `session.updated` 回显里读的——服务端**不回显**没显式传过的
采样字段。所以它是「文档说会用的值」，不是「服务端确认用了的值」；真要钉死就得显式传，
那是另一个决定（显式传会把尺子从「模型默认」换成「我们自己调的」）。
"""

__all__ = ["KNOWN_SAMPLING", "sampling"]

#: 模型 id → 服务端默认采样参数。只列**有官方文档默认值**的那几档，不猜。
#:
#: 取自厂商文档的会话参数速查（文档页与模型页两份一致）。
KNOWN_SAMPLING = {
    "qwen3.8-omni-flash-realtime": {"temperature": 0.6, "top_p": 0.95, "top_k": 20,
                                    "repetition_penalty": 0, "presence_penalty": 1},
}


def sampling(model):
    """这一批实际生效的采样参数；不认识的模型返回 `None`（= 未知，不是「没有」）。"""
    known = KNOWN_SAMPLING.get(model)
    if known is None:
        return None
    return {"source": "model_default", **dict(known)}
