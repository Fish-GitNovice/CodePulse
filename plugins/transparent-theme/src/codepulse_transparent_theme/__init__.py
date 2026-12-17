"""CodePulse optional transparent-theme desktop plugin."""
from __future__ import annotations

from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "assets"

from codepulse_transparent_theme.plugin import TransparentThemePlugin, create_plugin

__all__ = ["ASSETS", "TransparentThemePlugin", "create_plugin"]
