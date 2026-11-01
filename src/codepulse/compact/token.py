"""Approximate token accounting anchored to provider usage."""

from __future__ import annotations

import json
import math

from ..conversation import Conversation, _message_chars, _message_units, text_units
from ..llm import Message, Request, request_context


def message_chars(message: Message) -> int:
    return _message_chars(message)


def message_units(message: Message) -> int:
    """单条消息的 token 估算单位（CJK 感知口径，见 conversation.text_units）。"""
    return _message_units(message)


def request_overhead(request: Request) -> int:
    """Conservative extra input estimate; provider usage remains the anchor.

    UTF-8 bytes / 3 deliberately reserves more room for non-ASCII instructions
    than the history's unit heuristic. This is not an exact tokenizer.
    """
    parts = [request.system.stable, request_context(request)]
    if request.tools:
        parts.append(json.dumps(request.tools, ensure_ascii=False))
    return math.ceil(sum(len(part.encode('utf-8')) for part in parts) / 3) + 16 * len(request.tools)


def estimate_request(request: Request, conversation: Conversation) -> int:
    return int(conversation.estimate_tokens(request.messages, overhead_tokens=request_overhead(request)))


__all__ = [
    "estimate_request",
    "message_chars",
    "message_units",
    "request_overhead",
    "text_units",
]
