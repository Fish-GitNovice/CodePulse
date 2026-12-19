"""Opt-in effects must restore both themes and every wallpaper setting exactly."""
from dataclasses import replace

import pytest

pytest.importorskip("codepulse_transparent_theme")
from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPixmap

from codepulse.desktop.theme.desktop_background_state import read_background_state
from codepulse_transparent_theme.boot_animation import create_boot_splash
from codepulse.desktop.shell.desktop_splash import SplashScreen
from codepulse_transparent_theme.reveal import REVEAL_POSTER
from codepulse.preferences import Preferences, load_preferences, save_preferences
from codepulse.desktop.settings.desktop_plugins import open_theme_configuration
from test_desktop_redesign import app, settle, window  # noqa: F401


def test_effects_default_off_and_persist_independently(tmp_path):
    assert not Preferences().wallpaper_effects_enabled
    path = tmp_path / "preferences.yaml"
    save_preferences(path, Preferences(theme="dark", glass_opacity=23, wallpaper_effects_enabled=True))
    saved = load_preferences(path, 1)
    assert saved.wallpaper_effects_enabled and saved.theme == "dark" and saved.glass_opacity == 23


def test_no_animation_when_effects_are_off(app, tmp_path):
    settings = QSettings(str(tmp_path / "profile.ini"), QSettings.Format.IniFormat)
    settings.setValue("preferences/startup_animation", True)
    splash = create_boot_splash(settings)
    try:
        assert isinstance(splash, SplashScreen)
    finally:
        splash.close()


@pytest.mark.parametrize("surface", ["main_panel", "topbar"])
def test_animation_panels_keep_the_full_resolution_background(window, surface):
    """Fine lines must survive entry into the UI, including its panel samples."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QImage, QPainter
    from codepulse.glass.surface import paint_effects_header, paint_panel_surface

    window._apply_settings(replace(window.preferences, theme="dark", wallpaper_effects_enabled=True),
                           changed_fields={"theme", "wallpaper_effects_enabled"}, announce=False)
    window._wallpaper_motion._failed()
    settle(window)
    ratio = window.devicePixelRatioF()
    source = QImage(round(window.width() * ratio), round(window.height() * ratio), QImage.Format.Format_RGB32)
    source.fill(QColor("#121c35"))
    with QPainter(source) as painter:
        painter.setPen(QColor("#8ab8ff"))
        for x in range(0, source.width(), 6):
            painter.drawLine(x, 0, x, source.height())
    window._background_pixmap = QPixmap.fromImage(source)
    window._background_cache_key = None
    window._background_prev = QPixmap()
    panel = getattr(window, surface)
    rendered = QImage(round(panel.width() * ratio), round(panel.height() * ratio), QImage.Format.Format_RGB32)
    rendered.setDevicePixelRatio(ratio)
    rendered.fill(Qt.GlobalColor.black)
    with QPainter(rendered) as painter:
        if surface == "main_panel":
            assert paint_panel_surface(panel, painter, "mainGlass", divider=False)
        else:
            assert paint_effects_header(panel, painter)
    clear = window._background_scaled.toImage()
    origin = panel.mapTo(window, QPoint())
    samples = [(x, rendered.height() // 2) for x in range(30, min(rendered.width() - 30, 300))]
    assert samples
    for x, y in samples:
        assert rendered.pixelColor(x, y) == clear.pixelColor(round(origin.x() * ratio) + x,
                                                            round(origin.y() * ratio) + y)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_toggle_restores_saved_theme_opacity_and_wallpaper(window, tmp_path, mode):
    original = QPixmap(80, 60)
    original.fill(QColor("#587b92"))
    path = tmp_path / "original.png"
    original.save(str(path))
    window._apply_background_selection(str(path))
    window._commit_background({"background_fit": "custom", "background_zoom": 1.4,
                               "background_focus_x": .2, "background_focus_y": .8})
    window._apply_settings(replace(window.preferences, theme=mode, glass_opacity=27),
                           changed_fields={"theme", "glass_opacity"}, announce=False)
    stored = read_background_state(window._settings)
    theme = window.preferences.theme
    original_radius = window.composer.radius
    from PySide6.QtTest import QTest
    from codepulse.desktop.desktop_glass import BACKGROUND_FADE_MS
    QTest.qWait(BACKGROUND_FADE_MS + 50)
    bar = window.window_bar
    probe = (round(bar.width() * .65), bar.height() // 2)
    original_bar = bar.grab().toImage().pixelColor(*probe)
    original_header = window.topbar.grab().toImage()
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                           changed_fields={"wallpaper_effects_enabled"}, announce=False)
    settle(window)
    assert window._wallpaper_effects_active
    assert window.background_image_path == str(REVEAL_POSTER)
    assert read_background_state(window._settings) == stored
    assert window.preferences.theme == theme and window.preferences.glass_opacity == 27
    assert not window.welcome.isHidden()
    assert window.composer.radius == 14
    assert bar.grab().toImage().pixelColor(*probe) != original_bar
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=False),
                           changed_fields={"wallpaper_effects_enabled"}, announce=False)
    settle(window)
    assert not window._wallpaper_effects_active
    assert not window._wallpaper_motion._active
    assert read_background_state(window._settings) == stored
    assert all(getattr(window, key) == value for key, value in stored.items())
    assert window.preferences.theme == theme and window.preferences.glass_opacity == 27
    assert not window.welcome.isHidden()
    assert window.composer.radius == original_radius
    assert bar.grab().toImage().pixelColor(*probe) == original_bar
    QTest.qWait(BACKGROUND_FADE_MS + 50)
    assert window.topbar.grab().toImage() == original_header
    assert not hasattr(window, "mascot")


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_brand_belongs_to_sidebar_column_and_title_stays_in_main_pane(window, mode):
    from PySide6.QtCore import QPoint

    window._apply_settings(replace(window.preferences, theme=mode, wallpaper_effects_enabled=True),
                           changed_fields={"theme", "wallpaper_effects_enabled"}, announce=False)
    # A uniform decoded frame isolates header tint/seams from image variation.
    window._wallpaper_motion._failed()
    background = QPixmap(80, 60)
    background.fill(QColor("#587b92"))
    window._background_pixmap = background
    window._background_cache_key = None
    from PySide6.QtTest import QTest
    from codepulse.desktop.desktop_glass import BACKGROUND_FADE_MS
    QTest.qWait(BACKGROUND_FADE_MS + 50)
    settle(window)
    sidebar = window.navigation_sidebar
    header = window.topbar
    brand = window.sidebar_navigation.sidebar_header
    assert sidebar.isAncestorOf(brand)
    assert brand.mapTo(window, QPoint()).y() == header.mapTo(window, QPoint()).y()
    assert brand.height() == header.height()
    image = window.grab().toImage()
    scale = image.devicePixelRatio()
    y = header.mapTo(window, QPoint()).y()
    # Use the outer gutter, clear of button outlines and the top-right curve.
    left = sidebar.width() - 6
    right = sidebar.width() + header.width() // 2
    column = image.pixelColor(round(left * scale), round((y + header.height() + 8) * scale))
    for dy in (20, header.height() - 1, header.height() + 3):
        sample = image.pixelColor(round(left * scale), round((y + dy) * scale))
        assert max(abs(a - b) for a, b in zip(sample.getRgb(), column.getRgb())) <= 2
    assert image.pixelColor(round(right * scale), round((y + 3) * scale)) != column
    window._toggle_sidebar()
    settle(window)
    from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH

    assert not brand.isVisible() and header.isVisible()
    assert window.left_rail.isVisible()
    assert header.mapTo(window, QPoint()).x() == RAIL_WIDTH


def test_settings_switch_controls_effects_without_theme_write(window):
    open_theme_configuration(window)
    page = window._settings_dialog
    # SettingsSwitch is intentionally a distinct, accessible control type.
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
    switch = page.findChild(SettingsSwitch, "settingsWallpaperEffects")
    assert switch is not None and not switch.isChecked()
    before = window.preferences.theme
    switch.setChecked(True)
    settle(window)
    assert window.preferences.wallpaper_effects_enabled
    # Applying settings can rebuild the page; obtain its current live switch.
    page = window._settings_dialog
    switch = page.findChild(SettingsSwitch, "settingsWallpaperEffects")
    switch.setChecked(False)
    settle(window)
    assert not window.preferences.wallpaper_effects_enabled
    assert window.preferences.theme == before
    page.reject()


def test_effects_switch_is_visible_at_top_of_general_settings(window):
    from PySide6.QtCore import QPoint, QRect
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch

    open_theme_configuration(window)
    page = window._settings_dialog
    settle(window)
    switch = page.findChild(SettingsSwitch, "settingsWallpaperEffects")
    viewport = switch.parentWidget()
    while viewport.objectName() != "qt_scrollarea_viewport":
        viewport = viewport.parentWidget()
        assert viewport is not None
    bounds = QRect(switch.mapTo(viewport, QPoint()), switch.size())
    assert switch.isVisible() and viewport.rect().contains(bounds)
    page.reject()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_wallpaper_disable_button_restores_plain_theme_and_persists(window, tmp_path, mode):
    from PySide6.QtWidgets import QPushButton, QLabel
    from codepulse.desktop.shell.desktop_panels import load_window_preferences
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch

    image = QPixmap(80, 60)
    image.fill(QColor("#587b92"))
    source = tmp_path / "original.png"
    image.save(str(source))
    assert window._apply_background_selection(str(source))
    saved_image = window.background_image_path
    window._apply_settings(replace(window.preferences, theme=mode, glass_opacity=27,
                                   wallpaper_effects_enabled=True),
                           changed_fields={"theme", "glass_opacity", "wallpaper_effects_enabled"},
                           announce=False)
    open_theme_configuration(window)
    page = window._settings_dialog
    close = page.findChild(QPushButton, "settingsWallpaperDisable")
    assert close is not None and close.isEnabled()
    close.click()
    settle(window)
    assert not window.preferences.wallpaper_effects_enabled
    assert not window._wallpaper_effects_active and not window._wallpaper_motion._active
    assert window.background_image_path == "" and window._background_pixmap.isNull()
    assert read_background_state(window._settings)["background_image_path"] == ""
    assert window.preferences.theme == mode and window.preferences.glass_opacity == 27
    persisted = load_window_preferences(window.project, len(window.providers),
                                        settings=window._settings, persist=False)
    assert not persisted.wallpaper_effects_enabled and persisted.theme == mode
    assert source.is_file()
    from pathlib import Path
    assert Path(saved_image).is_file()  # removal only clears the active selection
    assert not page.findChild(SettingsSwitch, "settingsWallpaperEffects").isChecked()
    assert page.findChild(QLabel, "wallpaperCurrentName").text() == "未设置"
    assert not close.isEnabled()
    page.reject()
    open_theme_configuration(window)
    page = window._settings_dialog
    assert not page.findChild(QPushButton, "settingsWallpaperDisable").isEnabled()
    page.reject()


def test_wallpaper_disable_failure_keeps_switch_and_wallpaper_active(window, monkeypatch):
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch

    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=True),
                           changed_fields={"wallpaper_effects_enabled"}, announce=False)
    open_theme_configuration(window)
    page = window._settings_dialog
    previous = window.background_image_path
    monkeypatch.setattr(page, "commit_preferences", lambda: False)
    page.findChild(QPushButton, "settingsWallpaperDisable").click()
    settle(window)
    assert window.preferences.wallpaper_effects_enabled and window._wallpaper_effects_active
    assert window.background_image_path == previous
    assert page.findChild(SettingsSwitch, "settingsWallpaperEffects").isChecked()
    page.reject()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_restore_transparent_theme_after_disabling_persists(window, mode):
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop.shell.desktop_panels import load_window_preferences
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch

    window._apply_settings(replace(window.preferences, theme=mode, wallpaper_effects_enabled=True),
                           changed_fields={"theme", "wallpaper_effects_enabled"}, announce=False)
    open_theme_configuration(window)
    page = window._settings_dialog
    restore = page.findChild(QPushButton, "settingsWallpaperRestoreTransparent")
    close = page.findChild(QPushButton, "settingsWallpaperDisable")
    assert not restore.isEnabled()
    close.click()
    settle(window)
    assert restore.isEnabled() and not window._wallpaper_effects_active
    restore.click()
    settle(window)
    assert window.preferences.wallpaper_effects_enabled and window._wallpaper_effects_active
    assert window._wallpaper_motion._active
    assert window.background_image_path == str(REVEAL_POSTER)
    assert not window._background_pixmap.isNull()
    assert window.preferences.theme == mode
    assert page.findChild(SettingsSwitch, "settingsWallpaperEffects").isChecked()
    assert close.isEnabled() and not restore.isEnabled()
    persisted = load_window_preferences(window.project, len(window.providers),
                                        settings=window._settings, persist=False)
    assert persisted.wallpaper_effects_enabled and persisted.theme == mode
    page.reject()
    open_theme_configuration(window)
    assert not window._settings_dialog.findChild(QPushButton, "settingsWallpaperRestoreTransparent").isEnabled()
    window._settings_dialog.reject()


def test_restore_transparent_failure_rolls_back_switch(window, monkeypatch):
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch

    open_theme_configuration(window)
    page = window._settings_dialog
    monkeypatch.setattr(page, "commit_preferences", lambda: False)
    restore = page.findChild(QPushButton, "settingsWallpaperRestoreTransparent")
    restore.click()
    settle(window)
    assert not window.preferences.wallpaper_effects_enabled and not window._wallpaper_effects_active
    assert not page.findChild(SettingsSwitch, "settingsWallpaperEffects").isChecked()
    assert restore.isEnabled()
    page.reject()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_navigation_panel_suppresses_wallpaper_contrast_but_chat_remains_transparent(window, mode):
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from codepulse.desktop.desktop_glass import BACKGROUND_FADE_MS

    window._apply_settings(replace(window.preferences, theme=mode, glass_opacity=0,
                                   wallpaper_effects_enabled=True),
                           changed_fields={"theme", "glass_opacity", "wallpaper_effects_enabled"},
                           announce=False)
    window._wallpaper_motion._failed()
    QTest.qWait(BACKGROUND_FADE_MS + 50)
    sidebar = window.navigation_sidebar
    y = window.topbar.mapTo(window, QPoint()).y() + window.topbar.height() + 60
    samples = []
    for tone in ("#000000", "#ffffff"):
        background = QPixmap(80, 60)
        background.fill(QColor(tone))
        window._background_pixmap = background
        window._background_cache_key = None
        window._refresh_background_surfaces()
        settle(window)
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        samples.append([image.pixelColor(round(x * ratio), round(y * ratio))
                        for x in (sidebar.width() - 6, window.width() - 12)])
    contrast = [max(abs(a - b) for a, b in zip(samples[0][column].getRgb()[:3],
                                             samples[1][column].getRgb()[:3]))
                for column in (0, 1)]
    assert contrast[0] <= 15, "Wallpaper code should not compete with navigation labels"
    assert contrast[1] > contrast[0] + 80, "The chat canvas should keep its wallpaper transparency"
