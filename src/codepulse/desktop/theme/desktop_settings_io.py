"""Low-level QSettings transactional helpers and bounded appearance audit log."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys

from PySide6.QtCore import QSettings

from codepulse.userdirs import path as user_path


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
        return Path.home() / ".codepulse" / "logs" / f"appearance-{os.getpid()}.jsonl"
    return Path(filename).with_name(Path(filename).name + f".appearance-{os.getpid()}.jsonl")


def record_appearance_event(settings, event: str, **details) -> None:
    """Never turn a diagnostic write failure into a preference save failure."""
    try:
        target = audit_path(settings)
        target.parent.mkdir(parents=True, exist_ok=True)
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
