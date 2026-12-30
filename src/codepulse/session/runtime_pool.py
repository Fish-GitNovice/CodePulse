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
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

from .assembler import (
    MCPConnectTimeoutError,
    SessionBuildSpec,
    abuild_session_service,
    build_session_service,
    create_turn_agent,
)
from .backends import ProjectBackend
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


__all__ = [
    "MCPConnectTimeoutError",
    "ProjectRuntime",
    "ProjectRuntimePool",
    "SessionBuildSpec",
    "abuild_session_service",
    "build_session_service",
    "create_turn_agent",
]
