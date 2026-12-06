"""Extracted pure turn/tool/event support helpers for :mod:`codepulse.agent.runner`."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from ..compact.token import request_overhead
from ..conversation import Conversation
from ..llm import Request, ToolCallComplete, ToolResultBlock, ToolUseBlock
from ..permission import FILE_TOOLS, PermissionEngine
from ..tool import Result
from .events import ToolPhase
from .types import CANCELLED_NOTICE, MAX_ITERATIONS_NOTICE, Event, _Response, _SYNTHETIC_TEXTS


def save_assistant_turn(
    conv: Conversation,
    response: _Response,
    *,
    turn_status: str = "",
    turn_error: str = "",
    completion_report: dict[str, object] | None = None,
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
    )


def record_turn_usage(conv: Conversation, response: _Response, request: Request) -> None:
    end = response.end
    if end is not None and (
        end.usage_available or end.input_tokens or end.cache_read or end.cache_creation or end.cache_write
    ):
        conv.update_usage(
            end.input_tokens,
            end.output_tokens,
            end.cache_read,
            end.cache_creation or end.cache_write,
            input_includes_cache=end.input_includes_cache,
            messages=request.messages + [conv.history[-1]],
            request_overhead_tokens=request_overhead(request),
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
    grants: set[str] = set()
    for target in targets:
        if not isinstance(target, str) or not target.strip() or engine.sandbox.contains(target):
            continue
        try:
            grants.add(str(engine.sandbox.resolve(target)))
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


def extract_final_text(conv: Conversation) -> str:
    for message in reversed(conv.history):
        if message.role == "assistant" and message.content and not is_synthetic_text(message.content):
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
    if tool is not None:
        setattr(queue, "codepulse_last_activity", tool.name)
    if event.context_used:
        setattr(queue, "codepulse_context_used", int(event.context_used))
    if event.context_size:
        setattr(queue, "codepulse_context_size", int(event.context_size))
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
        setattr(queue, "codepulse_overflow", pending)
