"""Public Core Agent contract facade for UI clients (Desktop, TUI, CLI).

Frontends import event types, UI-visible structures, and headless protocol
wrappers from this single surface rather than reaching into internal runner,
decision, plan, or subagent modules directly.
"""
from __future__ import annotations

from .agent_tool import SubAgentHost
from .decision import Clarification
from .events import ToolEvent, ToolPhase
from .headless_runtime import (
    CoreSessionService,
    HeadlessProtocolServer,
    HeadlessSubprocessClient,
    event_to_dict,
)
from .pending_question import pending_choice
from .plan import PlanDoc, PlanStore
from .protocol import CoreAgentProtocol, HostStatusSink, TurnEventSink
from .runner import make_hook_subagent_runner, run_hook_subagent
from .tool_loading import ToolLoading, guided_tools, select_tool_loading_mode
from .types import (
    CANCELLED_NOTICE,
    ERROR_NOTICE,
    MAX_ITERATIONS,
    Event,
    PlanMode,
    truncation_retry_guidance,
)

__all__ = [
    "CANCELLED_NOTICE",
    "Clarification",
    "CoreAgentProtocol",
    "CoreSessionService",
    "ERROR_NOTICE",
    "Event",
    "HeadlessProtocolServer",
    "HeadlessSubprocessClient",
    "HostStatusSink",
    "MAX_ITERATIONS",
    "PlanDoc",
    "PlanMode",
    "PlanStore",
    "SubAgentHost",
    "ToolEvent",
    "ToolLoading",
    "ToolPhase",
    "TurnEventSink",
    "event_to_dict",
    "guided_tools",
    "make_hook_subagent_runner",
    "pending_choice",
    "run_hook_subagent",
    "select_tool_loading_mode",
    "truncation_retry_guidance",
]
