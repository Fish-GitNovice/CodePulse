"""Targeted regression tests for 2026-12-22 Qt render & disk sync optimizations."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication

from codepulse.checkpoint_store import MessageStore
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_chat_code import CODE_VERTICAL_PADDING
from codepulse.filehistory import FileHistory
from codepulse.mutations import file_lock
from codepulse.stream_markdown import _is_nested_fence_closer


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


def test_frozen_card_ending_with_blank_line_is_not_rewrapped(row):
    fence = "```"
    code = "\n".join(f"x_{i} = {i}" if i % 6 != 5 else "" for i in range(120))
    source = f"说明\n\n{fence}python\n{code}\n{fence}\n\n"
    row.stream.text(source)
    row.stream.flush(animate=True)
    row.stream.timer.stop()

    doc = row.body.document()
    ranges = row._framed_ranges()
    assert len(ranges) == 1
    assert row._range_has_card_padding(doc, *ranges[0])

    # Subsequent streaming chunks into a second section/card must skip re-merging card #1.
    row.stream.text(f"## 第二段\n\n{fence}python\nprint(1)\n")
    row.stream.flush(animate=True)
    row.stream.timer.stop()

    first_range = row._framed_ranges()[0]
    assert row._range_has_card_padding(doc, *first_range)
    orig_merge = QTextCursor.mergeBlockFormat
    merged_positions: list[int] = []

    def spy_merge(self, fmt):
        merged_positions.append(self.block().position())
        return orig_merge(self, fmt)

    with patch.object(QTextCursor, "mergeBlockFormat", spy_merge):
        row.stream.text("print(2)\nprint(3)\n")
        row.stream.flush(animate=True)
        row.stream.timer.stop()

    assert not any(first_range[0] <= pos < first_range[1] for pos in merged_positions)
    head = doc.findBlock(first_range[0]).blockFormat()
    tail = doc.findBlock(first_range[1] - 1)
    assert round(head.rightMargin()) == 48 and round(head.topMargin()) == CODE_VERTICAL_PADDING
    assert round(tail.blockFormat().bottomMargin()) == CODE_VERTICAL_PADDING
    assert tail.charFormat().fontFixedPitch()
    assert row._code_buttons[0]._code_text == code


def test_live_fence_close_with_trailing_prose_reuses_rendered_card(row, monkeypatch):
    fence = "```"
    code = "\n".join(f"return call_{i}({i})" for i in range(100))
    row._append_markdown(f"{fence}python\n{code}\n", live=True)

    original_rich = row._markdown_stream._rich
    rich_inputs: list[str] = []

    def spy_rich(cursor, source, **kwargs):
        rich_inputs.append(source)
        return original_rich(cursor, source, **kwargs)

    monkeypatch.setattr(row._markdown_stream, "_rich", spy_rich)
    row._append_markdown(f"{fence}\n\n后续说明 [blocked](file:///example)\n\n", live=True)
    row._append_markdown("结尾", done=True, live=True)

    assert rich_inputs and all("return call_0" not in chunk for chunk in rich_inputs)
    assert row._code_buttons[0]._code_text == code
    plain = row.body.toPlainText()
    assert "后续说明 blocked" in plain and plain.endswith("结尾")
    doc = row.body.document()
    cursor = QTextCursor(doc)
    cursor.setPosition(plain.index("blocked") + 1)
    assert not cursor.charFormat().anchorHref()


def test_apply_footer_skips_to_plain_text_during_active_stream(row, monkeypatch):
    row._append_markdown("正在输出的正文内容\n" * 50, live=True)

    def fail_to_plain_text():
        raise AssertionError("toPlainText must not run on active non-paused footer refresh")

    monkeypatch.setattr(row.body, "toPlainText", fail_to_plain_text)
    row._apply_footer()


def test_direct_append_markdown_updates_body_height_after_edit_block(row):
    fence = "```"
    code = "\n".join(f"def fn_{i}(): return {i}" for i in range(150))
    row._append_markdown(f"{fence}python\n{code}\n", live=True)
    expected = max(20, int(row.body.document().size().height()))
    assert row.body.height() >= expected
    assert not row._body_fit_dirty


def test_nested_fence_closer_fast_reject_matches_contract():
    assert not _is_nested_fence_closer("plain code line", 0, "```")
    assert not _is_nested_fence_closer("  `` not enough", 0, "```")
    assert _is_nested_fence_closer("   ```  ", 0, "```")
    assert _is_nested_fence_closer("````", 0, "```")
    assert _is_nested_fence_closer("> > ~~~", 2, "~~~")
    assert not _is_nested_fence_closer("> ~~~", 2, "~~~")


def test_file_lock_resolves_target_path_once(tmp_path, monkeypatch):
    target = tmp_path / "lock.target"
    target.write_text("ok", encoding="utf-8")
    original_resolve = Path.resolve
    calls: list[Path] = []

    def spy_resolve(self, strict=False):
        calls.append(self)
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    with file_lock(target):
        pass
    assert calls.count(target) == 1


@pytest.mark.skipif(os.name != "nt", reason="Win32 junction check")
def test_checked_dir_rejects_redirected_directory(tmp_path):
    import _winapi

    store_root = tmp_path / "store"
    other = tmp_path / "other"
    other.mkdir()
    store = MessageStore(store_root)
    store_root.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(other), str(store.directory))
    try:
        with pytest.raises(ValueError, match="越界"):
            with store.checked_dir():
                pass
    finally:
        store.directory.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Win32 junction check")
def test_file_history_transaction_rejects_redirected_directory(tmp_path):
    import _winapi

    other = tmp_path / "other"
    other.mkdir()
    hist = FileHistory(tmp_path, "redirect-test")
    hist.directory.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(other), str(hist.directory))
    try:
        with pytest.raises(ValueError, match="越界"):
            with hist._transaction():
                pass
    finally:
        hist.directory.rmdir()


def test_file_history_same_tx_keeps_corruption_and_mtime_guarantees(tmp_path):
    path = tmp_path / "sample.py"
    path.write_bytes(b"v1-data")
    hist = FileHistory(tmp_path, "safety")
    hist.make_snapshot([], "init")
    hist.track_edit(path.name)
    bak = next(hist.directory.glob("*.bak"))
    bak.write_bytes(b"bad")
    hist.make_snapshot([], "rebuild")
    assert bak.read_bytes() == b"v1-data"
    st = path.stat()
    path.write_bytes(b"v2-data")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    hist.make_snapshot([], "same-stamp")
    path.write_bytes(b"v3-data")
    hist.rewind(2)
    assert path.read_bytes() == b"v2-data"
