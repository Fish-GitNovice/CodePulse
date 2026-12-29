"""End-to-end local sends, Qt selection and cursor regressions."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QImage, QTextCursor, QTextDocument
from PySide6.QtWidgets import QPlainTextEdit

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_clarification import ClarificationCard, _InlinePromptEdit
from codepulse.desktop.workspace.desktop_workspace_widgets import CodeFind
from codepulse.hook import Event as HookEvent
from codepulse.mutations import file_lock
from codepulse.session.lease import SessionLease
from codepulse.sessions import load_session
from test_desktop_background_runs import agents, begin, pump  # noqa: F401
from test_desktop_glass import qapp, window  # noqa: F401


@pytest.mark.parametrize('first_file,cancel', [(False, False), (True, False), (True, True)])
def test_waiting_send_never_consumes_next_files_or_image(window, agents, first_file, cancel):
    sid, controller, _ = begin(window, agents, 'warmup')
    agents.releases['warmup'].set()
    pump(window, lambda: not window.busy)
    held, unblock = threading.Event(), threading.Event()

    def hold():
        with file_lock(controller.writer.path):
            held.set()
            unblock.wait(10)

    worker = threading.Thread(target=hold)
    worker.start()
    try:
        assert held.wait(4)
        if first_file:
            window._attached_files['first.txt'] = 'FIRST_ONLY'
        window.input.setPlainText('A')
        window.send()
        assert window.busy and window._pending_prompt
        other = window.project / 'next.py'
        other.write_text('NEXT_ONLY', encoding='utf8')
        window._add_files([other])
        image = QImage(32, 32, QImage.Format.Format_RGB32)
        image.fill(0xff332211)
        window._paste_image(image)
        assert len(window._attached_images) == 1
        if cancel:
            window.stop()
    finally:
        unblock.set()
        worker.join()
    if cancel:
        pump(window, lambda: not window.busy)
        assert 'A' not in agents.started
        assert window._pending_prompt_queue[0].files == {'first.txt': 'FIRST_ONLY'}
        assert window._pending_prompt_queue[0].text == 'A'
        assert not window.input.toPlainText()
    else:
        pump(window, lambda: 'A' in agents.started)
        agents.releases['A'].set()
        pump(window, lambda: not window.busy)
        _, saved = load_session(str(window.project), sid)
        sent, = [m for m in saved.history if m.content == 'A']
        assert ('FIRST_ONLY' in (sent.attachment_context or '')) == first_file
        assert 'NEXT_ONLY' not in (sent.attachment_context or '') and not sent.images
    assert list(window._attached_files.values()) == ['NEXT_ONLY']
    assert len(window._attached_images) == 1
    if not cancel:
        window.input.setPlainText('B')
        window.send()
        pump(window, lambda: 'B' in agents.started)
        agents.releases['B'].set()
        pump(window, lambda: not window.busy)
        _, saved = load_session(str(window.project), sid)
        sent, = [m for m in saved.history if m.content == 'B']
        assert 'NEXT_ONLY' in sent.attachment_context and len(sent.images) == 1
        assert 'FIRST_ONLY' not in sent.attachment_context


def test_busy_lease_retains_draft_and_hook_for_retry(window, monkeypatch):
    monkeypatch.setattr(window, '_prompt_gate_events', lambda: (HookEvent.SESSION_START,))
    window._session_hooks_started = False
    window._attached_files['first.txt'] = 'draft'
    window.input.setPlainText('  未发送的正文\n第二行  ')
    sid = window.context_runtime.session_id
    lease = SessionLease.acquire(window.project, sid, client='test-client', run_id='held')
    try:
        window.send()
        assert not window.busy and window._pending_prompt is None
        assert not window._session_hooks_started
        assert window.input.toPlainText() == '  未发送的正文\n第二行  '
        assert window._attached_files == {'first.txt': 'draft'}
        assert not window.conversation.history and not window._pending_prompt_queue
    finally:
        lease.release()


@pytest.mark.parametrize('lead', ['注意事项：', '先看这里。'])
@pytest.mark.parametrize('sep', ['', ' ', '\u3000'])
def test_spaced_and_adjacent_leads_preserve_partial_and_whole_copy(qapp, lead, sep):
    passage = '今天的演示用了同一套流程，大家都注意到了其中的差异。' + (
        '如果中途需要切换窗口，先保存当前输入，回来后再继续原来的操作。🚀' * 12)
    row = ChatMessage('assistant', '')
    row.set_width(520)
    row.append(f'**{lead}**{sep}{passage}\n\n作者下一段。')
    row.stream.finish()
    qapp.processEvents()
    try:
        doc = row.body.document()
        assert doc.blockCount() >= 6
        assert doc.firstBlock().text() == lead
        expected = lead + sep + passage + '\n作者下一段。'
        assert row.copy_text() == expected
        cur = row.body.textCursor()
        cur.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cur)
        mime = row.body.createMimeDataFromSelection()
        assert mime.text() == expected
        rich = QTextDocument()
        rich.setHtml(mime.html())
        assert rich.toPlainText() == expected
        cur.setPosition(2)
        cur.setPosition(doc.lastBlock().position() - 1, QTextCursor.MoveMode.KeepAnchor)
        row.body.setTextCursor(cur)
        assert row.body.createMimeDataFromSelection().text() == (lead + sep + passage)[2:]
        body = doc.firstBlock().next()
        cur.setPosition(body.position())
        cur.setPosition(body.position() + 5, QTextCursor.MoveMode.KeepAnchor)
        row.body.setTextCursor(cur)
        assert row.body.createMimeDataFromSelection().text() == passage[:5]
    finally:
        row.close()
        row.deleteLater()


def test_free_answer_refocus_after_emoji(qapp):
    field = _InlinePromptEdit()
    field.setText('用🚀方案')
    field.setCursorPosition(0)
    card = SimpleNamespace(answer_field=field, hint=Mock(), relayout=Mock(), _sync_other_inline=Mock())
    ClarificationCard.details_focus(card)
    assert field.cursorPosition() == field.document().characterCount() - 1
    field.insertPlainText('！')
    assert field.text() == '用🚀方案！'
    field.close()


def test_failed_find_preserves_scroll_and_selection_and_wrap_works(qapp):
    editor = QPlainTextEdit()
    editor.setPlainText('first\n' + 'hello\n' * 250 + 'last')
    editor.show()
    qapp.processEvents()
    cursor = editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.movePosition(QTextCursor.MoveOperation.PreviousWord, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    top = editor.verticalScrollBar().value()
    assert top > 0
    find = SimpleNamespace(owner=SimpleNamespace(active_editor=lambda: editor), query=Mock())
    find.query.text.return_value = 'not in file'
    CodeFind.find_next(find)
    assert editor.textCursor().selectedText() == 'last'
    assert editor.textCursor().position() == cursor.position()
    assert editor.verticalScrollBar().value() == top
    find.query.text.return_value = 'first'
    CodeFind.find_next(find)
    assert editor.textCursor().selectedText() == 'first'
    editor.close()
