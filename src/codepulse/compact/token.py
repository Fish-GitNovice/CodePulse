"""Approximate token accounting anchored to provider usage."""

from __future__ import annotations

from ..conversation import _message_chars
from ..llm import Message
from .const import CHARS_PER_TOKEN


def message_chars(message: Message) -> int:
    return _message_chars(message)


def estimate_messages(messages: list[Message]) -> int:
    return int(sum(message_chars(item) for item in messages) / CHARS_PER_TOKEN)
