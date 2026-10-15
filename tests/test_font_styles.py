"""Font preferences must survive Qt stylesheet polishing and streamed Markdown."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QLabel

from codepulse import desktop_glass, desktop_typography as typography
from codepulse.agent import Phase, ToolEvent
from codepulse.desktop_chat import ToolRecord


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
        assert window.input.font().families()[0] == family
        assert message.body.font().families()[0] == family
        assert window.input.font().pixelSize() == 18
        assert message.body.font().pixelSize() == 18
        assert typography.font_css(family) in window.input.styleSheet()
        assert typography.font_css(family) in message.body.styleSheet()
        assert all(fmt.fontFamilies()[0] == family for _, fmt in text_fragments(message.body))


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
    for _, fmt in fragments:
        code = fmt.fontFixedPitch()
        expected = typography.text_font(18, mono=code, family=family)
        assert fmt.fontHintingPreference() == expected.hintingPreference()
        assert fmt.fontStyleStrategy() == expected.styleStrategy()
        assert fmt.fontFamilies()[0] == ("Consolas" if code else family)
        if code or fmt.fontWeight() < 600:
            assert fmt.fontWeight() == expected.weight()
        assert fmt.foreground().color().alpha() == 255


def test_welcome_text_has_no_blurred_text_effect(window):
    title = window.findChild(QLabel, "hero")
    assert title is not None
    assert title.graphicsEffect() is None
    # Keep the card's soft shadow and the established conversation edge fade.
    assert window.composer.graphicsEffect() is not None
    assert window.transcript.viewport().graphicsEffect() is window.transcript.edge_fade


def test_tool_output_keeps_regular_monospace_under_rounded_parent_qss(window):
    record = ToolRecord(ToolEvent("font-check", "bash", {"command": "echo test"}, Phase.START), window)
    record.content.ensurePolished()
    font = record.content.font()
    assert font.families()[0] == "Consolas"
    assert font.weight() == 400
    assert font.styleStrategy() == typography.text_font(14, mono=True).styleStrategy()
