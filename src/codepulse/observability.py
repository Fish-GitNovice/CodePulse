"""Lightweight process metrics, Prometheus formatting, and opt-in alert webhook."""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from functools import lru_cache
import gc
import json
import logging
import math
import os
import statistics
import sys
import threading
import time
import urllib.request
from typing import Any

from .llm.concurrency import concurrency_stats
from .secret_guard import redact_json_value

_ALERT_LOCK = threading.Lock()
_ALERT_LAST_SENT: dict[tuple[str, str], float] = {}
_DEFAULT_COOLDOWN_SECONDS = 300.0
_STARTED_AT = time.monotonic()

_REQ_LOCK = threading.Lock()
_MAX_REQ_EVENTS = 1024
_DEFAULT_WINDOW_SECONDS = 300.0
# Each entry: (monotonic_ts, ok, is_timeout, http_status, elapsed_ms)
_REQ_EVENTS: deque[tuple[float, bool, bool, int | None, float]] = deque(maxlen=_MAX_REQ_EVENTS)


def record_request_outcome(
    *,
    ok: bool,
    elapsed_ms: float = 0.0,
    is_timeout: bool = False,
    http_status: int | None = None,
) -> None:
    """Record one model request outcome in a bounded in-memory sliding window."""
    ms = float(elapsed_ms) if isinstance(elapsed_ms, (int, float)) and math.isfinite(elapsed_ms) and elapsed_ms >= 0 else 0.0
    status = int(http_status) if isinstance(http_status, int) and not isinstance(http_status, bool) else None
    with _REQ_LOCK:
        _REQ_EVENTS.append((time.monotonic(), bool(ok), bool(is_timeout), status, ms))


def _percentiles(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"samples": 0, "p50": None, "p95": None, "p99": None}
    ordered = sorted(values)
    n = len(ordered)
    return {
        "samples": n,
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[math.ceil(n * 0.95) - 1], 3),
        "p99": round(ordered[math.ceil(n * 0.99) - 1], 3),
    }


def sliding_window_request_stats(*, window_seconds: float = _DEFAULT_WINDOW_SECONDS) -> dict[str, Any]:
    """Return error rate, timeout count, status breakdown, and p50/p95/p99 latency for the recent window."""
    cutoff = time.monotonic() - max(1.0, float(window_seconds))
    with _REQ_LOCK:
        items = [item for item in _REQ_EVENTS if item[0] >= cutoff]
    total = len(items)
    errors = sum(1 for item in items if not item[1])
    timeouts = sum(1 for item in items if not item[1] and item[2])
    by_status = dict(Counter(str(item[3]) for item in items if not item[1] and item[3] is not None))
    latencies = [item[4] for item in items if item[4] > 0.0]
    return {
        "window_seconds": window_seconds,
        "requests": total,
        "errors": errors,
        "timeouts": timeouts,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "errors_by_status": by_status,
        "latency_ms": _percentiles(latencies),
    }


def reset_request_window() -> None:
    """Clear in-memory sliding-window request telemetry (intended for tests)."""
    with _REQ_LOCK:
        _REQ_EVENTS.clear()


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    # ctypes caches pointer types. Defining the structure per sample would
    # retain a new class (and all its field descriptors) on every poll.
    class _ProcessMemoryCountersEx(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    @lru_cache(maxsize=1)
    def _process_kernel32():
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetProcessHandleCount.restype = wintypes.BOOL
        return kernel32

    @lru_cache(maxsize=1)
    def _process_memory_info():
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCountersEx),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        return psapi.GetProcessMemoryInfo


def open_handle_count() -> int | None:
    """Best-effort open OS handle / file descriptor count without required third-party deps."""
    if os.name == "nt":
        try:
            handle_count = wintypes.DWORD(0)
            kernel32 = _process_kernel32()
            if kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(handle_count)):
                return int(handle_count.value)
        except Exception:
            return None
        return None
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        try:
            if os.path.isdir(fd_dir):
                return len(os.listdir(fd_dir))
        except OSError:
            continue
    return None


def _windows_memory_counters() -> tuple[int, int] | None:
    """Return ``(working_set_bytes, private_bytes)`` on Windows with 64-bit safe ctypes."""
    if os.name != "nt":
        return None
    try:
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(counters)
        get_memory_info = _process_memory_info()
        if get_memory_info(_process_kernel32().GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize), int(counters.PrivateUsage)
    except Exception:
        return None
    return None


def process_private_bytes() -> int | None:
    """Best-effort committed private memory bytes (Windows PrivateUsage)."""
    pair = _windows_memory_counters()
    return pair[1] if pair is not None else None


def process_rss_bytes() -> int | None:
    """Best-effort resident memory (RSS) without mandatory external dependencies."""
    try:
        import psutil  # type: ignore[import-not-found]

        return int(psutil.Process().memory_info().rss)
    except Exception:
        pass
    pair = _windows_memory_counters()
    if pair is not None:
        return pair[0]
    try:
        import resource

        rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return rss if sys.platform == "darwin" else rss * 1024
    except Exception:
        return None


def runtime_metrics_snapshot(*, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Collect process, thread, GC, SQLite, sliding-window, and LLM AIMD concurrency metrics."""
    from .execution import sqlite_stats

    llm = concurrency_stats()
    payload: dict[str, Any] = {
        "uptime_s": round(max(0.0, time.monotonic() - _STARTED_AT), 3),
        "pid": os.getpid(),
        "thread_count": threading.active_count(),
        "rss_bytes": process_rss_bytes(),
        "private_bytes": process_private_bytes(),
        "open_handles": open_handle_count(),
        "gc_counts": list(gc.get_count()),
        "llm_concurrency": llm,
        "requests_window": sliding_window_request_stats(),
        "sqlite": sqlite_stats(),
    }
    if extra:
        payload.update(extra)
    return payload


def format_prometheus_metrics(snapshot: dict[str, Any]) -> str:
    """Render a minimal Prometheus text-exposition view of runtime metrics."""
    lines: list[str] = [
        "# TYPE codepulse_uptime_seconds gauge",
        f"codepulse_uptime_seconds {snapshot.get('uptime_s', 0)}",
        "# TYPE codepulse_threads gauge",
        f"codepulse_threads {snapshot.get('thread_count', 0)}",
    ]
    rss = snapshot.get("rss_bytes")
    if isinstance(rss, int) and rss >= 0:
        lines.extend([
            "# TYPE codepulse_process_rss_bytes gauge",
            f"codepulse_process_rss_bytes {rss}",
        ])
    priv = snapshot.get("private_bytes")
    if isinstance(priv, int) and priv >= 0:
        lines.extend([
            "# TYPE codepulse_process_private_bytes gauge",
            f"codepulse_process_private_bytes {priv}",
        ])
    handles = snapshot.get("open_handles")
    if isinstance(handles, int) and handles >= 0:
        lines.extend([
            "# TYPE codepulse_open_handles gauge",
            f"codepulse_open_handles {handles}",
        ])
    llm = snapshot.get("llm_concurrency") or {}
    for metric, key in (
        ("codepulse_llm_in_flight", "total_in_flight"),
        ("codepulse_llm_queued", "total_queued"),
        ("codepulse_llm_throttled_total", "total_throttled"),
        ("codepulse_llm_recoveries_total", "total_recoveries"),
    ):
        lines.extend([f"# TYPE {metric} gauge" if "total" not in metric else f"# TYPE {metric} counter",
                      f"{metric} {int(llm.get(key, 0) or 0)}"])
    window = snapshot.get("requests_window") or {}
    lines.extend([
        "# TYPE codepulse_request_window_error_rate gauge",
        f"codepulse_request_window_error_rate {float(window.get('error_rate', 0.0) or 0.0)}",
        "# TYPE codepulse_request_window_timeouts gauge",
        f"codepulse_request_window_timeouts {int(window.get('timeouts', 0) or 0)}",
    ])
    sqlite_info = snapshot.get("sqlite") or {}
    lines.extend([
        "# TYPE codepulse_sqlite_errors_total counter",
        f"codepulse_sqlite_errors_total {int(sqlite_info.get('errors_total', 0) or 0)}",
        "# TYPE codepulse_sqlite_lock_errors_total counter",
        f"codepulse_sqlite_lock_errors_total {int(sqlite_info.get('lock_errors_total', 0) or 0)}",
    ])
    for key in ("active_runs", "active_sessions", "max_active_turns", "runtime_pool_size"):
        val = snapshot.get(key)
        if isinstance(val, int):
            lines.extend([f"# TYPE codepulse_{key} gauge", f"codepulse_{key} {val}"])
    rejected = snapshot.get("rejected_turns_total")
    if isinstance(rejected, int):
        lines.extend([
            "# TYPE codepulse_rejected_turns_total counter",
            f"codepulse_rejected_turns_total {rejected}",
        ])
    tasks = snapshot.get("tasks")
    if isinstance(tasks, dict):
        for key in ("active_background", "queued_background", "active_inline", "done_queue_depth"):
            val = tasks.get(key)
            if isinstance(val, int):
                lines.extend([f"# TYPE codepulse_tasks_{key} gauge", f"codepulse_tasks_{key} {val}"])
    return "\n".join(lines) + "\n"


def _send_webhook(url: str, body: bytes) -> None:
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            resp.read(256)
    except Exception:
        logging.getLogger(__name__).warning("告警 Webhook 发送失败", exc_info=True)


def emit_alert(kind: str, message: str, *, key: str = "", severity: str = "error", details: dict[str, Any] | None = None) -> bool:
    """Opt-in deduplicated alert emitter controlled by ``CODEPULSE_ALERT_WEBHOOK_URL``.

    Returns True when an alert was dispatched (not suppressed by missing URL or cooldown).
    """
    url = os.environ.get("CODEPULSE_ALERT_WEBHOOK_URL", "").strip()
    if not url or not (url.startswith(("https://", "http://"))):
        return False
    try:
        cooldown = max(0.0, float(os.environ.get("CODEPULSE_ALERT_COOLDOWN_SECONDS", str(_DEFAULT_COOLDOWN_SECONDS))))
    except ValueError:
        cooldown = _DEFAULT_COOLDOWN_SECONDS
    dedup_key = (str(kind or "alert"), str(key or message[:120]))
    now = time.monotonic()
    with _ALERT_LOCK:
        last = _ALERT_LAST_SENT.get(dedup_key)
        if last is not None and now - last < cooldown:
            return False
        _ALERT_LAST_SENT[dedup_key] = now
    payload = redact_json_value({
        "time": time.time(),
        "kind": kind,
        "severity": severity,
        "message": str(message or "")[:512],
        "details": details or {},
    })
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    threading.Thread(target=_send_webhook, args=(url, encoded), daemon=True, name="codepulse-alert").start()
    return True


async def measure_event_loop_lag_ms() -> float:
    """Quick 10ms-sleep drift probe to expose event-loop starvation."""
    started = time.perf_counter()
    await asyncio.sleep(0.01)
    return round(max(0.0, (time.perf_counter() - started - 0.01) * 1000.0), 3)


def reset_alert_state() -> None:
    """Clear alert deduplication cache (intended for tests)."""
    with _ALERT_LOCK:
        _ALERT_LAST_SENT.clear()
