"""Framework-independent slash-command metadata."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from .ui import UI


class Kind(Enum):
    LOCAL = "local"
    UI = "ui"
    PROMPT = "prompt"


Handler = Callable[["UI", str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    description: str
    kind: Kind
    handler: Handler
    aliases: tuple[str, ...] = ()
    hidden: bool = False
    accepts_arguments: bool = False
    argument_kind: Kind | None = None
    # Skill 自动注册的命令标记；Reload 时按它整体摘除再重新注册。
    is_skill: bool = False

    def execution_kind(self, arguments: str) -> Kind:
        return (self.argument_kind or self.kind) if arguments else self.kind
