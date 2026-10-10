"""Theme drafts, committed appearance and project transitions must not overwrite each other."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QSlider

from codepulse import desktop_glass, desktop_panels, desktop_theme as theme
from codepulse.preferences import Preferences, load_preferences, save_preferences


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def make_window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="first", model="first-model"),
                 SimpleNamespace(name="second", model="second-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    windows = []

    def create(project):
        project.mkdir(parents=True, exist_ok=True)
        client = desktop_glass.SilverDesktopApp(project)
        client.user_config_path = tmp_path / "unused-user-config.yaml"
        client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        client.show()
        qapp.processEvents()
        windows.append(client)
        return client

    yield create
    for client in windows:
        client.close()
        client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(theme.LIGHT)


@pytest.fixture
def window(make_window, tmp_path):
    project = tmp_path / "first-project"
    save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT))
    return make_window(project)


def choose_theme(window, name):
    window._open_settings_now()
    page = window._settings_dialog
    assert page is not None
    box = page.findChild(QComboBox, "settingsTheme")
    box.setCurrentIndex(box.findData(name))
    QApplication.processEvents()
    return page


def controlled_system(monkeypatch, initial=theme.LIGHT):
    scheme = {"value": initial}
    original = theme.resolve

    def resolve(name, *, app=None):
        return scheme["value"] if name == theme.SYSTEM else original(name, app=app)

    monkeypatch.setattr(theme, "resolve", resolve)
    return scheme


@pytest.mark.parametrize("chosen", [theme.LIGHT, theme.DARK])
def test_explicit_preview_survives_system_notification(window, monkeypatch, chosen):
    scheme = controlled_system(monkeypatch)
    window._apply_settings(replace(window.preferences, theme=theme.SYSTEM), changed_fields={"theme"})
    choose_theme(window, chosen)
    scheme["value"] = theme.DARK if chosen == theme.LIGHT else theme.LIGHT
    window._on_system_scheme_changed()
    assert theme.current() == chosen
    assert window.preferences.theme == theme.SYSTEM  # Preview is not a save.


def test_system_preview_tracks_system_when_committed_theme_is_explicit(window, monkeypatch):
    scheme = controlled_system(monkeypatch)
    page = choose_theme(window, theme.SYSTEM)
    scheme["value"] = theme.DARK
    window._on_system_scheme_changed()
    assert theme.current() == theme.DARK
    assert window.preferences.theme == theme.LIGHT
    page.reject()
    assert theme.current() == theme.LIGHT


def test_font_slider_and_refresh_keep_the_draft_theme(window):
    page = choose_theme(window, theme.DARK)
    page.findChild(QComboBox, "appearance_chat_font_family").setCurrentText("Microsoft YaHei UI")
    page.findChild(QSlider, "appearance_chat_font_size").setValue(19)
    window._restore_preferences()
    assert theme.current() == theme.DARK
    assert window._appearance_preferences.theme == theme.DARK
    assert window._appearance_preferences.chat_font_size == 19
    assert window.input.font().pixelSize() == 19
    assert window.preferences.theme == theme.LIGHT


def test_accept_never_temporarily_reapplies_the_old_theme(window, monkeypatch):
    page = choose_theme(window, theme.DARK)
    calls = []
    original = window.apply_theme

    def apply(name):
        calls.append(name)
        return original(name)

    monkeypatch.setattr(window, "apply_theme", apply)
    page.accept()
    QApplication.processEvents()
    assert theme.LIGHT not in calls, "Saving a dark draft must not flash the old light theme."
    assert window.preferences.theme == theme.DARK
    assert window._appearance_preferences.theme == theme.DARK
    assert theme.current() == theme.DARK


def test_cancel_restores_current_committed_preferences_instead_of_open_snapshot(window):
    page = choose_theme(window, theme.DARK)
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK, chat_font_size=20))
    page.reject()
    QApplication.processEvents()
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK
    assert window._appearance_preferences.chat_font_size == 20
    assert window.input.font().pixelSize() == 20


def test_restore_preferences_does_not_persist_selector_signals(window, monkeypatch):
    writes = []
    original = desktop_panels.save_window_preferences

    def save(*args, **kwargs):
        writes.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(desktop_panels, "save_window_preferences", save)
    window.preferences = replace(window.preferences, provider_index=1,
                                 permission_mode="bypassPermissions", capability_mode="fast")
    window._restore_preferences()
    assert writes == [], "Restoring controls must not write the old in-memory appearance back."
    assert window.provider_menu.currentIndex() == 1
    assert window.permission_menu.currentData() == "bypassPermissions"
    assert window.capability_menu.currentData() == "fast"


def test_project_switch_closes_old_draft_without_saving_it(window, tmp_path):
    other = tmp_path / "other-project"
    other.mkdir()
    path = desktop_panels.preferences_path(other)
    save_preferences(path, Preferences(theme=theme.SYSTEM, chat_font_family="Noto Sans SC",
                                       enabled_tools=("read_file",)))
    before = path.read_bytes()
    page = choose_theme(window, theme.DARK)
    page.findChild(QSlider, "appearance_chat_font_size").setValue(19)
    window._set_project(other, opened=True)
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert window._appearance_preview is None
    assert window.project == other.resolve()
    assert window.preferences.theme == theme.LIGHT
    assert theme.current() == theme.LIGHT
    assert path.read_bytes() == before, "A previous project's draft must not be saved into the new project."


def test_save_failure_restores_committed_theme_and_leaves_disk_unchanged(window, monkeypatch):
    before = window.preferences_path.read_bytes()
    page = choose_theme(window, theme.DARK)
    page.findChild(QSlider, "appearance_chat_font_size").setValue(19)

    def fail(*_args, **_kwargs):
        raise OSError("模拟设置存储失败")

    monkeypatch.setattr(desktop_panels, "save_window_preferences", fail)
    page.accept()
    assert window._settings_dialog is None
    assert window.preferences.theme == theme.LIGHT
    assert window._appearance_preview is None
    assert theme.current() == theme.LIGHT
    assert window.input.font().pixelSize() == window.preferences.chat_font_size
    assert window.preferences_path.read_bytes() == before
    assert "保存设置失败" in window.status.text()


def test_saved_theme_and_font_survive_project_change_and_restart(window, make_window, tmp_path):
    page = choose_theme(window, theme.DARK)
    page.findChild(QSlider, "appearance_chat_font_size").setValue(19)
    page.accept()
    other = tmp_path / "old-light-project"
    other.mkdir()
    save_preferences(desktop_panels.preferences_path(other), Preferences(theme=theme.LIGHT,
                                                                        chat_font_size=14))
    window._set_project(other, opened=True)
    assert theme.current() == theme.DARK
    assert window.preferences.chat_font_size == 19
    window.close()
    restarted = make_window(other)
    assert restarted.preferences.theme == theme.DARK
    assert restarted.preferences.chat_font_size == 19
    assert theme.current() == theme.DARK
    assert restarted.input.font().pixelSize() == 19
    assert load_preferences(desktop_panels.preferences_path(other), 2).theme == theme.LIGHT
