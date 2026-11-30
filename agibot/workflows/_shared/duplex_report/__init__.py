"""全双工评测的报告层（事件口径）。

逐样本判据来自 `duplex_event_eval`，本包只做「读回来 → 渲染配置 + 计数 + 事件节」。
报告只渲染有数据源的表。
"""

from agibot.workflows._shared.duplex_report.report import (  # noqa: F401
    SESSION_KEYS, load_metrics, write_report,
)

__all__ = ["SESSION_KEYS", "load_metrics", "write_report"]
