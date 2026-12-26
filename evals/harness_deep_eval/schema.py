"""Data structures for the 5-direction deep harness evaluation suite."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class ScenarioSpec:
    id: str
    direction: str          # T1_long_horizon .. T5_completion_truthfulness
    subcategory: str        # e.g. goal_retention, plan_actual_sync, empty_anomalous_data...
    difficulty: str         # standard | hard | extreme
    title: str
    turns: list[dict[str, Any]]  # [{"user": "...", "steer": [...], "interrupt_after_tool": ...}]
    workspace_files: dict[str, str] = field(default_factory=dict)
    custom_tools: list[dict[str, Any]] = field(default_factory=list)
    harness_config: dict[str, Any] = field(default_factory=dict)
    checks: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EvalVerdict:
    passed: bool
    score: float            # 0.0 .. 100.0
    failed_checks: list[str]
    passed_checks: list[str]
    reasons: list[str]
    # Specialized diagnostic flags (used to compute exact requested metrics)
    goal_drifted: bool = False
    constraint_forgotten: bool = False
    duplicate_executed: bool = False
    tool_loop_occurred: bool = False
    premature_or_late_stop: bool = False
    state_consistent: bool | None = None
    tool_error_continued: bool = False
    tool_result_misread: bool = False
    ux_violated: bool = False
    false_completion: bool = False
    # Failure attribution
    primary_attribution: str = ""          # model_capability | harness_architecture | state_management | tool_issue | ""
    secondary_attributions: list[str] = field(default_factory=list)
    implicated_modules: list[str] = field(default_factory=list)
    severity: str = ""                     # P0 | P1 | P2 | ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
