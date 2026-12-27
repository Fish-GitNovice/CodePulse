"""Low-level QSettings transactional helpers and bounded appearance audit log."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time

from PySide6.QtCore import QSettings

from codepulse.userdirs import path as user_path

MAX_APPEARANCE_LOG_FILES = 20
MAX_APPEARANCE_LOG_AGE_DAYS = 14.0
_APPEARANCE_LOG_RE = re.compile(r"(?:^|\.)appearance-\d+(?:\.previous)?\.jsonl$")
_PRUNE_LOCK = threading.Lock()
_PRUNED_DIRS: set[str] = set()


def desktop_settings_path() -> Path:
    return user_path("desktop.ini")


def sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法读取或保存桌面设置（{reason}）")


def settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status."""
    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def audit_path(settings) -> Path:
    filename = settings.fileName()
    if filename.startswith("\\HKEY_") or Path(filename).resolve() == desktop_settings_path().resolve():
        return user_path("logs") / f"appearance-{os.getpid()}.jsonl"
    return Path(filename).with_name(Path(filename).name + f".appearance-{os.getpid()}.jsonl")


def prune_appearance_logs(
    directory: Path,
    *,
    max_files: int = MAX_APPEARANCE_LOG_FILES,
    max_age_days: float = MAX_APPEARANCE_LOG_AGE_DAYS,
    now: float | None = None,
    keep_path: Path | None = None,
) -> int:
    """Bound per-PID appearance audit files by age and count; returns number removed."""
    if not directory.is_dir():
        return 0
    current = time.time() if now is None else float(now)
    cutoff = current - max(0.0, float(max_age_days)) * 86400.0
    keep_name = keep_path.name if keep_path is not None else f"appearance-{os.getpid()}.jsonl"
    candidates: list[tuple[float, Path]] = []
    removed = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not _APPEARANCE_LOG_RE.search(entry.name):
                    continue
                if entry.name == keep_name:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                path = Path(entry.path)
                if mtime < cutoff:
                    try:
                        path.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        pass
                else:
                    candidates.append((mtime, path))
    except OSError:
        return removed
    limit = max(0, int(max_files))
    if len(candidates) > limit:
        candidates.sort(key=lambda item: item[0])
        for _, stale in candidates[: len(candidates) - limit]:
            try:
                stale.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _prune_once(directory: Path, *, keep_path: Path | None = None) -> None:
    key = os.path.normcase(str(directory.resolve())) if directory.exists() else ""
    if not key:
        return
    with _PRUNE_LOCK:
        if key in _PRUNED_DIRS:
            return
        _PRUNED_DIRS.add(key)
    prune_appearance_logs(directory, keep_path=keep_path)


def record_appearance_event(settings, event: str, **details) -> None:
    """Never turn a diagnostic write failure into a preference save failure."""
    try:
        target = audit_path(settings)
        target.parent.mkdir(parents=True, exist_ok=True)
        _prune_once(target.parent, keep_path=target)
        if target.exists() and target.stat().st_size >= 1024 * 1024:
            target.replace(target.with_suffix(".previous.jsonl"))
        record = {
            "time": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "executable": sys.executable,
            "store": settings.fileName(),
            "event": event,
            **details,
        }
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        logging.getLogger(__name__).warning("无法写入外观保存记录", exc_info=True)
