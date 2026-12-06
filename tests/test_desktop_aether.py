"""End-to-end contracts specific to the supplied Aether layout."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QListWidget
import pytest

from test_desktop_redesign import app, window, settle  # noqa: F401
from test_desktop_redesign import settle
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.conversation import Conversation
from codepulse.sessions import save_session, get_session_file_path


def test_artifact_opening_is_managed_internally(window):
    window._open_settings_now()
    page = window._settings_dialog
    assert page.findChild(SettingsSwitch, "settingsAutoArtifacts") is None
    assert window.preferences.auto_expand_artifacts is True
    page.reject()
    settle(window)
    assert window.preferences.auto_expand_artifacts is True


def test_font_search_opens_the_compact_conversation_size_setting(window):
    from PySide6.QtWidgets import QLineEdit, QComboBox
    from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice, SettingRow
    window._open_settings_now()
    page = window._settings_dialog
    page.findChild(QLineEdit, "settingsSearch").setText("字体")
    settle(window)
    assert page.findChild(QListWidget, "settingsCategories").currentRow() == category_row("general")
    rows = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert len(rows) == 1 and isinstance(rows[0].control, FontSizeChoice)
    assert rows[0].title.text() == '字号大小'
    page.findChild(QLineEdit, "settingsSearch").clear()
    from theme_actions import choose_theme
    assert page.findChild(QComboBox, "settingsTheme") is None
    for mode in (theme.DARK, theme.LIGHT):
        choose_theme(window, mode)
        settle(window)
        assert rows[0].control.isVisible()
        assert rows[0].control.palette().color(rows[0].control.foregroundRole()).name() == theme.token("ink")


def test_sidebar_click_surface_is_the_neutral_session_grey(window):
    """侧栏里点中/悬停那一层必须是中性灰——参考图里侧栏没有一处偏蓝。

    空间行原来用 `hover`(#f0f2f5)、导航按钮用 `sidebar_hover`(#e0e4e9)，两个都
    带蓝偏；点完焦点留在按钮上，整块就一直是"淡蓝"的。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QImage, QPainter, QRegion
    from PySide6.QtWidgets import QWidget

    def fill(widget):
        # 悬停/聚焦是同一条绘制分支，直接顶掉 `underMouse()` 更稳定。
        widget.underMouse = lambda: True
        image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            widget.render(painter, QPoint(0, 0), QRegion(), QWidget.RenderFlag.DrawChildren)
        finally:
            painter.end()
        # 行右端既没有图标也没有文字，采到的就是底色。
        return image.pixelColor(image.width() - 6, image.height() // 2)

    neutral = theme.token_color("session_selected")
    assert fill(window.project_buttons[window.project]) == neutral
    assert fill(window.schedules_button) == neutral


def test_project_row_discloses_history_and_only_session_selection_switches_directory(window):
    current_project, current_session = window.project, window.session_id
    second = window.project / "second"
    second.mkdir()
    history = Conversation()
    history.add_user("existing task")
    history.add_assistant("existing response")
    save_session(str(second), "existing", history, title="Existing history")
    archive = get_session_file_path(second, "existing")
    original = archive.read_bytes()
    window.project_registry.add(second)
    window._refresh_sessions()
    settle(window)
    QTest.mouseClick(window.project_buttons[second], Qt.MouseButton.LeftButton)
    settle(window)
    assert window.project == current_project and window.session_id == current_session
    assert window.sidebar_navigation.project_lists[second].isVisible()
    assert archive.read_bytes() == original
    window._open_selected_session(window.sidebar_navigation.project_lists[second].item(0))
    settle(window)
    assert window.selected_project == second
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.conversation.history[0].content == 'existing task'
    assert archive.read_bytes() == original


def test_navigation_keyboard_shortcut_keeps_current_chat(window):
    initial = window.navigation_sidebar.isVisible()
    draft = "keep this draft"
    window.input.setPlainText(draft)
    window.activateWindow()
    window.input.setFocus()
    QTest.keyClick(window.input, Qt.Key.Key_Backslash, Qt.KeyboardModifier.ControlModifier)
    settle(window)
    assert window.navigation_sidebar.isVisible() is not initial
    assert window.input.toPlainText() == draft


def test_code_has_readable_syntax_in_both_themes_after_switch(window):
    from PySide6.QtGui import QColor
    def luminance(color):
        parts = [color.redF(), color.greenF(), color.blueF()]
        return sum(weight*(x/12.92 if x <= .04045 else ((x+.055)/1.055)**2.4)
                   for x, weight in zip(parts, (.2126, .7152, .0722)))
    window._set_chat_mode(True)
    window._start_message("assistant")
    window._append('```python\n# comment\ndef validate(value: str):\n    return "ok" if value else 42\n```')
    row = window.transcript.current
    for mode in (theme.LIGHT, theme.DARK, theme.LIGHT):
        window.apply_theme(mode)
        settle(window)
        bg = luminance(QColor(theme.token("code_bg")))
        code_fragments = 0
        block = row.body.document().firstBlock()
        while block.isValid():
            cursor = block.begin()
            while not cursor.atEnd():
                fragment = cursor.fragment()
                if fragment.isValid() and fragment.charFormat().fontFixedPitch():
                    ink = luminance(fragment.charFormat().foreground().color())
                    a, b = sorted((bg, ink))
                    assert (b+.05)/(a+.05) >= 4.5, (mode, fragment.text())
                    code_fragments += 1
                cursor += 1
            block = block.next()
        assert code_fragments >= 5


@pytest.mark.parametrize("suffix,source", [
    (".md", "# Document title\n\nHello **world**."),
    (".html", "<h1>Document title</h1><p>Hello <strong>world</strong>.</p>"),
])
def test_artifact_preview_and_code_switch_without_changing_source(window, suffix, source):
    path = window.project / ("document" + suffix)
    path.write_text(source, encoding="utf-8")
    panel = window.file_workspace
    panel.open_file(path)
    for _ in range(60):
        QTest.qWait(20)
        if panel._preview_kind == "text" and panel.pages.currentWidget() is not panel.text:
            break
    # Markdown 走 QTextDocument；`.html` 的「预览」是 Chromium（见 HtmlPreview）。
    assert panel.pages.currentWidget() is (
        panel.document_preview if suffix == ".md" else panel._html_preview_page)
    panel.view_modes.setCurrentIndex(1)
    assert panel.pages.currentWidget() is panel.text
    assert panel.text.toPlainText() == source
    panel.view_modes.setCurrentIndex(0)
    window.apply_theme(theme.DARK)
    settle(window)
    if suffix == ".md":
        assert "Document title" in panel.document_preview.toPlainText()
    else:
        assert panel.pages.currentWidget() is panel._html_preview_page
    assert path.read_text(encoding="utf-8") == source
