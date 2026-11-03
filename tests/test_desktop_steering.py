"""Steering must keep drafts, attachments, stop controls and session ownership."""
from types import SimpleNamespace
import time

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from codepulse.agent import Event
from codepulse import desktop_events as events
from test_desktop_glass import qapp, window


def test_busy_send_queues_text_without_starting_a_second_turn(window, monkeypatch):
    accepted = []
    monkeypatch.setattr(window.session_runs, 'steer', lambda text: accepted.append(text) or True)
    window.busy = True
    window.send_controls.setCurrentWidget(window.stop_button)
    window.input.setPlainText('保留原任务，把输出改成 CSV')
    original = window.conversation
    QTest.keyClick(window.input, Qt.Key.Key_Return)
    assert accepted == ['保留原任务，把输出改成 CSV']
    assert window.input.toPlainText() == ''
    assert window.busy and window.conversation is original
    assert window.send_controls.currentWidget() is window.stop_button
    window.busy = False


def test_unaccepted_steering_keeps_the_draft(window, monkeypatch):
    monkeypatch.setattr(window.session_runs, 'steer', lambda text: False)
    window.busy = True
    window.input.setPlainText('尚未接收的补充')
    window.send()
    assert window.input.toPlainText() == '尚未接收的补充'
    window.busy = False


def test_busy_attachments_remain_owned_by_the_draft(window, monkeypatch):
    def forbidden(text):
        raise AssertionError('text was queued without its attachment')
    monkeypatch.setattr(window.session_runs, 'steer', forbidden)
    window.busy = True
    window.input.setPlainText('看看这个文件')
    window._attached_files['report.txt'] = 'attachment text'
    window.send()
    assert window.input.toPlainText() == '看看这个文件'
    assert window._attached_files == {'report.txt': 'attachment text'}
    window.busy = False


def test_accepted_user_event_creates_a_user_row_and_new_response(window):
    window._set_chat_mode(True)
    window.conversation.add_user('原任务')
    window._start_message('user', '原任务')
    window._start_message('assistant', '已有进度')
    window.busy = True
    window.transcript.set_busy(True)
    window._turn_started = time.monotonic()
    window.conversation.add_user('补充要求')
    index = len(window.conversation.history) - 1
    window.messages.put(events.ModelEvent(Event(user_message='补充要求', user_history_index=index)))
    QApplication.processEvents()
    window._drain()
    assert [m.role for m in window.transcript.messages[-2:]] == ['user', 'assistant']
    assert window.transcript.messages[-2].body.toPlainText() == '补充要求'
    assert window.transcript.messages[-2].history_index == index
    assert window.transcript.current.role == 'assistant'
    window.busy = False


def test_run_router_only_targets_the_current_controller(window, monkeypatch):
    received = []
    active = SimpleNamespace(runner=SimpleNamespace(agent=SimpleNamespace(
        steer=lambda text: received.append(text) or True)), running=True)
    monkeypatch.setattr(window.session_runs, 'current', lambda: active)
    assert window.session_runs.steer('当前会话的补充')
    active.running = False
    assert not window.session_runs.steer('已结束会话')
    monkeypatch.setattr(window.session_runs, 'current', lambda: None)
    assert not window.session_runs.steer('无运行会话')
    assert received == ['当前会话的补充']


def test_saved_delivery_notice_reopens_separately_from_json_answer(window):
    from codepulse.llm import Message
    from codepulse.sessions import _message_from_dict, _message_to_dict
    report = {'status': 'completed', 'delivery': {'artifacts': ['result.txt'], 'verified_operations': [
        {'tool': 'write', 'target': 'result.txt'}]}}
    saved = _message_from_dict(_message_to_dict(Message('assistant', '{"saved":true}', completion_report=report)))
    window.conversation.add_user('保存并核验文件，只输出 JSON')
    window.conversation._append(saved)
    window._render_conversation()
    QApplication.processEvents()
    row = window.transcript.messages[-1]
    row.stream.flush()
    assert row.copy_text() == '{"saved":true}'
    notices = [block.buf for block in row.stream.state.blocks if block.id in row.stream.adapter.notices]
    assert any('result.txt' in text and '已有相关验收证据' in text for text in notices)
