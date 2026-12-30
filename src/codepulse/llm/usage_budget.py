"""Execution-local accounting for provider usage, independent of replay size."""
from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import StreamEnd, StreamEvent


@dataclass
class UsageBudget:
    limit: int
    spent: int = 0
    unreported: int = 0

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.limit

    def charge(self, end: StreamEnd) -> None:
        # Reasoning is a subset of output, including the part omitted from replay.
        total = max(0, end.input_tokens) + max(0, end.output_tokens)
        if not end.input_includes_cache:
            total += max(0, end.cache_read) + max(0, end.cache_creation or end.cache_write)
        if not end.usage_available and not total:
            self.unreported += 1
        self.spent += total


current_budget: ContextVar[UsageBudget | None] = ContextVar("provider_usage_budget", default=None)


@contextmanager
def track_usage(limit: int) -> Iterator[UsageBudget]:
    budget = UsageBudget(limit)
    token = current_budget.set(budget)
    try:
        yield budget
    finally:
        current_budget.reset(token)


async def metered_stream(
    stream: AsyncGenerator[StreamEvent, None], budget: UsageBudget,
) -> AsyncGenerator[StreamEvent, None]:
    from . import StreamEnd

    try:
        if budget.exhausted:
            raise RuntimeError("单次任务 Token 预算已用尽")
        async for item in stream:
            if isinstance(item, StreamEnd):
                budget.charge(item)
            yield item
    finally:
        close = getattr(stream, 'aclose', None)
        if close is not None:
            await close()
