"""能力平台的新骨架。分层与依赖方向见 `docs/principles/ARCHITECTURE.md` §2。

当前只有 `catalog`（能力清单的模型、扫描、解析、导出）。其余子包随里程碑逐步落地；
本轮（M0–M2）新代码允许 import 旧路径（`common`/`task`/…），M3 迁移完成后由 I6 禁止。
"""

__all__ = []
