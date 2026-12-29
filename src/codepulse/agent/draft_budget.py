"""Observe sustained repetition during initial UI discovery, never classify prompt complexity."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ..llm import Message


def discovery_only(history: Sequence[Message]) -> bool:
    """Require successful directory discovery for a fresh task, with no other work."""
    if not history or history[0].role != 'user' or not history[0].content.strip():
        return False
    pending: set[str] = set()
    completed = False
    for i, msg in enumerate(history):
        if msg.images or msg.attachment_context or msg.steering_id or msg.turn_status == 'failed':
            return False
        if i and msg.role == 'user' and (msg.content.strip() or not msg.tool_results):
            return False
        if msg.role == 'assistant' and not msg.tool_uses:
            return False
        for call in msg.tool_uses:
            if call.name != 'find':
                return False
            pending.add(call.tool_use_id)
        for result in msg.tool_results:
            if result.is_error or result.image or result.tool_use_id not in pending:
                return False
            pending.remove(result.tool_use_id)
            completed = True
    return completed and not pending


@dataclass(frozen=True)
class DraftBudget:
    output: int
    remaining_seconds: float
    previous_peak: int

    @property
    def review_after(self) -> int:
        # A checkpoint, never a generation limit. Allow at least twice the
        # successful reasoning volume already observed in this turn.
        return max(8_192, self.output // 8, 2 * self.previous_peak)

    def confirmation_units(self, rate: float) -> int:
        # Ask for roughly 1% of the remaining turn time in *additional*
        # repeated output. Bound noise from sparse chunks and throughput spikes.
        return max(1_024, min(self.output // 16, int(rate * self.remaining_seconds / 100)))


class RepetitionWatch:
    """Attempt-local two-stage check. No samples are logged or stored on the turn."""

    def __init__(self, budget: DraftBudget):
        self.budget = budget
        self._tail = ''
        self._pattern = ''
        self._check_at = budget.review_after
        self._armed_at = 0.0

    def observe(self, chunk: str, units: int, elapsed: float) -> bool:
        if self._pattern:
            # Require uninterrupted repetition across independent observations.
            pattern = self._pattern
            n, extra = divmod(len(chunk), len(pattern))
            if chunk == pattern * n + pattern[:extra]:
                self._pattern = pattern[extra:] + pattern[:extra]
                return units >= self._check_at and elapsed > self._armed_at
            self._pattern = ''
            self._tail = ''
            self._check_at = units + 1_024
        self._tail = (self._tail + chunk[-4096:])[-4096:]
        if units < self._check_at or elapsed <= 0 or len(self._tail) < 4096:
            return False
        self._check_at = units + 1_024
        # Four or more identical cycles across a 4 Ki-character suffix.
        period = self._tail.find(self._tail[:2048], 1)
        if 0 < period <= 1024 and self._tail[period:] == self._tail[:-period]:
            self._pattern = self._tail[-period:]
            self._armed_at = elapsed
            self._check_at = units + self.budget.confirmation_units(units / elapsed)
        return False


def supports_thinking_budget(provider: object) -> bool:
    if getattr(provider, '_supports_wire_thinking_budget', False):
        return True
    options = getattr(provider, '_gen_options', None)
    extra = options.get('extra_body') if isinstance(options, dict) else None
    return isinstance(extra, dict) and 'thinking_budget' in extra
