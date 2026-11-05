"""兼容层：事件叶子类型的定义已移到包外的 ``codepulse.agent_events``。

保持它在这里是为了历史 ``from .events import Phase, ToolPhase`` 与
``from ..agent.events import ToolPhase`` 继续可用；新代码请直接从
``codepulse.agent_events`` 取，那条路径不会触发 ``codepulse.agent`` 包的导入。
"""
from ..agent_events import Phase, ToolEvent, ToolPhase

__all__ = ["Phase", "ToolEvent", "ToolPhase"]
