"""Runtime Harness profile switch for safe rollout, A/B evals, and instant rollback.

Profiles controlled via ``CODEPULSE_HARNESS_PROFILE``:
- ``slim`` (default): streamlined budgets, non-destructive quality checks,
  reduced redundant tool friction, and preserved security boundaries.
- ``legacy`` / ``baseline``: restores prior guardrails/budgets for A/B comparison
  or immediate rollback without reverting code.
- ``minimal``: bare-model ablation profile with minimal prompt and no optional
  review/recovery/rewrite layers (all security and sandbox boundaries remain active).
"""
from __future__ import annotations

import os

_VALID_PROFILES = frozenset({"slim", "legacy", "baseline", "minimal"})


def harness_profile() -> str:
    raw = os.getenv("CODEPULSE_HARNESS_PROFILE", "slim").strip().lower()
    if raw == "baseline":
        return "legacy"
    return raw if raw in _VALID_PROFILES else "slim"


def is_legacy() -> bool:
    return harness_profile() == "legacy"


def is_slim() -> bool:
    return harness_profile() in {"slim", "minimal"}


def is_minimal() -> bool:
    return harness_profile() == "minimal"
