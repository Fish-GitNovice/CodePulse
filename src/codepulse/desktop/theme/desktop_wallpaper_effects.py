"""An optional visual layer; canonical wallpaper and theme settings stay intact."""
from __future__ import annotations

from codepulse.desktop.theme.desktop_wallpaper_reveal import REVEAL_POSTER, WALLPAPER_FRAMING


def effective_background(window, stored):
    from codepulse.desktop.theme.desktop_backdrop import is_lightweight_mode

    if is_lightweight_mode(window) or not getattr(window, "_wallpaper_effects_active", False):
        return stored
    return {**stored, "background_image_path": str(REVEAL_POSTER),
            "background_image_name": "赛博鲸鱼娘 · 动态壁纸", **WALLPAPER_FRAMING}


def sync_wallpaper_effects(window):
    from codepulse.desktop.theme.desktop_backdrop import is_lightweight_mode
    from codepulse.desktop.theme.desktop_background_state import apply_saved_background
    from codepulse.desktop.theme import desktop_theme as theme

    if is_lightweight_mode(window):
        window._wallpaper_effects_active = False
        theme.set_animation_theme(False)
        return
    enabled = bool(getattr(window.preferences, "wallpaper_effects_enabled", False))
    changed = enabled != getattr(window, "_wallpaper_effects_active", False)
    window._wallpaper_effects_active = enabled
    toggle = getattr(window, "theme_toggle", None)
    if toggle is not None:
        toggle.setVisible(not enabled)
    if theme.set_animation_theme(enabled):
        window.apply_theme(window.preferences.theme)
    if changed:
        apply_saved_background(window)
        if not hasattr(window, "_effects_original_radius"):
            window._effects_original_radius = window.composer.radius
        window.composer.radius = 14 if enabled else window._effects_original_radius
        window._layout_stage()
    motion = getattr(window, "_wallpaper_motion", None)
    if enabled and motion is None:
        from codepulse.desktop.theme.desktop_wallpaper_motion import WallpaperMotion
        window._wallpaper_motion = WallpaperMotion(window)
    elif motion is not None:
        motion.sync_source()
    if not enabled:
        reveal = getattr(window, "_wallpaper_reveal", None)
        if reveal is not None:
            reveal._complete()
    if changed:
        window.update()
        window._refresh_background_surfaces()
        window.composer.update()
        sidebar = getattr(window, "navigation_sidebar", None)
        if sidebar is not None:
            from PySide6.QtWidgets import QWidget
            for child in sidebar.findChildren(QWidget):
                child.update()
