"""Lightweight cross-process session execution lease shared by Qt Desktop and Web server.

Both Desktop (Qt) and Web (``codepulse.server``) share ``sessions.CLIENT_DESKTOP``.
The lease metadata file (``run.lease``) lives inside the session directory so
``delete_session`` removes it automatically; mutual exclusion across processes
is serialized through ``codepulse.mutations.file_lock`` (stored in temp dir so
Windows never hits WinError 32 on active-handle deletion).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

from .. import sessions
from ..background_registry import _pid_alive, _process_started
from ..mutations import atomic_write, file_lock, win_long_path

_LOG = logging.getLogger(__name__)
LEASE_FILE_NAME = "run.lease"
_START_TOLERANCE_SECONDS = 2.0
_UNLINK_RETRIES = 3
_UNLINK_RETRY_DELAY = 0.02
_PROCESS_LEASES_LOCK = threading.Lock()
_PROCESS_LEASES: dict[str, dict[str, LeaseInfo]] = {}


@dataclass(frozen=True)
class LeaseInfo:
    pid: int
    started_at: float | None
    client: str
    run_id: str
    acquired_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "started_at": self.started_at,
            "client": self.client,
            "run_id": self.run_id,
            "acquired_at": self.acquired_at,
        }

    def public_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "client": self.client,
            "run_id": self.run_id,
            "acquired_at": self.acquired_at,
        }


class SessionLeaseBusy(RuntimeError):
    """Raised when another live process currently owns the session execution lease."""

    def __init__(self, holder: LeaseInfo) -> None:
        self.holder = holder
        super().__init__(
            f"该会话正在另一客户端（{holder.client}, pid={holder.pid}）运行中，当前只读"
        )


def _lease_path(project: Path | str, session_id: str) -> Path:
    return sessions.get_session_file_path(str(project), session_id).parent / LEASE_FILE_NAME


def _read_lease(path: Path) -> LeaseInfo | None:
    io_path = win_long_path(path)
    if not io_path.is_file():
        return None
    try:
        raw = json.loads(io_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        pid = int(raw.get("pid") or 0)
        acquired_at = float(raw.get("acquired_at") or 0.0)
    except (TypeError, ValueError):
        return None
    raw_started = raw.get("started_at")
    started_at: float | None
    if raw_started is None:
        started_at = None
    else:
        try:
            started_at = float(raw_started)
        except (TypeError, ValueError):
            started_at = None
    return LeaseInfo(
        pid=pid,
        started_at=started_at,
        client=str(raw.get("client") or "unknown"),
        run_id=str(raw.get("run_id") or ""),
        acquired_at=acquired_at,
    )


def _is_holder_alive(holder: LeaseInfo) -> bool:
    if holder.pid <= 0:
        return False
    if not _pid_alive(holder.pid):
        return False
    if holder.started_at is not None:
        live_started = _process_started(holder.pid)
        if live_started is not None and abs(live_started - holder.started_at) > _START_TOLERANCE_SECONDS:
            return False
    return True


def inspect_session_lease(project: Path | str, session_id: str) -> LeaseInfo | None:
    """Return the active cross-process holder for ``(project, session_id)``, if alive."""
    if not session_id:
        return None
    try:
        path = _lease_path(project, session_id)
    except ValueError:
        return None
    holder = _read_lease(path)
    if holder is None:
        return None
    return holder if _is_holder_alive(holder) else None


def active_project_lease_count(project: Path | str) -> int:
    """Count active in-process session leases owned under ``project`` (for runtime pool refcounting)."""
    try:
        sessions_root = os.path.normcase(os.path.abspath(str(sessions.sessions_dir(str(project)))))
    except (OSError, ValueError):
        return 0
    prefix = sessions_root.rstrip("\\/") + os.sep
    with _PROCESS_LEASES_LOCK:
        total = 0
        for key, holders in _PROCESS_LEASES.items():
            if key.startswith(prefix) or key == sessions_root:
                total += len(holders)
        return total


class SessionLease:
    """Owned execution lease token for one active session turn."""

    def __init__(self, path: Path, info: LeaseInfo) -> None:
        self.path = path
        self.info = info
        self._released = False

    @classmethod
    def acquire(
        cls,
        project: Path | str,
        session_id: str,
        *,
        client: str,
        run_id: str,
        allow_same_process: bool = False,
    ) -> SessionLease:
        """Acquire or reclaim a stale session lease; raises ``SessionLeaseBusy`` on live conflict."""
        path = _lease_path(project, session_id)
        my_pid = os.getpid()
        my_started = _process_started(my_pid)
        with file_lock(path):
            existing = _read_lease(path)
            if existing is not None and _is_holder_alive(existing):
                same_proc = existing.pid == my_pid and (
                    existing.started_at is None
                    or my_started is None
                    or abs(existing.started_at - my_started) <= _START_TOLERANCE_SECONDS
                )
                if not (allow_same_process and same_proc):
                    if not (existing.pid == my_pid and existing.run_id == run_id):
                        raise SessionLeaseBusy(existing)
            info = LeaseInfo(
                pid=my_pid,
                started_at=my_started,
                client=client,
                run_id=run_id,
                acquired_at=time.time(),
            )
            win_long_path(path.parent).mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps(info.to_dict(), ensure_ascii=False))
            key = os.path.normcase(os.path.abspath(str(path)))
            with _PROCESS_LEASES_LOCK:
                _PROCESS_LEASES.setdefault(key, {})[run_id] = info
            return cls(path, info)

    def release(self) -> None:
        """Release the lease only if this exact ``(pid, run_id)`` still owns it."""
        if self._released:
            return
        self._released = True
        key = os.path.normcase(os.path.abspath(str(self.path)))
        try:
            with file_lock(self.path):
                with _PROCESS_LEASES_LOCK:
                    active = _PROCESS_LEASES.get(key)
                    if active is not None:
                        active.pop(self.info.run_id, None)
                        remaining = list(active.values())
                        if not remaining:
                            _PROCESS_LEASES.pop(key, None)
                    else:
                        remaining = []
                existing = _read_lease(self.path)
                if existing is not None and existing.pid == self.info.pid and existing.run_id == self.info.run_id:
                    if remaining:
                        atomic_write(self.path, json.dumps(remaining[-1].to_dict(), ensure_ascii=False))
                    else:
                        target = win_long_path(self.path)
                        last_exc: OSError | None = None
                        for attempt in range(_UNLINK_RETRIES):
                            try:
                                target.unlink(missing_ok=True)
                                last_exc = None
                                break
                            except OSError as exc:
                                last_exc = exc
                                if attempt + 1 < _UNLINK_RETRIES:
                                    time.sleep(_UNLINK_RETRY_DELAY)
                        if last_exc is not None:
                            _LOG.warning("释放会话租约文件失败 (%s): %s", self.path, last_exc)
        except OSError as exc:
            _LOG.warning("释放会话租约锁失败 (%s): %s", self.path, exc)
