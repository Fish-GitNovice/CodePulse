from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PermissionEffect = Literal["allow", "deny", "ask"]
PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions"]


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
