"""A shared desktop profile with an explicit file path in every launch context."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile

from PySide6.QtCore import QSettings

from codepulse.team.mailbox import file_lock
from codepulse.userdirs import path as user_path


def settings_path() -> Path:
    # 走 userdirs 而不是直接拼 ~/.codepulse：测试与诊断脚本用 CODEPULSE_HOME
    # 重定向整个用户目录时，桌面设置必须跟着走，否则会写进用户真实的 desktop.ini。
    return user_path("desktop.ini")


def _checked(settings):
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise OSError(f"无法读取或保存桌面设置：{settings.fileName()}（{settings.status().name}）")
    return settings


def open_desktop_settings(path=None, *, legacy=None, settings_factory=QSettings):
    """Migrate once, then never consult the process-dependent registry again.

    Publish the complete migration atomically under a process lock. Existing
    profiles are authoritative even when another launch context's old registry
    contains different values. An unreadable profile is reported, not replaced
    with defaults or with that older registry snapshot.
    """
    target = Path(path) if path is not None else settings_path()
    target = target.expanduser().resolve()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(target.with_name(target.name + ".migration.lock")):
            if not target.exists():
                source = legacy if legacy is not None else settings_factory("CodePulse", "Desktop")
                source.sync()
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=target.parent, prefix="desktop-migrate-",
                                                     suffix=".ini", delete=False) as stream:
                        temporary = Path(stream.name)
                    writer = settings_factory(str(temporary), QSettings.Format.IniFormat)
                    writer.setFallbacksEnabled(False)
                    for key in source.allKeys():
                        writer.setValue(key, source.value(key))
                    writer.setValue("storage/version", 1)
                    writer.setValue("storage/migrated_from", source.fileName())
                    writer.setValue("storage/migrated_at", datetime.now(timezone.utc).isoformat())
                    _checked(writer)
                    del writer
                    os.replace(temporary, target)
                    temporary = None
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
    settings = settings_factory(str(target), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    return _checked(settings)


def profile_stamp(settings) -> tuple | None:
    """A cheap identity for the profile file's current on-disk state.

    Two ints (mtime_ns, size) are enough to tell "someone else wrote since I
    last looked". Returns None when the file cannot be stat'd, which callers
    treat as "unknown — proceed", never as "changed".
    """
    try:
        stat = Path(settings.fileName()).stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def overwritten_by_another_process(settings, stamp: tuple | None) -> bool:
    """True when the profile changed on disk since ``stamp`` was taken.

    The multi-window failure mode: two windows both hold a snapshot in memory;
    the one closed last writes its stale copy and undoes the other's change.
    Callers that only *restore* convenience state (window geometry, last-viewed
    project) should skip their write in that case and keep the newer values.
    """
    if stamp is None:
        return False
    current = profile_stamp(settings)
    if current is None:
        return False
    return current != stamp

