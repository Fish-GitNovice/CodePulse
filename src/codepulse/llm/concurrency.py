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
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit
import weakref

from .errors import RateLimitError

_LOG = logging.getLogger(__name__)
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

    def __init__(self, max_limit: int, *, min_limit: int = _DEFAULT_MIN_CONCURRENCY, endpoint: str = "") -> None:
        self.endpoint = endpoint or "unknown"
        self.max_limit = max(1, int(max_limit))
        self.min_limit = max(1, min(self.max_limit, int(min_limit)))
        self.limit = self.max_limit
        self.in_flight = 0
        self.queued = 0
        self.throttled_total = 0
        self.recoveries_total = 0
        self.max_in_flight = 0
        self.wait_ms_total = 0.0
        self.wait_samples = 0
        self.last_event_at = 0.0
        self._success_streak = 0
        self._last_decrease = 0.0
        self._cond = asyncio.Condition()

    async def acquire(self) -> None:
        wait_started = 0.0
        waiting = False
        async with self._cond:
            try:
                while self.in_flight >= self.limit:
                    if not waiting:
                        waiting = True
                        self.queued += 1
                        wait_started = time.perf_counter()
                    await self._cond.wait()
            finally:
                if waiting:
                    self.queued = max(0, self.queued - 1)
                    self.wait_ms_total += (time.perf_counter() - wait_started) * 1000.0
                    self.wait_samples += 1
            self.in_flight += 1
            if self.in_flight > self.max_in_flight:
                self.max_in_flight = self.in_flight

    async def release(self, *, rate_limited: bool, succeeded: bool) -> None:
        # Update counters synchronously before any await so even double-cancellation
        # can never leak an in_flight slot and deadlock the endpoint gate.
        self.in_flight = max(0, self.in_flight - 1)
        now = time.monotonic()
        if rate_limited:
            self._success_streak = 0
            if now - self._last_decrease >= _DECREASE_COOLDOWN_SECONDS and self.limit > self.min_limit:
                old_limit = self.limit
                self.limit = max(self.min_limit, self.limit // 2)
                self._last_decrease = now
                self.throttled_total += 1
                self.last_event_at = time.time()
                _LOG.warning(
                    "AIMD 限流降级 endpoint=%s limit=%d->%d in_flight=%d queued=%d",
                    self.endpoint,
                    old_limit,
                    self.limit,
                    self.in_flight,
                    self.queued,
                )
                try:
                    from ..observability import emit_alert

                    emit_alert(
                        "llm_rate_limit_throttle",
                        f"AIMD limit {old_limit}->{self.limit} on {self.endpoint}",
                        key=self.endpoint,
                        severity="warning",
                        details={"endpoint": self.endpoint, "limit": self.limit, "queued": self.queued},
                    )
                except Exception:
                    pass
        elif succeeded:
            if self.limit < self.max_limit:
                self._success_streak += 1
                if self._success_streak >= _RECOVERY_SUCCESS_STREAK:
                    old_limit = self.limit
                    self.limit = min(self.max_limit, self.limit + 1)
                    self._success_streak = 0
                    self.recoveries_total += 1
                    self.last_event_at = time.time()
                    _LOG.info(
                        "AIMD 限流恢复 endpoint=%s limit=%d->%d in_flight=%d queued=%d",
                        self.endpoint,
                        old_limit,
                        self.limit,
                        self.in_flight,
                        self.queued,
                    )
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                async with self._cond:
                    self._cond.notify_all()
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled

    def snapshot(self) -> dict[str, object]:
        return {
            "endpoint": self.endpoint,
            "limit": self.limit,
            "max_limit": self.max_limit,
            "min_limit": self.min_limit,
            "in_flight": self.in_flight,
            "max_in_flight": self.max_in_flight,
            "queued": self.queued,
            "throttled_total": self.throttled_total,
            "recoveries_total": self.recoveries_total,
            "wait_samples": self.wait_samples,
            "avg_wait_ms": round(self.wait_ms_total / self.wait_samples, 3) if self.wait_samples else 0.0,
            "last_event_at": self.last_event_at or None,
        }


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
        endpoint_label = key.split("|", 1)[0] or "unknown"
        gate = _AdaptiveEndpointGate(limit, endpoint=endpoint_label)
        per_loop[(key, limit)] = gate
    return gate


def concurrency_stats() -> dict[str, object]:
    """Return aggregate and per-endpoint AIMD concurrency statistics for active loops."""
    endpoints: list[dict[str, object]] = []
    total_in_flight = 0
    total_queued = 0
    total_throttled = 0
    total_recoveries = 0
    for loop in list(_LOOP_GATES):
        per_loop = getattr(loop, "_codepulse_endpoint_gates", None)
        if not isinstance(per_loop, dict):
            continue
        for gate in list(per_loop.values()):
            snap = gate.snapshot()
            endpoints.append(snap)
            total_in_flight += int(snap["in_flight"])
            total_queued += int(snap["queued"])
            total_throttled += int(snap["throttled_total"])
            total_recoveries += int(snap["recoveries_total"])
    return {
        "gate_count": len(endpoints),
        "total_in_flight": total_in_flight,
        "total_queued": total_queued,
        "total_throttled": total_throttled,
        "total_recoveries": total_recoveries,
        "endpoints": endpoints,
    }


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
    for loop in list(_LOOP_GATES):
        per_loop = getattr(loop, "_codepulse_endpoint_gates", None)
        if isinstance(per_loop, dict):
            per_loop.clear()
    _LOOP_GATES.clear()
