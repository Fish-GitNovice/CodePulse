"""本地壁纸入口、移除与换图叠化；设置页不展示内置图库。"""
from __future__ import annotations

import os

import pytest

pytest.importorskip("codepulse_transparent_theme")

from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QWidget

from codepulse.desktop.settings import desktop_wallpaper_picker as picker
from codepulse.desktop.settings.desktop_plugins import open_theme_configuration
from test_desktop_redesign import app, settle, window  # noqa: F401


@pytest.fixture
def choose_wallpaper(window, tmp_path, monkeypatch):
    def choose():
        picture = QPixmap(80, 60)
        picture.fill(QColor("#305578"))
        source = tmp_path / "local-wallpaper.png"
        assert picture.save(str(source), "PNG")
        monkeypatch.setattr(picker.QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(source), ""))
        window._settings_dialog.findChild(QWidget, "settingsWallpaperPick").click()
        settle(window)
        return source
    return choose


def test_settings_page_exposes_the_wallpaper_rows(window):
    open_theme_configuration(window)
    page = window._settings_dialog
    assert page is not None, window.status.text()
    assert page.findChild(QWidget, "settingsWallpaperPick") is not None
    assert page.findChild(QWidget, "settingsWallpaperAdjust") is not None
    assert page.findChild(QWidget, "settingsWallpaperClear") is not None
    assert page.findChild(QWidget, "wallpaperGallery") is None
    assert page.findChild(QWidget, "settingsWallpaperBuiltin") is None
    assert page.findChild(QWidget, "settingsWallpaperRestoreTransparent") is not None
    # 没设壁纸时，「调整」与「移除」都该是灰的——点了也没有对象可改。
    assert not page.findChild(QWidget, "settingsWallpaperAdjust").isEnabled()
    assert not page.findChild(QWidget, "settingsWallpaperClear").isEnabled()
    page.reject()


def test_local_wallpaper_is_copied_into_user_storage(window, choose_wallpaper):
    open_theme_configuration(window)
    page = window._settings_dialog
    source = choose_wallpaper()
    settle(window)
    stored = window.background_image_path
    assert stored and os.path.isfile(stored)
    # 使用托管副本，本地原图移动后仍可显示。
    assert stored != str(source)
    assert "desktop-backgrounds" in stored.replace("\\", "/")
    assert source.is_file()
    assert page.findChild(QWidget, "settingsWallpaperClear").isEnabled()
    page.reject()


def test_switching_wallpapers_crossfades_instead_of_cutting(window, tmp_path, choose_wallpaper):
    open_theme_configuration(window)
    page = window._settings_dialog
    choose_wallpaper()
    settle(window)
    assert window.background_image_path
    # 第一张是从"没有壁纸"切过来的，没有旧图可垫，本来就不该叠化。
    assert window._background_fade_start == 0

    picture = QPixmap(40, 30)
    picture.fill(QColor("#203040"))
    replacement = tmp_path / "next.png"
    assert picture.save(str(replacement), "PNG")
    assert window._apply_background_selection(str(replacement))
    settle(window)
    # 第二张必须把第一张垫在下面淡出，否则换图瞬间会闪一下底色。
    assert not window._background_prev.isNull()
    assert window._background_fade_start > 0
    page.reject()


def test_crossfade_repaints_every_surface_that_draws_the_wallpaper(window, monkeypatch, choose_wallpaper):
    """叠化的每一帧都要刷侧栏/正文/顶栏，否则只有窗口本体在淡。"""
    open_theme_configuration(window)
    page = window._settings_dialog
    choose_wallpaper()
    settle(window)
    repainted = []
    for name in window.BACKGROUND_SURFACES:
        surface = getattr(window, name, None)
        if surface is not None:
            monkeypatch.setattr(surface, "update", lambda *a, _name=name, **k: repainted.append(_name))
    window._start_background_fade()
    window._tick_background_fade()
    assert "navigation_sidebar" in repainted
    assert "stage" in repainted
    page.reject()


def test_removing_the_wallpaper_clears_it(window, choose_wallpaper):
    open_theme_configuration(window)
    page = window._settings_dialog
    choose_wallpaper()
    settle(window)
    assert window.background_image_path
    page.findChild(QWidget, "settingsWallpaperClear").click()
    settle(window)
    assert window.background_image_path == ""
    assert not page.findChild(QWidget, "settingsWallpaperClear").isEnabled()
    page.reject()
