"""Regression coverage for cached paint values and incremental tool text."""
from types import SimpleNamespace
import subprocess
import sys

import pytest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTextBrowser

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ToolRecord, _navigation_text


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("animated", [False, True])
@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_cached_colors_are_owned_values(app, animated, mode):
    previous = theme.current(), theme.animation_enabled()
    try:
        theme.set_theme(mode)
        theme.set_animation_theme(animated)
        for make in (lambda: theme.token_color('table_bg'),
                     lambda: theme.paint_color('ink'),
                     lambda: theme.paint_color('#123456'),
                     lambda: theme.animation_surface_color(hover=True)):
            expected = make().rgba()
            value = make()
            value.setAlpha(0)
            value.setRed(255)
            assert make().rgba() == expected
    finally:
        theme.set_theme(previous[0])
        theme.set_animation_theme(previous[1])


def test_navigation_reuses_text_until_document_changes(app, monkeypatch):
    body = QTextBrowser()
    body.setPlainText('first\n  prompt')
    message = SimpleNamespace(body=body)
    original = body.toPlainText
    calls = []
    def read():
        calls.append(True)
        return original()
    monkeypatch.setattr(body, 'toPlainText', read)
    assert _navigation_text(message) == 'first prompt'
    assert _navigation_text(message) == 'first prompt'
    assert len(calls) == 1
    body.setPlainText('edited')
    assert _navigation_text(message) == 'edited'
    assert len(calls) == 2
    replacement = QTextBrowser()
    replacement.setPlainText('replacement')
    message.body = replacement
    assert _navigation_text(message) == 'replacement'


def test_tool_text_appends_without_reset_and_falls_back(app, monkeypatch):
    content = QPlainTextEdit()
    record = SimpleNamespace(name='raw', content=content, output='', _sync_card=lambda: None)
    original = content.setPlainText
    resets = []
    def reset(text):
        resets.append(text)
        original(text)
    monkeypatch.setattr(content, 'setPlainText', reset)
    ToolRecord._set_content(record, 'args', 'one')
    cursor = content.textCursor()
    cursor.setPosition(6)
    cursor.setPosition(9, QTextCursor.MoveMode.KeepAnchor)
    content.setTextCursor(cursor)
    ToolRecord._set_content(record, 'args', 'one\ntwo😀')
    assert content.toPlainText() == 'args\n\none\ntwo😀'
    assert content.textCursor().selectedText() == 'one'
    assert len(resets) == 1
    ToolRecord._set_content(record, 'args', 'replacement')
    assert len(resets) == 2
    assert content.toPlainText() == 'args\n\nreplacement'
    ToolRecord._set_content(record, 'args', 'x' * 31000)
    assert len(resets) == 3
    assert content.toPlainText().startswith('args\n\n' + 'x' * 29994)
    ToolRecord._set_content(record, 'args', 'x' * 32000)
    assert len(resets) == 3


def test_registry_and_account_imports_leave_heavy_dependencies_unloaded():
    result = subprocess.run([sys.executable, '-c',
        "import sys; import codepulse.account; "
        "from codepulse.tool import new_default_registry; new_default_registry(); "
        "assert 'httpx' not in sys.modules; assert 'PIL.Image' not in sys.modules"],
        capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("animated", [False, True])
def test_startup_warms_chromium_after_handoff_only(app, monkeypatch, tmp_path, animated):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.workspace import desktop_workspace_browser
    from codepulse.desktop.shell import desktop_startup_geometry
    from codepulse.desktop.settings import desktop_settings

    timers, warmed, terminals, chats = [], [], [], []
    monkeypatch.setattr(desktop_glass.QTimer, 'singleShot',
                        lambda delay, *args: timers.append((delay, args[-1])))
    monkeypatch.setattr(desktop_workspace_browser, 'prewarm_web_engine', lambda: warmed.append(True))
    monkeypatch.setattr(desktop_startup_geometry, 'prepare_startup_geometry', lambda *a, **kw: None)
    monkeypatch.setattr(desktop_glass, 'load_user_fonts', lambda: None)
    settings = QSettings(str(tmp_path / 'settings.ini'), QSettings.Format.IniFormat)
    monkeypatch.setattr(desktop_settings, 'open_desktop_settings', lambda: settings)
    monkeypatch.setattr(app, 'exec', lambda: 0)

    class Window(QWidget):
        def __init__(self, *a, **kw):
            super().__init__()
            self._settings = settings
            self.file_workspace = SimpleNamespace(warm_terminal=lambda: terminals.append(True))
        def warm_chat_surface(self):
            chats.append(True)

    monkeypatch.setattr(desktop_glass, 'SilverDesktopApp', Window)

    class Splash(QWidget):
        def bump(self, *args):
            pass
        def finish(self, window):
            self.window = window

    splash = Splash()
    if animated:
        splash.when_ready = lambda callback: callback()
    try:
        desktop_glass.main(startup_splash=splash)
        assert bool(warmed) is not animated
        assert bool(terminals) is not animated
        assert bool(chats) is not animated
        if animated:
            callback = next(cb for delay, cb in timers if delay == 1500)
            callback()
            assert not warmed
            assert timers[-1][0] == 100
            splash.hide()
            timers[-1][1]()
            assert warmed == [True]
            assert terminals == [True]
            assert chats == [True]
    finally:
        splash.close()
        if hasattr(splash, 'window'):
            splash.window.close()
