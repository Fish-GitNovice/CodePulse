"""Two-layer session runtime: long-lived ProjectRuntimePool + unified SessionServiceBuilder.

Layer 1 — ``ProjectRuntime`` / ``ProjectRuntimePool``:
    Owns per-project infrastructure (``ProjectBackend``, ``WorktreeManager``,
    ``MemoryManager``, ``SkillCatalog``, ``HookEngine``) with strict 4-zero idle
    reference counting:
      1. active foreground turns == 0
      2. active background subagents / team members == 0
      3. active in-process SessionLeases for this project == 0
      4. pinned UI / caller references == 0
    Only when all four reach zero does the idle TTL timer begin; bounded LRU
    eviction never reclaims a busy project runtime.

Layer 2 — ``build_session_service``:
    Single canonical turn-runtime assembler shared by Web, Headless stdio daemon,
    and automation/CLI callers so every client gets identical MCP/Skills/Hooks/
    Memory/Checkpoints/SubAgent wiring without drift.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, cast
import weakref

from ..conversation import Conversation
from ..permission.models import PermissionMode
from .backends import ProjectBackend
from .controller import SessionController
from .lease import active_project_lease_count

_LOG = logging.getLogger(__name__)


def _project_key(project: str | Path) -> str:
    from ..user_scope import resolve_user_key, scope_hash

    base = os.path.normcase(str(Path(project).resolve()))
    tid, uid = resolve_user_key()
    if uid:
        return f"{base}\0{scope_hash(tid, uid)}"
    return base


class ProjectRuntime:
    """Long-lived per-project infrastructure shared across turns on one project."""

    def __init__(self, project: str | Path, *, enable_worktree: bool = True) -> None:
        from ..hook import load_with_pending as load_hooks_with_pending
        from ..memory.manager import MemoryManager
        from ..skills import load_catalog_with_pending

        self.project = Path(project).resolve()
        self.key = _project_key(self.project)
        self.worktree_manager: Any = None
        if enable_worktree:
            try:
                from ..worktree import Manager as WorktreeManager

                self.worktree_manager = WorktreeManager(self.project)
            except (ValueError, OSError):
                self.worktree_manager = None
        self.backend = ProjectBackend(self.project, worktree_manager=self.worktree_manager)
        self.memory_manager = MemoryManager(self.project)
        self.skill_catalog, self.pending_skills = load_catalog_with_pending(self.project)
        self.hook_engine, self.pending_hooks = load_hooks_with_pending(self.project)

        self._lock = threading.RLock()
        self._active_turns = 0
        self._pinned_refs = 0
        self._idle_since: float | None = time.monotonic()
        self._last_used: float = time.monotonic()
        self._closed = False

    @property
    def active_turns(self) -> int:
        with self._lock:
            return self._active_turns

    @property
    def pinned_refs(self) -> int:
        with self._lock:
            return self._pinned_refs

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def ref_counts(self) -> dict[str, int]:
        """Inspect all four liveness counters governing idle TTL eligibility."""
        with self._lock:
            turns = self._active_turns
            pinned = self._pinned_refs
        subagents = 1 if self.backend.background_active() else 0
        leases = active_project_lease_count(self.project)
        return {
            "active_turns": turns,
            "active_subagents": subagents,
            "active_leases": leases,
            "pinned_refs": pinned,
        }

    def is_idle(self) -> bool:
        counts = self.ref_counts()
        idle = (
            counts["active_turns"] == 0
            and counts["active_subagents"] == 0
            and counts["active_leases"] == 0
            and counts["pinned_refs"] == 0
        )
        with self._lock:
            if idle:
                if self._idle_since is None:
                    self._idle_since = time.monotonic()
            else:
                self._idle_since = None
        return idle

    def idle_seconds(self, *, now: float | None = None) -> float:
        if not self.is_idle():
            return 0.0
        current = time.monotonic() if now is None else now
        with self._lock:
            since = self._idle_since
        return max(0.0, current - since) if since is not None else 0.0

    def acquire_turn(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("ProjectRuntime 已关闭，无法启动新回合")
            self._active_turns += 1
            self._idle_since = None
            self._last_used = time.monotonic()

    def release_turn(self) -> None:
        with self._lock:
            self._active_turns = max(0, self._active_turns - 1)
            self._last_used = time.monotonic()
        self.is_idle()

    def pin(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("ProjectRuntime 已关闭")
            self._pinned_refs += 1
            self._idle_since = None
            self._last_used = time.monotonic()

    def unpin(self) -> None:
        with self._lock:
            self._pinned_refs = max(0, self._pinned_refs - 1)
            self._last_used = time.monotonic()
        self.is_idle()

    async def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            if self.hook_engine is not None:
                await self.hook_engine.drain_on_exit()
        except Exception:
            _LOG.debug("ProjectRuntime hook drain failed", exc_info=True)
        try:
            await self.backend.close()
        except Exception:
            _LOG.debug("ProjectRuntime backend close failed", exc_info=True)


class ProjectRuntimePool:
    """Bounded per-project runtime cache (single instance per project, 4-zero idle eviction)."""

    def __init__(self, *, max_projects: int = 3, idle_ttl_seconds: float = 300.0) -> None:
        self.max_projects = max(1, int(max_projects))
        self.idle_ttl_seconds = max(0.0, float(idle_ttl_seconds))
        self._lock = threading.RLock()
        self._runtimes: dict[str, ProjectRuntime] = {}

    def get(self, project: str | Path) -> ProjectRuntime | None:
        key = _project_key(project)
        with self._lock:
            rt = self._runtimes.get(key)
            return None if (rt is None or rt.closed) else rt

    def size(self) -> int:
        with self._lock:
            return len(self._runtimes)

    def task_metrics_snapshot(self) -> dict[str, int]:
        """Aggregate task queue/concurrency metrics across all pooled project backends."""
        totals = {
            "active_background": 0,
            "queued_background": 0,
            "active_inline": 0,
            "done_queue_depth": 0,
            "retained_tasks": 0,
            "retained_inline": 0,
        }
        with self._lock:
            runtimes = [rt for rt in self._runtimes.values() if not rt.closed]
        for rt in runtimes:
            tasks_mgr = getattr(getattr(rt, "backend", None), "tasks", None)
            snap_fn = getattr(tasks_mgr, "metrics_snapshot", None)
            if not callable(snap_fn):
                continue
            snap = snap_fn()
            for key in totals:
                totals[key] += int(snap.get(key, 0) or 0)
        return totals

    def acquire(self, project: str | Path, *, enable_worktree: bool = True) -> tuple[ProjectRuntime, list[ProjectRuntime]]:
        """Return (runtime, evicted_idle_runtimes) with at most 1 instance per normalized project."""
        key = _project_key(project)
        evicted: list[ProjectRuntime] = []
        with self._lock:
            existing = self._runtimes.get(key)
            if existing is not None and not existing.closed:
                existing._last_used = time.monotonic()
                return existing, evicted
            # Evict oldest idle entries when at capacity; never evict active runtimes.
            if len(self._runtimes) >= self.max_projects:
                idle_candidates = [
                    (rt._idle_since or rt._last_used, k, rt)
                    for k, rt in self._runtimes.items()
                    if rt.is_idle()
                ]
                idle_candidates.sort(key=lambda row: row[0])
                while len(self._runtimes) >= self.max_projects and idle_candidates:
                    _, old_key, old_rt = idle_candidates.pop(0)
                    self._runtimes.pop(old_key, None)
                    evicted.append(old_rt)
            created = ProjectRuntime(project, enable_worktree=enable_worktree)
            self._runtimes[key] = created
            return created, evicted

    async def sweep_idle(self, *, now: float | None = None) -> int:
        """Close and remove all runtimes whose 4-zero idle duration reached ``idle_ttl_seconds``."""
        to_close: list[ProjectRuntime] = []
        with self._lock:
            for key, rt in list(self._runtimes.items()):
                if rt.is_idle() and rt.idle_seconds(now=now) >= self.idle_ttl_seconds:
                    self._runtimes.pop(key, None)
                    to_close.append(rt)
        if to_close:
            await asyncio.gather(*(rt.close() for rt in to_close), return_exceptions=True)
        return len(to_close)

    async def close_all(self) -> None:
        with self._lock:
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
        if runtimes:
            await asyncio.gather(*(rt.close() for rt in runtimes), return_exceptions=True)


@dataclass(frozen=True)
class SessionBuildSpec:
    """Normalized specification consumed by the single session runtime assembler."""

    cwd: Path
    model: str = ""
    permission_mode: str = "default"
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None
    max_turns: int | None = None
    allowed_tools: list[str] | None = None
    denied_tools: tuple[str, ...] = ("ask_user",)
    session_id: str | None = None
    conversation: Conversation | None = None
    synced: bool = False
    enable_subagents: bool = True
    enable_mcp: bool = False
    project_runtime: ProjectRuntime | None = None
    runtime_pool: ProjectRuntimePool | None = None


def build_session_service(spec: SessionBuildSpec) -> tuple[Any, Callable[[], Awaitable[None]]]:
    """Single canonical assembler for headless/Web/daemon session services."""
    from ..agent.agent_tool import SubAgentHost
    from ..agent.headless_runtime import CoreSessionService
    from ..agent.runner import make_hook_subagent_runner
    from ..agent.types import AgentOptions, AgentRuntime, MAX_ITERATIONS
    from ..config import load_effective
    from ..hook import load_with_pending as load_hooks_with_pending
    from ..llm import lazy_reply_review_provider_for, lazy_summary_provider_for, new_provider
    from ..memory.context_trust import prompt_instructions
    from ..memory.manager import MemoryManager
    from ..permission import PermissionEngine
    from ..prompt import build_system_prompt, render_skills_catalog
    from ..runtime_services import close_provider
    from ..skills import ActiveSkills, load_catalog_with_pending
    from ..tool import LoadSkillTool, new_default_registry

    cwd = Path(spec.cwd).resolve()
    providers = load_effective(cwd).providers
    if not providers:
        raise RuntimeError("尚未配置任何模型提供商")
    if spec.model:
        needle = spec.model.strip()
        selected = next(
            (p for p in providers if p.name == needle or p.model == needle),
            None,
        ) or next(
            (p for p in providers if p.name.casefold() == needle.casefold() or p.model.casefold() == needle.casefold()),
            None,
        )
        if selected is None:
            available = ", ".join(f"{item.name}({item.model})" for item in providers)
            raise ValueError(f"未找到模型 {spec.model!r}；可用配置：{available}")
    else:
        selected = providers[0]

    pooled_runtime = spec.project_runtime
    evicted_runtimes: list[ProjectRuntime] = []
    if pooled_runtime is None and spec.runtime_pool is not None:
        pooled_runtime, evicted_runtimes = spec.runtime_pool.acquire(cwd)
    if pooled_runtime is not None:
        pooled_runtime.acquire_turn()

    provider = None
    summary_provider = None
    reply_review_provider = None
    controller: SessionController | None = None
    hook_engine: Any = None
    shared_hook_engine = pooled_runtime.hook_engine if pooled_runtime is not None else None
    try:
        provider = new_provider(selected)
        summary_provider = lazy_summary_provider_for(selected)
        reply_review_provider = lazy_reply_review_provider_for(selected)
        registry = new_default_registry(cwd)
        active_skills = ActiveSkills()
        if pooled_runtime is not None:
            skill_catalog = pooled_runtime.skill_catalog
            base_hooks = pooled_runtime.hook_engine
            hook_engine = (
                base_hooks.for_session()
                if base_hooks is not None and hasattr(base_hooks, "for_session")
                else base_hooks
            )
            from ..user_scope import resolve_user_key

            tid, uid = resolve_user_key()
            rt_mem = pooled_runtime.memory_manager
            if (getattr(rt_mem, "tenant_id", ""), getattr(rt_mem, "user_id", "")) == (tid, uid):
                memory_manager = rt_mem
            else:
                memory_manager = MemoryManager(cwd)
        else:
            skill_catalog, _pending_skills = load_catalog_with_pending(cwd)
            hook_engine, _pending_hooks = load_hooks_with_pending(cwd)
            memory_manager = MemoryManager(cwd)
        registry.register(LoadSkillTool(skill_catalog, active_skills, registry))

        normalized_mode: PermissionMode = (
            cast(PermissionMode, spec.permission_mode)
            if spec.permission_mode in {"default", "acceptEdits", "plan", "bypassPermissions"}
            else "default"
        )
        engine = PermissionEngine(cwd, mode=normalized_mode, sandbox=registry.sandbox)

        async def _deny_prompt(_request: Any) -> str:
            return "deny"

        prompt_cb = spec.permission_prompt or _deny_prompt
        system = build_system_prompt(
            instructions=prompt_instructions(cwd),
            memory=memory_manager.build_system_reminder(),
            skills_catalog=render_skills_catalog(skill_catalog.to_prompt_records()),
        )
        if hook_engine is not None and hasattr(hook_engine, "set_subagent_runner"):
            hook_engine.set_subagent_runner(
                make_hook_subagent_runner(
                    cwd=cwd,
                    provider=provider,
                    registry=registry,
                    system_prompt=system,
                    permission_engine=engine,
                    summary_provider=summary_provider,
                )
            )
        controller = SessionController(cwd)
        conv = spec.conversation if spec.conversation is not None else Conversation()
        controller.bind(
            cwd,
            conv,
            session_id=spec.session_id,
            active_skills=active_skills,
            hook_engine=hook_engine,
            synced=spec.synced,
        )
        session_host: SubAgentHost | None = None
        if spec.enable_subagents and pooled_runtime is not None:
            session_host = SubAgentHost(
                provider=provider,
                registry=registry,
                permission_engine=engine,
                permission_prompt=prompt_cb,
                hook_engine=hook_engine,
                cwd=str(cwd),
                system_prompt=system,
                max_iterations=spec.max_turns if spec.max_turns is not None and spec.max_turns > 0 else MAX_ITERATIONS,
                file_history=controller.file_history,
                summary_provider=summary_provider,
                active_skills=active_skills,
            )
            session_host_ref = weakref.ref(session_host)

            def _get_session_host() -> SubAgentHost | None:
                return session_host_ref()

            session_agent_tool = pooled_runtime.backend.agent_tool_for(_get_session_host)
            if not registry.has_registered(session_agent_tool.name):
                registry.register(session_agent_tool)
            for extra_tool in (*pooled_runtime.backend.agent_tools, *pooled_runtime.backend.team_tools):
                if extra_tool.name == session_agent_tool.name:
                    continue
                if not registry.has_registered(extra_tool.name):
                    registry.register(extra_tool)

        agent_options = AgentOptions(
            cwd=str(cwd),
            max_iterations=spec.max_turns if spec.max_turns is not None and spec.max_turns > 0 else MAX_ITERATIONS,
            allowed_tools=spec.allowed_tools,
            denied_tools=list(spec.denied_tools),
        )
        agent_runtime = AgentRuntime(
            permission_engine=engine,
            permission_prompt=prompt_cb,
            active_skills=active_skills,
            hook_engine=hook_engine,
            summary_provider=summary_provider,
            reply_review_provider=reply_review_provider,
        )
        agent = controller.create_agent(
            provider,
            registry,
            system,
            options=agent_options,
            runtime=agent_runtime,
        )
        if session_host is not None and pooled_runtime is not None:
            agent._subagent_host = session_host
            agent._project_backend = pooled_runtime.backend
            del session_host
        service = CoreSessionService(agent, conv, controller=controller)
    except BaseException:
        if pooled_runtime is not None:
            pooled_runtime.release_turn()
        if hook_engine is not None and hook_engine is not shared_hook_engine and hasattr(hook_engine, "set_subagent_runner"):
            hook_engine.set_subagent_runner(None)
        if controller is not None:
            controller.close(close_journals=True)
        for res in (reply_review_provider, summary_provider, provider):
            if res is not None:
                try:
                    asyncio.get_running_loop().create_task(close_provider(res))
                except RuntimeError:
                    close_sync = getattr(res, "close", None)
                    if callable(close_sync):
                        try:
                            close_sync()
                        except Exception:
                            pass
        raise

    class _ProviderCloser:
        def __init__(self, target: Any) -> None:
            self._target = target

        async def close(self) -> None:
            await close_provider(self._target)

    async def _cleanup() -> None:
        try:
            if controller.writer is not None or controller.persistence_error is not None:
                try:
                    await asyncio.to_thread(controller.save, model=selected.model, provider=selected.name)
                except Exception as exc:
                    controller.persistence_error = exc
                    conv.persistence_error = exc
                    _LOG.warning("会话收尾保存失败", exc_info=True)
            if hook_engine is not None and hasattr(hook_engine, "drain_on_exit"):
                try:
                    await hook_engine.drain_on_exit()
                except Exception:
                    _LOG.debug("session hook_engine drain failed", exc_info=True)
            if hook_engine is not None and hook_engine is not shared_hook_engine and hasattr(hook_engine, "set_subagent_runner"):
                hook_engine.set_subagent_runner(None)
            agent._subagent_host = None
            agent._project_backend = None
            if pooled_runtime is not None:
                # Always go through release_resources so once background_active() drops to False,
                # both current providers AND any earlier deferred providers are closed immediately.
                await pooled_runtime.backend.release_resources(
                    _ProviderCloser(reply_review_provider) if reply_review_provider is not None else None,
                    _ProviderCloser(summary_provider) if summary_provider is not None else None,
                    _ProviderCloser(provider) if provider is not None else None,
                )
                if evicted_runtimes:
                    await asyncio.gather(*(rt.close() for rt in evicted_runtimes), return_exceptions=True)
            else:
                await asyncio.gather(
                    close_provider(reply_review_provider),
                    close_provider(summary_provider),
                    close_provider(provider),
                    *(rt.close() for rt in evicted_runtimes),
                    return_exceptions=True,
                )
            controller.close(close_journals=True)
        finally:
            if pooled_runtime is not None:
                pooled_runtime.release_turn()

    return service, _cleanup


__all__ = [
    "ProjectRuntime",
    "ProjectRuntimePool",
    "SessionBuildSpec",
    "build_session_service",
]
