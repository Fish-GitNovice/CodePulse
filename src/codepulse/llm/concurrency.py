"""Adaptive client-side per-endpoint concurrency gate (AIMD) for remote LLM providers.

Prevents retry-storm avalanches when many sessions hit a rate-limited upstream
concurrently: active slots halve on HTTP 429 and recover additively after
consecutive clean completions. Loopback endpoints stay ungated by default unless
explicitly configured.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hashlib
import os
import time
from typing import Any
from urllib.parse import urlsplit
import weakref

from .errors import RateLimitError

_DEFAULT_REMOTE_MAX_CONCURRENCY = 16
_DEFAULT_MIN_CONCURRENCY = 2
_RECOVERY_SUCCESS_STREAK = 4
_DECREASE_COOLDOWN_SECONDS = 1.5
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _is_loopback_host(endpoint: str) -> bool:
    raw = (endpoint or "").strip()
    if not raw:
        return True
    parsed = urlsplit(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    return not host or host in _LOOPBACK_HOSTS


def _configured_default_limit() -> int | None:
    raw = os.environ.get("CODEPULSE_PROVIDER_MAX_CONCURRENCY", "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return max(0, val)


class _AdaptiveEndpointGate:
    """Async AIMD concurrency limiter bound to one event loop."""

    def __init__(self, max_limit: int, *, min_limit: int = _DEFAULT_MIN_CONCURRENCY) -> None:
        self.max_limit = max(1, int(max_limit))
        self.min_limit = max(1, min(self.max_limit, int(min_limit)))
        self.limit = self.max_limit
        self.in_flight = 0
        self._success_streak = 0
        self._last_decrease = 0.0
        self._cond = asyncio.Condition()

    async def acquire(self) -> None:
        async with self._cond:
            while self.in_flight >= self.limit:
                await self._cond.wait()
            self.in_flight += 1

    async def release(self, *, rate_limited: bool, succeeded: bool) -> None:
        async with self._cond:
            self.in_flight = max(0, self.in_flight - 1)
            now = time.monotonic()
            if rate_limited:
                self._success_streak = 0
                if now - self._last_decrease >= _DECREASE_COOLDOWN_SECONDS and self.limit > self.min_limit:
                    self.limit = max(self.min_limit, self.limit // 2)
                    self._last_decrease = now
            elif succeeded:
                if self.limit < self.max_limit:
                    self._success_streak += 1
                    if self._success_streak >= _RECOVERY_SUCCESS_STREAK:
                        self.limit = min(self.max_limit, self.limit + 1)
                        self._success_streak = 0
            self._cond.notify_all()


_LOOP_GATES: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def _provider_gate_key(provider: Any) -> tuple[str, int] | None:
    explicit = getattr(provider, "_max_concurrency", None)
    if explicit is not None:
        limit = int(explicit)
        if limit <= 0:
            return None
    else:
        env_limit = _configured_default_limit()
        endpoint = str(getattr(provider, "_endpoint_host", "") or "").strip().lower()
        if _is_loopback_host(endpoint):
            if not env_limit:
                return None
            limit = env_limit
        else:
            limit = env_limit if env_limit is not None else _DEFAULT_REMOTE_MAX_CONCURRENCY
            if limit <= 0:
                return None
    endpoint = str(getattr(provider, "_endpoint_host", "") or "").strip().lower()
    api_key = str(getattr(getattr(provider, "_client", None), "api_key", "") or "")
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12] if api_key else "nokey"
    return f"{endpoint}|{key_hash}", limit


def _get_gate(provider: Any) -> _AdaptiveEndpointGate | None:
    info = _provider_gate_key(provider)
    if info is None:
        return None
    key, limit = info
    loop = asyncio.get_running_loop()
    # The loop owns its gates. A contested Condition holds the loop,
    # so a strong value in a global weak-key map would keep both alive.
    per_loop = getattr(loop, '_codepulse_endpoint_gates', None)
    if per_loop is None or loop not in _LOOP_GATES:
        per_loop = {}
        setattr(loop, '_codepulse_endpoint_gates', per_loop)
        _LOOP_GATES.add(loop)
    gate = per_loop.get((key, limit))
    if gate is None:
        gate = _AdaptiveEndpointGate(limit)
        per_loop[(key, limit)] = gate
    return gate


@asynccontextmanager
async def provider_slot(provider: Any) -> AsyncIterator[None]:
    """Acquire an adaptive concurrency slot for ``provider`` around one upstream stream."""
    gate = _get_gate(provider)
    if gate is None:
        yield
        return
    await gate.acquire()
    rate_limited = False
    succeeded = False
    try:
        yield
        succeeded = True
    except RateLimitError:
        rate_limited = True
        raise
    finally:
        await gate.release(rate_limited=rate_limited, succeeded=succeeded)


def reset_concurrency_gates() -> None:
    """Clear process-local gates (intended for tests)."""
    _LOOP_GATES.clear()
