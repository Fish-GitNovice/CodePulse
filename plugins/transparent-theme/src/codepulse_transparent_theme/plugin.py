"""TransparentThemePlugin implementing CodePulse's VisualThemePlugin contract."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from codepulse.desktop.plugins.contracts import ThemePaletteOverlay


class TransparentThemePlugin:
    """Dynamic wallpaper, blue-glass palette overlay, and reveal boot animation."""

    key = "transparent-theme"
    title = "透明主题"
    description = "动态壁纸、玻璃质感与启动动画。"
    action = "配置主题"
    category = "外观与体验"

    def is_enabled(self, window: Any) -> bool:
        prefs = getattr(window, "preferences", None)
        return bool(getattr(prefs, "wallpaper_effects_enabled", False))

    def set_enabled(self, window: Any, enabled: bool) -> bool:
        window._apply_settings(
            replace(window.preferences, wallpaper_effects_enabled=bool(enabled)),
            changed_fields={"wallpaper_effects_enabled"},
            announce=False,
        )
        return bool(window.preferences.wallpaper_effects_enabled) == bool(enabled)

    def build_config_page(self, builder: Any) -> Any:
        from codepulse_transparent_theme.config_page import build_transparent_page

        return build_transparent_page(builder)

    def palette_overlay(self) -> ThemePaletteOverlay:
        from codepulse_transparent_theme.palette import TRANSPARENT_OVERLAY

        return TRANSPARENT_OVERLAY

    def create_boot_splash(self, settings: Any) -> Any:
        # Fast path: skip importing QtMultimedia when transparent theme is off.
        if settings is None:
            return None
        raw = settings.value("preferences/wallpaper_effects_enabled", None)
        if raw is None or str(raw).strip().lower() not in {"1", "true", "yes"}:
            return None
        from codepulse_transparent_theme.boot_animation import create_boot_splash

        return create_boot_splash(settings)

    def effective_background(self, window: Any, stored: dict[str, Any]) -> dict[str, Any]:
        if not getattr(window, "_wallpaper_effects_active", False):
            return stored
        from codepulse_transparent_theme.effects import effective_background

        return effective_background(window, stored)

    def paint_background_shade(self, window: Any, painter: Any, bounds: Any) -> bool:
        if not getattr(window, "_wallpaper_effects_active", False):
            return False
        from codepulse_transparent_theme.reveal import paint_wallpaper_shade

        paint_wallpaper_shade(painter, bounds)
        return True

    def sync_window(self, window: Any) -> None:
        from codepulse_transparent_theme.effects import sync_wallpaper_effects

        sync_wallpaper_effects(window)

    def teardown_window(self, window: Any) -> None:
        # Shared cleanup in visual_shell handles motion/reveal/pixmap caches.
        window._wallpaper_effects_active = False


def create_plugin() -> TransparentThemePlugin:
    return TransparentThemePlugin()
