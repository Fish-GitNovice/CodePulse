"""Theme drafts, committed appearance and project transitions must not overwrite each other."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QComboBox

from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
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
    from theme_actions import choose_theme as choose
    window._open_settings_now()
    page = window._settings_dialog
    assert page is not None
    assert page.findChild(QComboBox, "settingsTheme") is None
    choose(window, name)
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
def test_explicit_choice_survives_system_notification(window, monkeypatch, chosen):
    """显式选择即改即存；系统配色变化不得把人拽回跟随系统。"""
    scheme = controlled_system(monkeypatch)
    window._apply_settings(replace(window.preferences, theme=theme.SYSTEM), changed_fields={"theme"})
    choose_theme(window, chosen)
    assert window.preferences.theme == chosen
    scheme["value"] = theme.DARK if chosen == theme.LIGHT else theme.LIGHT
    window._on_system_scheme_changed()
    assert theme.current() == chosen
    assert window.preferences.theme == chosen


def test_system_mode_tracks_system_and_closing_settings_keeps_it(window, monkeypatch):
    """跟随系统档位随系统变化；关闭设置页不会回滚已经生效的值。"""
    scheme = controlled_system(monkeypatch)
    page = choose_theme(window, theme.SYSTEM)
    assert window.preferences.theme == theme.SYSTEM
    scheme["value"] = theme.DARK
    window._on_system_scheme_changed()
    assert theme.current() == theme.DARK
    page.reject()
    QApplication.processEvents()
    assert theme.current() == theme.DARK
    assert window.preferences.theme == theme.SYSTEM


def test_font_change_keeps_committed_theme_and_is_persisted(window):
    page = choose_theme(window, theme.DARK)
    page.findChild(FontSizeChoice, "appearance_chat_font_size").setValue(18)
    window._restore_preferences()
    assert theme.current() == theme.DARK
    assert window._appearance_preferences.theme == theme.DARK
    assert window._appearance_preferences.chat_font_size == 18
    assert window.input.font().pixelSize() == 18
    assert window.preferences.theme == theme.DARK
    assert load_preferences(window.preferences_path, len(window.providers)).chat_font_size == 18


def test_cancel_does_not_roll_back_immediate_changes(window):
    page = choose_theme(window, theme.DARK)
    assert window._apply_settings(replace(window.preferences, theme=theme.DARK, chat_font_size=18))
    page.reject()
    QApplication.processEvents()
    assert window.preferences.theme == theme.DARK
    assert theme.current() == theme.DARK
    assert window._appearance_preferences.chat_font_size == 18
    assert window.input.font().pixelSize() == 18


def test_restore_preferences_does_not_persist_selector_signals(window, monkeypatch):
    writes = []
    original = desktop_panels.save_window_preferences

    def save(*args, **kwargs):
        writes.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(desktop_panels, "save_window_preferences", save)
    from codepulse.desktop.chat.desktop_model_selection import model_key
    window.preferences = replace(window.preferences, provider_index=1,
                                 provider_key=model_key(window.providers[1]),
                                 permission_mode="bypassPermissions", capability_mode="fast")
    window._restore_preferences()
    assert writes == [], "Restoring controls must not write the old in-memory appearance back."
    assert window.provider_menu.currentIndex() == 1
    assert window.permission_menu.currentData() == "bypassPermissions"
    assert window.capability_menu.currentData() == "fast"


def test_project_switch_does_not_carry_appearance_into_new_project(window, tmp_path):
    other = tmp_path / "other-project"
    other.mkdir()
    path = desktop_panels.preferences_path(other)
    save_preferences(path, Preferences(theme=theme.SYSTEM, chat_font_family="Noto Sans SC",
                                       enabled_tools=("read",)))
    page = choose_theme(window, theme.DARK)
    page.findChild(FontSizeChoice, "appearance_chat_font_size").setValue(18)
    window._set_project(other, opened=True)
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert window._appearance_preview is None
    assert window.project == other.resolve()
    reloaded = load_preferences(path, len(window.providers))
    assert reloaded.theme == theme.SYSTEM, "旧项目的外观不得写进新项目"
    # 外观是应用级设置（共用一份 QSettings），切项目不重载它；
    # 这里要守的是「别把上一个项目的选择写进新项目的偏好文件」。
    assert theme.current() == theme.DARK


def test_save_failure_is_reported_without_pretending_to_persist(window, monkeypatch):
    """落盘失败要说出来，并且磁盘上确实没有这次改动。"""
    from PySide6.QtWidgets import QLabel
    page = choose_theme(window, theme.DARK)
    before = window.preferences_path.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError("模拟设置存储失败")

    monkeypatch.setattr(desktop_panels, "save_window_preferences", fail)
    page.findChild(FontSizeChoice, "appearance_chat_font_size").setValue(18)
    QApplication.processEvents()
    assert window.preferences_path.read_bytes() == before
    feedback = page.findChild(QLabel, "settingsFeedback")
    shown = (feedback.text() if feedback is not None else "") + window.status.text()
    assert "保存设置失败" in shown
