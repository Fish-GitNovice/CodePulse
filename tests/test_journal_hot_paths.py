"""Hot path equivalence for journal publication, tool paths and code cards."""
import hashlib
import json
from pathlib import Path

import pytest

from codepulse.checkpoint_store import MessageStore
from codepulse.mutations import atomic_write
from codepulse.permission.sandbox import PathSandbox, SandboxViolation, call_grants
from codepulse.tool.files import ReadFile


@pytest.mark.parametrize("parent", [None, "a" * 64])
@pytest.mark.parametrize("field", ["tool_uses", "tool_results"])
def test_inline_tool_node_matches_previous_canonical_bytes(tmp_path, parent, field):
    store = MessageStore(tmp_path)
    message = {"role": "assistant", field: [{"id": 'x"1', "content": "😀 汉字\n\\\t"}]}
    payload = {"parent": parent, "inline_tool": message}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    key = store.put_journal_node(parent, message)
    assert key == hashlib.sha256(raw).hexdigest()
    assert store._path(key).read_bytes() == raw
    assert store._read(key) == payload


def test_multibyte_tool_message_preserves_split_storage(tmp_path):
    store = MessageStore(tmp_path)
    message = {"tool_results": [{"content": "界" * 5800}]}
    tail = store.put_journal_node(None, message)
    assert store._read(tail) == {"parent": None, "message": store._put(message)}
    assert store.load(tail) == [message]


def test_atomic_replacement_does_not_attempt_to_recreate_existing_parent(tmp_path, monkeypatch):
    path = tmp_path / "new" / "nested" / "body"
    atomic_write(path, "first")
    original = Path.mkdir

    def mkdir(directory, *args, **kwargs):
        assert directory != path.parent
        return original(directory, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    atomic_write(path, "next")
    assert path.read_text() == "next"
    assert list(path.parent.iterdir()) == [path]


def test_tool_returns_exact_path_it_checked(tmp_path, monkeypatch):
    tool = ReadFile(tmp_path)
    first = tool.sandbox.root / "safe"
    paths = iter([first, tool.sandbox.root.parent / "other"])
    monkeypatch.setattr(tool.sandbox, "resolve", lambda value: next(paths))
    assert tool.path("anything") is first


def test_path_scope_grants_and_custom_policy(tmp_path):
    outside = tmp_path.parent / "not-granted"
    tool = ReadFile(tmp_path)
    with pytest.raises(SandboxViolation):
        tool.path(str(outside))
    with call_grants([outside]):
        assert tool.path(str(outside)) == outside.resolve()
        tool.sandbox.root_only = True
        with pytest.raises(SandboxViolation):
            tool.path(str(outside))
        with pytest.raises(SandboxViolation):
            tool.path(".git/config")

    class Deny(PathSandbox):
        def contains(self, value):
            return False

    with pytest.raises(SandboxViolation):
        ReadFile(tmp_path, Deny(tmp_path)).path("local.txt")


def _dispose_row(app, row):
    from PySide6.QtCore import QEvent

    row.deleteLater()
    app.sendPostedEvents(row, QEvent.Type.DeferredDelete)


def test_long_line_keeps_key_and_call_colours_and_whitespace():
    from PySide6.QtGui import QTextCursor
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_typography import text_brush

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row._generating = True
    row.set_width(760)
    code = ('call \t("key"\u2003: "str", name) + ' * 300) + '0\nreturn 1'
    marker = chr(96) * 3
    try:
        row._append_markdown(marker + "python\n" + code + "\n" + marker + "\n", live=True)
        assert row._code_buttons[0]._code_text == code
        cur = QTextCursor(row.body.document())
        for token, kind in [('call', 'method'), ('"key"', 'key'), ('"str"', 'string'),
                            ('name', 'ink'), ('return', 'keyword')]:
            cur.setPosition(code.rindex(token) + 1)
            assert cur.charFormat().foreground() == text_brush(theme.token_color('code_' + kind))
    finally:
        _dispose_row(app, row)


@pytest.mark.parametrize("marker", [chr(96) * 3, "~~~"])
def test_animation_keeps_buffered_closing_fence_together(marker, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row._generating = True
    row.set_width(760)
    row.stream_animation = True
    code = "return fn(42)\n" * 600
    highlight = row._highlight_code_blocks
    spans = []

    def record(ranges, **kwargs):
        spans.extend(ranges)
        return highlight(ranges, **kwargs)

    monkeypatch.setattr(row, "_highlight_code_blocks", record)
    try:
        row.stream.text(marker + "python\n" + code + marker + "\n")
        frames = 0
        while row.stream.pending():
            row.stream.flush(animate=True)
            row.stream.timer.stop()
            assert not row._md_text.endswith(("\n" + marker[:1], "\n" + marker[:2]))
            frames += 1
            assert frames < 120
        assert frames > 1
        assert len(code) <= sum(end - start for start, end in spans) <= len(code) + 1
        assert row._code_buttons[0]._code_text == row.body.toPlainText() == code.rstrip()
        row.stream.text("\nafter")
        row.stream.flush()
        assert row.body.toPlainText().endswith("after")
        assert row._code_buttons[0]._code_text == code.rstrip()
    finally:
        _dispose_row(app, row)


def test_animation_preserves_partial_marker_followed_by_literal_text():
    from PySide6.QtWidgets import QApplication

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row._generating = True
    row.stream_animation = True
    marker = chr(96) * 3
    code = "line\n" * 50 + marker[:2]
    try:
        row.stream.text(marker + "python\n" + code)
        for _ in range(120):
            if not row.stream.pending():
                break
            row.stream.flush(animate=True)
            row.stream.timer.stop()
        assert row.body.toPlainText() == code
        row.stream.text("x\n" + marker + "\n")
        row.stream.flush()
        assert row._code_buttons[0]._code_text == row.body.toPlainText() == code + "x"
    finally:
        _dispose_row(app, row)
