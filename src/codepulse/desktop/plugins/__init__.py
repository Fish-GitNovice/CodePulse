"""Desktop plugin contracts and registry."""
from __future__ import annotations

from codepulse.desktop.plugins.contracts import (
    DesktopPlugin,
    ThemePaletteOverlay,
    VisualThemePlugin,
    is_visual_theme_plugin,
)
from codepulse.desktop.plugins.manifest_adapter import (
    ManifestDesktopPlugin,
    ManifestThemePlugin,
    adapt_installed_plugin,
    reload_window_runtime,
    sync_declarative_theme_for_window,
)
from codepulse.desktop.plugins.registry import (
    ENTRY_POINT_GROUP,
    ensure_discovered,
    get_plugin,
    list_plugins,
    list_visual_theme_plugins,
    register_plugin,
    reload_manifest_plugins,
    reset_registry,
    sync_active_theme_overlay,
    unregister_plugin,
)

__all__ = [
    "DesktopPlugin",
    "ENTRY_POINT_GROUP",
    "ManifestDesktopPlugin",
    "ManifestThemePlugin",
    "ThemePaletteOverlay",
    "VisualThemePlugin",
    "adapt_installed_plugin",
    "ensure_discovered",
    "get_plugin",
    "is_visual_theme_plugin",
    "list_plugins",
    "list_visual_theme_plugins",
    "register_plugin",
    "reload_manifest_plugins",
    "reload_window_runtime",
    "reset_registry",
    "sync_active_theme_overlay",
    "sync_declarative_theme_for_window",
    "unregister_plugin",
]
