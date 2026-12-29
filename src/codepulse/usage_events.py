"""Durable, content-free usage records, independent of diagnostic trace retention."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from .mutations import file_lock, win_long_path
from .safe_paths import is_link

LEDGER = "usage-events.jsonl"
TRACES = ("requests.jsonl.prev", "requests.jsonl")


def missing_usage(usage: tuple[int, int, int, int], raw_input: int, output: int) -> tuple[int, int]:
    """Reconcile like-for-like request counters, never add the whole snapshot twice.

    The last two desktop counters describe the last step's cache, not lifetime totals.
    Requests can include the cache in input or report it separately, so compare the
    original counters before normalizing. Ignore a stale/inconsistent snapshot.
    """
    if usage[0] < raw_input or usage[1] < output:
        return 0, 0
    return usage[0] - raw_input, usage[1] - output


_FIELDS = (
    "event", "time", "model", "provider", "response_model", "usage_available", "input_tokens",
    "output_tokens", "cache_read", "cache_write", "input_includes_cache", "reasoning_tokens",
    "purpose", "request_id", "elapsed_ms", "http_status", "error_type", "error_code", "is_timeout",
)


def _line(record: dict, event_id: str) -> str:
    row = {k: record[k] for k in _FIELDS if k in record and isinstance(record[k], (int, float, str, bool))}
    return json.dumps(dict(row, usage_id=event_id), ensure_ascii=False, separators=(",", ":")) + "\n"


def _append(path: Path, lines: str) -> None:
    io_path = win_long_path(path)
    with file_lock(path):
        if is_link(io_path) or (io_path.exists() and io_path.stat().st_nlink != 1):
            raise OSError("无效的用量记录路径")
        with io_path.open("a", encoding="utf-8") as out:
            out.write(lines)


def record_usage(trace: Path, record: dict) -> None:
    event_id = uuid4().hex
    _append(trace.with_name(LEDGER), _line(record, event_id))
    record["usage_id"] = event_id


def event_identity(record: dict, line: str, index: int) -> str:
    event_id = record.get("usage_id")
    if isinstance(event_id, str) and event_id:
        return event_id
    raw = line.rstrip("\r\n").encode("utf-8")
    return f"legacy-{index}-" + hashlib.sha256(raw).hexdigest()


def retire_trace(path: Path) -> None:
    """Migrate pre-ledger rows before deletion. Retried migrations have stable IDs."""
    io_path = win_long_path(path)
    if path.name in TRACES and io_path.is_file():
        pending = []
        with io_path.open(encoding="utf-8", errors="ignore") as src:
            for index, line in enumerate(src):
                if '"response"' not in line and '"request_error"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(row, dict) and row.get("event") in ("response", "request_error")
                        and not row.get("usage_id")):
                    pending.append(_line(row, event_identity(row, line, index)))
        if pending:
            _append(path.with_name(LEDGER), "".join(pending))
    io_path.unlink(missing_ok=True)
