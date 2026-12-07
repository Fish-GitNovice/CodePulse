"""Font preferences must survive Qt stylesheet polishing and streamed Markdown."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QLabel

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ToolRecord


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="offline", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.ensurePolished()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def text_fragments(browser):
    block = browser.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.text().strip():
                yield fragment.text(), fragment.charFormat()
            iterator += 1
        block = block.next()


def test_selected_family_survives_parent_qss_polish_and_theme_switch(window):
    # The parent specifies the default rounded family. Local family declarations
    # must preserve a user's deliberate alternate face when Qt repolishes it.
    family = "Segoe UI"
    preferences = replace(window.preferences, chat_font_family=family, chat_font_size=18)
    message = window._start_message("user", "输入框与正文的字体应一致")
    window._apply_appearance(preferences)
    for mode in ("light", "dark", "light"):
        window.apply_theme(mode)
        window.input.ensurePolished()
        message.body.ensurePolished()
        assert window.input.font().families()[:2] == [typography.LATIN_FONT_FAMILY, family]
        assert message.body.font().families()[:2] == [typography.LATIN_FONT_FAMILY, family]
        assert window.input.font().pixelSize() == 18
        assert message.body.font().pixelSize() == 18
        assert typography.font_css(family) in window.input.styleSheet()
        assert typography.font_css(family) in message.body.styleSheet()
        assert all(fmt.fontFamilies()[:2] == [typography.LATIN_FONT_FAMILY, family]
                   for _, fmt in text_fragments(message.body))


@pytest.mark.parametrize("family", [typography.FONT_FAMILY, "Segoe UI"])
def test_markdown_render_flags_survive_stream_deltas_without_losing_emphasis(window, family):
    preferences = replace(window.preferences, chat_font_family=family, chat_font_size=18)
    window._apply_appearance(preferences)
    message = window._start_message("assistant", "")
    message.append("正文与 **加粗文字**，以及 *斜体文字*、`inline code`。\n\n```python\nvalue = 1\n```\n")
    message.append("\n代码后的普通文字。")
    fragments = list(text_fragments(message.body))
    assert any("加粗文字" in text and fmt.fontWeight() == 700 for text, fmt in fragments)
    assert any("斜体文字" in text and fmt.fontItalic() for text, fmt in fragments)
    assert any("inline code" in text and fmt.fontFixedPitch() for text, fmt in fragments)
    for text, fmt in fragments:
        code = fmt.fontFixedPitch()
        inline_code = code and "inline code" in text
        expected = typography.text_font(18, mono=code, family=family)
        if not code and fmt.fontWeight() >= 600:
            expected = typography.emphasis_font(18, family=family)
        assert fmt.fontHintingPreference() == expected.hintingPreference()
        assert fmt.fontStyleStrategy() == expected.styleStrategy()
        assert fmt.fontFamilies()[:2] == [(typography.CODE_FONT_FAMILY if code else typography.LATIN_FONT_FAMILY),
                                          ("Consolas" if code else family)]
        if inline_code:
            assert fmt.fontWeight() == typography.font_weight(family, mono=False)
            assert fmt.font().pixelSize() == 18
        elif code or fmt.fontWeight() < 600:
            assert fmt.fontWeight() == expected.weight()
        assert fmt.foreground().color().alpha() == 255


def test_the_card_shadow_and_conversation_fade_survive(window):
    # 空会话的问候标题（按时间问候）回来了，这里守另外两件事：
    # 输入卡不再挂模糊投影（现版是有描边的内嵌卡，见 LiquidPanel.paintEvent 的
    # composer 分支），而对话区顶部的边缘渐隐必须还在——它常被"去模糊"顺手删掉。
    assert window.findChild(QLabel, "hero") is not None
    assert window.composer.graphicsEffect() is None
    assert window.transcript.viewport().graphicsEffect() is window.transcript.edge_fade


def test_heading_and_bold_text_keep_the_body_rendering_settings(window):
    message = window._start_message('assistant',
        '建议的修复优先级\n\n**建议的修复优先级**\n\n## 建议的修复优先级')
    for mode in ('light', 'dark', 'light'):
        window.apply_theme(mode)
        fragments = list(text_fragments(message.body))
        regular = next(fmt for text, fmt in fragments if fmt.fontWeight() == typography.font_weight())
        bold = [fmt for text, fmt in fragments if fmt.fontWeight() >= 600]
        assert len(bold) >= 2
        for fmt in bold:
            assert fmt.fontFamilies() == regular.fontFamilies()
            assert fmt.fontHintingPreference() == regular.fontHintingPreference()
            assert fmt.fontStyleStrategy() == regular.fontStyleStrategy()
            assert fmt.fontLetterSpacingType() == regular.fontLetterSpacingType()
            assert fmt.fontLetterSpacing() == regular.fontLetterSpacing()


def test_tool_output_keeps_regular_monospace_under_rounded_parent_qss(window):
    record = ToolRecord(ToolEvent("font-check", "run", {"command": "echo test"}, ToolPhase.START), window)
    record.content.ensurePolished()
    font = record.content.font()
    assert font.families()[0] == typography.CODE_FONT_FAMILY
    assert "Consolas" in font.families()
    assert font.weight() == 400
    assert font.styleStrategy() == typography.text_font(14, mono=True).styleStrategy()


def test_interface_family_stays_separate_from_reading_and_code_across_refreshes(window):
    from PySide6.QtGui import QFontInfo
    from codepulse.desktop.theme.desktop_popup import refresh_popup_fonts
    from codepulse.font_catalog import UI_FONT_FAMILY
    from codepulse.glass.controls import GlassSessionPopup

    message = window._start_message('assistant', '正文 **重点** 与 `inline code`')
    window._open_settings_now()
    page = window._settings_dialog
    label = next(label for label in page.findChildren(QLabel) if label.text() == '字号大小')
    menu = GlassSessionPopup(window, [('打开文件夹', lambda: None)])
    try:
        for size, family, mode in [(13, 'Segoe UI', 'light'), (18, typography.FONT_FAMILY, 'dark'),
                                   (16, 'Segoe UI', 'light')]:
            window._apply_appearance(replace(window.preferences, chat_font_family=family, chat_font_size=size))
            window.apply_theme(mode)
            refresh_popup_fonts(menu)
            QApplication.processEvents()
            for widget in (window, label, menu.rows[0], window.recent_heading):
                widget.ensurePolished()
                assert QFontInfo(widget.font()).family() == typography.LATIN_FONT_FAMILY
                assert widget.font().families()[:2] == [typography.LATIN_FONT_FAMILY, UI_FONT_FAMILY]
            assert window.input.font().families()[:2] == [typography.LATIN_FONT_FAMILY, family]
            assert window.input.font().pixelSize() == size
            fragments = list(text_fragments(message.body))
            assert all(fmt.fontFamilies()[:2] == [(typography.CODE_FONT_FAMILY if fmt.fontFixedPitch() else typography.LATIN_FONT_FAMILY),
                                                  ('Consolas' if fmt.fontFixedPitch() else family)]
                       for _, fmt in fragments)
            assert any(fmt.fontFixedPitch() for _, fmt in fragments)
            assert any(fmt.fontWeight() == 700 for _, fmt in fragments)
    finally:
        menu.close()
        page.reject()
