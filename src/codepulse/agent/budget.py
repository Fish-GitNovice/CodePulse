"""Turn deadlines and optional output limits for agent requests."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math
import os

from ..permission.models import APPROVAL_BUDGET_PAUSE_CAP
from ..runtime_policy import TURN_CLOSING_RESERVE, TURN_HARD_DEADLINE, TURN_SOFT_DEADLINE


def _env_positive_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if math.isfinite(val) and val > 0 else None


def _env_positive_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val >= 1 else None


@dataclass(frozen=True)
class TurnLimits:
    soft_seconds: float = TURN_SOFT_DEADLINE
    hard_seconds: float = TURN_HARD_DEADLINE
    closing_seconds: float = TURN_CLOSING_RESERVE
    # Unlike provider defaults, this ceiling also applies to artifacts and retries.
    max_output_tokens_per_request: int | None = None
    # Optional wall-clock budget for a single task; derives 80% convergence and
    # tool-free closing reserve automatically so hard timeouts do not drop answers.
    task_wall_budget_s: float | None = None
    # Optional per-request reasoning/thinking ceiling to prevent runaway CoT tails.
    max_thinking_tokens_per_request: int | None = None

    @classmethod
    def from_env(cls) -> TurnLimits:
        """Build default TurnLimits, honoring optional environment guardrails when configured."""
        wall = _env_positive_float("CODEPULSE_TASK_WALL_BUDGET_S")
        thinking_cap = _env_positive_int("CODEPULSE_MAX_THINKING_TOKENS")
        if wall is None and thinking_cap is None:
            return cls()
        return cls(
            task_wall_budget_s=wall,
            max_thinking_tokens_per_request=thinking_cap,
        )

    def limit_output(self, requested: int) -> int:
        cap = self.max_output_tokens_per_request
        if cap is None:
            return requested
        return min(requested, cap) if requested > 0 else cap

    def limit_thinking(self, requested: int | None = None) -> int | None:
        cap = self.max_thinking_tokens_per_request
        if cap is None:
            return requested
        if requested is None or requested <= 0:
            return cap
        return min(requested, cap)

    def __post_init__(self) -> None:
        cap = self.max_output_tokens_per_request
        if cap is not None and (type(cap) is not int or cap < 1):
            raise ValueError('max_output_tokens_per_request must be a positive integer')
        tcap = self.max_thinking_tokens_per_request
        if tcap is not None and (type(tcap) is not int or tcap < 1):
            raise ValueError('max_thinking_tokens_per_request must be a positive integer')
        wall = self.task_wall_budget_s
        if wall is not None:
            if type(wall) not in (int, float) or not math.isfinite(wall) or wall <= 0:
                raise ValueError('task_wall_budget_s must be a positive finite number')
            wall_f = float(wall)
            eff_hard = wall_f if self.hard_seconds == TURN_HARD_DEADLINE else min(float(self.hard_seconds), wall_f)
            eff_soft = (
                eff_hard * 0.80
                if (self.soft_seconds == TURN_SOFT_DEADLINE or self.soft_seconds >= eff_hard)
                else float(self.soft_seconds)
            )
            max_closing = max(0.0, min(eff_hard * 0.12, eff_hard - eff_soft))
            eff_closing = (
                min(float(TURN_CLOSING_RESERVE), max_closing)
                if (self.closing_seconds == TURN_CLOSING_RESERVE or self.closing_seconds > max_closing)
                else float(self.closing_seconds)
            )
            object.__setattr__(self, 'hard_seconds', eff_hard)
            object.__setattr__(self, 'soft_seconds', eff_soft)
            object.__setattr__(self, 'closing_seconds', eff_closing)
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
    def remaining_seconds(self) -> float:
        return max(0.0, self.limits.hard_seconds - self.elapsed)

    @property
    def remaining_ratio(self) -> float:
        if self.limits.hard_seconds <= 0:
            return 0.0
        return max(0.0, min(1.0, self.remaining_seconds / self.limits.hard_seconds))

    @property
    def soft_due(self) -> bool:
        if self.elapsed >= self.limits.soft_seconds:
            return True
        return self.limits.task_wall_budget_s is not None and self.remaining_ratio <= 0.20

    @property
    def closing(self) -> bool:
        # Small explicit budgets must still permit useful work before closing.
        reserve = min(self.limits.closing_seconds, self.limits.hard_seconds / 10)
        return self.elapsed >= self.limits.hard_seconds - reserve

    @property
    def timed_out(self) -> bool:
        return self.scope is not None and self.scope.expired()
