"""Isolated optional heavy visual shell (boot sequence, video wallpaper, circular reveal).

Core chat, workspace, and theme layers interact with this facade rather than
coupling directly to visual theme plugin internals.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from PySide6.QtGui import QPixmap

from codepulse.desktop.plugins.registry import list_visual_theme_plugins
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_backdrop import (
    LIGHTWEIGHT_SHELL_ENV as LIGHTWEIGHT_SHELL_ENV,
    LIGHTWEIGHT_SHELL_KEY as LIGHTWEIGHT_SHELL_KEY,
    is_lightweight_mode as is_lightweight_shell,
    parse_bool_flag,
)

log = logging.getLogger(__name__)


def create_startup_shell(settings: Any = None):
    """Build the startup splash; lightweight mode or missing plugins return SplashScreen."""
    from codepulse.desktop.shell.desktop_splash import SplashScreen

    if is_lightweight_shell(settings=settings):
        return SplashScreen()
    for plugin in list_visual_theme_plugins():
        try:
            splash = plugin.create_boot_splash(settings)
        except Exception:  # noqa: BLE001
            log.warning("视觉主题插件 %s 创建启动画面失败，已回退默认启动卡", plugin.key, exc_info=True)
            continue
        if splash is not None:
            return splash
    return SplashScreen()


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


def effective_background(window: Any, stored: dict[str, Any]) -> dict[str, Any]:
    """Allow active visual theme plugins to provide an effective wallpaper override."""
    if is_lightweight_shell(host=window):
        return stored
    state = stored
    for plugin in list_visual_theme_plugins():
        try:
            updated = plugin.effective_background(window, state)
        except Exception:  # noqa: BLE001
            log.warning("视觉主题插件 %s 解析背景失败", plugin.key, exc_info=True)
            continue
        if isinstance(updated, dict):
            state = updated
    return state


def paint_background_shade(window: Any, painter: Any, bounds: Any) -> bool:
    """Delegate background shading/grading to the active visual theme plugin."""
    if is_lightweight_shell(host=window):
        return False
    for plugin in list_visual_theme_plugins():
        try:
            if plugin.paint_background_shade(window, painter, bounds):
                return True
        except Exception:  # noqa: BLE001
            log.warning("视觉主题插件 %s 绘制背景调色失败", plugin.key, exc_info=True)
    return False


def teardown_visual_effects(window: Any) -> None:
    """Stop and release active dynamic wallpaper / reveal / backdrop caches."""
    for plugin in list_visual_theme_plugins():
        try:
            plugin.teardown_window(window)
        except Exception:  # noqa: BLE001
            log.warning("视觉主题插件 %s 清理窗口资源失败", plugin.key, exc_info=True)
    window._wallpaper_effects_active = False
    theme.set_animation_theme(False)
    motion = getattr(window, "_wallpaper_motion", None)
    if motion is not None:
        for method_name in ("stop", "close", "deleteLater"):
            method = getattr(motion, method_name, None)
            if callable(method):
                try:
                    method()
                except RuntimeError:
                    pass
                if method_name in ("close", "deleteLater"):
                    break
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
            try:
                finish(drain_pending=not getattr(window, "_closing", False), animate_pending=False)
            except TypeError:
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
    """Sync optional wallpaper effects, or cleanly bypass them when disabled/uninstalled."""
    if is_lightweight_shell(host=window):
        teardown_visual_effects(window)
        transcript = getattr(window, "transcript", None)
        if transcript is not None:
            transcript.viewport().invalidate_ground()
        window.update()
        return
    from codepulse.desktop.plugins.registry import sync_active_theme_overlay

    active_manifest_theme = sync_active_theme_overlay(window)
    if active_manifest_theme is not None:
        try:
            active_manifest_theme.sync_window(window)
            from codepulse.desktop.theme.desktop_background_state import apply_saved_background

            apply_saved_background(window)
        except Exception:  # noqa: BLE001
            log.warning("声明式主题插件 %s 同步窗口失败", active_manifest_theme.key, exc_info=True)
        return
    plugins = list_visual_theme_plugins()
    if not plugins:
        window._wallpaper_effects_active = False
        if theme.set_animation_theme(False) and hasattr(window, "apply_theme"):
            window.apply_theme(window.preferences.theme)
        return
    for plugin in plugins:
        try:
            plugin.sync_window(window)
        except Exception:  # noqa: BLE001
            log.warning("视觉主题插件 %s 同步窗口特效失败", plugin.key, exc_info=True)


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


def _register_theme_hooks() -> None:
    from codepulse.desktop.theme.desktop_background_state import register_effective_background_hook
    from codepulse.desktop.theme.desktop_wallpaper_host import register_background_shade_hook

    register_effective_background_hook(effective_background)
    register_background_shade_hook(paint_background_shade)


_register_theme_hooks()
