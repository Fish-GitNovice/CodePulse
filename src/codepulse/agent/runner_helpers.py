"""Extracted pure turn/tool/event support helpers for :mod:`codepulse.agent.runner`."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

from ..compact.token import estimate_request, request_overhead
from ..conversation import Conversation, text_units
from ..llm import Message, Request, System, ToolCallComplete, ToolResultBlock, ToolUseBlock
from ..permission import FILE_TOOLS, PermissionEngine
from ..prompt import render_capabilities
from ..prompt.projection import is_builtin_system_prompt, render_tool_guidance
from ..tool import Result
from ..work_updates import WorkUpdates
from .events import ToolPhase
from .types import CANCELLED_NOTICE, MAX_ITERATIONS_NOTICE, Event, PlanMode, _Response, _SYNTHETIC_TEXTS

if TYPE_CHECKING:  # pragma: no cover
    from ..llm.output import OutputContract
    from .budget import TurnBudget
    from .decision_evidence import TableSource
    from .progress import ToolProgress

DEFAULT_ESTIMATE_REQUEST = estimate_request
_T = TypeVar("_T")


def decision_evidence_enabled() -> bool:
    """Enable legacy quantitative/DP decision guards only when opted in or in legacy profile."""
    raw = os.getenv("CODEPULSE_DECISION_CHECK", "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    from ..harness_profile import is_legacy
    return is_legacy()


def pkg_symbol(name: str, fallback: _T) -> _T:
    """Resolve package-level override in :mod:`codepulse.agent` (used by tests/monkeypatches)."""
    pkg = sys.modules.get("codepulse.agent")
    if pkg is not None and name in pkg.__dict__:
        return cast(_T, pkg.__dict__[name])
    return fallback


def dynamic_tool_prompt_tokens(
    system_prompt: str,
    exposed: Collection[str],
    model_capabilities: Any,
    tokenizer: Any,
) -> int:
    """Estimate dynamic tool guidance + capability prompt tokens for a candidate tool set."""
    text = render_capabilities(exposed, model_capabilities=model_capabilities)
    if is_builtin_system_prompt(system_prompt):
        guidance = render_tool_guidance(exposed)
        if guidance:
            text = guidance + "\n\n" + text
    return request_overhead(Request(system=System(environment=text)), tokenizer=tokenizer)


@dataclass
class _TurnRunState:
    """Turn-scoped mutable state shared across Agent._run() phase helpers."""

    conv: Conversation
    mode: PlanMode
    budget: TurnBudget
    completion: Any
    turn_contract: OutputContract | None
    progress: ToolProgress
    turn_started: float
    work_updates: WorkUpdates = field(default_factory=WorkUpdates)
    unknown_rounds: int = 0
    rejected_clarifications: int = 0
    stalled: bool = False
    termination_reason: str = ""
    outcome: str = "failed"
    total_retries: int = 0
    draft_redirected: bool = False
    peak_thinking_units: int = 0
    auto_compaction_failed: bool = False
    skip_emergency_compaction: bool = False
    auto_compaction_transient: bool = False
    auto_compaction_transient_failures: int = 0
    auto_compaction_retry_at: float = 0.0
    auto_compactions_this_turn: int = 0
    last_auto_compact_iteration: int = -10
    auto_compaction_min_messages: int = 0
    auto_compaction_stalled_count: int = 0
    truthfulness_repair_used: bool = False
    decision_table: TableSource | None = None
    decision_schema: dict[str, Any] | None = None
    decision_report: str = ""
    quantity_checkpoint: str = ""
    quantitative_review_used: bool = False
    active_response: _Response | None = None
    repair_draft: str | None = None
    response_saved: bool = False
    pending_calls: list[ToolCallComplete] = field(default_factory=list)
    completed_results: list[ToolResultBlock] = field(default_factory=list)
    cached_image_key: tuple[tuple[tuple[int, int], ...], Path] | None = None
    cached_attached_images: list[dict[str, str]] = field(default_factory=list)
    environment: Any = None
    journal_started: bool = False
    lease: Any = None
    image_gen_ready_cache: bool | None = None
    request: Request | None = None
    tool_defs: list[dict[str, Any]] = field(default_factory=list)
    active_block: str = ""
    full_input: int = 0
    output_budget: int = 0
    safety: int = 0
    pending_tools: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    compact_messages: list[Message] = field(default_factory=list)
    reuse_budget: bool = True
    continue_loop: bool = False
    finished: bool = False
    prepare_ms: float = 0.0
    stream_ms: float = 0.0
    tool_batch_ms: float = 0.0


def save_assistant_turn(
    conv: Conversation,
    response: _Response,
    *,
    turn_status: str = "",
    turn_error: str = "",
    completion_report: dict[str, object] | None = None,
    execution_id: str = "",
) -> None:
    conv.add_assistant(
        response.text,
        tool_uses=[
            ToolUseBlock(call.tool_id, call.tool_name, call.arguments, call.raw_arguments)
            for call in response.calls
        ],
        thinking_blocks=response.thinking,
        response_items=response.end.response_items if response.end else [],
        turn_status=turn_status,
        turn_error=turn_error,
        completion_report=completion_report,
        execution_id=execution_id,
    )


def record_turn_usage(
    conv: Conversation,
    response: _Response,
    request: Request,
    *,
    model: str = "",
    provider: str = "",
    window_tokens: int = 0,
    tokenizer: Any = None,
) -> None:
    end = response.end
    request = getattr(response, "usage_request", None) or request
    if end is not None and (
        end.usage_available or end.input_tokens or end.cache_read or end.cache_creation or end.cache_write
    ):
        # The completion includes reasoning, but the next request can only
        # replay reasoning that actually came back as thinking blocks or
        # persisted reasoning items. Billing still uses the full end.
        omitted = 0
        has_replayable_reasoning = bool(
            response.thinking
            or any(
                isinstance(item, dict) and item.get("type") == "reasoning"
                for item in (end.response_items or ())
            )
        )
        if request.replay_thinking is False or (
            end.reasoning_tokens_available
            and end.reasoning_tokens > 0
            and not has_replayable_reasoning
        ):
            omitted = end.reasoning_tokens
            if not omitted and not end.reasoning_tokens_available and response.thinking:
                # Some relays expose the blocks but no completion breakdown.
                # Never discount the visible part of the assistant response.
                visible = text_units(response.text)
                omitted = min(max(0, end.output_tokens - visible),
                              sum(text_units(block.thinking) for block in response.thinking))
        conv.update_usage(
            end.input_tokens,
            max(0, end.output_tokens - omitted),
            end.cache_read,
            end.cache_creation or end.cache_write,
            input_includes_cache=end.input_includes_cache,
            messages=request.messages + [conv.history[-1]],
            request_overhead_tokens=request_overhead(request, tokenizer=tokenizer),
            model=model,
            provider=provider,
            window_tokens=window_tokens,
            replay_thinking=request.replay_thinking,
        )


def collect_outside_grants(
    engine: PermissionEngine | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> frozenset[str]:
    """Collect single-use outside-sandbox grants for approved file/browser calls."""
    if engine is None or tool_name not in FILE_TOOLS | {"browser"}:
        return frozenset()
    targets: list[Any] = [arguments.get("path")]
    if tool_name == "review_ui":
        targets.extend((arguments.get("reference_path"), arguments.get("previous_path")))
    from ..tool.ctx import resolve_path

    grants: set[str] = set()
    for target in targets:
        if not isinstance(target, str) or not target.strip():
            continue
        effective = resolve_path(target)
        if engine.sandbox.contains(effective):
            continue
        try:
            grants.add(str(engine.sandbox.resolve(effective)))
        except (OSError, ValueError, RuntimeError):
            continue
    return frozenset(grants)


def cancel_tool_results(
    calls: list[ToolCallComplete],
    notice: str = CANCELLED_NOTICE,
    code: str = "cancelled",
) -> list[ToolResultBlock]:
    result = Result(notice, True, code)
    return [ToolResultBlock(call.tool_id, result.to_content(), True) for call in calls]


def result_code_from_content(content: str) -> str:
    try:
        return str(json.loads(content).get("code", ""))
    except (TypeError, ValueError, AttributeError):
        return ""


def is_synthetic_text(text: str) -> bool:
    return text in _SYNTHETIC_TEXTS or text.startswith(MAX_ITERATIONS_NOTICE)


def extract_final_text(conv: Conversation, *, execution_id: str = '') -> str:
    """Use the latest user turn, even when compaction replaced its history prefix."""
    for message in reversed(conv.history):
        if message.role == "user" and not message.tool_results:
            break
        if execution_id and message.execution_id and message.execution_id != execution_id:
            continue
        if (message.role == "assistant" and message.turn_status != "repair_retry"
                and message.content and not is_synthetic_text(message.content)):
            return message.content
    return ""


def forward_subagent_event(event: Event, queue: asyncio.Queue[Event]) -> None:
    """Forward non-blocking tool/token telemetry from child agent runs to parent queue."""
    tool = (
        event.tool
        if event.tool is not None and event.tool.phase in (ToolPhase.START, ToolPhase.END)
        else None
    )
    has_usage = bool(event.input_tokens or event.output_tokens or event.cache_read or event.cache_write)
    has_context = bool(event.context_used or event.context_size)
    if tool is None and not has_usage and not has_context:
        return
    payload = Event(
        tool=tool,
        iteration=event.iteration,
        input_tokens=event.input_tokens,
        output_tokens=event.output_tokens,
        cache_read=event.cache_read,
        cache_write=event.cache_write,
        input_includes_cache=event.input_includes_cache,
        context_used=event.context_used,
        context_size=event.context_size,
    )
    q_any: Any = queue
    if tool is not None:
        q_any.codepulse_last_activity = tool.name
    if event.context_used:
        q_any.codepulse_context_used = int(event.context_used)
    if event.context_size:
        q_any.codepulse_context_size = int(event.context_size)
    try:
        queue.put_nowait(payload)
    except asyncio.QueueFull:
        pending: dict[str, Any] = getattr(queue, "codepulse_overflow", {})
        if payload.tool is not None and payload.tool.phase is ToolPhase.END:
            pending["tool_count"] = pending.get("tool_count", 0) + 1
            pending["last_activity"] = payload.tool.name
        for source, target in (
            ("input_tokens", "input"),
            ("output_tokens", "output"),
            ("cache_read", "cache_read"),
            ("cache_write", "cache_write"),
        ):
            pending[target] = pending.get(target, 0) + getattr(payload, source)
        q_any.codepulse_overflow = pending
