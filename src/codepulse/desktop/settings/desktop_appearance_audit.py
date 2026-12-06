"""Local, bounded diagnostics for appearance commits and rejected legacy values."""
from __future__ import annotations

from codepulse.desktop.theme.desktop_settings_io import (
    audit_path as audit_path,
    record_appearance_event as record_appearance_event,
)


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
