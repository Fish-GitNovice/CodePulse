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


def test_send_defers_context_overhead_and_skips_sync_sidebar_rescan_on_followup(window, qapp, monkeypatch):
    from codepulse.agent.steering import SteerResult
    from codepulse.desktop.shell import desktop_panels
    from codepulse.desktop.shell.desktop_navigation import RUNNING_ROLE

    overhead_calls = []
    monkeypatch.setattr(
        desktop_panels,
        "_estimate_overhead_parts",
        lambda *a, **kw: overhead_calls.append(1) or {
            "system": 0, "instructions_memory": 0, "skills": 0, "builtin_tools": 0, "mcp_tools": 0,
        },
    )
    refresh_calls = []
    orig_refresh = window._refresh_sessions
    monkeypatch.setattr(window, "_refresh_sessions", lambda: (refresh_calls.append(1), orig_refresh())[1])

    class IdleThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr("codepulse.desktop.chat.desktop_runs.threading.Thread", IdleThread)

    window.input.setPlainText("第一条消息")
    window.send()
    assert overhead_calls == [], "_sync_context_ring must defer overhead estimation out of send()"
    assert refresh_calls == [], "first turn sidebar refresh should be deferred off the send frame"

    qapp.processEvents()
    assert len(refresh_calls) == 1

    # Simulate second turn in the same already-listed session.
    sid = window.session_id
    window.busy = False
    window.session_controller.running = False
    refresh_calls.clear()
    window.input.setPlainText("第二条追问")
    window.send()
    qapp.processEvents()
    assert refresh_calls == [], "follow-up turn in an existing sidebar session must use _sync_running_rows()"
    row = next(
        window.sessions_box.item(i)
        for i in range(window.sessions_box.count())
        if window.sessions_box.item(i).data(0x0100) == sid
    )
    assert bool(row.data(RUNNING_ROLE)) is True

    # Busy immediate send must not build and discard a PendingMessageRow before steering.
    sync_calls = []
    orig_sync = window._pending_queue.sync_pending_messages
    monkeypatch.setattr(
        window._pending_queue,
        "sync_pending_messages",
        lambda: (sync_calls.append(1), orig_sync())[1],
    )
    monkeypatch.setattr(window.session_runs, "steer", lambda text, **kw: SteerResult(True, steering_id="s-fast"))
    window.input.setPlainText("忙时补充")
    window.send()
    assert len(sync_calls) == 1
    window._drop_pending_guidance()
    window.busy = False
    window.session_runs.runs.clear()


def test_single_message_creation_holds_typography_controller(window, qapp, monkeypatch):
    from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller

    scaling = scaling_controller()
    assert scaling is not None
    filter_calls = []
    orig_filter = scaling.eventFilter
    monkeypatch.setattr(scaling, "eventFilter", lambda w, e: (filter_calls.append(1), orig_filter(w, e))[1])

    row = window.transcript.start_message("assistant")
    row.add_activity(time.monotonic())
    # Without holding TypographyController during construction, creating a row + activity
    # fires ~450+ eventFilter crossings; holding cuts it down to post-release layout events.
    assert len(filter_calls) < 50
    assert scaling._holds == 0
    assert scaling.busy is False
    row.deleteLater()


def test_first_send_skips_live_archive_rescan_and_idle_project_scans(window, qapp, monkeypatch, tmp_path):
    from codepulse import sessions as sessions_module
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat import desktop_conversations_sessions as conv_sessions

    other_proj = tmp_path / "other_project"
    other_proj.mkdir()
    other_conv = Conversation()
    other_conv.add_user("旧任务")
    other_conv.add_assistant("已完成")
    sessions_module.save_session(str(other_proj), "other-1", other_conv)

    window.project_registry.add(other_proj)
    window._refresh_sessions()
    qapp.processEvents()

    scans = []
    orig_scan = sessions_module._scan_jsonl_meta
    monkeypatch.setattr(
        sessions_module,
        "_scan_jsonl_meta",
        lambda path, sid: (scans.append(sid), orig_scan(path, sid))[1],
    )
    listed_cwds = []
    orig_list = conv_sessions.list_sessions
    monkeypatch.setattr(
        conv_sessions,
        "list_sessions",
        lambda cwd, *a, **kw: (listed_cwds.append(str(cwd)), orig_list(cwd, *a, **kw))[1],
    )

    class IdleThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr("codepulse.desktop.chat.desktop_runs.threading.Thread", IdleThread)

    window.input.setPlainText("首条消息不重扫")
    window.send()
    qapp.processEvents()

    assert scans == [], "brand-new live session must be seeded in memory without _scan_jsonl_meta"
    assert str(other_proj) not in listed_cwds, "idle projects must be reused from cache during send sidebar refresh"
    assert window.overview_controller._content_dirty is True, "closed overview panel should defer render on turn start"

    window.busy = False
    window.session_runs.runs.clear()


def test_context_ring_deferred_overhead_computes_off_gui_thread(window, qapp, monkeypatch):
    from codepulse.desktop.shell import desktop_panels

    window.conversation.add_user("测试后台计算上下文开销")
    window._context_overhead_cache = None

    worker_threads = []
    orig_compute = desktop_panels._compute_overhead_from_snapshot

    def spy_compute(snapshot):
        worker_threads.append(threading.current_thread().name)
        return orig_compute(snapshot)

    monkeypatch.setattr(desktop_panels, "_compute_overhead_from_snapshot", spy_compute)
    ring = window.context_ring
    ring.refresh(defer_overhead=True)
    ring._refresh_deferred_overhead()

    deadline = time.monotonic() + 3.0
    while (not worker_threads or ring._overhead_job_key is not None) and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()

    assert worker_threads and worker_threads[0] == "codepulse-overhead"
    assert ring.used > window.conversation.estimate_tokens()
    # Verify fast constBits alpha alignment produces valid center within widget bounds.
    baseline_y, center_y = ring._percent_alignment("12.3%", 1.0, 0.0)
    assert 0.0 < baseline_y < ring.height()
    assert 0.0 < center_y < ring.height()


def test_sidebar_navigation_updates_project_sessions_in_place(window, qapp, monkeypatch):
    from codepulse import sessions as sessions_module
    from codepulse.conversation import Conversation

    for idx in range(2):
        conv = Conversation()
        conv.add_user(f"历史问题 {idx}")
        sessions_module.save_session(str(window.project), f"seed-{idx}", conv)
    window._refresh_sessions()
    qapp.processEvents()

    nav = window.sidebar_navigation
    existing_row = window.project_buttons[window.project]
    existing_group = nav.project_groups[window.project]
    rebuilds = []
    orig_rebuild = nav._rebuild_projects
    monkeypatch.setattr(nav, "_rebuild_projects", lambda grouped: (rebuilds.append(1), orig_rebuild(grouped))[1])

    class IdleThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr("codepulse.desktop.chat.desktop_runs.threading.Thread", IdleThread)

    window.input.setPlainText("新增会话")
    window.send()
    qapp.processEvents()

    assert rebuilds == []
    assert window.project_buttons[window.project] is existing_row
    assert nav.project_groups[window.project] is existing_group
    assert existing_row.count == 3
    window.busy = False
    window.session_runs.runs.clear()
