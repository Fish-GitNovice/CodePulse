"""当前正在执行工具的 Agent 上下文。

Agent 工具需要知道自己是被谁调用的：主 Agent 调用它是正常委派，子 Agent 调用
它就是嵌套，必须拦下。工具执行器在本仓库只有 `execute(args)` 一个入口（没有
context 参数），所以用 ContextVar 传递调用方身份。

ContextVar 与 asyncio 任务天然配合：子 Agent 在自己的 task 里跑，写入的上下文
不会污染父任务；父任务的值在创建子任务时被复制，子 Agent 因此能读到自己的
调用方（而不是父的）。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注，避免运行时循环依赖
    from ..conversation import Conversation
    from . import Agent

_ACTIVE: ContextVar[tuple["Agent", "Conversation"] | None] = ContextVar("codepulse_active_agent", default=None)


@contextmanager
def active_agent(agent: "Agent", conversation: "Conversation") -> Iterator[None]:
    token = _ACTIVE.set((agent, conversation))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current_caller() -> tuple["Agent", "Conversation"] | None:
    """返回 (调用方 Agent, 它的对话)；不在工具执行上下文里时为 None。"""
    return _ACTIVE.get()


__all__ = ["active_agent", "current_caller"]
