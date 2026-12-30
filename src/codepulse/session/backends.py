"""Per-project background agents and teams; no UI or active-window references."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import weakref
from ..sessions import current_client

from typing import Any

from ..agent.agent_tool import AgentTool
from ..subagent import load_catalog
from ..task import Manager, SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool
from ..team import TeamManager, tools
from ..team.runtime import TeamRuntime
from ..tool.base import Tool
from .resources import ConnectionPool


class ProjectBackend:
    def __init__(self, project: str | Path, worktree_manager: Any = None) -> None:
        self.catalog = load_catalog(project)
        self.tasks = Manager(storage_dir=Path(project) / '.codepulse' / 'tasks' / current_client())
        self.teams = TeamManager(project)
        self._worktree_manager = worktree_manager
        # Concurrent conversations in one project share tools/connections, but
        # children inherit only the parent turn's provider and permissions.
        self._host: ContextVar[Any] = ContextVar(f"subagent_host_{id(self)}", default=None)
        self._resources: list[Any] = []
        backend_ref = weakref.ref(self)

        def _is_background_active() -> bool:
            backend = backend_ref()
            return False if backend is None else backend.background_active()

        self.connections = ConnectionPool(_is_background_active)

        def _get_host() -> Any:
            backend = backend_ref()
            return None if backend is None else backend.host

        self.agent_tool = AgentTool(self.catalog, self.tasks, _get_host,
                                    worktree_mgr=worktree_manager, team_mgr=self.teams)
        self.runtime = TeamRuntime(self.teams, self.agent_tool)
        self.agent_tools: list[Tool] = [
            self.agent_tool,
            tools.TaskListTool(self.teams, TaskListTool(self.tasks)),
            tools.TaskGetTool(self.teams, TaskGetTool(self.tasks)),
            TaskStopTool(self.tasks),
            tools.SendMessageTool(self.teams, SendMessageTool(self.tasks)),
        ]
        self.team_tools: list[Tool] = [cls(self.teams) for cls in (
            tools.TeamCreateTool, tools.TeamDeleteTool, tools.SpawnTeammateTool,
            tools.ListTeamsTool, tools.TaskCreateTool, tools.TaskUpdateTool)]

    def agent_tool_for(self, host: Callable[[], Any]) -> AgentTool:
        """Build a session-scoped AgentTool sharing project tasks/teams/catalog without mutating backend.host."""
        return AgentTool(
            self.catalog,
            self.tasks,
            host,
            bg_enabled=self.agent_tool.bg_enabled,
            worktree_mgr=self._worktree_manager,
            team_mgr=self.teams,
        )

    @contextmanager
    def bind_host(self, value: Any) -> Iterator[None]:
        """Bind ``host`` only within the active async task/context, restoring previous state on exit."""
        token = self._host.set(value)
        try:
            yield
        finally:
            self._host.reset(token)

    @property
    def host(self) -> Any:
        return self._host.get()

    @host.setter
    def host(self, value: Any) -> None:
        self._host.set(value)

    async def close(self) -> None:
        self.tasks.cancel_all()
        await asyncio.gather(self.tasks.wait_all(), self.runtime.close(), return_exceptions=True)
        # 关闭已 COMPLETED 保留任务上由子 Agent 自建的 provider 连接池，避免项目关闭后连接泄漏。
        from ..runtime_services import close_provider
        owned_providers = [
            task.sub_agent.provider
            for task in self.tasks.list()
            if task.sub_agent is not None and getattr(task.sub_agent, "_owns_provider", False)
        ]
        if owned_providers:
            await asyncio.gather(*(close_provider(p) for p in owned_providers), return_exceptions=True)
        await asyncio.gather(*(resource.close() for resource in self._resources), return_exceptions=True)
        self._resources.clear()
        await self.connections.close()

    def background_active(self) -> bool:
        return (any(not task.terminated for task in self.tasks.list()) or
                any(member.active for team in self.teams.list() for member in team.members.values()
                    if member.name != "lead"))

    async def release_resources(self, *resources: Any) -> None:
        valid = [resource for resource in resources if resource is not None]
        active = self.background_active()
        if active:
            self._resources.extend(valid)
        else:
            await asyncio.gather(*(resource.close() for resource in [*valid, *self._resources]), return_exceptions=True)
            self._resources.clear()
