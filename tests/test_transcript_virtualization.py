"""Tests for ChatTranscript offscreen dehydration and ChatTextBrowser widget pooling."""
from __future__ import annotations

from codepulse.desktop.chat.desktop_chat import ChatTextBrowser
from test_message_content_layout import qapp, window, settle  # noqa: F401


def test_offscreen_messages_dehydrate_and_reuse_browser_pool(window, qapp):
    view = window.transcript
    window._set_chat_mode(True)
    with view.restore_batch():
        for i in range(60):
            view.start_message(
                "user" if i % 2 == 0 else "assistant",
                f"第 {i} 条消息。\n\n```python\ndef fn_{i}():\n    return {i}\n```\n",
            )
    settle(qapp)

    stats = view.virtualization_stats()
    assert stats["total_rows"] == 60
    assert stats["dehydrated_rows"] > 0
    assert stats["hydrated_rows"] < 30
    assert stats["pool_size"] > 0
    assert len(view.findChildren(ChatTextBrowser)) == stats["hydrated_rows"]

    # Reading plain text & navigator never wakes dehydrated rows.
    plain = view.toPlainText()
    assert "第 0 条消息" in plain
    assert "第 59 条消息" in plain
    assert view.virtualization_stats()["dehydrated_rows"] == stats["dehydrated_rows"]

    # Scrolling to top hydrates top rows from the pool and dehydrates bottom rows.
    top_row = view.messages[0]
    bottom_row = view.messages[-2]
    assert top_row.is_dehydrated is True
    assert bottom_row.is_dehydrated is False

    view.verticalScrollBar().setValue(0)
    settle(qapp)
    assert top_row.is_dehydrated is False
    assert bottom_row.is_dehydrated is True
    assert "第 0 条消息" in top_row.body.toPlainText()

    # Scrolling to bottom rehydrates bottom_row cleanly and recycles top_row back to pool.
    view.scroll_to_message(bottom_row)
    settle(qapp)
    assert bottom_row.is_dehydrated is False
    assert "第 58 条消息" in bottom_row.body.toPlainText()

    # Theme switch while top rows are dehydrated + scroll_to_message(row 0)
    # must hydrate both row 0 and visible neighbor row 1 (with code copy buttons intact).
    window.apply_theme("light" if window.preferences.theme == "dark" else "dark")
    settle(qapp)
    assert top_row.is_dehydrated is True
    assert view.messages[1].is_dehydrated is True
    view.scroll_to_message(top_row)
    settle(qapp)
    assert top_row.is_dehydrated is False
    assert view.messages[1].is_dehydrated is False
    assert len(view.messages[1]._code_buttons) > 0
    assert len(view.messages[1].body._code_cards) > 0

    # Window resize must NOT rehydrate offscreen rows, and scrolling back rewraps lazily.
    assert bottom_row.is_dehydrated is True
    window.resize(780, 720)
    settle(qapp)
    assert bottom_row.is_dehydrated is True
    view.scroll_to_message(bottom_row)
    settle(qapp)
    assert bottom_row.is_dehydrated is False
    assert bottom_row._available_width == max(150, view.viewport().width())

    # Clearing recycles remaining live browsers into the bounded pool.
    view.clear()
    after_clear = view.virtualization_stats()
    assert after_clear["total_rows"] == 0
    assert after_clear["pool_size"] <= view._browser_pool_limit
    assert after_clear["pool_size"] > 0


def test_completed_activity_and_file_strip_rows_also_dehydrate(window, qapp, tmp_path):
    view = window.transcript
    window._set_chat_mode(True)
    doc = tmp_path / "note.md"
    doc.write_text("# hi\n", encoding="utf-8")
    with view.restore_batch():
        user_row = view.start_message("user", "请看附件")
        user_row.set_files([str(doc)])
        reply_row = view.start_message("assistant", "已完成检查。\n\n```python\ndef ok():\n    return True\n```\n")
        act = reply_row.add_activity(1.0)
        act.finish(elapsed_seconds=1.2)
        for i in range(40):
            view.start_message("user" if i % 2 == 0 else "assistant", f"后续消息 {i}。")
    settle(qapp)

    assert user_row.is_dehydrated is True
    assert reply_row.is_dehydrated is True

    view.scroll_to_message(user_row)
    settle(qapp)
    assert user_row.is_dehydrated is False
    assert reply_row.is_dehydrated is False
    assert len(user_row.file_cards) == 1
    assert reply_row.activity is not None
    assert "请看附件" in user_row.body.toPlainText()
