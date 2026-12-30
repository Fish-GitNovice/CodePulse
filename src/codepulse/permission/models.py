from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PermissionEffect = Literal["allow", "deny", "ask"]
PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions"]

APPROVAL_DECISIONS = ("allow_once", "allow_session", "allow_always", "deny")
APPROVAL_TTL_SECONDS = 1800.0
APPROVAL_BUDGET_PAUSE_CAP = 4 * 2700
DECISION_EXPIRED = "expired"
DECISION_UNAVAILABLE = "unavailable"
DECISION_TOOL_UNAVAILABLE = "tool_unavailable"
DECISION_BATCH_UNAVAILABLE = "batch_unavailable"
DECISION_REUSE = "reuse"


@dataclass(frozen=True)
class PermissionDecision:
    effect: PermissionEffect
    reason: str
    code: str = "permission"

    @property
    def allowed(self) -> bool:
        return self.effect == "allow"


@dataclass(frozen=True)
class PermissionRequest:
    tool_name: str
    arguments: dict[str, str]
    content: str
    reason: str
    category: str
    detail: str = ""
    options: tuple[str, ...] = APPROVAL_DECISIONS
    scope_hint: str = ""
    created_at: float = 0.0
