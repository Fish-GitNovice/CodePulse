"""Tests for isolating and bypassing the optional heavy visual shell."""
from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell import desktop_visual_shell as visual_shell
from codepulse.desktop.shell.desktop_splash import SplashScreen
from codepulse.desktop.theme import desktop_backdrop, desktop_theme as theme
from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal, toggle_theme


def test_lightweight_shell_bypasses_boot_sequence_and_webengine_prewarm(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    assert app is not None
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue("preferences/wallpaper_effects_enabled", True)
    settings.setValue("preferences/startup_animation", True)
    monkeypatch.setenv(visual_shell.LIGHTWEIGHT_SHELL_ENV, "1")

    splash = visual_shell.create_startup_shell(settings)
    try:
        assert type(splash) is SplashScreen
        assert visual_shell.should_prewarm_webengine(settings) is False
    finally:
        splash.close()
        splash.deleteLater()


def test_lightweight_shell_bypasses_theme_reveal_and_tears_down_motion(monkeypatch, tmp_path):
    from test_desktop_redesign import settle  # noqa: E402
    from codepulse.desktop import desktop_glass

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path))
    monkeypatch.setenv(visual_shell.LIGHTWEIGHT_SHELL_ENV, "0")
    cfg_dir = tmp_path / ".codepulse"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.yaml").write_text(
        "providers:\n  - name: test\n    protocol: anthropic\n    model: claude-sonnet-4-20250514\n    api_key: test\n",
        encoding="utf-8",
    )
    win = desktop_glass.SilverDesktopApp(tmp_path, start_on_home=False)
    try:
        win.resize(960, 680)
        win._set_chat_mode(True)
        settle(win)
        win._background_pixmap = QPixmap(64, 64)
        win._background_pixmap.fill()
        assert desktop_backdrop.has_wallpaper_pixmap(win) is True

        win.set_lightweight_shell(True, persist=True)
        assert visual_shell.is_lightweight_shell(host=win) is True
        assert desktop_backdrop.is_solid_backdrop(win) is True
        assert win._background_pixmap.isNull()
        assert getattr(win, "_wallpaper_motion", None) is None
        assert win._wallpaper_effects_active is False

        # Grab must not be called when lightweight shell bypasses ThemeReveal.
        grab_calls = []
        monkeypatch.setattr(win, "grab", lambda *a, **kw: grab_calls.append(1) or QPixmap())
        before = theme.current()
        assert toggle_theme(win) is True
        assert getattr(win, "_theme_reveal", None) is None
        assert not isinstance(getattr(win, "_theme_reveal", None), ThemeReveal)
        assert grab_calls == []
        assert theme.current() != before

        # Viewport signature collapses to lightweight key without wallpaper/opacity churn.
        sig = desktop_backdrop.backdrop_signature(win)
        assert sig == (theme.current(), "lightweight")
        # TranscriptViewport paintEvent works cleanly in lightweight mode without building ground.
        win.transcript.viewport()._ground = None
        win.transcript.viewport().repaint()
        app.processEvents()
        assert win.transcript.viewport()._ground is None
    finally:
        win.close()
        win.deleteLater()
