"""Wallpaper synchronization must follow storage without re-saving old values."""
import os

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QImageReader, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.theme.desktop_background_state import (
    BACKGROUND_FIELDS, apply_saved_background, background_signature, read_background_state,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def settings(tmp_path):
    return QSettings(str(tmp_path / "wallpaper.ini"), QSettings.Format.IniFormat)


class CountingWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.update_count = 0

    def update(self, *args):
        self.update_count += 1
        super().update(*args)


class WallpaperWindow(CountingWidget):
    def __init__(self, settings):
        super().__init__()
        self._settings = settings
        self._background_pixmap = QPixmap()
        self._background_cache_key = "cached-paint"
        self.read_count = 0
        self.navigation_sidebar = CountingWidget(self)
        self.main_panel = CountingWidget(self)
        for name, value in read_background_state(settings).items():
            setattr(self, name, value)

    def _read_background(self, path, *, quiet=False):
        assert quiet
        self.read_count += 1
        # QImageReader avoids the file-based QPixmap cache, as the real window does.
        return QPixmap.fromImage(QImageReader(path).read())


def save_picture(path, colour, width=17):
    picture = QPixmap(width, 13)
    picture.fill(QColor(colour))
    assert picture.save(str(path), "PNG")


def test_normalizes_background_keys_and_numeric_bounds(settings):
    settings.setValue("background_fit", " CUSTOM ")
    settings.setValue("background_position", "invalid")
    settings.setValue("background_zoom", "nan")
    settings.setValue("background_focus_x", -9)
    settings.setValue("background_focus_y", "12")
    state = read_background_state(settings)
    assert state["background_fit"] == "custom"
    assert state["background_position"] == "center"
    assert state["background_zoom"] == 1.
    assert state["background_focus_x"] == 0.
    assert state["background_focus_y"] == 1.
    settings.setValue("background_zoom", 88)
    assert read_background_state(settings)["background_zoom"] == 4.
    settings.setValue("background_zoom", "inf")
    assert read_background_state(settings)["background_zoom"] == 1.


def test_missing_profile_has_explicit_clear_state(settings):
    assert read_background_state(settings) == {
        "background_image_path": "", "background_image_name": "",
        "background_fit": "fit", "background_position": "center",
        "background_zoom": 1., "background_focus_x": .5, "background_focus_y": .5,
    }


def test_signature_changes_for_replacement_at_same_path(qapp, settings, tmp_path):
    path = tmp_path / "current.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    first = background_signature(settings)
    stamp = path.stat().st_mtime_ns
    save_picture(path, "red", width=24)
    os.utime(path, ns=(stamp + 2_000_000_000, stamp + 2_000_000_000))
    assert background_signature(settings) != first


def test_applies_image_crop_and_invalidates_all_panels(qapp, settings, tmp_path):
    path = tmp_path / "selected.png"
    save_picture(path, "blue")
    window = WallpaperWindow(settings)
    settings.setValue("background_image", str(path))
    settings.setValue("background_name", "selected.png")
    settings.setValue("background_fit", "custom")
    settings.setValue("background_zoom", 2.5)
    settings.setValue("background_focus_x", .3)
    assert apply_saved_background(window)
    assert window.background_image_path == str(path)
    assert window.background_image_name == "selected.png"
    assert window.background_fit == "custom"
    assert window.background_zoom == 2.5
    assert window.background_focus_x == .3
    assert window._background_pixmap.toImage().pixelColor(0, 0) == QColor("blue")
    assert window._background_cache_key is None
    assert window.update_count == 1
    assert all(panel.update_count == 1 for panel in (window.navigation_sidebar, window.main_panel))
    assert not apply_saved_background(window)
    assert window.read_count == 1
    assert window.update_count == 1
    window.close()


def test_same_path_replacement_reloads_the_pixmap(qapp, settings, tmp_path):
    path = tmp_path / "current.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    window = WallpaperWindow(settings)
    assert apply_saved_background(window)
    stamp = path.stat().st_mtime_ns
    save_picture(path, "red", width=25)
    os.utime(path, ns=(stamp + 2_000_000_000, stamp + 2_000_000_000))
    assert apply_saved_background(window)
    assert window._background_pixmap.width() == 25
    assert window._background_pixmap.toImage().pixelColor(0, 0) == QColor("red")
    window.close()


@pytest.mark.parametrize("replacement", ["missing.png", "broken.png"])
def test_invalid_replacement_preserves_last_valid_wallpaper(qapp, settings, tmp_path, replacement):
    path = tmp_path / "valid.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    window = WallpaperWindow(settings)
    assert apply_saved_background(window)
    old = {name: getattr(window, name) for name in BACKGROUND_FIELDS}
    old_key = window._background_pixmap.cacheKey()
    old_signature = window._saved_background_signature
    invalid = tmp_path / replacement
    if replacement == "broken.png":
        invalid.write_text("invalid picture", encoding="utf-8")
    settings.setValue("background_image", str(invalid))
    settings.setValue("background_fit", "fill")
    assert not apply_saved_background(window)
    assert {name: getattr(window, name) for name in BACKGROUND_FIELDS} == old
    assert window._background_pixmap.cacheKey() == old_key
    assert window._saved_background_signature == old_signature
    assert window.update_count == 1
    window.close()


def test_removing_image_key_clears_old_wallpaper(qapp, settings, tmp_path):
    path = tmp_path / "valid.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    window = WallpaperWindow(settings)
    assert apply_saved_background(window)
    settings.remove("background_image")
    assert apply_saved_background(window)
    assert window.background_image_path == ""
    assert window._background_pixmap.isNull()
    assert window._background_cache_key is None
    window.close()


def test_wallpaper_sync_does_not_write_or_flush_settings(qapp, settings, tmp_path):
    path = tmp_path / "valid.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    settings.sync()
    ini = tmp_path / "wallpaper.ini"
    before = ini.read_bytes()

    class ReadOnlySettings:
        def value(self, *args):
            return settings.value(*args)

        def sync(self):
            pytest.fail("Wallpaper readers must not flush settings")

        def setValue(self, *_args):
            pytest.fail("Wallpaper readers must not save settings")

        def remove(self, *_args):
            pytest.fail("Wallpaper readers must not remove settings")

    window = WallpaperWindow(ReadOnlySettings())
    assert apply_saved_background(window)
    assert background_signature(window._settings) == window._saved_background_signature
    assert ini.read_bytes() == before
    window.close()


@pytest.fixture
def persistent_window(qapp, settings, tmp_path):
    from codepulse.desktop.desktop_glass import SilverDesktopApp

    class PersistentWallpaperWindow(WallpaperWindow):
        _commit_background = SilverDesktopApp._commit_background
        _apply_background_layout = SilverDesktopApp._apply_background_layout
        _apply_background_selection = SilverDesktopApp._apply_background_selection
        _read_background = staticmethod(SilverDesktopApp._read_background)

        def _background_storage_dir(self):
            return tmp_path / "wallpapers"

        def _set_status(self, text):
            self.status_text = text

    window = PersistentWallpaperWindow(settings)
    window.status_text = ""
    yield window
    window.close()


def seed_old_wallpaper(window, tmp_path):
    path = tmp_path / "current.png"
    save_picture(path, "blue")
    window._settings.setValue("background_image", str(path))
    window._settings.setValue("background_name", "original.png")
    window._settings.setValue("background_fit", "custom")
    window._settings.setValue("background_zoom", 2.)
    window._settings.sync()
    assert apply_saved_background(window)
    return path


def test_wallpaper_commit_failure_keeps_previous_file_store_and_memory(persistent_window, monkeypatch, tmp_path):
    from codepulse.desktop.theme import desktop_wallpaper_host

    window = persistent_window
    previous_path = seed_old_wallpaper(window, tmp_path)
    previous_bytes = previous_path.read_bytes()
    previous_state = read_background_state(window._settings)
    previous_picture = window._background_pixmap.cacheKey()
    replacement = tmp_path / "replacement.png"
    save_picture(replacement, "red")

    def fail(_settings):
        raise OSError("存储只读")

    monkeypatch.setattr(desktop_wallpaper_host, "sync_settings", fail)
    assert not window._apply_background_selection(str(replacement))
    assert read_background_state(window._settings) == previous_state
    assert {name: getattr(window, name) for name in BACKGROUND_FIELDS} == previous_state
    assert window._background_pixmap.cacheKey() == previous_picture
    assert previous_path.read_bytes() == previous_bytes
    assert "保存背景设置失败" in window.status_text
    assert "存储只读" in window.status_text
    # A newly imported asset may remain for retry; the previously saved image
    # is never replaced just because its settings transaction failed.
    assert list((tmp_path / "wallpapers").glob("wallpaper-*.png"))


def test_wallpaper_clear_failure_restores_removed_keys(persistent_window, monkeypatch, tmp_path):
    from codepulse.desktop.theme import desktop_wallpaper_host

    window = persistent_window
    seed_old_wallpaper(window, tmp_path)
    old = read_background_state(window._settings)
    monkeypatch.setattr(desktop_wallpaper_host, "sync_settings", lambda _settings: (_ for _ in ()).throw(OSError("只读")))
    assert not window._apply_background_selection("")
    assert read_background_state(window._settings) == old
    assert window.background_image_path == old["background_image_path"]
    assert not window._background_pixmap.isNull()


def test_crop_failure_restores_only_touched_keys_and_does_not_repaint(persistent_window, monkeypatch, tmp_path):
    from codepulse.desktop.theme import desktop_wallpaper_host

    window = persistent_window
    seed_old_wallpaper(window, tmp_path)
    window._settings.setValue("preferences/theme", "dark")
    window._settings.sync()
    old = read_background_state(window._settings)
    old_keys = set(window._settings.allKeys())
    old_updates = window.update_count
    window._background_cache_key = "previous-render"
    monkeypatch.setattr(desktop_wallpaper_host, "sync_settings", lambda _settings: (_ for _ in ()).throw(OSError("只读")))
    assert not window._apply_background_layout("fill", "top", 3., .1, .9)
    assert read_background_state(window._settings) == old
    assert set(window._settings.allKeys()) == old_keys
    assert window._settings.value("preferences/theme") == "dark"
    assert {name: getattr(window, name) for name in BACKGROUND_FIELDS} == old
    assert window._background_cache_key == "previous-render"
    assert window.update_count == old_updates


def test_wallpaper_is_applied_only_after_a_successful_flush(persistent_window, monkeypatch, tmp_path):
    from codepulse.desktop.theme import desktop_wallpaper_host

    window = persistent_window
    old_path = seed_old_wallpaper(window, tmp_path)
    replacement = tmp_path / "replacement.png"
    save_picture(replacement, "red")
    flush = desktop_wallpaper_host.sync_settings
    seen = []

    def check(settings):
        seen.append(window.background_image_path)
        assert window.background_image_path == str(old_path)
        assert window._background_pixmap.toImage().pixelColor(0, 0) == QColor("blue")
        flush(settings)

    monkeypatch.setattr(desktop_wallpaper_host, "sync_settings", check)
    assert window._apply_background_selection(str(replacement))
    assert seen == [str(old_path)]
    assert window.background_image_path == window._settings.value("background_image")
    assert "wallpaper-" in window.background_image_path
    assert window._background_pixmap.toImage().pixelColor(0, 0) == QColor("red")
    assert old_path.is_file()


def test_selecting_same_visible_picture_checks_its_persisted_state(persistent_window, tmp_path):
    window = persistent_window
    old_path = seed_old_wallpaper(window, tmp_path)
    # A stale window may still display its old image after another settings
    # backend clears it. Selecting that visible image must actually commit it.
    window._settings.remove("background_image")
    window._settings.remove("background_name")
    window._settings.sync()
    assert window.background_image_path == str(old_path)
    assert window._apply_background_selection(str(old_path))
    assert window._settings.value("background_image") == window.background_image_path
    assert window._settings.value("background_name") == "original.png"
    assert not window._background_pixmap.isNull()


def test_success_broadcasts_wallpaper_and_crop_to_other_windows(persistent_window, tmp_path):
    window = persistent_window
    other = WallpaperWindow(window._settings)
    calls = []

    class Controller:
        def refresh(self):
            calls.append(True)
            apply_saved_background(other)

    window._appearance_controller = Controller()
    picture = tmp_path / "new.png"
    save_picture(picture, "red")
    assert window._apply_background_selection(str(picture))
    assert window._apply_background_layout("custom", "top", 2.5, .1, .8)
    assert len(calls) == 2
    assert read_background_state(window._settings) == {
        name: getattr(other, name) for name in BACKGROUND_FIELDS
    }
    assert other._background_pixmap.toImage().pixelColor(0, 0) == QColor("red")
    other.close()


def test_changed_settings_backend_applies_to_the_writing_window(persistent_window, tmp_path):
    window = persistent_window
    old_settings = window._settings
    window._settings = QSettings(str(tmp_path / "other-desktop.ini"), QSettings.Format.IniFormat)
    picture = tmp_path / "new.png"
    save_picture(picture, "red")
    assert window._apply_background_selection(str(picture))
    assert window.background_image_path == window._settings.value("background_image")
    assert not old_settings.contains("background_image")
    assert window._apply_background_layout("fill", "bottom")
    assert window.background_fit == "fill"
    assert window.background_position == "bottom"


def test_background_commit_can_retry_after_real_settings_access_error(persistent_window, tmp_path):
    window = persistent_window
    old = {name: getattr(window, name) for name in BACKGROUND_FIELDS}
    blocked = tmp_path / "blocked-parent"
    blocked.write_text("blocks the settings directory", encoding="utf-8")
    settings = QSettings(str(blocked / "desktop.ini"), QSettings.Format.IniFormat)
    window._settings = settings
    assert not window._apply_background_layout("custom", "top", 2.5, .1, .8)
    assert settings.status() == QSettings.Status.AccessError
    assert {name: getattr(window, name) for name in BACKGROUND_FIELDS} == old
    blocked.unlink()
    blocked.mkdir()
    assert window._apply_background_layout("custom", "top", 2.5, .1, .8)
    assert window.background_fit == "custom"
    assert window.background_zoom == 2.5
    assert window.background_focus_x == .1
    reopened = QSettings(settings.fileName(), settings.format())
    reopened.sync()
    assert reopened.status() == QSettings.Status.NoError
    assert reopened.value("background_fit") == "custom"


class FadingWindow(WallpaperWindow):
    """Real windows expose the crossfade hook; the plain stub deliberately does not."""

    def __init__(self, settings):
        super().__init__(settings)
        self.fade_count = 0

    def _start_background_fade(self):
        self.fade_count += 1


def test_changed_wallpaper_starts_one_crossfade_and_repeats_do_not(qapp, settings, tmp_path):
    path = tmp_path / "selected.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    window = FadingWindow(settings)
    assert apply_saved_background(window)
    assert window.fade_count == 1
    # 同一个签名再调一次必须早退，否则每次主题刷新都会重新叠化一遍。
    assert not apply_saved_background(window)
    assert window.fade_count == 1
    window.close()


def test_window_without_crossfade_hook_still_applies(qapp, settings, tmp_path):
    path = tmp_path / "selected.png"
    save_picture(path, "blue")
    settings.setValue("background_image", str(path))
    window = WallpaperWindow(settings)
    assert apply_saved_background(window)
    assert window._background_pixmap.width() > 0
    window.close()
