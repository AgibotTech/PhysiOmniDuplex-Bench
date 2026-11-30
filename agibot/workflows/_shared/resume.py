"""续跑判据：盘上的产物是不是**本次配置**产的。

三条 workflow 的会话指纹都落在 `<case>/run.json` 的 `session` 里，但过去只有
`full_duplex_bench` 会拿它比对；`perception_bench` / `scene_response_bench` 只判
`beats.jsonl` 在不在。同一个 run 目录里换了 model / instructions / beat_ms / window
重跑，旧回复会被当成新的复用——报告头写新口径、数字来自旧口径。那份偏差看起来像
"模型行为变了"，查起来极贵。

**只比两边都有的键**：老产物可能没有新加的字段，各家也不都支持同一组旋钮（MOSS 没有
voice）。缺键不是"不一致"，是"这一项不可比"。真要比的是它确实记下来的那些。
"""

__all__ = ["changed_keys"]


def changed_keys(recorded, expected, keys=None):
    """盘上指纹与本次预期不一致的键（空 = 可以复用）。

    `keys` 是允许比对的键集合；不给就取 `expected` 的全部键。只比 `recorded` 里也有的
    那些——见模块头。
    """
    if not recorded or not expected:
        return []
    candidates = keys if keys is not None else expected.keys()
    return sorted(key for key in candidates
                  if key in recorded and key in expected and recorded[key] != expected[key])
