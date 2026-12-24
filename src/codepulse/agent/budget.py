"""Wall-clock turn limits; the timeout is active only while the agent runs."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math

from ..permission.models import APPROVAL_BUDGET_PAUSE_CAP
from ..runtime_policy import TURN_CLOSING_RESERVE, TURN_HARD_DEADLINE, TURN_SOFT_DEADLINE


@dataclass(frozen=True)
class TurnLimits:
    soft_seconds: float = TURN_SOFT_DEADLINE
    hard_seconds: float = TURN_HARD_DEADLINE
    closing_seconds: float = TURN_CLOSING_RESERVE

    def __post_init__(self) -> None:
        if (any(type(value) not in (int, float) or not math.isfinite(value) for value in
                (self.soft_seconds, self.hard_seconds, self.closing_seconds))
                or not 0 <= self.soft_seconds < self.hard_seconds or self.closing_seconds < 0):
            raise ValueError('时间预算必须有限，且 0 <= 软线 < 硬线，收尾预留不得为负。')


@dataclass
class TurnBudget:
    limits: TurnLimits
    started: float = field(default_factory=lambda: asyncio.get_running_loop().time())
    scope: asyncio.Timeout | None = None
    exhausted: bool = False
    warned: bool = False
    paused: float = 0.0
    pause_cap: float = field(default_factory=lambda: APPROVAL_BUDGET_PAUSE_CAP)
    reason: str = ""

    def begin_pause(self, max_wait: float | None = None) -> tuple[float, float]:
        """Extend the active deadline while waiting for human approval; return (prev_started, granted)."""
        prev_started = self.started
        remaining = max(0.0, self.pause_cap - self.paused) if self.pause_cap > 0 else None
        if max_wait is not None and type(max_wait) in (int, float) and math.isfinite(max_wait) and max_wait > 0:
            grant = min(float(max_wait), remaining) if remaining is not None else float(max_wait)
        else:
            grant = remaining if remaining is not None else 0.0
        if grant > 0:
            self.started += grant
            if self.scope is not None:
                try:
                    self.scope.reschedule(self.deadline)
                except RuntimeError:
                    pass
        return prev_started, grant

    def end_pause(self, prev_started: float, seconds: float) -> None:
        """Restore the pre-wait baseline, then credit only the actual wait time (capped by pause_cap)."""
        remaining = max(0.0, self.pause_cap - self.paused) if self.pause_cap > 0 else None
        self.started = prev_started
        valid = type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0
        if not valid:
            if self.scope is not None:
                try:
                    self.scope.reschedule(self.deadline)
                except RuntimeError:
                    pass
            return
        actual = float(seconds)
        credit = min(actual, remaining) if remaining is not None else actual
        self.started += credit
        self.paused += actual
        if self.scope is not None:
            try:
                self.scope.reschedule(self.deadline)
            except RuntimeError:
                pass
        if self.pause_cap > 0 and self.paused > self.pause_cap:
            self.exhausted = True
            self.reason = "approval_budget_exhausted"

    def pause(self, seconds: float) -> None:
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            return
        self.started += seconds
        self.paused += seconds
        if self.scope is not None:
            try:
                self.scope.reschedule(self.deadline)
            except RuntimeError:
                pass
        if self.pause_cap > 0 and self.paused > self.pause_cap:
            self.exhausted = True
            self.reason = "approval_budget_exhausted"

    @property
    def deadline(self) -> float:
        return self.started + self.limits.hard_seconds

    @property
    def elapsed(self) -> float:
        return asyncio.get_running_loop().time() - self.started

    @property
    def closing(self) -> bool:
        # Small explicit budgets must still permit useful work before closing.
        reserve = min(self.limits.closing_seconds, self.limits.hard_seconds / 10)
        return self.elapsed >= self.limits.hard_seconds - reserve

    @property
    def timed_out(self) -> bool:
        return self.scope is not None and self.scope.expired()
