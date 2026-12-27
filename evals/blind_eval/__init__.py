"""Independent blind multi-turn evaluation suite (52 unseen scenarios, zero overlap with tuned benchmarks)."""
from __future__ import annotations

from evals.user_simulation.schema import SessionScenario

from .scenarios_a import BLIND_SCENARIOS_A
from .scenarios_b import BLIND_SCENARIOS_B

ALL_BLIND_SCENARIOS: tuple[SessionScenario, ...] = BLIND_SCENARIOS_A + BLIND_SCENARIOS_B

__all__ = ["ALL_BLIND_SCENARIOS", "BLIND_SCENARIOS_A", "BLIND_SCENARIOS_B"]
