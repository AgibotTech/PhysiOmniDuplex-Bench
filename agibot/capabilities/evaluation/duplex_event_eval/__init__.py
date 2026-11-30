"""逐 case 的 FDB 事件判据（skill: duplex_event_eval）。

判据本体在 `judge.py`：run 级汇总（`workflow.full_duplex_bench.event_metrics`）与本能力
共用同一份 `case_rows()`，两处不会漂。
"""

from agibot.capabilities.evaluation.duplex_event_eval.evaluate import DuplexEventEvalTask

__all__ = ["DuplexEventEvalTask"]
