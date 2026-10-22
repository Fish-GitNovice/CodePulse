"""Approximate token accounting anchored to provider usage."""

from __future__ import annotations

import json
import math

from ..conversation import _message_chars
from ..llm import Message, Request, request_context
from .const import CHARS_PER_TOKEN


def message_chars(message: Message) -> int:
    return _message_chars(message)


def estimate_messages(messages: list[Message]) -> int:
    return int(sum(message_chars(item) for item in messages) / CHARS_PER_TOKEN)


def request_overhead(request: Request) -> int:
    """Conservative extra input estimate; provider usage remains the anchor.

    UTF-8 bytes / 3 deliberately reserves more room for non-ASCII instructions
    than the history's character heuristic. This is not an exact tokenizer.
    """
    parts = [request.system.stable, request_context(request)]
    if request.tools:
        parts.append(json.dumps(request.tools, ensure_ascii=False))
    return math.ceil(sum(len(part.encode('utf-8')) for part in parts) / 3) + 16 * len(request.tools)


def estimate_request(request: Request, conversation) -> int:
    return conversation.estimate_tokens(request.messages, overhead_tokens=request_overhead(request))
