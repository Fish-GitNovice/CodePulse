"""Fork 式启动的公共 wiring。

Skill 的 fork 模式与 Agent 工具的 Fork 路径在底层是同一件事：新建独立
Conversation、独立 Agent Loop、受限工具集，跑完把最终文本交回来。差别只在外层
包装——SubAgent 工具暴露给模型用，参数里有完整的任务管理；Skill fork 内嵌在
Skill 执行流里，参数走 SKILL.md frontmatter。

把构造逻辑放在这里，两条路径就只有一个实现，不会各自漂移。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..compact import new_session_runtime
from ..conversation import Conversation
from ..hook import Engine as HookEngine
from ..llm import Provider
from ..permission import PermissionEngine, PermissionPrompt
from ..tool import Registry
from ..toolnames import canonical_tool_name
from . import MAX_ITERATIONS, Agent, AgentOptions, AgentRuntime, Event, Origin
from .context import current_caller

if TYPE_CHECKING:  # pragma: no cover
    from ..compact import SessionRuntime
    from ..filehistory import FileHistory


@dataclass
class ForkLaunchOpts:
    """一次 Fork 式启动需要的全部输入。

    `conversation` 必须已经装好任务（Fork 路径是 Boilerplate + 任务，Skill 是渲染
    后的 SOP），所以 `launch_fork` 调用 `run_to_completion` 时任务文本传空串。
    """

    provider: Provider
    registry: Registry
    conversation: Conversation
    allowed_tools: list[str] | None = None
    system_prompt: str = ""
    version: str = ""
    permission_engine: PermissionEngine | None = None
    permission_prompt: PermissionPrompt | None = None
    hook_engine: HookEngine | None = None
    max_iterations: int = MAX_ITERATIONS
    cwd: str | None = None
    events: asyncio.Queue[Event] | None = None
    origin: Origin = "fork"
    denied_tools: list[str] = field(default_factory=list)
    runtime: "SessionRuntime | None" = None
    file_history: FileHistory | None = None


async def launch_fork(opts: ForkLaunchOpts) -> str:
    """按统一 wiring 构造子 Agent 并跑到结束，返回最终文本。

    异常直接透传：调用方（Agent 工具 / Skill 执行器）自己决定怎么呈现失败。
    """
    runtime = opts.runtime or new_session_runtime(opts.cwd or opts.registry.cwd)
    caller = current_caller()
    history, limit = opts.file_history, opts.max_iterations
    if caller is not None:
        parent = caller[0]
        limit = min(limit, parent.max_iterations)
        if history is None and Path(opts.cwd or opts.registry.cwd).resolve() == Path(parent.cwd).resolve():
            history = parent.file_history
    # Forked skills have an explicit manifest. System tools and discovery
    # must not silently extend it when the skill lists no tools.
    skill_tools = frozenset(canonical_tool_name(name) for name in opts.allowed_tools or ())
    agent = Agent(
        opts.provider,
        opts.registry,
        system_prompt=opts.system_prompt or None,
        options=AgentOptions(
            version=opts.version,
            cwd=opts.cwd,
            max_turns=limit,
            allowed_tools=opts.allowed_tools,
            denied_tools=list(opts.denied_tools),
            origin=opts.origin,
        ),
        runtime=AgentRuntime(
            file_history=history,
            permission_engine=opts.permission_engine,
            permission_prompt=opts.permission_prompt,
            context_runtime=runtime,
            tool_filter=skill_tools.__contains__ if opts.origin == "skill" else None,
            hook_engine=opts.hook_engine,
        ),
    )
    return await agent.run_to_completion(opts.conversation, "", events=opts.events)


__all__ = ["ForkLaunchOpts", "launch_fork"]
