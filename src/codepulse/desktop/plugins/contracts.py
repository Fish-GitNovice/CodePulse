"""Protocol contracts for optional CodePulse desktop plugins."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ThemePaletteOverlay:
    """Optional light/dark semantic palette overlay supplied by a visual theme plugin."""

    light: dict[str, str] = field(default_factory=dict)
    dark: dict[str, str] = field(default_factory=dict)
    wash_alpha: dict[str, int] = field(default_factory=dict)
    token_alpha: dict[str, int] = field(default_factory=dict)
    glass_bg_light: str = "rgba(225,237,250,100)"
    glass_bg_dark: str = "rgba(16,30,53,100)"


class DesktopPlugin(Protocol):
    """Minimal contract for a desktop plugin shown in the Plugins catalog."""

    key: str
    title: str
    description: str
    action: str
    category: str

    def is_enabled(self, window: Any) -> bool:
        ...

    def set_enabled(self, window: Any, enabled: bool) -> bool:
        ...

    def build_config_page(self, builder: Any) -> Any:
        ...


class VisualThemePlugin(DesktopPlugin, Protocol):
    """Optional visual-shell theme plugin (palette overlay, wallpaper, boot splash)."""

    def palette_overlay(self) -> ThemePaletteOverlay | None:
        ...

    def create_boot_splash(self, settings: Any) -> Any:
        ...

    def effective_background(self, window: Any, stored: dict[str, Any]) -> dict[str, Any]:
        ...

    def paint_background_shade(self, window: Any, painter: Any, bounds: Any) -> bool:
        ...

    def sync_window(self, window: Any) -> None:
        ...

    def teardown_window(self, window: Any) -> None:
        ...


def is_visual_theme_plugin(plugin: Any) -> bool:
    """Return True if *plugin* implements the visual theme extension hooks."""
    return all(
        callable(getattr(plugin, method, None))
        for method in (
            "palette_overlay",
            "create_boot_splash",
            "effective_background",
            "paint_background_shade",
            "sync_window",
            "teardown_window",
        )
    )
