"""Approximate token accounting anchored to provider usage."""

from __future__ import annotations

import json
import math
from dataclasses import replace

from ..conversation import Conversation, _message_chars, _message_units, text_units
from ..llm import Message, Request, request_context


def message_chars(message: Message) -> int:
    return _message_chars(message)


def message_units(message: Message) -> int:
    """单条消息的 token 估算单位（CJK 感知口径，见 conversation.text_units）。"""
    return _message_units(message)


def _tools_utf8_bytes(request: Request) -> int:
    if not request.tools:
        return 0
    key = (id(request.tools), len(request.tools))
    cached = getattr(request, '_tools_bytes_cache', None)
    if cached is not None and cached[0] == key:
        return int(cached[1])
    size = len(json.dumps(request.tools, ensure_ascii=False).encode('utf-8'))
    try:
        object.__setattr__(request, '_tools_bytes_cache', (key, size))
    except Exception:
        pass
    return size


def request_overhead(request: Request) -> int:
    """Conservative extra input estimate; provider usage remains the anchor.

    UTF-8 bytes / 3 deliberately reserves more room for non-ASCII instructions
    than the history's unit heuristic. This is not an exact tokenizer.
    """
    base = sum(len(part.encode('utf-8')) for part in (request.system.stable, request_context(request)))
    return math.ceil((base + _tools_utf8_bytes(request)) / 3) + 16 * len(request.tools)


def estimate_request(request: Request, conversation: Conversation) -> int:
    return int(conversation.estimate_tokens(request.messages, overhead_tokens=request_overhead(request)))


def _allocate(total: int, weights: dict[str, float]) -> dict[str, int]:
    """Largest-remainder allocation keeps displayed estimates additive."""
    weights = {key: max(0.0, value) for key, value in weights.items()}
    weight = sum(weights.values())
    if not weight:
        return {key: 0 for key in weights}
    total = max(0, total)
    shares = {key: total * value / weight for key, value in weights.items()}
    result = {key: math.floor(value) for key, value in shares.items()}
    for key in sorted(shares, key=lambda key: shares[key] - result[key], reverse=True)[:total - sum(result.values())]:
        result[key] += 1
    return result


def usage_categories(request: Request, conversation: Conversation, *, skill_message: bool = False,
                     estimated_total: int | None = None) -> dict[str, int]:
    """Break down our context estimate, never claim these are billed tokens.

    The same UTF-8 overhead and provider usage anchor as estimate_request are
    used. Application wrappers and separators belong to environment/reminder;
    an injected skill message is removed from history to avoid double counting.
    """
    context = request_context(request)
    environment = request_context(replace(request, reminder=''))
    stable_bytes = len(request.system.stable.encode('utf-8'))
    context_bytes = len(context.encode('utf-8'))
    env_bytes = len(environment.encode('utf-8'))
    tools_bytes = _tools_utf8_bytes(request)
    tool_count_overhead = 16 * len(request.tools)
    components = {
        'system': stable_bytes / 3,
        'environment': env_bytes / 3,
        'tools': (tools_bytes / 3 + tool_count_overhead) if request.tools else 0,
        'reminder': (context_bytes - env_bytes) / 3,
    }
    raw_overhead = math.ceil((stable_bytes + context_bytes + tools_bytes) / 3) + tool_count_overhead
    total = max(0, int(conversation.estimate_tokens(request.messages, overhead_tokens=raw_overhead))
                if estimated_total is None else estimated_total)
    overhead = min(total, raw_overhead)
    result = _allocate(overhead, components)
    history_total = max(0, total - overhead)
    skill_units = message_units(request.messages[0]) if skill_message and request.messages else 0
    sum_units = getattr(conversation, '_sum_units', None)
    all_units = (sum_units(request.messages) if callable(sum_units)
                 else sum(message_units(message) for message in request.messages))
    result.update(_allocate(history_total, {'history': max(0, all_units - skill_units), 'skill_block': skill_units}))
    # Provider anchors can be positive even when a custom request has no messages.
    result['history'] += max(0, total - sum(result.values()))
    return result


__all__ = [
    "estimate_request",
    "message_chars",
    "message_units",
    "request_overhead",
    "text_units",
    "usage_categories",
]
