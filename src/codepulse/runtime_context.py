"""Standalone leaf ContextVar holding the active tool-executing Agent caller.

Extracted from ``codepulse.agent.context`` so ``codepulse.tool`` modules can
inspect the active caller or session archive runtime without importing
``codepulse.agent`` at runtime.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，避免运行时循环依赖
    from .agent import Agent
    from .conversation import Conversation

_ACTIVE: ContextVar[tuple[Agent, Conversation] | None] = ContextVar("codepulse_active_agent", default=None)


@contextmanager
def active_agent(agent: Agent, conversation: Conversation) -> Iterator[None]:
    token = _ACTIVE.set((agent, conversation))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current_caller() -> tuple[Agent, Conversation] | None:
    """返回 (调用方 Agent, 它的对话)；不在工具执行上下文里时为 None。"""
    return _ACTIVE.get()


def current_archive_runtime() -> Any | None:
    """返回当前活跃会话的归档运行时对象（若存在且非预览模式）。"""
    caller = _ACTIVE.get()
    manager = getattr(caller[0], "context_manager", None) if caller else None
    runtime = getattr(manager, "runtime", None)
    if runtime is None or getattr(runtime, "preview_only", False):
        return None
    return runtime


__all__ = ["_ACTIVE", "active_agent", "current_archive_runtime", "current_caller"]
