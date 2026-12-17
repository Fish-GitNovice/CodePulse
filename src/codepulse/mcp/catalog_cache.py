"""Persistent per-server MCP tool catalog cache keyed by project and config fingerprint."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from .. import userdirs
from ..config import MCPServerConfig
from .client import MCPToolInfo

_LOCK = threading.Lock()
_MAX_ENTRIES = 256
_DOC_CACHE: dict[str, tuple[int, int, dict[str, Any], dict[str, Any]]] = {}


def default_catalog_path() -> Path:
    return userdirs.path("cache") / "mcp_catalog.json"


def resolve_catalog_path(trust_path: Path | None = None, catalog_path: Path | None = None) -> Path:
    if catalog_path is not None:
        return catalog_path
    if trust_path is not None:
        return trust_path.with_name("mcp_catalog.json")
    return default_catalog_path()


def _entry_key(project_root: str, name: str, fingerprint: str) -> str:
    return f"{project_root}::{name}::{fingerprint}"


def _read_doc(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        st = path.stat()
    except OSError:
        _DOC_CACHE.pop(str(path), None)
        return {}, {}
    cache_key = str(path)
    cached = _DOC_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2]), dict(cached[3])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            entries = raw.get("entries")
            cooldowns = raw.get("cooldowns")
            e_map = dict(entries) if isinstance(entries, dict) else {}
            c_map = dict(cooldowns) if isinstance(cooldowns, dict) else {}
            _DOC_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, e_map, c_map)
            return dict(e_map), dict(c_map)
    except (OSError, ValueError, TypeError):
        pass
    return {}, {}


def _trim_records(records: dict[str, Any]) -> dict[str, Any]:
    if len(records) <= _MAX_ENTRIES:
        return records
    ordered = sorted(
        records.items(),
        key=lambda item: float(item[1].get("updated_at", 0.0)) if isinstance(item[1], dict) else 0.0,
        reverse=True,
    )
    return dict(ordered[:_MAX_ENTRIES])


def _write_doc(path: Path, entries: dict[str, Any], cooldowns: dict[str, Any]) -> None:
    entries = _trim_records(entries)
    cooldowns = _trim_records(cooldowns)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": 1, "entries": entries, "cooldowns": cooldowns}, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_catalog_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, path)
        _DOC_CACHE.pop(str(path), None)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_cached_tools(
    project_root: str | Path,
    config: MCPServerConfig,
    fingerprint: str,
    *,
    path: Path | None = None,
) -> tuple[MCPToolInfo, ...] | None:
    """Return cached tool metadata only when project, server name, and config fingerprint match."""
    target = path or default_catalog_path()
    root_key = str(Path(project_root).resolve())
    key = _entry_key(root_key, config.name, fingerprint)
    with _LOCK:
        entries, _ = _read_doc(target)
    record = entries.get(key)
    if not isinstance(record, dict) or not isinstance(record.get("tools"), list):
        return None
    parsed: list[MCPToolInfo] = []
    for raw in record["tools"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
            return None
        schema = raw.get("schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        parsed.append(
            MCPToolInfo(
                name=raw["name"],
                description=str(raw.get("description") or f"MCP tool {raw['name']}"),
                schema=schema,
                read_only=bool(raw.get("read_only", False)),
            )
        )
    return tuple(parsed)


def save_cached_tools(
    project_root: str | Path,
    config: MCPServerConfig,
    fingerprint: str,
    tools: Sequence[MCPToolInfo],
    *,
    path: Path | None = None,
) -> None:
    """Persist validated tools/list metadata atomically for future zero-process startup."""
    target = path or default_catalog_path()
    root_key = str(Path(project_root).resolve())
    key = _entry_key(root_key, config.name, fingerprint)
    serialized = [
        {
            "name": tool.name,
            "description": tool.description,
            "schema": tool.schema,
            "read_only": bool(tool.read_only),
        }
        for tool in tools
    ]
    with _LOCK:
        entries, cooldowns = _read_doc(target)
        entries[key] = {
            "name": config.name,
            "fingerprint": fingerprint,
            "updated_at": time.time(),
            "tools": serialized,
        }
        cooldowns.pop(key, None)
        try:
            _write_doc(target, entries, cooldowns)
        except OSError:
            pass


def load_server_cooldown(
    project_root: str | Path,
    config: MCPServerConfig,
    fingerprint: str,
    *,
    path: Path | None = None,
) -> str | None:
    """Return active persisted failure reason if server is in cross-restart cooldown."""
    target = path or default_catalog_path()
    root_key = str(Path(project_root).resolve())
    key = _entry_key(root_key, config.name, fingerprint)
    with _LOCK:
        entries, cooldowns = _read_doc(target)
        record = cooldowns.get(key)
        if not isinstance(record, dict):
            return None
        until = float(record.get("until", 0.0) or 0.0)
        if until <= time.time():
            cooldowns.pop(key, None)
            try:
                _write_doc(target, entries, cooldowns)
            except OSError:
                pass
            return None
        return str(record.get("reason") or "上次连接超时或失败，冷却跳过")


def record_server_failure(
    project_root: str | Path,
    config: MCPServerConfig,
    fingerprint: str,
    reason: str,
    *,
    base_cooldown: float,
    path: Path | None = None,
) -> None:
    """Persist exponential backoff cooldown so dead MCP servers stay skipped after restart."""
    if base_cooldown <= 0:
        return
    target = path or default_catalog_path()
    root_key = str(Path(project_root).resolve())
    key = _entry_key(root_key, config.name, fingerprint)
    with _LOCK:
        entries, cooldowns = _read_doc(target)
        prev = cooldowns.get(key)
        failures = int(prev.get("failures", 0)) + 1 if isinstance(prev, dict) else 1
        duration = min(1800.0, float(base_cooldown) * (2 ** min(failures - 1, 3)))
        now = time.time()
        cooldowns[key] = {
            "name": config.name,
            "fingerprint": fingerprint,
            "failures": failures,
            "reason": reason,
            "until": now + duration,
            "updated_at": now,
        }
        try:
            _write_doc(target, entries, cooldowns)
        except OSError:
            pass


def clear_server_cooldown(
    project_root: str | Path,
    config: MCPServerConfig,
    fingerprint: str,
    *,
    path: Path | None = None,
) -> None:
    """Remove persisted failure backoff after a successful connection."""
    target = path or default_catalog_path()
    root_key = str(Path(project_root).resolve())
    key = _entry_key(root_key, config.name, fingerprint)
    with _LOCK:
        entries, cooldowns = _read_doc(target)
        if key not in cooldowns:
            return
        cooldowns.pop(key, None)
        try:
            _write_doc(target, entries, cooldowns)
        except OSError:
            pass
