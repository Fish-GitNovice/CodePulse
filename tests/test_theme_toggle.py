"""One persistent theme action and a reveal of the actual updated window."""
from dataclasses import replace
import math
from time import perf_counter

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton, QWidget

from codepulse import desktop_panels, desktop_theme as theme
from codepulse.desktop_settings_widgets import FontSizeChoice
from codepulse.desktop_theme_transition import ThemeReveal, ThemeToggleButton, toggle_theme
from codepulse.desktop_chat import ChatMessage
from test_desktop_redesign import app, window, settle


def complete(window, app):
    reveal = window._theme_reveal
    reveal.animation.setCurrentTime(reveal.animation.duration())
    app.processEvents()
    assert window._theme_reveal is None


def test_theme_action_is_single_and_immediately_before_conversation_menu(window, app):
    toggle, = window.findChildren(ThemeToggleButton)
    menu = window.findChild(QPushButton, 'conversationMenu')
    header = window.conversation_header.layout()
    assert header.indexOf(toggle) + 1 == header.indexOf(menu)
    assert toggle.isVisible()
    window._open_settings_now()
    page = window._settings_dialog
    assert page.findChild(QWidget, 'settingsTheme') is None
    assert len(window.findChildren(ThemeToggleButton)) == 1


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_click_persists_opposite_theme_and_reveals_from_top_right_corner(window, app, initial):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    settle(window)
    before = window.grab().toImage()
    target = 'dark' if initial == 'light' else 'light'
    QTest.mouseClick(window.theme_toggle, Qt.MouseButton.LeftButton)
    reveal = window._theme_reveal
    assert isinstance(reveal, ThemeReveal)
    reveal.animation.pause()
    reveal.animation.setCurrentTime(0)
    expected = window.rect().topRight()
    assert reveal.origin.toPoint() == expected
    assert expected.x() > window.width() / 2 and expected.y() < window.height() / 3
    assert reveal.max_radius > math.hypot(expected.x(), window.height() - expected.y())
    assert window.preferences.theme == theme.current() == target
    assert window._settings.value('preferences/theme') == target
    assert window.theme_toggle.accessibleName() == ('切换为浅色' if target == 'dark' else '切换为深色')
    assert not toggle_theme(window), 'A second click must not race an active transition.'
    # Sample a regular grid, comparing both the old frame and the live target.
    reveal.hide()
    after = window.grab().toImage()
    reveal.show()
    reveal.raise_()
    radius = reveal.max_radius * .45
    reveal.set_radius(radius)
    mixed = window.grab().toImage()
    dpr = mixed.devicePixelRatio()
    inside = outside = 0
    for x in range(40, window.width() - 40, 100):
        for y in range(80, window.height() - 40, 90):
            point = QPoint(round(x * dpr), round(y * dpr))
            old, new = before.pixelColor(point), after.pixelColor(point)
            if old == new:
                continue
            distance = math.hypot(x - expected.x(), y - expected.y())
            if distance < radius - 8:
                assert mixed.pixelColor(point) == new
                inside += 1
            elif distance > radius + 8:
                assert mixed.pixelColor(point) == old
                outside += 1
    assert inside > 0 and outside > 0
    reveal.finish()
    app.processEvents()
    assert window._theme_reveal is None


def test_new_theme_survives_font_edit_and_closing_settings(window, app):
    window._open_settings_now()
    choice = window._settings_dialog.findChild(FontSizeChoice, 'appearance_chat_font_size')
    choice.setValue(17)
    assert window._appearance_preview is None
    window.theme_toggle.click()
    target = window.preferences.theme
    complete(window, app)
    choice.setValue(19)
    window._settings_dialog.reject()
    assert window.preferences.theme == target
    assert desktop_panels.load_window_preferences(window.project, 1, settings=window._settings).theme == target


def test_animation_reuses_cached_frames_without_recapturing_window(window, app, monkeypatch):
    window.theme_toggle.click()
    reveal = window._theme_reveal
    reveal.animation.pause()
    assert not reveal.target_snapshot.isNull()
    assert reveal.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    def unexpected_capture(*args):
        pytest.fail('Animation frames must not recapture the widget tree.')
    monkeypatch.setattr(window, 'grab', unexpected_capture)
    for index in range(1, 8):
        reveal.animation.setCurrentTime(index * reveal.animation.duration() // 8)
        app.processEvents()
    reveal.finish()


def test_failed_save_and_resize_remove_overlay_without_stranding_input(window, app, monkeypatch):
    before = window.preferences.theme
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError('test disk failure')
        patch.setattr(desktop_panels, 'save_window_preferences', fail)
        assert not toggle_theme(window)
    assert window._theme_reveal is None
    assert window.preferences.theme == before
    window.theme_toggle.click()
    assert window._theme_reveal is not None
    window.resize(window.width() - 20, window.height() - 20)
    settle(window)
    assert window._theme_reveal is None
    assert not any(item.isVisible() for item in window.findChildren(ThemeReveal))


@pytest.mark.parametrize('initial', ['light', 'dark'])
def test_long_history_theme_work_is_limited_to_visible_rows(window, app, monkeypatch, initial):
    window._apply_settings(replace(window.preferences, theme=initial), changed_fields={'theme'})
    window._set_chat_mode(True)
    page = window.transcript
    with page.restore_batch():
        for index in range(90):
            page.start_message('user', f'问题 {index}')
            page.start_message('assistant', '正文与 **重点**、`code`。\n\n' * 18)
    settle(window)
    rows = tuple(page.messages)
    old_style = window.styleSheet()
    bar = page.verticalScrollBar()
    old_scroll = bar.value()
    recolored = []
    original = ChatMessage._recolor_text
    def observe(row):
        recolored.append(row)
        return original(row)
    monkeypatch.setattr(ChatMessage, '_recolor_text', observe)
    began = perf_counter()
    window.theme_toggle.click()
    assert perf_counter() - began < .8
    assert window.styleSheet() == old_style
    assert 0 < len(recolored) < 8, 'Offscreen history must not be repainted on click.'
    assert len(recolored) == len(set(recolored)), 'One theme change must not recolor a row three times.'
    complete(window, app)
    assert tuple(page.messages) == rows
    assert abs(bar.value() - old_scroll) <= 2
    # Scrolling reveals old rows in the new theme, with identical text/font.
    bar.setValue(0)
    app.processEvents()
    first = rows[0]
    assert first._appearance_signature[0] == theme.current()
    assert first in recolored
    assert first.body.toPlainText() == '问题 0'
    from codepulse import desktop_typography
    assert first.body.document().begin().begin().fragment().charFormat().foreground().color().name() == desktop_typography.INK
