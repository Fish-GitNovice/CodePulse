"""Cross-check the user-visible result of a turn across delivery and navigation."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from codepulse.agent import Event
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
from codepulse.desktop.chat.desktop_runs import DesktopRuns, SessionRun, session_key
from codepulse.desktop.shell import desktop_inbox
from codepulse.llm import StreamEnd, TextDelta
from test_desktop_glass import qapp, window  # noqa: F401
from test_reply_review import Provider, collect


@pytest.mark.parametrize('reviewed', [False, True])
def test_one_answer_stays_one_request_when_tail_is_flushed(tmp_path, window, reviewed):
    draft = '正文。' + ('有需要随时找我。' if reviewed else '不带标点的结尾')
    main = Provider([[TextDelta(draft), StreamEnd(input_tokens=120, output_tokens=15, cache_read=9,
                                                usage_available=True, response_model='main')]])
    review = Provider([[TextDelta('{"suffix":"有需要随时找我。"}'),
                        StreamEnd(input_tokens=40, output_tokens=5, cache_read=2, usage_available=True)]])
    _, _, items = collect(tmp_path, main, review)
    window._set_chat_mode(True)
    window._start_message('assistant')
    for item in items:
        window.conversation_view._handle_model_event(item)
    stats = window._session_telemetry
    assert stats.request_count == 1 and len(stats.steps) == 1
    assert stats.actual_model == 'main' and stats.total_output == 15
    assert (window.last_input_tokens, window.cache_read_tokens) == (120, 9)
    assert window.total_output_tokens == 15 + 5 * reviewed


def test_waiting_question_does_not_consume_an_unrelated_draft(window, monkeypatch):
    from test_desktop_clarification import suspend

    queued = PendingMessage('另一个任务，稍后再做')
    sent = Mock()
    monkeypatch.setattr(window, '_send_pending_message', sent)
    window._pending_prompt_queue.append(queued)
    assert suspend(window, monkeypatch) is not None
    sent.assert_not_called()
    assert queued in window._pending_prompt_queue
    window._turn_outcome = 'answered'
    window._flush_queued_prompts()
    sent.assert_called_once_with(queued)


def make_run(manager, project, sid='same', turn_id='t1'):
    identity = events.EventScope(project, sid, 'g', turn_id)
    controller = SimpleNamespace(identity=identity, project=project, session_id=sid, save_stats=Mock())
    run = SessionRun(SimpleNamespace(session_controller=controller), '后台任务')
    manager.runs[session_key(project, sid)] = run
    return run, identity


def test_inbox_routes_and_dismisses_by_project_and_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_inbox, 'unseen_automation_runs', lambda *a, **kw: [])
    view = SimpleNamespace(_request_session_open=Mock(return_value=True), _open_session_by_id=Mock())
    w = SimpleNamespace(conversation_view=view, _show_chat=Mock(), _inbox_dismissed_keys=set())
    w.session_runs = DesktopRuns(w)
    for project in [tmp_path/'A', tmp_path/'B']:
        run, _ = make_run(w.session_runs, project)
        run.running = False
    items = desktop_inbox.collect_inbox_items(w)
    assert len({item.key for item in items}) == 2
    page = SimpleNamespace(w=w, _dismiss_store=lambda: w._inbox_dismissed_keys)
    item = items[0]
    desktop_inbox.InboxPage._open_item(page, item)
    assert view._request_session_open.call_args.args[:2] == (item.project, 'same')
    assert len(desktop_inbox.collect_inbox_items(w)) == 2
    view._request_session_open.call_args.kwargs['on_opened']()
    assert len(desktop_inbox.collect_inbox_items(w)) == 1
    new, _ = make_run(w.session_runs, item.project, turn_id='t2')
    new.running = False
    assert len(desktop_inbox.collect_inbox_items(w)) == 2


def test_inbox_opens_the_right_archive_and_acknowledges_current_session(window, tmp_path):
    import time

    from PySide6.QtTest import QTest
    from codepulse.conversation import Conversation
    from codepulse.sessions import save_session

    other = tmp_path / 'other-project'
    for project, text in [(window.project, '原项目'), (other, '目标项目')]:
        conversation = Conversation()
        conversation.add_user(text)
        conversation.add_assistant('已收到')
        save_session(str(project), 'same', conversation, title=text)
    window.conversation_view._request_session_open(window.project, 'same', title='原项目', from_sidebar=True)
    assert window.conversation.history[0].content == '原项目'
    page = desktop_inbox.InboxPage(window)
    item = desktop_inbox.InboxItem('first', 'done', '目标项目', '', '', 0, session_id='same', project=other)
    page._open_item(item)
    deadline = time.monotonic() + 5
    while 'first' not in page._dismiss_store() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert 'first' in page._dismiss_store()
    assert window.project == other and window.conversation.history[0].content == '目标项目'
    original = window.transcript
    page._dismiss_store().clear()
    page._open_item(item)
    assert 'first' in page._dismiss_store() and window.transcript is original


@pytest.mark.parametrize('outcome,reason,kind,label,status', [
    ('needs_input', 'needs_input', 'waiting', '补充', ''),
    ('blocked', 'max_iterations', 'error', '未完成', ''),
    ('answered', 'stop', 'error', '部分完成', 'partial'),
    ('answered', 'stop', 'error', '未完成', 'blocked'),
])
def test_incomplete_background_turn_is_not_announced_as_completed(tmp_path, monkeypatch, outcome, reason, kind, label, status):
    monkeypatch.setattr(desktop_inbox, 'unseen_automation_runs', lambda *a, **kw: [])
    w = SimpleNamespace(_set_status=Mock(), project_registry=Mock(), _refresh_sessions=Mock())
    w.session_runs = DesktopRuns(w)
    run, scope = make_run(w.session_runs, tmp_path)
    event = Event(done=True, outcome=outcome, stop_reason=reason, task_status=status)
    w.session_runs.route(events.ModelEvent(event, scope=scope))
    w.session_runs.route(events.Finished(scope=scope))
    item, = desktop_inbox.collect_inbox_items(w)
    assert not run.running and item.kind == kind
    assert label in item.subtitle and label in w._set_status.call_args.args[0]


@pytest.mark.parametrize("outcome,status,report", [
    ("blocked", "", {}),
    ("answered", "blocked", {"status": "needs_attention"}),
])
def test_blocked_turn_keeps_queue_and_history_state(window, monkeypatch, outcome, status, report):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('检查项目')
    sent = Mock()
    monkeypatch.setattr(window, '_send_pending_message', sent)
    window._pending_prompt_queue.append(PendingMessage('接着发布'))
    text = '当前轮次已达上限。'
    window.conversation.add_assistant(text, turn_status=outcome, completion_report=report)
    view = window.conversation_view
    view._handle_model_event(Event(text=text, outcome=outcome, task_status=status, done=True))
    view._handle_finished_item(window.session_runs)
    assert window.transcript.current.activity._outcome == '未完成'
    sent.assert_not_called()
    assert len(window._pending_prompt_queue) == 1
    window._render_conversation()
    assert window.transcript.current.activity._outcome == '未完成'


def test_partial_turn_keeps_incomplete_badge_and_auto_dispatches_queue(window, monkeypatch):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('检查项目')
    queued = PendingMessage('接着发布')
    sent = Mock()
    monkeypatch.setattr(window, '_send_pending_message', sent)
    window._pending_prompt_queue.append(queued)
    text = '已修改文件，尚未执行测试。'
    report = {'status': 'partial'}
    window.conversation.add_assistant(text, turn_status='answered', completion_report=report)
    view = window.conversation_view
    view._handle_model_event(Event(text=text, outcome='answered', task_status='partial', done=True))
    view._handle_finished_item(window.session_runs)
    assert window.transcript.current.activity._outcome == '部分完成'
    sent.assert_called_once_with(queued)
    window._render_conversation()
    assert window.transcript.current.activity._outcome == '部分完成'


@pytest.mark.parametrize('cancelled', [False, True])
def test_finished_after_model_done_finalizes_reply_once(window, monkeypatch, cancelled):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('你好')
    view = window.conversation_view
    seal = Mock(wraps=view._finish_reply)
    monkeypatch.setattr(view, '_finish_reply', seal)
    event = (Event(outcome='interrupted', stop_reason='cancelled', done=True) if cancelled
             else Event(text='你好。', outcome='answered', done=True))
    view._handle_model_event(event)
    view._handle_finished_item(window.session_runs)
    seal.assert_called_once_with()
    assert not window.busy


def test_late_failure_overrides_model_done_and_preserves_queue(window, monkeypatch):
    monkeypatch.setattr(window, '_run_turn', lambda: None)
    window._begin_turn('检查项目')
    sent = Mock()
    monkeypatch.setattr(window, '_send_pending_message', sent)
    window._pending_prompt_queue.append(PendingMessage('接着发布'))
    view = window.conversation_view
    view._handle_model_event(Event(text='检查结束。', outcome='answered', done=True))
    view._handle_terminal_error_or_cancel(events.Failure('保存失败'))
    view._handle_finished_item(window.session_runs)
    assert window.transcript.current.activity._outcome == '请求失败'
    sent.assert_not_called()
    assert not window.busy


def test_cancel_event_ends_stream_as_interrupted(window):
    window._set_chat_mode(True)
    window._start_message('assistant')
    view = window.conversation_view
    view._handle_model_event(Event(text='保留这段', iteration=1))
    view._handle_model_event(Event(stop_reason='cancelled', done=True, outcome='cancelled'))
    assert window.transcript.current.stream.state.phase == 'cancelled'
    assert window._stopped


@pytest.mark.parametrize('field', ['text', 'thinking'])
def test_long_background_stream_is_batched_without_changing_order(tmp_path, field):
    manager = DesktopRuns(None)
    run, scope = make_run(manager, tmp_path)
    parts = ['第' + str(i) + '段消息' for i in range(6000)]
    for index, part in enumerate(parts):
        ev = Event(**{field: part}, stream_output_tokens=index + 1)
        manager._append_pending(run, events.ModelEvent(ev, scope=scope))
    assert 1 < len(run.pending) < 20
    assert ''.join(getattr(item.event, field) for item in run.pending) == ''.join(parts)
    assert run.pending[-1].event.stream_output_tokens == len(parts)


def test_background_review_does_not_overwrite_session_context(tmp_path):
    manager = DesktopRuns(None)
    run, scope = make_run(manager, tmp_path)
    for event in [Event(input_tokens=200, output_tokens=60, cache_read=17),
                  Event(input_tokens=20, output_tokens=4, cache_read=2, usage_purpose='reply_review')]:
        manager._append_pending(run, events.ModelEvent(event, scope=scope))
    manager._persist_finished_usage(run)
    run.controller.save_stats.assert_called_once_with(usage=(220, 64, 17, 0), last_input=200)
