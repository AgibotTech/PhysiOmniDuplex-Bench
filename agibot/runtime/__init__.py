"""运行时：能力基类（`task.BaseTask`）、task 注册表、跑批记账（`RunContext` / `step()`）。

layering（11 §5 I5）：runtime 可 import core/providers/catalog/runstore，不被它们 import。
"""

from .context import RunContext, StepScope, step

__all__ = ["RunContext", "StepScope", "step"]
