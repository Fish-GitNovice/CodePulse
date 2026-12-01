"""Agent 事件协议里的叶子类型，零重依赖。

``ToolPhase`` / ``ToolEvent`` 只描述"某个工具调用走到哪一步了"，本身不需要
Agent 运行时：不碰 llm、permission、tool 包、hook。放进包外的叶子模块后，
界面层（``desktop_chat`` / ``desktop_conversations``）要判一个阶段标记时就不必
拉起整个 ``codepulse.agent``——那会连带 ``tool → image_generation → httpx``、
``llm.tools → jsonschema`` 等几秒级的导入。``agent/events.py`` 与
``agent/__init__.py`` 原样再导出，历史 ``from ..agent import ToolPhase`` 不受影响。

``ToolEvent.result`` 只在运行时携带工具结果对象，注解用 TYPE_CHECKING 前向引用，
避免为了一个类型名去导入 ``tool`` 包。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from .tool.base import Result


class ToolPhase(Enum):
    REQUESTED = "requested"
    START = "start"
    END = "end"


# Public compatibility alias for existing integrations.
Phase = ToolPhase


@dataclass
class ToolEvent:
    tool_id: str
    name: str
    arguments: dict
    phase: ToolPhase
    result: "Result | None" = None
    execution_status: str = ""
    approval_status: str = ""
    started_at: float = 0.0
    duration_ms: float | None = None


__all__ = ["Phase", "ToolEvent", "ToolPhase"]
