"""Steering must keep drafts, attachments, stop controls and session ownership."""
from types import SimpleNamespace
from dataclasses import replace
import time

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from codepulse.agent import Event
from codepulse.agent.steering import SteerResult
from codepulse.desktop import desktop_events as events
from test_desktop_glass import qapp, window  # noqa: F401


def test_busy_send_appends_the_message_to_the_conversation(window, monkeypatch):
    accepted = []
    monkeypatch.setattr(window.session_runs, 'steer',
                        lambda text: accepted.append(text) or SteerResult(True, steering_id='steer-one'))
    window._set_chat_mode(True)
    window._start_message('assistant')
    streaming = window.transcript.current
    window.busy = True
    window.send_controls.setCurrentWidget(window.stop_button)
    window.input.setPlainText('保留原任务，把输出改成 CSV')
    original = window.conversation
    QTest.keyClick(window.input, Qt.Key.Key_Return)
    assert accepted == ['保留原任务，把输出改成 CSV']
    assert window.input.toPlainText() == ''
    assert window.busy and window.conversation is original
    assert window.send_controls.currentWidget() is window.stop_button
    # 提交即是对话里的一条消息：普通用户气泡，排在最后，不占输入框上方的暂存区。
    row = window.transcript.messages[-1]
    assert row.role == 'user' and row is not streaming
    assert row.body.toPlainText() == '保留原任务，把输出改成 CSV'
    assert row.pending_message is not None and row.pending_message.kind == 'pending'
    # 正在写的助手行仍然是 current，补充不会把这一轮从中间劈开。
    assert window.transcript.current is streaming
    assert not window._pending_guidance_rows
    assert window.pending_messages.isHidden()
    window._drop_pending_guidance()
    window.busy = False


def test_injected_supplement_keeps_its_row_instead_of_adding_a_second_one(window, monkeypatch):
    monkeypatch.setattr(window.session_runs, 'steer',
                        lambda text: SteerResult(True, steering_id='steer-one'))
    window._set_chat_mode(True)
    window._start_message('assistant')
    window.busy = True
    window.transcript.set_busy(True)
    window._turn_started = time.monotonic()
    window.input.setPlainText('补充要求')
    window.send()
    row = window.transcript.messages[-1]
    window.conversation.add_user('补充要求', turn_status='steering_pending', steering_id='steer-one')
    index = len(window.conversation.history) - 1
    window.messages.put(events.ModelEvent(Event(user_message='补充要求', user_history_index=index,
                                                steering_id='steer-one')))
    QApplication.processEvents()
    window._drain()
    users = [message for message in window.transcript.messages if message.role == 'user']
    assert users == [row]
    assert row.pending_message is None and row.history_index == index
    assert row.withdraw_button is None
    assert window.transcript.messages[-1].role == 'assistant'
    assert not window._pending_prompt_queue
    window.busy = False


def test_finalization_race_keeps_the_complete_staged_message(window, monkeypatch):
    monkeypatch.setattr(window.session_runs, 'steer', lambda text: SteerResult(False, reason='idle'))
    window.busy = True
    window.input.setPlainText('尚未接收的补充')
    window.send()
    assert window.input.toPlainText() == ''
    assert window._pending_prompt_queue[0].text == '尚未接收的补充'
    assert window._pending_prompt_queue[0].kind == 'queued'
    window.busy = False


def test_busy_attachments_are_submitted_with_the_text(window, monkeypatch):
    received = []
    monkeypatch.setattr(window.session_runs, 'steer',
                        lambda text, **payload: received.append((text, payload)) or SteerResult(True))
    window.busy = True
    window.input.setPlainText('看看这个文件')
    window._attached_files['report.txt'] = 'attachment text'
    window.send()
    assert window.input.toPlainText() == ''
    assert window._attached_files == {}
    assert received == [('看看这个文件', {'attachment_context': '[{"path": "report.txt", "content": "attachment text"}]'})]
    assert window._pending_prompt_queue[0].files == {'report.txt': 'attachment text'}
    window.busy = False


def test_queue_row_edits_text_image_and_video_back_to_composer(window, tmp_path):
    from PySide6.QtGui import QImage, QColor
    from codepulse.desktop.chat.desktop_attachments import encode_image
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    video = tmp_path / 'clip.mp4'
    video.write_bytes(b'video-placeholder')
    image = QImage(12, 12, QImage.Format.Format_RGB32)
    image.fill(QColor('blue'))
    block = encode_image(image, 'picture.png')
    window.busy = True
    window._add_files([str(video)])
    window._attached_images['clipboard:test'] = block
    window.input.setPlainText('补充图和视频')
    window.send()
    row = window._pending_guidance_rows[0][0]
    assert row.parent() is window.pending_messages_content
    assert row.edit_button.accessibleName() == '编辑消息'
    assert row.guide_button.toolTip() == '立即发送'
    assert row.edit_button.toolTip() == '编辑'
    assert row.remove_button.toolTip() == '删除'
    assert not window.transcript.messages and not window.conversation.history
    assert not window._attached_images and not window._attached_files
    row.edit_button.click()
    assert window.input.toPlainText() == '补充图和视频'
    assert window._attached_images == {'clipboard:test': block}
    assert str(video) in window._attached_files
    assert 'video' in window._attached_files[str(video)]
    assert not window._pending_prompt_queue
    assert window.pending_messages.isHidden()
    window.busy = False


def test_edit_pending_message_preserves_the_new_draft(window):
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    window.busy = True
    window.input.setPlainText('原补充')
    window.send()
    row = window._pending_guidance_rows[0][0]
    window.input.setPlainText('还没发送的新草稿')
    window._attached_files['draft.txt'] = 'draft'
    row.edit_button.click()
    assert window.input.toPlainText() == '原补充'
    assert window._attached_files == {}
    saved = window._pending_prompt_queue[0]
    assert saved.text == '还没发送的新草稿' and saved.files == {'draft.txt': 'draft'}
    window.busy = False


def test_guide_submits_current_task_and_edit_withdraws_before_consumption(window, monkeypatch):
    from codepulse.agent.steering import SteeringInbox
    inbox = SteeringInbox()
    monkeypatch.setattr(window.session_runs, 'steer', inbox.submit)
    monkeypatch.setattr(window.session_runs, 'unsteer', inbox.withdraw)
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    window.busy = True
    window.input.setPlainText('修改当前要求')
    window.send()
    assert not inbox.pending
    staged = window._pending_guidance_rows[0][0]
    staged.guide_button.click()
    assert inbox.pending and window.busy
    assert not window.conversation.history
    # 提交之后它就是对话里的消息，编辑入口在消息自己的页脚上。
    row = window.transcript.messages[-1]
    assert row.pending_message is not None
    assert not window._pending_guidance_rows
    row.edit_button.click()
    assert not inbox.pending
    assert window.input.toPlainText() == '修改当前要求'
    assert not window._pending_prompt_queue
    assert row not in window.transcript.messages
    window.busy = False


def test_withdraw_action_removes_the_row_before_the_model_reads_it(window, monkeypatch):
    from codepulse.agent.steering import SteeringInbox
    inbox = SteeringInbox()
    monkeypatch.setattr(window.session_runs, 'steer', inbox.submit)
    monkeypatch.setattr(window.session_runs, 'unsteer', inbox.withdraw)
    window.busy = True
    window.input.setPlainText('这条不发现在这个')
    window.send()
    row = window.transcript.messages[-1]
    assert row.withdraw_button is not None
    row.withdraw_button.click()
    assert not inbox.pending
    assert row not in window.transcript.messages
    assert not window._pending_prompt_queue
    window.busy = False


def test_edit_cannot_withdraw_a_message_already_being_consumed(window, monkeypatch):
    from codepulse.agent.steering import SteeringInbox
    inbox = SteeringInbox()
    monkeypatch.setattr(window.session_runs, 'steer', inbox.submit)
    monkeypatch.setattr(window.session_runs, 'unsteer', inbox.withdraw)
    window.busy = True
    window.input.setPlainText('已开始读取')
    window.send()
    row = window.transcript.messages[-1]
    inbox.drain_entries()
    window.input.setPlainText('新草稿')
    row.edit_button.click()
    assert window.input.toPlainText() == '新草稿'
    assert window._pending_prompt_queue[0].text == '已开始读取'
    assert row in window.transcript.messages
    window.busy = False


def test_finished_dispatches_queue_with_attachments_and_preserves_draft(window, monkeypatch):
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    window.busy = True
    window._attached_files['report.txt'] = 'original attachment'
    window.input.setPlainText('原排队消息')
    window.send()
    window.input.setPlainText('后来写的草稿')
    window._attached_files['new.txt'] = 'later attachment'
    received = []
    monkeypatch.setattr(window, '_submit', lambda text, **kwargs:
                        (received.append((text, dict(window._attached_files))), True)[-1])
    window.messages.put(events.Finished())
    window._drain()
    assert received == [('原排队消息', {'report.txt': 'original attachment'})]
    assert window.input.toPlainText() == '后来写的草稿'
    assert window._attached_files == {'new.txt': 'later attachment'}
    assert not window._pending_prompt_queue


def test_pending_confirmation_matches_identity_instead_of_fifo(window):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    first = PendingMessage('first', kind='pending', steering_id='one')
    second = PendingMessage('second', kind='pending', steering_id='two')
    window._pending_prompt_queue.extend([first, second])
    window._sync_pending_messages()
    assert window._pop_pending_guidance('pending', 'two')
    assert list(window._pending_prompt_queue) == [first]


def test_finish_resumes_persisted_unread_guidance_without_duplicate_user_message(window, monkeypatch):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    window.conversation.add_user('原请求')
    window.conversation.add_user('补充', turn_status='steering_pending', steering_id='one')
    window._pending_prompt_queue.append(PendingMessage('补充', kind='pending', steering_id='one'))
    launches = []
    monkeypatch.setattr(window, '_launch_turn', lambda: launches.append(True))
    window._continue_pending_guidance()
    assert launches == [True]
    assert len(window.conversation.history) == 2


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


def test_two_unread_supplements_keep_submit_order_with_the_answer_between(window, monkeypatch):
    identities = iter(['first', 'second'])
    monkeypatch.setattr(window.session_runs, 'steer',
                        lambda text: SteerResult(True, steering_id=next(identities)))
    window._set_chat_mode(True)
    window._start_message('assistant')
    window.busy = True
    window.transcript.set_busy(True)
    window._turn_started = time.monotonic()
    for text, identity in (('第一条补充', 'first'), ('第二条补充', 'second')):
        window.input.setPlainText(text)
        window.send()
        window.conversation.add_user(text, turn_status='steering_pending', steering_id=identity)
    first_index = next(i for i, message in enumerate(window.conversation.history)
                       if message.steering_id == 'first')
    window.messages.put(events.ModelEvent(Event(user_message='第一条补充',
                                                user_history_index=first_index, steering_id='first')))
    QApplication.processEvents()
    window._drain()
    assert [message.role for message in window.transcript.messages] == [
        'assistant', 'user', 'assistant', 'user']
    assert [message.body.toPlainText() for message in window.transcript.messages][1::2] == [
        '第一条补充', '第二条补充']
    assert window.transcript.current is window.transcript.messages[-2]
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
    assert not [block.buf for block in row.stream.state.blocks if block.id in row.stream.adapter.notices]
    activity = row.activity
    assert activity is not None and activity._notices_label is not None
    rendered = activity._notices_label.text()
    assert 'result.txt' in rendered and '已有相关验收证据' in rendered


def test_overlong_delivery_notice_renders_as_short_separate_lines(window):
    from codepulse.llm import Message
    base = 'C:/work/chats/job'
    report = {'status': 'partial',
              'delivery': {'artifacts': [base + '/index.html', base + '/ui-plan.json'],
                           'verified_operations': [{}]},
              'failed_operations': [{'tool': 'bash', 'target':
                                     'powershell -NoProfile -Command "Get-ChildItem -Path C:\\work -Recurse '
                                     '-File -Include *.png -ErrorAction SilentlyContinue | Format-Table"'}],
              'unverified_operations': [{'tool': 'write', 'target': base + '/index.html'}]}
    window.conversation.add_user('做完并验收')
    window.conversation._append(Message('assistant', '已生成页面。', completion_report=report))
    window._render_conversation()
    QApplication.processEvents()
    row = window.transcript.messages[-1]
    row.stream.flush()
    activity = row.activity
    assert activity is not None and activity._notices_label is not None
    rendered = activity._notices_label.text()
    # 命令原文不进正文，条目各自成行，用户能一眼扫到缺了哪一类。
    assert 'Get-ChildItem' not in rendered
    lines = [line for line in rendered.splitlines() if line.startswith('· ')]
    assert len(lines) >= 4
    assert any('尚未解决 1 项：powershell' in line for line in lines)


def test_pending_rows_keep_height_when_rebuilt_and_many_messages_scroll(window):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    from codepulse.desktop.theme.desktop_typography import ui_px
    window._pending_prompt_queue.append(PendingMessage('first'))
    window._sync_pending_messages()
    QApplication.processEvents()
    assert window._pending_guidance_rows[0][0].height() == ui_px(44)
    assert window.pending_messages.height() == ui_px(44)
    for i in range(7):
        window._pending_prompt_queue.append(PendingMessage(str(i)))
    window._sync_pending_messages()
    QApplication.processEvents()
    QTest.qWait(50)
    assert window.pending_messages.height() == ui_px(144)
    assert window.pending_messages.verticalScrollBar().maximum() > 0
    assert window.compose_group.geometry().top() >= 0


def test_queue_attachment_snapshot_survives_async_prompt_gate(window, monkeypatch):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    from codepulse.hook import Event as HookEvent
    staged = PendingMessage('queued text', {'queued.txt': 'queued attachment'})
    window._pending_prompt_queue.append(staged)
    window.input.setPlainText('new draft')
    window._attached_files['new.txt'] = 'new attachment'
    gate = SimpleNamespace(gate={})
    monkeypatch.setattr(window.session_runs, 'current', lambda: gate)
    monkeypatch.setattr(window.session_runs, 'finished', lambda: None)
    monkeypatch.setattr(window.session_runs, 'start_gate', lambda *args: None)
    monkeypatch.setattr(window, '_prompt_gate_events', lambda: (HookEvent.USER_PROMPT_SUBMIT,))
    accepted = []
    monkeypatch.setattr(window, '_begin_turn', lambda prompt, **_kwargs:
                        accepted.append((prompt, dict(window._attached_files))))
    window._send_pending_message(staged)
    assert window.busy and gate.gate['staged_message'] is staged
    assert window._attached_files == {'new.txt': 'new attachment'}
    window._finish_prompt_gate(None)
    assert accepted == [('queued text', {'queued.txt': 'queued attachment'})]
    assert window.input.toPlainText() == 'new draft'
    assert window._attached_files == {'new.txt': 'new attachment'}


def test_blocked_queued_prompt_returns_to_staging_without_overwriting_draft(window, monkeypatch):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    staged = PendingMessage('blocked', {'queued.txt': 'queued attachment'})
    gate = SimpleNamespace(gate={'staged_message': staged})
    monkeypatch.setattr(window.session_runs, 'current', lambda: gate)
    monkeypatch.setattr(window.session_runs, 'finished', lambda: None)
    window._pending_prompt = ('blocked', 'blocked', True)
    window.input.setPlainText('new draft')
    window._attached_files['new.txt'] = 'new attachment'
    window._finish_prompt_gate(SimpleNamespace(blocked_result=lambda: 'Blocked by test policy'))
    assert window._pending_prompt_queue[0] is staged and staged.kind == 'held'
    assert window.input.toPlainText() == 'new draft'
    assert window._attached_files == {'new.txt': 'new attachment'}


def test_pending_messages_remain_owned_by_session_when_switching(window, monkeypatch):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    from codepulse.sessions import save_session
    window.conversation.add_user('original session')
    window.session_id = window.context_runtime.session_id
    save_session(window.project, window.session_id, window.conversation, title='original session')
    window._set_chat_mode(True)
    window._render_conversation()
    queued = PendingMessage('supplement', {'clip.mp4': 'video reference'})
    window._pending_prompt_queue.append(queued)
    window._sync_pending_messages()
    window.conversation_view._save_current_page()
    key = (window.project.resolve(), window.session_id)
    state = window.conversation_view.session_states[key]
    window.new_chat()
    assert not window._pending_prompt_queue
    window._open_session_by_id(state.key[1])
    assert list(window._pending_prompt_queue) == [queued]
    assert window._pending_guidance_rows[0][0].message.files == {'clip.mp4': 'video reference'}


def test_busy_file_drop_is_staged_instead_of_blocked(window, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl, QPointF
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    window.busy = True
    path = tmp_path / 'note.txt'
    path.write_text('supplement contents', encoding='utf-8')
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    target = window.input.viewport()
    point = QPointF(target.rect().center())
    enter = QDragEnterEvent(point, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, enter)
    assert enter.isAccepted()
    drop = QDropEvent(point, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, drop)
    assert drop.isAccepted()
    window.send()
    assert window._pending_prompt_queue[0].files == {str(path): 'supplement contents'}
    window.busy = False


def test_persisted_unread_message_can_be_edited_after_failure(window):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    window.conversation.add_user('original')
    window.conversation.add_user('unread', turn_status='steering_pending', steering_id='unread-one')
    queued = PendingMessage('unread', {'video.mp4': 'video reference'}, kind='pending', steering_id='unread-one')
    window._pending_prompt_queue.append(queued)
    window._last_error = 'connection closed'
    window._sync_pending_messages()
    row = window.transcript.messages[-1]
    assert row.body.toPlainText() == 'unread' and row.pending_message is queued
    row.edit_button.click()
    assert window.input.toPlainText() == 'unread'
    assert window._attached_files == {'video.mp4': 'video reference'}
    assert not window._pending_prompt_queue
    assert all(message.steering_id != 'unread-one' for message in window.conversation.history)
    assert row not in window.transcript.messages


def test_cancelling_prompt_gate_returns_staged_payload_to_pending_area(window, monkeypatch):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    staged = PendingMessage('queued', {'clip.mp4': 'video reference'})
    run = SimpleNamespace(gate={'staged_message': staged})
    holder = {'run': run}
    monkeypatch.setattr(window.session_runs, 'current', lambda: holder['run'])
    monkeypatch.setattr(window.session_runs, 'finished', lambda: holder.update(run=None))
    window._pending_prompt = ('queued', 'queued', True)
    window.busy = True
    window.messages.put(events.Cancelled())
    window.messages.put(events.Finished())
    while not window.messages.empty():
        window._drain()
    assert window._pending_prompt_queue[0] is staged
    assert staged.kind == 'held' and staged.files == {'clip.mp4': 'video reference'}
    assert not window.busy


def test_reopened_unread_supplement_appears_in_the_conversation_and_keeps_attachments(window):
    from codepulse.conversation import Conversation
    from codepulse.sessions import save_session
    conv = Conversation()
    conv.add_user('original')
    conv.add_assistant('progress')
    conv.add_user('unread supplement', attachment_context='[{"path":"clip.mp4","content":"video reference"}]',
                  turn_status='steering_pending', steering_id='saved-unread')
    save_session(window.project, 'saved-pending', conv, title='pending input')
    window._open_session_by_id('saved-pending')
    # 重开会话：未读补充仍在对话里（正文按普通用户消息重建），不在输入框上方另开一处。
    assert 'unread supplement' in window.transcript.toPlainText()
    assert len(window._pending_prompt_queue) == 1
    assert not window._pending_guidance_rows
    row = window.transcript.messages[-1]
    assert row.role == 'user' and row.pending_message is not None
    row.edit_button.click()
    assert window.input.toPlainText() == 'unread supplement'
    assert window._attached_files == {'clip.mp4': 'video reference'}


def test_editing_a_queued_message_turns_the_stop_button_back_into_send(window):
    """运行中点「编辑」把排队那句塞回输入框，右侧按钮必须立刻换成可点的发送。

    原来 `_input_changed` 带着 `not self.busy`，忙碌时发送钮永远禁用，栈也停在
    停止页：用户改完这句话，输入框里明明有字，却找不到提交的入口。
    """
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    window._set_chat_mode(True)
    window.busy = True
    queued = PendingMessage('先看一下 app.py', {}, {})
    window._pending_prompt_queue.append(queued)
    window._sync_pending_messages()
    QApplication.processEvents()
    assert window.send_controls.currentWidget() is window.stop_button
    assert not window.send_button.isEnabled()

    window._edit_pending_message(queued)
    QApplication.processEvents()
    assert window.input.toPlainText() == '先看一下 app.py'
    assert window.send_controls.currentWidget() is window.send_button
    assert window.send_button.isEnabled()

    # 清空（提交后 / 手动删掉）就收回停止钮：这一轮还在跑。
    window.input.clear()
    QApplication.processEvents()
    assert window.send_controls.currentWidget() is window.stop_button
    assert not window.send_button.isEnabled()
    window.busy = False


def test_attachments_only_queued_message_also_switches_to_send(window):
    """只有附件、没有文字时 setPlainText('') 不发 textChanged，按钮也得跟着变。"""
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
    window._set_chat_mode(True)
    window.busy = True
    queued = PendingMessage('', {'notes.md': 'content'}, {})
    window._pending_prompt_queue.append(queued)
    window._sync_pending_messages()
    QApplication.processEvents()
    assert window.send_controls.currentWidget() is window.stop_button

    window._edit_pending_message(queued)
    QApplication.processEvents()
    assert window.send_controls.currentWidget() is window.send_button
    assert window.send_button.isEnabled()
    window.busy = False


def test_pending_row_hides_attachment_names_when_text_is_present(qapp):
    """有正文时不把附件名拼在正文后面，附件详情留在 tooltip 里；纯附件时才兜底展示。"""
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.chat.desktop_attachments import encode_image
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage, PendingMessageRow

    image = QImage(12, 12, QImage.Format.Format_RGB32)
    image.fill(QColor('blue'))
    shot = encode_image(image, '截图-1.png')

    with_text = PendingMessage('你可以模仿原版的', {'dir/spec.md': 'x'}, {'img:1': shot})
    row = PendingMessageRow(with_text, lambda _: None, lambda _: None, lambda _: None, None)
    row.resize(520, 44)
    QApplication.processEvents()
    assert row.preview.text() == '你可以模仿原版的'
    assert '截图-1.png' not in row.preview.text()
    assert 'spec.md' in row.preview.toolTip() and '截图-1.png' in row.preview.toolTip()

    image_only = PendingMessage('', {}, {'img:1': shot})
    img_row = PendingMessageRow(image_only, lambda _: None, lambda _: None, lambda _: None, None)
    img_row.resize(520, 44)
    QApplication.processEvents()
    assert img_row.preview.text() == '1 张图片'
    assert img_row.preview.toolTip() == '附件：截图-1.png'

    file_only = PendingMessage('   ', {'dir/notes.md': 'content'}, {})
    file_row = PendingMessageRow(file_only, lambda _: None, lambda _: None, lambda _: None, None)
    file_row.resize(520, 44)
    QApplication.processEvents()
    assert file_row.preview.text() == 'notes.md'
    assert file_row.preview.toolTip() == ''

    mixed_only = PendingMessage('', {'dir/notes.md': 'content'}, {'img:1': shot})
    mixed_row = PendingMessageRow(mixed_only, lambda _: None, lambda _: None, lambda _: None, None)
    mixed_row.resize(520, 44)
    QApplication.processEvents()
    assert mixed_row.preview.text() == 'notes.md、1 张图片'
    assert mixed_row.preview.toolTip() == '附件：notes.md、截图-1.png'


def test_edit_middle_pending_message_preserves_queue_order(window):
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage

    window.busy = True
    first = PendingMessage('第一条', {}, {}, kind='queued')
    middle = PendingMessage('第二条', {}, {}, kind='queued')
    last = PendingMessage('第三条', {}, {}, kind='queued')
    window._pending_prompt_queue.extend([first, middle, last])
    window._sync_pending_messages()

    window.input.setPlainText('正在打的草稿')
    window._edit_pending_message(middle)

    assert window.input.toPlainText() == '第二条'
    assert [m.text for m in window._pending_prompt_queue] == ['第一条', '正在打的草稿', '第三条']
    window.busy = False


def test_desktop_rewind_resets_auto_compact_fuse_via_context_runtime(window):
    window.context_runtime.auto_compact.failed()
    window.context_runtime.auto_compact.failed()
    window.context_runtime.auto_compact.failed()
    assert window.context_runtime.auto_compact.tripped() is True

    window._recall_truncate(0)
    assert window.context_runtime.auto_compact.consecutive_failures == 0
    assert window.context_runtime.auto_compact.tripped() is False


@pytest.mark.parametrize('mode', ['dark', 'light'])
def test_pending_message_row_matches_composer_surface_and_outline(qapp, mode):
    """排队消息条的底色与描边应与输入卡保持一致，深色档不再残留旧 wash(#202022) 中性灰。"""
    from codepulse.desktop.chat.desktop_pending_messages import PendingMessage, PendingMessageRow
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.glass.controls import COMPOSER_OUTLINE_LIGHT

    previous = theme.current()
    try:
        theme.set_theme(mode)
        row = PendingMessageRow(PendingMessage('可以升级玩法'), lambda _: None, lambda _: None, lambda _: None, None)
        row.resize(520, 44)
        QApplication.processEvents()
        image = row.grab().toImage()
        dpr = image.devicePixelRatio()

        # 取右侧留白区域（避开文字与按钮）检查填充底色。
        fill_pixel = image.pixelColor(int(row.width() * 0.65 * dpr), int(row.height() * 0.5 * dpr))
        expected_fill = theme.token_color('sidebar' if mode == 'dark' else 'sheet')
        assert abs(fill_pixel.red() - expected_fill.red()) <= 1
        assert abs(fill_pixel.green() - expected_fill.green()) <= 1
        assert abs(fill_pixel.blue() - expected_fill.blue()) <= 1

        # 检查顶边描边色与 composer_outline 一致。
        border_pixel = image.pixelColor(int(row.width() * 0.5 * dpr), 0)
        expected_border = theme.token_color('sidebar_border') if mode == 'dark' else COMPOSER_OUTLINE_LIGHT
        assert abs(border_pixel.red() - expected_border.red()) <= 2
        assert abs(border_pixel.green() - expected_border.green()) <= 2
        assert abs(border_pixel.blue() - expected_border.blue()) <= 2

        # 左侧排队角标也对齐冷黑曜石 border_strong 描边。
        from codepulse.desktop.chat.desktop_pending_messages import _QueueBadge
        badge = row.findChild(_QueueBadge)
        assert badge is not None
        badge_image = badge.grab().toImage()
        badge_dpr = badge_image.devicePixelRatio()
        badge_border = badge_image.pixelColor(int(badge.width() * 0.5 * badge_dpr), 0)
        expected_badge_border = theme.token_color('border_strong')
        assert abs(badge_border.red() - expected_badge_border.red()) <= 2
        assert abs(badge_border.green() - expected_badge_border.green()) <= 2
        assert abs(badge_border.blue() - expected_badge_border.blue()) <= 2
    finally:
        theme.set_theme(previous)


def test_multiple_queued_messages_enter_one_by_one_in_order(window, monkeypatch):
    window.preferences = replace(window.preferences, queue_send_mode='queue')
    window.busy = True
    for text in ('第一条', '第二条', '第三条'):
        window.input.setPlainText(text)
        window.send()
    assert [m.text for m in window._pending_prompt_queue] == ['第一条', '第二条', '第三条']

    sent = []

    def fake_submit(text, **kwargs):
        sent.append(text)
        window.busy = True
        return True

    monkeypatch.setattr(window, '_submit', fake_submit)

    for expected_sent, expected_remaining, status in (
        (['第一条'], ['第二条', '第三条'], 'partial'),
        (['第一条', '第二条'], ['第三条'], 'completed'),
        (['第一条', '第二条', '第三条'], [], 'partial'),
    ):
        window.conversation_view._handle_model_event(
            Event(text='完成', outcome='answered', task_status=status, done=True)
        )
        window.messages.put(events.Finished())
        window._drain()
        assert sent == expected_sent
        assert [m.text for m in window._pending_prompt_queue] == expected_remaining
        assert [row.message.text for row, _kind in window._pending_guidance_rows] == expected_remaining
        assert (not window.pending_messages.isHidden()) is bool(expected_remaining)
    window.busy = False
