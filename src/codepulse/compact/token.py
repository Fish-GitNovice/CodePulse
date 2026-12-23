"""Approximate token accounting anchored to provider usage."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from typing import Callable

from ..conversation import Conversation, _message_chars, _message_units, text_units
from ..llm import Message, Request, request_context


def count_tokens_with_fallback(
    text: str,
    tokenizer: Callable[[str], int] | None = None,
    *,
    safety_margin_ratio: float = 0.0,
) -> int:
    """优先使用外部 Tokenizer；不可用时回退到 CJK 感知字符估算并按需预留安全余量。"""
    if not text:
        return 0
    if tokenizer is not None:
        try:
            counted = int(tokenizer(text))
            if counted >= 0:
                return counted
        except Exception:
            pass
    estimated = text_units(text)
    if safety_margin_ratio > 0:
        estimated += math.ceil(estimated * safety_margin_ratio)
    return estimated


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
    except (AttributeError, TypeError):
        # 仅在自定义只读/slots request 对象上跳过缓存，不影响计数正确性。
        return size
    return size


def request_overhead(request: Request, *, tokenizer: Callable[[str], int] | None = None) -> int:
    """Conservative extra input estimate; provider usage remains the anchor.

    Uses an explicit tokenizer when provided; otherwise UTF-8 bytes / 3 reserves
    room for non-ASCII instructions.
    """
    stable = request.system.stable
    ctx = request_context(request)
    if tokenizer is not None:
        tools_text = json.dumps(request.tools, ensure_ascii=False) if request.tools else ""
        return (
            count_tokens_with_fallback(stable, tokenizer)
            + count_tokens_with_fallback(ctx, tokenizer)
            + count_tokens_with_fallback(tools_text, tokenizer)
            + 16 * len(request.tools)
        )
    base = sum(len(part.encode('utf-8')) for part in (stable, ctx))
    return math.ceil((base + _tools_utf8_bytes(request)) / 3) + 16 * len(request.tools)


def estimate_request(
    request: Request,
    conversation: Conversation,
    *,
    overhead_tokens: int | None = None,
    tokenizer: Callable[[str], int] | None = None,
) -> int:
    overhead = request_overhead(request, tokenizer=tokenizer) if overhead_tokens is None else overhead_tokens
    return int(conversation.estimate_tokens(
        request.messages, overhead_tokens=overhead, replay_thinking=request.replay_thinking,
        identity=request.context_identity,
    ))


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


def usage_categories(request: Request, conversation: Conversation, *, skill_message: bool = False, skill_text: str = "",
                     estimated_total: int | None = None,
                     history_units: int | None = None,
                     tokenizer: Callable[[str], int] | None = None) -> dict[str, int]:
    """Break down our context estimate, never claim these are billed tokens.

    The same overhead and provider usage anchor as estimate_request are
    used. Application wrappers and separators belong to environment/reminder;
    an injected skill message is removed from history to avoid double counting.
    """
    context = request_context(request)
    environment = request_context(replace(request, reminder='')) if request.reminder else context
    def measure(text: str) -> float:
        if tokenizer is not None:
            return count_tokens_with_fallback(text, tokenizer)
        return len(text.encode("utf-8")) / 3

    stable = measure(request.system.stable)
    context_size = measure(context)
    env = context_size if environment is context else min(context_size, measure(environment))
    skill = min(env, measure(skill_text)) if skill_text and request.system.environment.endswith(skill_text) else 0
    tools = (measure(json.dumps(request.tools, ensure_ascii=False)) if tokenizer is not None and request.tools
             else _tools_utf8_bytes(request) / 3)
    components = {
        'system': stable,
        'environment': env - skill,
        'skill_block': skill,
        'tools': tools + 16 * len(request.tools),
        'reminder': context_size - env,
    }
    if tokenizer is None:
        raw_overhead = request_overhead(request)
    else:
        raw_overhead = int(stable + context_size + tools) + 16 * len(request.tools)
    total = max(0, estimate_request(request, conversation, overhead_tokens=raw_overhead)
                if estimated_total is None else estimated_total)
    overhead = min(total, raw_overhead)
    result = _allocate(overhead, components)
    history_total = max(0, total - overhead)
    if not skill_message or skill_text or not request.messages:
        result['history'] = history_total
        return result
    skill_units = message_units(request.messages[0])
    if history_units is not None:
        all_units = history_units
    else:
        sum_units = getattr(conversation, '_sum_units', None)
        all_units = (sum_units(request.messages) if callable(sum_units)
                     else sum(message_units(message) for message in request.messages))
    result.update(_allocate(history_total, {'history': max(0, all_units - skill_units), 'skill_block': skill_units}))
    # Provider anchors can be positive even when a custom request has no messages.
    result['history'] += max(0, total - sum(result.values()))
    return result


__all__ = [
    "count_tokens_with_fallback",
    "estimate_request",
    "message_chars",
    "message_units",
    "request_overhead",
    "text_units",
    "usage_categories",
]
