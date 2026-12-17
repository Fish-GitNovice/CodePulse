"""Tests for the desktop plugin registry, theme overlay contract, and zero-plugin degradation."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout

from codepulse.desktop.plugins import (
    ThemePaletteOverlay,
    get_plugin,
    list_plugins,
    register_plugin,
    reset_registry,
    unregister_plugin,
)
from codepulse.desktop.settings.desktop_plugins import open_plugin_configuration
from codepulse.desktop.shell import desktop_visual_shell as visual_shell
from codepulse.desktop.shell.desktop_splash import SplashScreen
from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_redesign import app, settle, window  # noqa: F401


class _FakeVisualPlugin:
    key = "fake-aurora"
    title = "极光测试主题"
    description = "用于测试插件注册中心与色板覆盖协议。"
    action = "配置极光"
    category = "外观与体验"

    def __init__(self):
        self.enabled = False
        self.sync_calls = 0
        self.teardown_calls = 0

    def is_enabled(self, win):
        return self.enabled

    def set_enabled(self, win, enabled):
        self.enabled = bool(enabled)
        theme.set_animation_theme(self.enabled)
        return True

    def build_config_page(self, builder):
        dlg = QDialog(builder.app_window.main_panel, Qt.WindowType.Widget)
        dlg.setWindowFlags(Qt.WindowType.Widget)
        dlg._plugin_id = self.key
        dlg._plugin_title = self.title
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("fake config"))
        return dlg

    def palette_overlay(self):
        return ThemePaletteOverlay(
            light={"sheet": "#d0e8ff", "table_bg": "#cde4fa"},
            dark={"sheet": "#112233", "table_bg": "#122436"},
            wash_alpha={"hover": 90},
            token_alpha={"user_bg": 100, "table_bg": 100},
        )

    def create_boot_splash(self, settings):
        return None

    def effective_background(self, win, stored):
        return stored

    def paint_background_shade(self, win, painter, bounds):
        return False

    def sync_window(self, win):
        self.sync_calls += 1

    def teardown_window(self, win):
        self.teardown_calls += 1


def test_zero_plugins_degrades_gracefully(window, tmp_path):
    try:
        reset_registry(discovered=True)
        assert list_plugins() == ()
        assert get_plugin("transparent-theme") is None
        assert theme.has_palette_overlay() is False
        assert theme.set_animation_theme(True) is False
        assert theme.animation_enabled() is False

        # Saved wallpaper_effects_enabled=True must not crash or alter base theme when plugin is absent.
        window._apply_settings(
            replace(window.preferences, wallpaper_effects_enabled=True),
            changed_fields={"wallpaper_effects_enabled"},
            announce=False,
        )
        settle(window)
        assert window._wallpaper_effects_active is False
        assert theme.animation_enabled() is False

        # Startup shell falls back to SplashScreen cleanly.
        settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        settings.setValue("preferences/wallpaper_effects_enabled", True)
        settings.setValue("preferences/startup_animation", True)
        splash = visual_shell.create_startup_shell(settings)
        try:
            assert type(splash) is SplashScreen
        finally:
            splash.close()
            splash.deleteLater()

        # Plugins page renders friendly empty state with reset button hidden.
        window._open_plugins()
        settle(window)
        catalog = window._plugins_page.catalog
        assert catalog.empty.isVisible()
        assert catalog.empty_title.text() == "尚未安装可选插件"
        assert not catalog.reset_button.isVisible()
        assert catalog.count.text() == "0 个插件"

        # Appearance settings page must not show a broken transparent-theme shortcut when absent.
        window._open_settings_now()
        settle(window)
        assert window._settings_dialog.findChild(QLabel, "settingsOpenThemeConfig") is None
        from PySide6.QtWidgets import QPushButton
        assert window._settings_dialog.findChild(QPushButton, "settingsOpenThemeConfig") is None
        window._settings_dialog.reject()
        settle(window)
    finally:
        reset_registry(discovered=False)
        theme.set_animation_theme(False)


def test_dynamic_plugin_registration_overlay_and_config_routing(window):
    plugin = _FakeVisualPlugin()
    try:
        reset_registry(discovered=True)
        register_plugin(plugin)
        assert [p.key for p in list_plugins()] == ["fake-aurora"]
        assert theme.has_palette_overlay() is True

        theme.set_theme(theme.LIGHT)
        assert theme.set_animation_theme(True) is True
        assert theme.animation_enabled() is True
        assert theme.token("sheet") == "#d0e8ff"
        assert theme.token_color("user_bg").alpha() == 100

        window._open_plugins()
        settle(window)
        page = window._plugins_page
        assert "fake-aurora" in page.catalog.cards
        page.controls["fake-aurora"][0].click()
        settle(window)
        assert plugin.enabled is True

        open_plugin_configuration(window, "fake-aurora")
        settle(window)
        assert window._settings_dialog is not None
        assert window._settings_dialog._plugin_id == "fake-aurora"
        assert window.destination_title.text() == "插件 / 极光测试主题"
        window._settings_dialog.reject()
        settle(window)

        # Appearance settings page dynamically surfaces installed visual theme plugins.
        from PySide6.QtWidgets import QPushButton
        window._open_settings_now()
        settle(window)
        dlg = window._settings_dialog
        if getattr(dlg, "web_bridge", None) is not None:
            plugins_state = dlg.web_bridge.build_initial_state().get("visualPlugins", [])
            assert any(p.get("key") == "fake-aurora" for p in plugins_state)
        else:
            assert dlg.findChild(QPushButton, "settingsOpenPluginConfig_fake-aurora") is not None
        dlg.reject()
        settle(window)

        # Unregistering restores base tokens and disables overlay cleanly.
        unregister_plugin("fake-aurora")
        assert theme.has_palette_overlay() is False
        assert theme.animation_enabled() is False
        assert QColor(theme.token("sheet")) == QColor(theme.DESIGN_TOKENS[theme.LIGHT]["sheet"])
    finally:
        reset_registry(discovered=False)
        theme.set_animation_theme(False)
