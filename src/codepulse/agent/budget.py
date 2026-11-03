"""Wall-clock turn limits; the timeout is active only while the agent runs."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math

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
