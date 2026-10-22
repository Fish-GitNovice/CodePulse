"""Project-owned connections; turn leases and background tasks govern retirement."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass


@dataclass(eq=False)
class ResourceLease:
    kind: str
    key: str
    resource: object
    users: int = 0
    retired: bool = False
    closed: bool = False


class ConnectionPool:
    def __init__(self):
        self._entries = []
        self._current = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def acquire(self, kind, key, factory, *, reusable=None):
        async with self._lock:
            if self._closed:
                raise RuntimeError('Project connection pool is closed')
            entry = self._current.get(kind)
            if entry is None or entry.key != key or (reusable is not None and not reusable(entry.resource)):
                resource = await factory()
                if entry is not None:
                    entry.retired = True
                entry = ResourceLease(kind, key, resource)
                self._entries.append(entry)
                self._current[kind] = entry
            entry.users += 1
            return entry

    async def release(self, leases, *, background_active=False):
        async with self._lock:
            for entry in leases:
                entry.users = max(0, entry.users - 1)
            if not background_active:
                obsolete = [entry for entry in self._entries if entry.retired and not entry.users]
                for entry in obsolete:
                    await self._close(entry)
                self._entries = [entry for entry in self._entries if not entry.closed]

    @staticmethod
    async def _close(entry):
        if not entry.closed:
            entry.closed = True
            await entry.resource.close()

    async def close(self):
        async with self._lock:
            self._closed = True
            await asyncio.gather(*(self._close(entry) for entry in self._entries), return_exceptions=True)
            self._entries.clear()
            self._current.clear()
