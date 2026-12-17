"""Retry countdowns, recovery, and manual continuation share the real UI path.

「继续尝试」的语义是**重发最后一个请求**：不追加用户消息、不跑提示词 Hook、
不重跑已完成的工具，只把失败那一轮留下的 assistant 占位摘掉再请求一次。
"""
from types import SimpleNamespace

import pytest

from codepulse.desktop.chat import desktop_stream_widgets as stream_widgets
from codepulse.desktop import desktop_events as events
from codepulse.agent import ERROR_NOTICE, Event, RetryStatus
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_stream_widgets import PhaseBar, TurnFailureCard
from codepulse.sessions import save_session
from test_desktop_glass import qapp, window  # noqa: F401
from test_desktop_background_runs import agents, pump  # noqa: F401


def test_retry_countdown_uses_deadline_and_yields_to_real_response(qapp, monkeypatch):
    now = [100.]
    monkeypatch.setattr(stream_widgets, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    bar = PhaseBar()
    bar.show()
    try:
        bar.set_retry(RetryStatus('网络连接失败', 2, 3, 104.))
        assert bar.text() == '网络连接失败 · 4s 后重试 · 2/3'
        now[0] = 101.2
        bar._tick()
        assert '3s 后重试' in bar.text()
        bar.set_phase('model_requesting')
        assert '3s 后重试' in bar.text()
        now[0] = 105.
        bar._tick()
        assert '等待重新连接' in bar.text()
        bar.set_retry(RetryStatus('网络连接失败', 2, 3))
        assert bar.text() == '正在重新连接 · 2/3'
        bar.start('思考中…')
        assert bar.retry is None and bar.text() == '思考中…'
        bar.show_status('')
        assert not bar._timer.isActive()
    finally:
        bar.close()


@pytest.mark.parametrize('code, message, allowed, expected_detail', [
    ('NetworkError', '网络连接失败（已自动重试 5 次仍失败，不再重试）', True, '网络连接失败，已自动重试 5 次。'),
    ('RateLimitError', '429 rate limit', True, None),
    ('AuthenticationError', 'invalid api key', False, None),
    ('quota', 'quota exhausted', False, None),
])
def test_failure_continuation_is_for_transient_errors(qapp, code, message, allowed, expected_detail):
    card = TurnFailureCard()
    try:
        card.set_error({'code': code, 'message': message})
        assert card.retryable == allowed
        if expected_detail is not None:
            assert card.details.text() == expected_detail
    finally:
        card.close()


def test_real_event_queue_replaces_retry_notice_on_recovery(window):
    window.busy = True
    window.transcript.set_busy(True)
    row = window._start_message('assistant')
    activity = row.add_activity()
    retry = RetryStatus('网络连接失败', 1, 3)
    try:
        window.messages.put(events.ModelEvent(Event(notice='网络连接失败，2 秒后自动重试…', notice_kind='retry', retry=retry)))
        window._drain()
        assert activity.phase_label.retry == retry
        assert activity.phase_label.text() == '正在重新连接 · 1/3'
        window.messages.put(events.ModelEvent(Event(text='连接已恢复。')))
        window._drain()
        row.stream.flush()
        assert activity.phase_label.retry is None
        assert not activity.notices
        assert '网络连接失败' not in row.body.toPlainText()
        assert row.body.toPlainText() == '连接已恢复。'
    finally:
        window.busy = False
        window.transcript.set_busy(False)


def test_continue_resends_the_last_request_without_touching_the_draft(window, monkeypatch):
    """「继续尝试」= 重发最后一个请求：不新增用户消息，草稿与附件原样留着。

    以前这里会 `_submit('继续上次未完成的任务。')`，等于把「继续」当成一句新的
    用户输入：历史里凭空多一条指令，提示词 Hook、工具轮次全部重来一遍。
    """
    window._set_chat_mode(True)
    window.conversation.add_user('帮我完成这个任务')
    window.conversation.add_assistant('', turn_status='failed', turn_error='连接中断')
    failed = window._start_message('assistant')
    failed.show_failure({'code': 'NetworkError', 'message': '连接中断'})
    window.input.setPlainText('另一个尚未发送的问题')
    window._attached_files['C:/draft/作业.txt'] = '草稿附件内容'
    launches, gates = [], []
    monkeypatch.setattr(window, '_launch_turn', lambda: launches.append(True))
    monkeypatch.setattr(window.session_runs, 'start_gate', lambda *args: gates.append(args))
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.isEnabled()
    window.retry_notice.retry_button.click()

    assert launches == [True]
    # 重发不是新的用户输入：既不跑提示词判定，也不往历史里塞一条假消息。
    assert gates == []
    assert [message.role for message in window.conversation.history] == ['user']
    assert window.conversation.history[-1].content == '帮我完成这个任务'
    assert window.input.toPlainText() == '另一个尚未发送的问题'
    assert window._attached_files == {'C:/draft/作业.txt': '草稿附件内容'}
    assert window.retry_notice.isHidden()
    assert not window.retry_notice.retry_button.isEnabled()
    failed.retryRequested.emit(failed)
    assert launches == [True]


def test_continue_keeps_tool_results_and_drops_only_the_failed_placeholder(window, monkeypatch):
    """断在工具之后：工具结果留在历史里，重发的请求正好从那里接着走。"""
    from codepulse.llm import ToolUseBlock

    window._set_chat_mode(True)
    window.conversation.add_user('查一下玉林天气')
    window.conversation.add_assistant('', tool_uses=[ToolUseBlock('t1', 'get_weather', {'city': '玉林'})])
    window.conversation.add_tool_result('t1', '{"status":"ok"}')
    window.conversation.add_assistant('', turn_status='failed', turn_error='断流')
    failed = window._start_message('assistant')
    failed.show_failure({'code': 'NetworkError', 'message': '断流'})
    launches = []
    monkeypatch.setattr(window, '_launch_turn', lambda: launches.append(True))
    assert window.retry_notice.isVisible()
    window.retry_notice.retry_button.click()

    history = window.conversation.history
    assert launches == [True]
    assert not any(message.turn_status == 'failed' for message in history)
    assert history[-1].role == 'user' and history[-1].tool_results[0].tool_use_id == 't1'
    assert len([message for message in history if message.role == 'user' and message.content]) == 1


@pytest.mark.parametrize('cached', [False, True])
def test_restored_failure_continuation_uses_current_session(window, monkeypatch, cached):
    conversation = Conversation()
    conversation.add_user('保留的任务')
    conversation.add_assistant(ERROR_NOTICE, turn_status='failed', turn_error='网络连接失败')
    save_session(str(window.project), 'retry-history', conversation)
    window._open_session_by_id('retry-history')
    pump(window, lambda: bool(window.transcript.messages)
         and hasattr(window.transcript.messages[-1], 'failure_card'))
    if cached:
        original = window.transcript
        window.sidebar_navigation.new_chat()
        window._open_session_by_id('retry-history')
        pump(window, lambda: window.transcript is original)
    launches = []
    monkeypatch.setattr(window, '_launch_turn', lambda: launches.append(True))
    assert window.retry_notice.isVisible()
    window.retry_notice.retry_button.click()
    assert launches == [True]
    # 恢复出来的会话同样只补发请求：失败占位被摘掉，历史回到那条用户消息。
    assert [message.content for message in window.conversation.history] == ['保留的任务']


def test_resume_runs_the_real_turn_on_the_existing_history(window, agents):
    """走真实开轮路径：假 Agent 收到的最后一条消息仍是原来的用户问题。

    只要历史里还留着「继续上次未完成的任务。」这条合成输入，这里读到的就会是它。
    """
    window._set_chat_mode(True)
    window.conversation.add_user('查一下玉林天气')
    failed = window._start_message('assistant')
    failed.show_failure({'code': 'NetworkError', 'message': '连接中断'})
    window.conversation.add_assistant('', turn_status='failed', turn_error='连接中断')

    assert window.retry_notice.isVisible()
    window.retry_notice.retry_button.click()
    pump(window, lambda: '查一下玉林天气' in agents.started)
    agents.releases['查一下玉林天气'].set()
    pump(window, lambda: not window.busy)

    assert '查一下玉林天气完成' in window.transcript.toPlainText()
    assert [message.role for message in window.conversation.history] == ['user', 'assistant']
    assert window.conversation.history[-1].content == '查一下玉林天气完成'


def test_mid_turn_network_failure_keeps_timeline_change_summary_and_diagnostics(window, qapp):
    """中途网络失败且没有最终正文时：过程时间线、已编辑文件卡、进度与诊断详情默认可看。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    window._set_chat_mode(True)
    row = window._start_message('assistant')
    activity = row.add_activity(time.monotonic())
    row.append('先检查并更新配置文件。')
    activity.tool_event(ToolEvent('t-read', 'read', {'path': 'app.py'}, ToolPhase.START))
    activity.tool_event(ToolEvent('t-read', 'read', {'path': 'app.py'}, ToolPhase.END, Result('print(1)', False)))
    activity.tool_event(ToolEvent('t-edit', 'edit', {'path': 'app.py', 'old_string': 'print(1)', 'new_string': 'print(2)\nprint(3)'}, ToolPhase.START))
    activity.tool_event(ToolEvent('t-edit', 'edit', {'path': 'app.py', 'old_string': 'print(1)', 'new_string': 'print(2)\nprint(3)'}, ToolPhase.END, Result('ok', False)))

    err = {'code': 'NetworkError', 'message': 'connection reset by peer（已自动重试 5 次仍失败，不再重试）'}
    row.stream.finish('error', err)
    activity.finish(error=err['message'], elapsed_seconds=1049)
    qapp.processEvents()

    # 1. 过程时间线保持展开，不会把已完成操作折叠消失
    assert activity.isVisible() and activity.process_content.isVisible()
    assert activity.summary_toggle.expanded
    assert activity.summary_toggle.always_show_chevron
    assert activity.summary_toggle.text() == '请求失败，用时 17m 29s'
    assert '先检查并更新配置文件' in activity.sealed_text()
    assert activity.records['t-edit'].state == 'end'

    # 2. 已落盘的编辑文件摘要卡片直接可见，排在失败卡片上方
    assert row.summary_card is not None and row.summary_card.isVisible()
    assert row.summary_card.heading.text() == '已编辑 1 个文件'
    assert row.column_layout.indexOf(row.summary_card) < row.column_layout.indexOf(row.failure_card)

    # 3. 失败卡片带进度上下文、断点续跑按钮与可折叠技术详情
    card = row.failure_card
    assert card.isVisible()
    assert card.details.text() == '网络连接失败，已自动重试 5 次。'
    assert card.progress_label.isVisible()
    assert '已完成 2 次操作' in card.progress_label.text()
    assert '修改了 1 个文件' in card.progress_label.text()
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '从中断处继续'
    assert '已完成 2 次操作' in window.retry_notice.subtitle_label.text()
    assert card.diagnostic_toggle.isVisible() and card.diagnostic_view.isHidden()
    card.diagnostic_toggle.click()
    assert card.diagnostic_view.isVisible()
    assert 'NetworkError' in card.diagnostic_view.text()
    assert 'connection reset by peer' in card.diagnostic_view.text()

    # 4. 重载已保存的历史会话同样保留可见时间线与编辑摘要，不丢真实错误
    conv = Conversation()
    conv.add_user('帮我修改 app.py')
    conv.add_assistant('先检查并更新配置文件。', tool_uses=[
        ToolUseBlock('t-read', 'read', {'path': 'app.py'}),
        ToolUseBlock('t-edit', 'edit', {'path': 'app.py', 'old_string': 'print(1)', 'new_string': 'print(2)\nprint(3)'}),
    ])
    conv.add_tool_result('t-read', 'print(1)')
    conv.add_tool_result('t-edit', 'ok')
    conv.add_assistant(ERROR_NOTICE, turn_status='failed', turn_error=err['message'])
    save_session(str(window.project), 'mid-turn-net-fail', conv)
    window._open_session_by_id('mid-turn-net-fail')
    pump(window, lambda: bool(window.transcript.messages)
         and hasattr(window.transcript.messages[-1], 'failure_card'))
    restored = window.transcript.messages[-1]
    assert restored.activity.isVisible() and restored.activity.process_content.isVisible()
    assert restored.summary_card is not None and restored.summary_card.isVisible()
    assert restored.failure_card.details.text() == '网络连接失败，已自动重试 5 次。'
    assert '已完成 2 次操作' in restored.failure_card.progress_label.text()
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '从中断处继续'


def test_zero_progress_failure_stays_compact_without_progress_line(window, qapp):
    """刚发起就失败（零进度）：不显示多余进度提示，输入框上方弹窗保持「继续尝试」。"""
    window._set_chat_mode(True)
    row = window._start_message('assistant')
    activity = row.add_activity()
    row.stream.finish('error', {'code': 'NetworkError', 'message': '连接中断'})
    activity.finish(error='连接中断', elapsed_seconds=3)
    qapp.processEvents()

    assert not activity.isVisible()
    assert row.summary_card is None
    assert row.failure_card.isVisible()
    assert row.failure_card.progress_label.isHidden()
    assert window.retry_notice.isVisible()
    assert window.retry_notice.subtitle_label.isHidden()
    assert window.retry_notice.retry_button.text() == '继续尝试'


def test_retry_notice_dismiss_and_non_retryable_isolation(window, qapp):
    """重试弹窗支持关闭，且不可重试错误不弹出输入框上方重试提示。"""
    window._set_chat_mode(True)
    row = window._start_message('assistant')
    row.show_failure({'code': 'NetworkError', 'message': '连接中断'})
    qapp.processEvents()
    assert window.retry_notice.isVisible()

    window.retry_notice.dismiss_button.click()
    qapp.processEvents()
    assert window.retry_notice.isHidden()
    assert row.failure_card.isVisible()

    row2 = window._start_message('assistant')
    row2.show_failure({'code': 'quota', 'message': 'insufficient_quota'})
    qapp.processEvents()
    assert row2.failure_card.isVisible()
    assert not row2.failure_card.retryable
    assert window.retry_notice.isHidden()
