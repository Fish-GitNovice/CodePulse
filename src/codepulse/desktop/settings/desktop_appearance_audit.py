"""Local, bounded diagnostics for appearance commits and rejected legacy values."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys


def audit_path(settings) -> Path:
    from codepulse.desktop.settings.desktop_settings import settings_path
    filename = settings.fileName()
    if filename.startswith("\\HKEY_") or Path(filename).resolve() == settings_path().resolve():
        return Path.home() / ".codepulse" / "logs" / f"appearance-{os.getpid()}.jsonl"
    return Path(filename).with_name(Path(filename).name + f".appearance-{os.getpid()}.jsonl")


def record_appearance_event(settings, event: str, **details) -> None:
    """Never turn a diagnostic write failure into a preference save failure.

    Callers pass only appearance fields: no conversations, credentials or model
    configuration. Each process owns its log, avoiding cross-process rotation.
    """
    try:
        target = audit_path(settings)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size >= 1024 * 1024:
            target.replace(target.with_suffix(".previous.jsonl"))
        record = {
            "time": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(),
            "executable": sys.executable, "store": settings.fileName(),
            "event": event, **details,
        }
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        logging.getLogger(__name__).warning("无法写入外观保存记录", exc_info=True)


def ignored_legacy_values(settings) -> dict:
    from codepulse.desktop.theme.desktop_background_state import BACKGROUND_IMAGE_COMMIT_KEY
    from codepulse.desktop.shell.desktop_panels import THEME_COMMIT_KEY, committed_theme

    conflicts = {}
    for old, committed in (("preferences/theme", THEME_COMMIT_KEY),
                           ("background_image", BACKGROUND_IMAGE_COMMIT_KEY)):
        if not settings.contains(committed):
            continue
        chosen = settings.value(committed)
        if old == "preferences/theme" and chosen != committed_theme(settings):
            continue
        legacy = settings.value(old, "")
        if legacy != chosen:
            conflicts[old] = {"ignored": legacy, "effective": chosen}
    return conflicts
