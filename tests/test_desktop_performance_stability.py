"""Desktop rendering, event queue, and multi-session stability regressions."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtGui import QTextDocument

from codepulse.agent import Event, ToolEvent, ToolPhase
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
from codepulse.desktop.chat.desktop_runs import SessionRun
from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskBoard
from codepulse.desktop.workspace import desktop_tables
from codepulse.session.controller import SessionController
from test_desktop_glass import qapp, window  # noqa: F401


def test_frozen_markdown_fences_and_inline_scan_avoid_quadratic_work(qapp):
    message = ChatMessage('assistant', 'CodePulse')
    message.set_width(720)
    match_spy = Mock(wraps=ChatMessage._match_fence)
    original_match = ChatMessage._match_fence
    ChatMessage._match_fence = staticmethod(lambda *a, **kw: match_spy(*a, **kw))
    try:
        blocks = 20
        for index in range(blocks):
            message._append_markdown(
                f'### Section {index}\n\nUse `item_{index}` and `helper_{index}`.\n\n'
                f'```python\nx_{index} = {index}\ny_{index} = x_{index} + 1\n```\n\n',
                live=False,
            )
        # Quadratic behavior on 20 frozen blocks takes 20*21/2 = 210+ match probes;
        # prefix caching keeps probe count near linear (~20).
        assert match_spy.call_count <= 45
        assert len(message._framed_code_blocks()) == blocks
    finally:
        ChatMessage._match_fence = staticmethod(original_match)
        message.deleteLater()


def test_reflow_tables_skips_redundant_layout_passes(qapp, monkeypatch):
    doc = QTextDocument()
    doc.setHtml('<p>Header</p><table><tr><td>ColA</td><td>ColB</td></tr><tr><td>1</td><td>2</td></tr></table>')
    doc.setTextWidth(600)
    desktop_tables.style_tables(doc, doc.defaultFont())

    calls = 0
    real_tables = desktop_tables.tables

    def counted_tables(d):
        nonlocal calls
        calls += 1
        return real_tables(d)

    monkeypatch.setattr(desktop_tables, 'tables', counted_tables)
    # style_tables already ran reflow_tables for width 600, so repeat 600 is 0 calls.
    desktop_tables.reflow_tables(doc, 600, doc.defaultFont())
    assert calls == 0
    desktop_tables.reflow_tables(doc, 480, doc.defaultFont())
    desktop_tables.reflow_tables(doc, 480, doc.defaultFont())
    assert calls == 1


def test_chat_transcript_batches_preview_and_scroll_signals(qapp):
    transcript = ChatTranscript()
    transcript.set_busy(True)
    transcript.start_message('assistant')
    emitted = 0
    transcript.turnPreviewChanged.connect(lambda: _inc())

    def _inc():
        nonlocal emitted
        emitted += 1

    transcript._stream_batch = True
    try:
        for i in range(10):
            transcript.append_text(f'chunk {i} ')
        transcript.reasoning('thinking ')
        transcript.tool_event(ToolEvent('t1', 'read', {'path': 'a.py'}, ToolPhase.REQUESTED))
        assert emitted == 0
    finally:
        transcript._stream_batch = False
        transcript.end_stream_batch()
    assert emitted == 1
    transcript.deleteLater()


def test_event_queue_wakes_stopped_drain_timer_from_worker_thread(window, qapp):
    qapp.processEvents()
    window._drain()
    assert not window._drain_timer.isActive()

    scope = events.EventScope.session(window.session_controller.identity)

    def producer():
        window.messages.put(events.ModelEvent(Event(text='worker wake ok'), scope=scope))

    thread = threading.Thread(target=producer)
    thread.start()
    thread.join()

    deadline = time.monotonic() + 2.0
    while 'worker wake ok' not in window.transcript.toPlainText() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert 'worker wake ok' in window.transcript.toPlainText()
    window._drain()
    assert not window._drain_timer.isActive()


def test_desktop_runs_coalesces_parked_deltas_and_tracks_cross_project_live(window, qapp, tmp_path):
    other_project = (tmp_path / 'other_space').resolve()
    other_project.mkdir()

    controller = SessionController(other_project)
    controller.bind(other_project, Conversation(), 'bg-session')
    controller.conversation.add_user('hello background')
    controller.prepare_turn()

    runner = SimpleNamespace(session_controller=controller, cancel=lambda: None)
    run = SessionRun(runner, 'Background Run')
    key = session_key(other_project, 'bg-session')
    window.session_runs.runs[key] = run
    try:
        scope = events.EventScope.session(controller.identity)
        for i in range(20):
            assert window.session_runs.route(events.ModelEvent(Event(text=f't{i} '), scope=scope))
        for i in range(10):
            assert window.session_runs.route(events.ModelEvent(Event(thinking=f'r{i} '), scope=scope))
        for i in range(15):
            assert window.session_runs.route(
                events.ModelEvent(Event(tool=ToolEvent('call-1', 'read', {'path': f'f{i}.py'}, ToolPhase.REQUESTED)),
                                  scope=scope)
            )
        assert len(run.pending) == 3
        assert run.pending[0].event.text == ''.join(f't{i} ' for i in range(20))
        assert run.pending[1].event.thinking == ''.join(f'r{i} ' for i in range(10))
        assert run.pending[2].event.tool.arguments == {'path': 'f14.py'}

        # Cross-project live lookup must include background runs on other projects.
        live = window.conversation_view._live_conversations(other_project)
        assert live is not None and 'bg-session' in live
        assert live['bg-session'] is controller.conversation.history
    finally:
        window.session_runs.runs.pop(key, None)
        controller.close()


def test_background_task_board_skips_unchanged_idle_poll(qapp, tmp_path):
    from PySide6.QtCore import QObject
    parent = QObject()
    host = type('Host', (QObject,), {})()
    host.project = tmp_path
    host.session_id = 's1'
    board = BackgroundTaskBoard(host)
    notifications = []
    board.add_listener(lambda: notifications.append(board.version))
    board._last_snapshot_sig = None
    initial_version = board.version
    board.refresh()
    board.refresh()
    board.refresh()
    assert board.version == initial_version + 1
    assert len(notifications) == 1
    board._poller.stop()
    parent.deleteLater()


def test_frozen_markdown_inline_code_prefix_scan_anchors_incrementally(qapp):
    message = ChatMessage('assistant', 'CodePulse')
    message.set_width(720)
    accumulated = ''
    for index in range(12):
        accumulated += f'Paragraph {index} references `sym_{index}` and **`imp_{index}`**.\n\n'
        message._append_markdown(accumulated, done=False, live=True)
    message._append_markdown(accumulated, done=True, live=True)

    scan = getattr(message, '_inline_code_prefix_scan', None)
    assert scan is not None and scan[0] is message.body.document()
    anchor = message.body.document().findBlock(scan[1])
    assert anchor.isValid() and anchor.position() == scan[1]
    assert anchor.text() == scan[2] and scan[2] != ''
    assert scan[3] > 0
    message.deleteLater()
