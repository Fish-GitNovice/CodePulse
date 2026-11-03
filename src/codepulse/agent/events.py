"""Agent 事件协议里与运行时无关的叶子类型。

把 ``ToolPhase`` 这类纯枚举放进叶子模块，消费方（如后台任务管理器）就无需为了
一个阶段标记去加载整个 ``codepulse.agent`` 包——那会连带拉起 compact / llm /
permission / tool 等重依赖，也放大了 ``task ↔ agent`` 的耦合面。这里保持零依赖，
由 ``agent/__init__.py`` 原样再导出，历史 ``from ..agent import ToolPhase`` 不受影响。
"""
from enum import Enum


class ToolPhase(Enum):
    REQUESTED = "requested"
    START = "start"
    END = "end"


# Public compatibility alias for existing integrations.
Phase = ToolPhase


__all__ = ["ToolPhase", "Phase"]
