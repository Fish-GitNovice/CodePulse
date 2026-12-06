"""ReAct Agent Loop public facade.

The loop implementation lives in ``runner.py`` and shared data structures/constants
in ``types.py``. All historical package-level exports remain available here.
"""
from __future__ import annotations

from ..compact.layer1 import deduplicate_results
from ..compact.token import estimate_request
from ..llm import Message, ToolCallComplete
from ..prompt import gather_environment
from .events import Phase, ToolEvent, ToolPhase
from .headless_runtime import (
    CoreSessionService,
    HeadlessProtocolServer,
    HeadlessSubprocessClient,
    event_to_dict,
)
from .protocol import CoreAgentProtocol, HostStatusSink, TurnEventSink
from .runner import Agent
from .types import (
    CANCELLED_NOTICE,
    CLARIFICATION_REJECTIONS,
    ERROR_NOTICE,
    LIMIT_NOTICE,
    MAX_ITERATIONS,
    MAX_ITERATIONS_NOTICE,
    MAX_PARALLEL_TOOLS,
    MAX_UNKNOWN_TOOL_ROUNDS,
    META_TOOL_NAMES,
    NO_PROGRESS_NOTICE,
    PLAN_REMINDER_INTERVAL,
    STEERING_INTERRUPTED_NOTICE,
    STEERING_INTERRUPT_GRACE,
    STEERING_POLL_SECONDS,
    STEERING_STREAM_GRACE,
    STREAM_MAX_RETRIES,
    STREAM_RETRY_MAX_DELAY,
    STREAM_TURN_MAX_RETRIES,
    TRUNCATION_MAX_RETRIES,
    TURN_LIMIT_NOTICE,
    UNKNOWN_TOOL_NOTICE,
    AgentOptions,
    AgentRuntime,
    ApprovalUpgrader,
    Event,
    MaxTurnsReached,
    Origin,
    PlanMode,
    RetryStatus,
    _retries_exhausted,
    _retry_reason,
    _retry_too_long,
    _truncation_exhausted,
    max_iterations_notice,
)

__all__ = [
    "Agent",
    "AgentOptions",
    "AgentRuntime",
    "ApprovalUpgrader",
    "CANCELLED_NOTICE",
    "CLARIFICATION_REJECTIONS",
    "CoreAgentProtocol",
    "CoreSessionService",
    "ERROR_NOTICE",
    "Event",
    "HeadlessProtocolServer",
    "HeadlessSubprocessClient",
    "HostStatusSink",
    "LIMIT_NOTICE",
    "MAX_ITERATIONS",
    "MAX_ITERATIONS_NOTICE",
    "MAX_PARALLEL_TOOLS",
    "MAX_UNKNOWN_TOOL_ROUNDS",
    "META_TOOL_NAMES",
    "MaxTurnsReached",
    "Message",
    "NO_PROGRESS_NOTICE",
    "Origin",
    "PLAN_REMINDER_INTERVAL",
    "Phase",
    "PlanMode",
    "RetryStatus",
    "STEERING_INTERRUPTED_NOTICE",
    "STEERING_INTERRUPT_GRACE",
    "STEERING_POLL_SECONDS",
    "STEERING_STREAM_GRACE",
    "STREAM_MAX_RETRIES",
    "STREAM_RETRY_MAX_DELAY",
    "STREAM_TURN_MAX_RETRIES",
    "TRUNCATION_MAX_RETRIES",
    "TURN_LIMIT_NOTICE",
    "ToolCallComplete",
    "ToolEvent",
    "ToolPhase",
    "TurnEventSink",
    "UNKNOWN_TOOL_NOTICE",
    "_retries_exhausted",
    "_retry_reason",
    "_retry_too_long",
    "_truncation_exhausted",
    "deduplicate_results",
    "estimate_request",
    "event_to_dict",
    "gather_environment",
    "max_iterations_notice",
]
