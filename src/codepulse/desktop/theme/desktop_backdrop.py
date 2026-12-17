"""Pure backdrop descriptor separating chat/workspace rendering from wallpaper internals."""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtGui import QPixmap

from codepulse.desktop.theme import desktop_theme as theme

LIGHTWEIGHT_SHELL_ENV = "CODEPULSE_LIGHTWEIGHT_SHELL"
LIGHTWEIGHT_SHELL_KEY = "preferences/lightweight_shell"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def parse_bool_flag(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


def is_lightweight_mode(host: Any = None, settings: Any = None) -> bool:
    """Return True when the heavy visual shell (video wallpaper, reveal, acrylic) is bypassed."""
    use_host_settings = False
    if host is not None:
        explicit = getattr(host, "_lightweight_shell", None)
        if isinstance(explicit, bool):
            return explicit
        if settings is None:
            settings = getattr(host, "_settings", None)
            use_host_settings = settings is not None
    env_raw = os.environ.get(LIGHTWEIGHT_SHELL_ENV)
    if env_raw is not None:
        env_flag = parse_bool_flag(env_raw)
        if env_flag is not None:
            return env_flag
    if settings is not None:
        if use_host_settings:
            cached = getattr(host, "_lightweight_settings_cache", None)
            if cached is not None and cached[0] == id(settings):
                return cached[1]
        try:
            stored = parse_bool_flag(settings.value(LIGHTWEIGHT_SHELL_KEY, None))
        except (AttributeError, RuntimeError):
            stored = None
        result = bool(stored) if stored is not None else False
        if use_host_settings:
            try:
                host._lightweight_settings_cache = (id(settings), result)
            except (AttributeError, RuntimeError):
                pass
        return result
    return False


def has_wallpaper_pixmap(host: Any) -> bool:
    if host is None or is_lightweight_mode(host):
        return False
    for attr in ("_background_pixmap", "_background_scaled"):
        bg = getattr(host, attr, None)
        if isinstance(bg, QPixmap) and not bg.isNull():
            return True
    return False


def is_solid_backdrop(host: Any) -> bool:
    return not has_wallpaper_pixmap(host)


def backdrop_signature(host: Any) -> tuple:
    """Stable cache key for viewport ground without exposing wallpaper internals to chat/."""
    if is_lightweight_mode(host):
        return (theme.current(), "lightweight")
    if not has_wallpaper_pixmap(host):
        return (theme.current(), "solid")
    bg = getattr(host, "_background_pixmap", None)
    prefs = getattr(host, "_appearance_preferences", None) or getattr(host, "preferences", None)
    opacity = getattr(prefs, "glass_opacity", 40) if prefs is not None else 40
    return (
        theme.current(),
        "wallpaper",
        bg.cacheKey() if bg is not None else 0,
        getattr(host, "_background_cache_key", None),
        bool(getattr(host, "_wallpaper_effects_active", False)),
        opacity,
    )
