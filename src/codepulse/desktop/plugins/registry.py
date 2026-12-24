"""Discovery and registration of desktop plugins (entry-point + `~/.codepulse/plugins`).

Combines:
1. Trusted Python entry-point plugins (`codepulse.desktop_plugins`), e.g. `transparent-theme`.
2. User-installed manifest plugins stored in `~/.codepulse/plugins/` (`plugin.json` bundles).
"""
from __future__ import annotations

from importlib import metadata
import logging
import sys
from typing import Any

from codepulse.desktop.plugins.contracts import DesktopPlugin, VisualThemePlugin, is_visual_theme_plugin

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "codepulse.desktop_plugins"

_entry_plugins: dict[str, DesktopPlugin] = {}
_manifest_plugins: dict[str, DesktopPlugin] = {}
_explicit_plugins: dict[str, DesktopPlugin] = {}
_discovered = False
_manifest_loaded = False
_manifest_root: Any = None
_manifest_discovery_enabled = True


def _iter_entry_points() -> tuple[Any, ...]:
    eps = metadata.entry_points()
    if hasattr(eps, "select"):
        return tuple(eps.select(group=ENTRY_POINT_GROUP))
    return tuple(eps.get(ENTRY_POINT_GROUP, ()))


def _all_plugins_map() -> dict[str, DesktopPlugin]:
    merged: dict[str, DesktopPlugin] = {}
    merged.update(_entry_plugins)
    merged.update(_manifest_plugins)
    merged.update(_explicit_plugins)
    return merged


def sync_active_theme_overlay(window: Any = None) -> VisualThemePlugin | None:
    """Activate the highest-priority theme overlay and return active manifest theme (if any).

    When a user-installed declarative theme plugin is enabled, its palette overlay
    takes precedence. Otherwise fall back to any registered visual theme plugin's
    overlay (such as `transparent-theme`).
    """
    from codepulse.desktop.theme import desktop_theme as theme

    all_plugins = list(_all_plugins_map().values())
    active_manifest_theme: VisualThemePlugin | None = None

    for plugin in _manifest_plugins.values():
        if is_visual_theme_plugin(plugin):
            try:
                if plugin.is_enabled(window):
                    overlay = plugin.palette_overlay()
                    if overlay is not None:
                        theme.register_palette_overlay(overlay)
                        active_manifest_theme = plugin
                        return active_manifest_theme
            except Exception:  # noqa: BLE001
                log.warning("加载声明式主题插件 %s 色板失败", getattr(plugin, "key", plugin), exc_info=True)

    overlay = None
    for plugin in all_plugins:
        if plugin.key in _manifest_plugins:
            continue
        if is_visual_theme_plugin(plugin):
            try:
                candidate = plugin.palette_overlay()
            except Exception:  # noqa: BLE001
                log.warning("桌面主题插件 %s 提供色板覆盖失败", getattr(plugin, "key", plugin), exc_info=True)
                continue
            if candidate is not None:
                overlay = candidate
                break
    theme.register_palette_overlay(overlay)
    return None


def reload_manifest_plugins() -> None:
    """Re-scan `~/.codepulse/plugins/installed/` and refresh manifest plugin adapters."""
    global _manifest_loaded, _manifest_root
    _manifest_plugins.clear()
    _manifest_loaded = True
    if not _manifest_discovery_enabled:
        _manifest_root = None
        sync_active_theme_overlay()
        return
    try:
        from codepulse.desktop.plugins.manifest_adapter import adapt_installed_plugin
        from codepulse.plugins.store import PluginStore

        store = PluginStore()
        _manifest_root = store.root
        for installed in store.list_installed():
            adapter = adapt_installed_plugin(installed, store=store)
            _manifest_plugins[adapter.key] = adapter
    except Exception:  # noqa: BLE001
        log.warning("扫描用户插件目录失败", exc_info=True)
    sync_active_theme_overlay()


def ensure_discovered() -> None:
    """Discover installed entry-point and user manifest plugins once per process."""
    global _discovered
    if not _discovered:
        _discovered = True
        try:
            entries = _iter_entry_points()
        except Exception:  # noqa: BLE001
            log.warning("枚举桌面插件 entry points 失败", exc_info=True)
            entries = ()
        for entry in entries:
            try:
                factory = entry.load()
                plugin = factory() if callable(factory) else factory
            except Exception:  # noqa: BLE001
                log.warning("加载桌面插件 %s 失败，已忽略", getattr(entry, "name", entry), exc_info=True)
                continue
            if plugin is None or not getattr(plugin, "key", ""):
                continue
            _entry_plugins.setdefault(plugin.key, plugin)
        if getattr(sys, "frozen", False) and "transparent-theme" not in _entry_plugins:
            try:
                import codepulse_transparent_theme

                plugin = codepulse_transparent_theme.create_plugin()
                if plugin is not None and getattr(plugin, "key", ""):
                    _entry_plugins.setdefault(plugin.key, plugin)
            except ImportError:
                pass
        from codepulse.desktop.plugins.builtin_quota import ProviderQuotaPlugin

        _entry_plugins.setdefault(ProviderQuotaPlugin.key, ProviderQuotaPlugin())
    from codepulse.plugins.store import default_plugins_dir

    if not _manifest_loaded or (_manifest_discovery_enabled and _manifest_root != default_plugins_dir()):
        reload_manifest_plugins()
    elif _entry_plugins or _manifest_plugins or _explicit_plugins:
        sync_active_theme_overlay()


def register_plugin(plugin: DesktopPlugin, *, replace: bool = True) -> None:
    """Explicitly register a plugin instance (used by tests or frozen bundles)."""
    key = getattr(plugin, "key", "")
    if not key:
        raise ValueError("Plugin must define a non-empty 'key'")
    if replace or key not in _explicit_plugins:
        _explicit_plugins[key] = plugin
        sync_active_theme_overlay()


def unregister_plugin(key: str) -> DesktopPlugin | None:
    """Remove a registered plugin by key."""
    removed = _explicit_plugins.pop(key, None) or _entry_plugins.pop(key, None) or _manifest_plugins.pop(key, None)
    if removed is not None:
        sync_active_theme_overlay()
    return removed


def reset_registry(*, discovered: bool = False) -> None:
    """Reset plugin registry state (primarily for unit tests)."""
    global _discovered, _manifest_loaded, _manifest_root, _manifest_discovery_enabled
    _entry_plugins.clear()
    _manifest_plugins.clear()
    _explicit_plugins.clear()
    _discovered = discovered
    _manifest_loaded = discovered
    _manifest_root = None
    _manifest_discovery_enabled = not discovered
    sync_active_theme_overlay()


def list_plugins() -> tuple[DesktopPlugin, ...]:
    """Return all available desktop plugins in registration order."""
    ensure_discovered()
    return tuple(_all_plugins_map().values())


def get_plugin(key: str) -> DesktopPlugin | None:
    """Look up a desktop plugin by its key."""
    ensure_discovered()
    return _all_plugins_map().get(key)


def list_visual_theme_plugins() -> tuple[VisualThemePlugin, ...]:
    """Return all registered plugins implementing VisualThemePlugin."""
    ensure_discovered()
    return tuple(plugin for plugin in _all_plugins_map().values() if is_visual_theme_plugin(plugin))


try:
    from codepulse.desktop.theme import desktop_theme as _desktop_theme

    _desktop_theme.register_overlay_loader(ensure_discovered)
except Exception:  # noqa: BLE001
    pass
