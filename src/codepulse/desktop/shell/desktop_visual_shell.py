"""Isolated optional heavy visual shell (boot sequence, video wallpaper, circular reveal).

Core chat, workspace, and theme layers interact with this facade rather than
coupling directly to WallpaperMotion, BootSequence, or ThemeReveal internals.
"""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtGui import QPixmap

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_backdrop import (
    LIGHTWEIGHT_SHELL_ENV as LIGHTWEIGHT_SHELL_ENV,
    LIGHTWEIGHT_SHELL_KEY as LIGHTWEIGHT_SHELL_KEY,
    is_lightweight_mode as is_lightweight_shell,
    parse_bool_flag,
)


def create_startup_shell(settings: Any = None):
    """Build the startup splash; lightweight mode returns the minimal SplashScreen directly."""
    if is_lightweight_shell(settings=settings):
        from codepulse.desktop.shell.desktop_splash import SplashScreen

        return SplashScreen()
    from codepulse.desktop.shell.desktop_boot_animation import create_boot_splash

    return create_boot_splash(settings)


def should_prewarm_webengine(settings: Any = None) -> bool:
    """Keep Chromium completely lazy at startup in lightweight mode or when opted out."""
    if is_lightweight_shell(settings=settings):
        return False
    lazy_flag = parse_bool_flag(os.getenv("CODEPULSE_LAZY_WEBENGINE"))
    if lazy_flag is True:
        return False
    return True


def should_load_background(window: Any) -> bool:
    return not is_lightweight_shell(host=window)


def should_apply_acrylic(window: Any) -> bool:
    return not is_lightweight_shell(host=window) and bool(getattr(window, "acrylic_enabled", False))


def teardown_visual_effects(window: Any) -> None:
    """Stop and release active dynamic wallpaper / reveal / backdrop caches."""
    window._wallpaper_effects_active = False
    theme.set_animation_theme(False)
    motion = getattr(window, "_wallpaper_motion", None)
    if motion is not None:
        stop = getattr(motion, "close", None) or getattr(motion, "deleteLater", None)
        if callable(stop):
            try:
                stop()
            except RuntimeError:
                pass
        player = getattr(motion, "_player", None)
        if player is not None:
            try:
                player.stop()
            except RuntimeError:
                pass
        window._wallpaper_motion = None
    reveal = getattr(window, "_wallpaper_reveal", None)
    if reveal is not None:
        complete = getattr(reveal, "_complete", None)
        if callable(complete):
            complete()
        window._wallpaper_reveal = None
    theme_reveal = getattr(window, "_theme_reveal", None)
    if theme_reveal is not None:
        finish = getattr(theme_reveal, "finish", None)
        if callable(finish):
            finish()
        window._theme_reveal = None
    if hasattr(window, "_background_pixmap"):
        window._background_pixmap = QPixmap()
    if hasattr(window, "_background_scaled"):
        window._background_scaled = QPixmap()
    if hasattr(window, "_glass_background_scaled"):
        window._glass_background_scaled = QPixmap()
    if hasattr(window, "_background_prev"):
        window._background_prev = QPixmap()
    window._background_cache_key = None
    window._background_tint_sample = None
    window._background_fade_start = 0.0
    toggle = getattr(window, "theme_toggle", None)
    if toggle is not None:
        toggle.setVisible(True)
    if hasattr(window, "_effects_original_radius") and getattr(window, "composer", None) is not None:
        window.composer.radius = window._effects_original_radius


def sync_visual_effects(window: Any) -> None:
    """Sync optional wallpaper effects, or cleanly bypass them in lightweight mode."""
    if is_lightweight_shell(host=window):
        teardown_visual_effects(window)
        transcript = getattr(window, "transcript", None)
        if transcript is not None:
            transcript.viewport().invalidate_ground()
        window.update()
        return
    from codepulse.desktop.theme.desktop_wallpaper_effects import sync_wallpaper_effects

    sync_wallpaper_effects(window)


def set_lightweight_shell(window: Any, enabled: bool, *, persist: bool = True) -> None:
    """Switch lightweight performance shell mode on/off at runtime."""
    flag = bool(enabled)
    window._lightweight_shell = flag
    if persist:
        settings = getattr(window, "_settings", None)
        if settings is not None:
            from codepulse.desktop.theme.desktop_settings_io import settings_for_write, sync_settings

            writer = settings_for_write(settings)
            writer.setValue(LIGHTWEIGHT_SHELL_KEY, flag)
            sync_settings(writer)
    if flag:
        teardown_visual_effects(window)
    else:
        bg_path = getattr(window, "background_image_path", "")
        if bg_path and hasattr(window, "_read_background"):
            window._background_pixmap = window._read_background(bg_path, quiet=True)
        sync_visual_effects(window)
    refresh = getattr(window, "_refresh_background_surfaces", None)
    if callable(refresh):
        refresh()
    transcript = getattr(window, "transcript", None)
    if transcript is not None:
        transcript._update_edge_fade()
    window.update()
