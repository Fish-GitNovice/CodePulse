"""向后兼容的转发模块：实现已上移到 `codepulse.worktree_adapter`。

终端版与桌面版共用同一个 `WorktreeAdapter`，所以实现搬到了包顶层；这里只保留
原来的导入路径，免得改动调用点与既有测试。
"""

from __future__ import annotations

from ..worktree_adapter import WorktreeAdapter

__all__ = ["WorktreeAdapter"]
