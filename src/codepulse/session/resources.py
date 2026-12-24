"""Project-owned connections; turn leases and background tasks govern retirement."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Awaitable, Callable

_LOG = logging.getLogger(__name__)


@dataclass(eq=False)
class ResourceLease:
    kind: str
    key: str
    resource: Any
    users: int = 0
    retired: bool = False
    closed: bool = False


class ConnectionPool:
    def __init__(self) -> None:
        self._entries: list[ResourceLease] = []
        self._current: dict[str, ResourceLease] = {}
        self._creation_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._evict_generation: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def _creation_lock(self, kind: str, key: str) -> asyncio.Lock:
        if len(self._creation_locks) > 64:
            for k in [slot for slot, lk in self._creation_locks.items() if not lk.locked()]:
                self._creation_locks.pop(k, None)
        slot = (kind, key)
        lock = self._creation_locks.get(slot)
        if lock is None:
            lock = asyncio.Lock()
            self._creation_locks[slot] = lock
        return lock

    async def acquire(
        self,
        kind: str,
        key: str,
        factory: Callable[[], Awaitable[Any]],
        *,
        reusable: Callable[[Any], bool] | None = None,
    ) -> ResourceLease:
        async with self._lock:
            if self._closed:
                raise RuntimeError('Project connection pool is closed')
            entry = self._current.get(kind)
            if entry is not None and entry.key == key and (reusable is None or reusable(entry.resource)):
                entry.users += 1
                return entry
            creation_lock = self._creation_lock(kind, key)
        # Never hold the pool state lock across slow network/MCP factories or
        # unrelated connection teardown; other kinds/sessions proceed freely.
        async with creation_lock:
            async with self._lock:
                if self._closed:
                    raise RuntimeError('Project connection pool is closed')
                entry = self._current.get(kind)
                if entry is not None and entry.key == key and (reusable is None or reusable(entry.resource)):
                    entry.users += 1
                    return entry
                gen_before = self._evict_generation.get(kind, 0)
            resource = await factory()
            close_rejected = False
            async with self._lock:
                if self._closed:
                    close_rejected = True
                else:
                    evicted_during_create = self._evict_generation.get(kind, 0) != gen_before
                    entry = ResourceLease(kind, key, resource, users=1, retired=evicted_during_create)
                    self._entries.append(entry)
                    if not evicted_during_create:
                        previous = self._current.get(kind)
                        if previous is not None:
                            previous.retired = True
                        self._current[kind] = entry
                    return entry
            if close_rejected:
                try:
                    await resource.close()
                except Exception:
                    _LOG.debug("关闭已拒收连接池资源失败", exc_info=True)
                raise RuntimeError('Project connection pool is closed')

    async def release(self, leases: list[ResourceLease] | tuple[ResourceLease, ...], *, background_active: bool = False) -> None:
        obsolete: list[ResourceLease] = []
        async with self._lock:
            for entry in leases:
                entry.users = max(0, entry.users - 1)
            if not background_active:
                obsolete = [entry for entry in self._entries if entry.retired and not entry.users and not entry.closed]
                for entry in obsolete:
                    entry.closed = True
                if obsolete:
                    self._entries = [entry for entry in self._entries if not entry.closed]
        if obsolete:
            await asyncio.gather(*(entry.resource.close() for entry in obsolete), return_exceptions=True)

    async def evict(self, kind: str) -> int:
        """Retire pooled resources of *kind* and close any idle ones immediately.

        Active leases (``users > 0``) stay alive for the in-flight turn and are
        closed automatically when :meth:`release` runs.
        """
        to_close: list[ResourceLease] = []
        async with self._lock:
            self._evict_generation[kind] = self._evict_generation.get(kind, 0) + 1
            current = self._current.pop(kind, None)
            if current is not None:
                current.retired = True
            for entry in self._entries:
                if entry.kind == kind and not entry.closed:
                    entry.retired = True
                    if entry.users == 0:
                        entry.closed = True
                        to_close.append(entry)
            if to_close:
                self._entries = [entry for entry in self._entries if not entry.closed]
        if to_close:
            await asyncio.gather(*(entry.resource.close() for entry in to_close), return_exceptions=True)
        return len(to_close)

    @staticmethod
    async def _close(entry: ResourceLease) -> None:
        if not entry.closed:
            entry.closed = True
            await entry.resource.close()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            entries = [entry for entry in self._entries if not entry.closed]
            for entry in entries:
                entry.closed = True
            self._entries.clear()
            self._current.clear()
            self._creation_locks.clear()
        if entries:
            await asyncio.gather(*(entry.resource.close() for entry in entries), return_exceptions=True)
