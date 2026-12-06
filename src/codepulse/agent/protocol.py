"""Headless Core Agent protocol contracts for Desktop, TUI, and CLI clients.

UI frontends interact with the Agent runtime strictly as event consumers and
steering/permission dispatchers through these structural ``Protocol`` types,
keeping core orchestration decoupled from PySide6 / Textual widgets.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Sequence
from typing import Any, Protocol, runtime_checkable

from ..conversation import Conversation
from ..llm import ImageBlock
from .steering import SteerResult
from .types import Event, PlanMode


@runtime_checkable
class TurnEventSink(Protocol):
    """Frontend consumer receiving streamed Core Agent turn events."""

    def __call__(self, event: Event) -> Any: ...


@runtime_checkable
class CoreAgentProtocol(Protocol):
    """Minimal headless interface exposed by Core Agent to UI/CLI clients."""

    cwd: str

    def run(self, conv: Conversation, mode: PlanMode = PlanMode.NORMAL) -> AsyncGenerator[Event, None]: ...

    def steer(self, text: str, *, images: Sequence[ImageBlock] = (), attachment_context: str = "") -> SteerResult: ...

    def unsteer(self, identity: str) -> bool: ...


@runtime_checkable
class HostStatusSink(Protocol):
    """UI status & error sink injected into runtime controllers."""

    def _set_status(self, message: str) -> Any: ...


CoreRunnerFactory = Callable[..., CoreAgentProtocol]
