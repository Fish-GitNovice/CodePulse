"""Regression coverage for code cards next to live Markdown paragraphs."""
import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_stream import MarkdownStream


@pytest.fixture
def row():
    app = QApplication.instance() or QApplication([])
    message = ChatMessage("assistant", "")
    message.set_width(760)
    message._generating = True
    message.stream_animation = False
    yield message
    message.deleteLater()
    app.sendPostedEvents(message, QEvent.Type.DeferredDelete)


def _send(row, text):
    row.stream.text(text)
    row.stream.flush(animate=True)
    row.stream.timer.stop()
    assert not row.stream.pending()


@pytest.mark.parametrize("marker", ["```", "~~~"])
@pytest.mark.parametrize("ending", ["", "\n"])
def test_whole_card_matches_general_parser_and_per_line_highlight(row, monkeypatch, marker, ending):
    from codepulse.desktop.chat import desktop_chat_code as cards

    # Numeric substitutions in identifiers, keys, values and comments must
    # not change ink. Include a different token sequence of the same length.
    lines = [f'return fn{i}("k{i}": {i}.23) # {i}' for i in range(100, 250)]
    lines[10] = lines[10].replace("return", "Result")
    lines[20] = 'return 中文("值": 123)'
    lines[30] = "x" * 600
    source = marker + "python\n" + "\n".join(lines) + "\n" + marker + ending

    def render():
        _send(row, source)
        doc = row.body.document()
        initial = doc.toHtml(), row._code_buttons[0]._code_text, list(row.body._code_cards)
        row.stream.finish()
        return initial, doc.toHtml(), doc.toPlainText()

    assert MarkdownStream._single_closed_card(source) == ("python", "\n".join(lines), True)
    actual = render()
    row.reset_body()
    monkeypatch.setattr(MarkdownStream, "_single_closed_card", staticmethod(lambda source: None))
    monkeypatch.setattr(cards, "_DIGIT_SHAPE", bytes(range(256)))
    assert render() == actual


@pytest.mark.parametrize("source", [
    "````py\na\nb\n```\n", "```py`\na\nb\n```\n", "~~~py\na\nb\n~~~\ntext\n~~~\n",
    "```py\na\r\nb\n```\n", "~~~py\na\u2028b\nc\n~~~\n", "~~~py\na\n~~~\n",
    "```py\n\na\nb\n```\n", "~~~py\na\nb\n~~~\n\n", "  ~~~py\na\nb\n~~~\n",
])
def test_ambiguous_card_uses_general_parser(source):
    assert MarkdownStream._single_closed_card(source) is None


@pytest.mark.parametrize("marker", ["```", "~~~"])
@pytest.mark.parametrize("suffix", ["\n", "\n**后续**说明"])
def test_initial_card_does_not_reimport_code_as_markdown(row, marker, suffix, monkeypatch):
    code = "return call(42)\n" * 300
    original = row._markdown_fragment

    def check(text, **kwargs):
        assert "return call" not in text
        return original(text, **kwargs)

    monkeypatch.setattr(row, "_markdown_fragment", check)
    _send(row, marker + "python\n" + code + marker + "\n" + suffix)
    assert row._code_buttons[0]._code_text == code.rstrip()
    assert len(row.body._code_cards) == 1
    row.stream.finish()
    assert row.body.toPlainText() == (code + ("后续说明" if suffix.strip() else "")).rstrip()


def test_appending_complete_paragraph_keeps_coloured_card(row, monkeypatch):
    code = "return call(42)\n" * 300
    _send(row, "```python\n" + code + "```\n")
    first = row.body.document().firstBlock()
    ink = first.begin().fragment().charFormat()
    original = row._highlight_code_blocks

    def check(ranges, **kwargs):
        assert not ranges
        return original(ranges, **kwargs)

    monkeypatch.setattr(row, "_highlight_code_blocks", check)
    _send(row, "\n**后续**说明\n\n")
    assert first.isValid() and first.begin().fragment().charFormat() == ink
    assert row.body.toPlainText() == code + "后续说明"
    assert row._code_buttons[0]._code_text == code.rstrip()
    _send(row, "继续")
    row.stream.finish()
    assert row.body.toPlainText().endswith("后续说明\n继续")


@pytest.mark.parametrize("line", ["\tcall(42)", "first\n\nsecond", "return fn(1)"])
def test_mixed_card_matches_markdown_import(row, monkeypatch, line):
    code = (line + "\n") * 500
    source = "~~~python\n" + code + "~~~\n\n"
    _send(row, source)
    row.stream.finish()
    doc = row.body.document()
    expected = doc.toHtml(), doc.toPlainText(), [button._code_text for button in row._code_buttons]
    row.reset_body()
    monkeypatch.setattr(MarkdownStream, "_standalone_fence", staticmethod(lambda source: None))
    _send(row, source)
    row.stream.finish()
    doc = row.body.document()
    assert (doc.toHtml(), doc.toPlainText(), [button._code_text for button in row._code_buttons]) == expected


def test_following_sections_keep_markdown_and_link_filtering(row):
    _send(row, "```python\n" + "return fn(1)\n" * 350 + "```\n")
    _send(row, "\n---\n\n[unsafe](file:///example)\n\n~~~js\na()\nb()\n~~~\n")
    row.stream.finish()
    assert row._code_buttons[1]._code_text == "a()\nb()"
    doc = row.body.document()
    cursor = QTextCursor(doc)
    cursor.setPosition(doc.toPlainText().index("unsafe") + 1)
    assert not cursor.charFormat().anchorHref()


@pytest.mark.parametrize("marker", ["```", "~~~"])
@pytest.mark.parametrize("suffix", ["", "\n后续说明"])
def test_intro_and_code_in_one_delta_only_imports_prose(row, marker, suffix, monkeypatch):
    code = "return fn(123)\n" * 320
    intro = "**示例** [打不开](file:///example)"
    source = intro + "\n\n" + marker + "python\n" + code + marker + "\n" + suffix
    original = row._markdown_fragment

    def check(text, **kwargs):
        assert "return fn" not in text
        return original(text, **kwargs)

    monkeypatch.setattr(row, "_markdown_fragment", check)
    _send(row, source)
    row.stream.finish()
    doc = row.body.document()
    assert doc.toPlainText() == "示例 打不开\n" + code.rstrip() + suffix
    assert row._code_buttons[0]._code_text == code.rstrip()
    assert len(row.body._code_cards) == 1
    cursor = QTextCursor(doc)
    cursor.setPosition(doc.toPlainText().index("打不开") + 1)
    assert not cursor.charFormat().anchorHref()
    cursor.setPosition(doc.toPlainText().index("return") + 1)
    assert cursor.charFormat().fontFixedPitch()
