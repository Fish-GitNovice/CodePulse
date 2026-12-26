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

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import os

_VALID_PROFILES = frozenset({"slim", "legacy", "baseline", "minimal"})
_PROFILE_OVERRIDE: ContextVar[str | None] = ContextVar("codepulse_harness_profile_override", default=None)


def normalize_profile(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if value == "baseline":
        return "legacy"
    return value if value in _VALID_PROFILES else "slim"


@contextmanager
def harness_profile_scope(profile: str | None) -> Iterator[None]:
    """Bind a task/coroutine-local harness profile without mutating global ``os.environ``."""
    scoped = None if profile is None else normalize_profile(profile)
    token = _PROFILE_OVERRIDE.set(scoped)
    try:
        yield
    finally:
        _PROFILE_OVERRIDE.reset(token)


def harness_profile() -> str:
    override = _PROFILE_OVERRIDE.get()
    if override is not None:
        return override
    return normalize_profile(os.getenv("CODEPULSE_HARNESS_PROFILE", "slim"))


def is_legacy() -> bool:
    return harness_profile() == "legacy"


def is_slim() -> bool:
    return harness_profile() in {"slim", "minimal"}


def is_minimal() -> bool:
    return harness_profile() == "minimal"
