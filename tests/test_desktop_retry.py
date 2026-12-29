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
    assert not hasattr(card, 'progress_label')
    assert '已完成 2 次操作' in card.progress_prefix
    assert '修改了 1 个文件' in card.progress_prefix
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '从中断处继续'
    assert window.retry_notice.subtitle_label.isHidden()
    assert window.retry_notice.subtitle_label.text() == ''
    assert 'NetworkError' in card.diagnostics
    assert 'connection reset by peer' in card.diagnostics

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
    assert not hasattr(restored.failure_card, 'progress_label')
    assert '已完成 2 次操作' in restored.failure_card.progress_prefix
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '从中断处继续'
    assert window.retry_notice.subtitle_label.isHidden()
    assert window.retry_notice.subtitle_label.text() == ''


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
    assert not hasattr(row.failure_card, 'progress_label')
    assert not row.failure_card.progress_prefix
    assert window.retry_notice.isVisible()
    assert window.retry_notice.subtitle_label.isHidden()
    assert window.retry_notice.retry_button.text() == '继续尝试'


def test_retry_notice_dismiss_then_quota_opens_model_picker(window, qapp):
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
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '切换模型'
    window.retry_notice.retry_button.click()
    qapp.processEvents()
    assert window.provider_menu.popup.isVisible()
    window.provider_menu.popup.close()
    window.provider_menu.setCurrentIndex(1)
    qapp.processEvents()
    assert window.retry_notice.isHidden()
    assert not window.busy


def test_auth_notice_opens_model_settings(window, qapp, monkeypatch):
    window._set_chat_mode(True)
    row = window._start_message('assistant')
    row.show_failure({'status_code': 401, 'message': 'invalid_api_key'})
    qapp.processEvents()
    assert not row.failure_card.retryable
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '前往设置'
    monkeypatch.setattr(window, '_retry_failed_reply', lambda *_: pytest.fail('unexpected retry'))
    window.retry_notice.retry_button.click()
    assert window._pending_settings_category == 'models'
    qapp.processEvents()
    assert window._settings_dialog.isVisible()
    window._settings_dialog.close()


def test_quota_without_alternative_opens_settings(window, qapp, monkeypatch):
    window._set_chat_mode(True)
    row = window._start_message('assistant')
    row.show_failure({'status_code': 402, 'message': 'Payment Required'})
    qapp.processEvents()
    monkeypatch.setattr(window.provider_menu, 'items', window.provider_menu.items[:1])
    opened = []
    monkeypatch.setattr(window, 'open_settings', opened.append)
    window.retry_notice.retry_button.click()
    assert opened == ['models']
    window.retry_notice.dismiss_button.click()
    window._sync_retry_notice()
    assert window.retry_notice.isHidden()


def test_retries_exhausted_uses_structured_retry_count(qapp):
    from codepulse.agent.types import _retries_exhausted
    from codepulse.llm.errors import NetworkError

    err = _retries_exhausted(NetworkError('socket hangup'), 4)
    assert err.retries == 4

    card = TurnFailureCard()
    try:
        card.set_error({'code': 'NetworkError', 'message': 'socket hangup without phrase', 'retries': 4})
        assert card.retryable
        assert card.details.text() == '网络连接失败，已自动重试 4 次。'
    finally:
        card.close()


def test_truncated_pending_write_does_not_fabricate_edited_file_and_resume_preserves_prior_steps(window, qapp, monkeypatch):
    """回归：输出截断时未执行的 write 不可伪造「已编辑 1 个文件」；点「从中断处继续」保留已完成步骤并带截断续跑提示。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    window._set_chat_mode(True)
    window.conversation.add_user('创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画')
    window.conversation.add_assistant('先检查目录。', tool_uses=[
        ToolUseBlock('t-find', 'find', {'pattern': '*'}),
        ToolUseBlock('t-run', 'run', {'command': 'python --version'}),
    ])
    window.conversation.add_tool_result('t-find', '未找到匹配文件')
    window.conversation.add_tool_result('t-run', '{"exit_code": 0}')
    trunc_msg = (
        'Chat Completions 响应不完整：length。本轮输出上限是 65,536 tokens，已经是可用上限；'
        '这个体量需要分次完成：先写结构与关键参数，再用 edit 分段补全。'
    )
    window.conversation.add_assistant('准备写入 pelican-bicycle.html', turn_status='failed', turn_error=trunc_msg)

    row = window._start_message('assistant')
    activity = row.add_activity(time.monotonic())
    activity.tool_event(ToolEvent('t-find', 'find', {'pattern': '*'}, ToolPhase.START))
    activity.tool_event(ToolEvent('t-find', 'find', {'pattern': '*'}, ToolPhase.END, Result('未找到匹配文件', False)))
    activity.tool_event(ToolEvent('t-run', 'run', {'command': 'python --version'}, ToolPhase.START))
    activity.tool_event(ToolEvent('t-run', 'run', {'command': 'python --version'}, ToolPhase.END, Result('{"exit_code": 0}', False)))
    # Simulate a write tool call that only reached REQUESTED before ResponseIncompleteError cut off the stream
    activity.tool_event(ToolEvent('t-write', 'write', {'path': 'pelican-bicycle.html', 'content': '<html>...'}, ToolPhase.REQUESTED))

    err = {'code': 'ResponseIncompleteError', 'message': trunc_msg}
    row.stream.finish('error', err)
    activity.finish(error=trunc_msg, elapsed_seconds=378)
    qapp.processEvents()

    # 1. Aborted pending write MUST NOT become a successful edit or spawn a fake change summary card
    assert activity.records['t-write'].state != 'end'
    assert activity.records['t-write'].failed is True
    assert activity._completed_edited_files() == []
    assert row.summary_card is None
    assert '修改了' not in row.failure_card.progress_prefix
    assert '已完成 2 次操作' in row.failure_card.progress_prefix

    # 2. Clicking「从中断处继续」keeps `row` (and its completed find/run steps) in transcript,
    # clears the failure card, opens a continuation segment under `turn_head=row`, and sets truncation guidance.
    launched_heads = []
    monkeypatch.setattr(window, '_launch_turn', lambda *, resuming_head=None: launched_heads.append(resuming_head))
    assert window.retry_notice.isVisible()
    window.retry_notice.retry_button.click()
    qapp.processEvents()

    assert row in window.transcript.messages
    assert not hasattr(row, 'failure_card')
    assert launched_heads == [row]
    assert window.transcript.current is not row
    assert window.transcript.current.turn_head is row
    assert 'token 上限被截断' in window._retry_continuation_note
    assert 'write' in window._retry_continuation_note and 'edit' in window._retry_continuation_note


def test_thinking_exhausted_without_resumable_progress_labels_strategy_retry(window, qapp, monkeypatch):
    """仅有思考文本、截断提示和未执行工具时，不得误标为「从中断处继续」，且主文案直出真实原因。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase

    window._set_chat_mode(True)
    trunc_msg = (
        'Chat Completions 响应不完整：length。思考过程耗尽了单轮输出上限（16,384 tokens），'
        '未能产出可续接正文或工具调用，已自动重试 1 次（累计耗时 320s）。'
        '请分次完成：改用精简思路、先写骨架再 edit 补全，或降低思考档位后重新尝试。'
    )
    window.conversation.add_user('创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画')
    window.conversation.add_assistant('', turn_status='failed', turn_error=trunc_msg)

    row = window._start_message('assistant')
    activity = row.add_activity(time.monotonic())
    activity.add_reasoning('用户要求创建一个 HTML，反复推演 SVG 结构……')
    activity.add_notice('思考过程耗尽单轮上限（8,192 tokens），已要求精简思考并改为分步交付，把上限提到 16,384 后重试（第 1/2 次）…')
    activity.tool_event(ToolEvent('t-write', 'write', {'path': 'pelican.html', 'content': '<svg'}, ToolPhase.REQUESTED))

    row.stream.finish('error', {'code': 'ResponseIncompleteError', 'message': trunc_msg, 'retries': 1})
    activity.finish(error=trunc_msg, elapsed_seconds=320)
    qapp.processEvents()

    card = row.failure_card
    assert not card.has_progress
    assert card.details.text() == '思考耗尽单轮输出上限，未生成可续接内容（已自动重试 1 次）。'
    assert card.retry_label == '换策略重试'
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.text() == '换策略重试'

    monkeypatch.setattr(window, '_launch_turn', lambda *, resuming_head=None: None)
    window.retry_notice.retry_button.click()
    qapp.processEvents()
    assert '主要额度消耗在思考阶段' in window._retry_continuation_note


def test_partial_body_failure_resumes_in_place_without_discarding_output(window, qapp, monkeypatch):
    """无工具调用但已有半截可见正文时：点「从中断处继续」保留原行并携带续写上下文，而不是删掉重来。"""
    window._set_chat_mode(True)
    partial = '第一段：已经生成的开头内容。'
    window.conversation.add_user('写一篇长文')
    window.conversation.add_assistant(partial, turn_status='failed', turn_error='网络连接失败')

    row = window._start_message('assistant')
    row.append(partial)
    row.stream.finish('error', {'code': 'NetworkError', 'message': '连接中断'})
    qapp.processEvents()

    assert row.failure_card.has_progress
    assert window.retry_notice.retry_button.text() == '从中断处继续'

    launched_heads = []
    monkeypatch.setattr(window, '_launch_turn', lambda *, resuming_head=None: launched_heads.append(resuming_head))
    window.retry_notice.retry_button.click()
    qapp.processEvents()

    assert row in window.transcript.messages
    assert launched_heads == [row]
    assert window.transcript.current.turn_head is row
    assert partial in window._retry_continuation_note
    assert '不要重复已输出的部分' in window._retry_continuation_note


@pytest.mark.asyncio
async def test_runner_stream_emits_not_applied_for_pending_tools_when_truncation_exhausted(tmp_path):
    """ResponseIncompleteError 无法继续扩容时，必须先给 pending_tools 发 not_applied 终态再抛异常。"""
    from codepulse.agent import Agent, AgentOptions, ToolPhase
    from codepulse.conversation import Conversation
    from codepulse.llm import Request, ToolCallComplete, ToolCallStart
    from codepulse.llm.errors import ResponseIncompleteError
    from codepulse.tool import new_default_registry

    class _TruncatingProvider:
        name = 'fake'
        model = 'deepseek-v4.1-flash-1214'
        capabilities = frozenset()
        _max_output_tokens = 65536
        _context_window = 65536

        async def stream(self, req: Request):
            yield ToolCallStart(tool_id='call-write-1', tool_name='write')
            yield ToolCallComplete(tool_id='call-write-1', tool_name='write', arguments={'path': 'a.html', 'content': 'x'})
            raise ResponseIncompleteError('Chat Completions 响应不完整：length')

    agent = Agent(_TruncatingProvider(), new_default_registry(tmp_path), options=AgentOptions(cwd=str(tmp_path)))
    conv = Conversation()
    conv.add_user('写一个超长 HTML')

    tool_end_events = []
    errors = []
    async for ev in agent.run(conv):
        if ev.tool is not None and ev.tool.phase == ToolPhase.END:
            tool_end_events.append(ev.tool)
        if ev.err is not None:
            errors.append(ev.err)

    assert any(isinstance(e, ResponseIncompleteError) for e in errors)
    assert any(t.tool_id == 'call-write-1' and t.execution_status == 'not_applied' and t.result and t.result.is_error
               for t in tool_end_events)
    assert not (tmp_path / 'a.html').exists()


@pytest.mark.asyncio
async def test_runner_stream_closes_orphan_requested_tools_on_stream_end(tmp_path):
    """StreamEnd 后没有匹配 ToolCallComplete 的 REQUESTED 调用必须补发 not_applied 终态。"""
    from codepulse.agent import Agent, AgentOptions, ToolPhase
    from codepulse.conversation import Conversation
    from codepulse.llm import Request, StreamEnd, TextDelta, ToolCallComplete, ToolCallStart
    from codepulse.tool import new_default_registry

    (tmp_path / 'a.txt').write_text('hello', encoding='utf-8')

    class _OrphanToolProvider:
        name = 'fake'
        model = 'test-model'
        capabilities = frozenset()
        _max_output_tokens = 8192
        _context_window = 65536

        def __init__(self):
            self.calls = 0

        async def stream(self, req: Request):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallStart(tool_id='orphan-1', tool_name='read')
                yield ToolCallStart(tool_id='real-1', tool_name='read')
                yield ToolCallComplete(tool_id='real-1', tool_name='read', arguments={'path': 'a.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('done')
                yield StreamEnd(stop_reason='end_turn')

    agent = Agent(_OrphanToolProvider(), new_default_registry(tmp_path), options=AgentOptions(cwd=str(tmp_path)))
    conv = Conversation()
    conv.add_user('读 a.txt')

    end_events = {}
    async for ev in agent.run(conv):
        if ev.tool is not None and ev.tool.phase == ToolPhase.END:
            end_events[ev.tool.tool_id] = ev.tool

    assert 'orphan-1' in end_events
    assert end_events['orphan-1'].execution_status == 'not_applied'
    assert end_events['orphan-1'].result is not None and end_events['orphan-1'].result.is_error
    assert 'real-1' in end_events
    assert end_events['real-1'].result is not None and not end_events['real-1'].result.is_error


@pytest.mark.asyncio
async def test_runner_stream_closes_pending_tools_on_prompt_too_long_retry(tmp_path):
    """PromptTooLongError 触发压缩重试前，已发出的 REQUESTED 工具必须先收到 not_applied 终态。"""
    from codepulse.agent import Agent, AgentOptions, ToolPhase
    from codepulse.conversation import Conversation
    from codepulse.llm import Request, StreamEnd, TextDelta, ToolCallStart
    from codepulse.llm.errors import PromptTooLongError
    from codepulse.tool import new_default_registry

    class _PromptTooLongProvider:
        name = 'fake'
        model = 'test-model'
        capabilities = frozenset()
        _max_output_tokens = 8192
        _context_window = 65536

        def __init__(self):
            self.calls = 0

        async def stream(self, req: Request):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallStart(tool_id='call-ptl-1', tool_name='read')
                raise PromptTooLongError('too long')
            yield TextDelta('summary')
            yield StreamEnd(stop_reason='end_turn')

    agent = Agent(_PromptTooLongProvider(), new_default_registry(tmp_path), options=AgentOptions(cwd=str(tmp_path)))
    conv = Conversation()
    conv.add_user('长对话')

    end_events = {}
    async for ev in agent.run(conv):
        if ev.tool is not None and ev.tool.phase == ToolPhase.END:
            end_events[ev.tool.tool_id] = ev.tool

    assert 'call-ptl-1' in end_events
    assert end_events['call-ptl-1'].execution_status == 'not_applied'
    assert end_events['call-ptl-1'].result is not None and end_events['call-ptl-1'].result.is_error


def test_repeated_failure_on_continuation_segment_preserves_original_turn_head(window, qapp, monkeypatch):
    """续跑段本身再次失败且未完成新工具时：移除空失败续段，但仍挂回原始 turn_head 继续，不丢失首段已完成步骤。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    window._set_chat_mode(True)
    window.conversation.add_user('任务')
    window.conversation.add_assistant('先查目录。', tool_uses=[ToolUseBlock('t1', 'find', {'pattern': '*'})])
    window.conversation.add_tool_result('t1', 'ok')
    window.conversation.add_assistant('', turn_status='failed', turn_error='网络连接失败')

    head = window._start_message('assistant')
    head_act = head.add_activity(time.monotonic())
    head_act.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.START))
    head_act.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.END, Result('ok', False)))
    # Also verify an interrupted/stopped pending tool is NOT counted as completed
    head_act.tool_event(ToolEvent('t-stop', 'write', {'path': 'x.html'}, ToolPhase.REQUESTED))
    head_act.finish(stopped=True, elapsed_seconds=10)
    assert head_act._history_tool_names() == ['find']

    cont = window._start_message('assistant', supersede=False, continuation=True, turn_head=head)
    cont.add_activity(time.monotonic())
    cont.show_failure({'code': 'NetworkError', 'message': '网络连接失败'})
    qapp.processEvents()

    launched_heads = []
    monkeypatch.setattr(window, '_launch_turn', lambda *, resuming_head=None: launched_heads.append(resuming_head))
    window.retry_notice.retry_button.click()
    qapp.processEvents()

    assert head in window.transcript.messages
    assert cont not in window.transcript.messages
    assert launched_heads == [head]
    assert window.transcript.current.turn_head is head


def test_retry_notice_buttons_stay_compact_under_window_stylesheet(window, qapp):
    """「忽略」与「切换模型」按钮字号不得被窗口 QWidget 全局样式表冲成 17px，应小一号于提示文案。"""
    from codepulse.desktop.theme import desktop_theme as theme, desktop_typography as typography

    window._set_chat_mode(True)
    row = window._start_message('assistant')
    row.show_failure({'code': 'quota', 'message': 'insufficient_quota'})
    qapp.processEvents()

    notice = window.retry_notice
    assert notice.isVisible()
    assert notice.retry_button.text() == '切换模型'

    original_theme = theme.current()
    try:
        for mode in (theme.DARK, theme.LIGHT):
            window.apply_theme(mode)
            qapp.processEvents()
            title_px = notice.title_label.font().pixelSize()
            dismiss_px = notice.dismiss_button.font().pixelSize()
            retry_px = notice.retry_button.font().pixelSize()
            expected_btn_px = typography.ui_px(notice.retry_button.FONT_SIZE)
            assert title_px == typography.ui_px(13)
            assert dismiss_px == expected_btn_px
            assert retry_px == expected_btn_px
            assert dismiss_px < title_px and retry_px < title_px
            assert notice.dismiss_button.font().weight() == notice.dismiss_button.FONT_WEIGHT
            assert notice.retry_button.font().weight() == notice.retry_button.FONT_WEIGHT
            assert notice.dismiss_button._label_font().pixelSize() == expected_btn_px
            assert notice.retry_button._label_font().pixelSize() == expected_btn_px
            assert notice.retry_button.height() == typography.ui_px(notice.retry_button.HEIGHT)
            assert notice.dismiss_button.height() == typography.ui_px(notice.dismiss_button.HEIGHT)
    finally:
        window.apply_theme(original_theme)
        qapp.processEvents()


def test_retry_continuation_keeps_timeline_continuity_marker_and_flush_spacing(window, qapp, monkeypatch):
    """断网重试续跑：保留原任务节奏、显示「已从中断处继续」标识、与前段操作行无缝衔接，收尾折叠不留多余开场白。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    prompt = '评价项目结构与核心代码，每 20 秒同步进度。'
    window._set_chat_mode(True)
    window._start_message('user', prompt)
    window.conversation.add_user(prompt)
    window.conversation.add_assistant('我先查看项目结构。', tool_uses=[
        ToolUseBlock('t1', 'find', {'pattern': '*'}),
        ToolUseBlock('t2', 'read', {'path': 'README.md'}),
    ])
    window.conversation.add_tool_result('t1', 'ok')
    window.conversation.add_tool_result('t2', 'ok')
    window.conversation.add_assistant('', turn_status='failed', turn_error='网络连接失败')

    head = window._start_message('assistant')
    window.transcript.start_activity(time.monotonic(), prompt=prompt)
    head_act = head.activity
    head.append('我先查看项目结构。')
    head_act.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.START))
    head_act.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.END, Result('ok', False)))
    head_act.tool_event(ToolEvent('t2', 'read', {'path': 'README.md'}, ToolPhase.START))
    head_act.tool_event(ToolEvent('t2', 'read', {'path': 'README.md'}, ToolPhase.END, Result('ok', False)))
    head.stream.finish('error', {'code': 'NetworkError', 'message': '网络连接失败'})
    head_act.finish(error='网络连接失败', elapsed_seconds=30)
    head_act.timeline.updates.last_visible = 123.0
    head_act.timeline.updates._last_finding = '已确认目录结构'
    qapp.processEvents()

    monkeypatch.setattr(window.session_runs, 'start', lambda *_a, **_kw: None)
    window.retry_notice.retry_button.click()
    qapp.processEvents()

    cont = window.transcript.current
    assert cont is not head and cont.turn_head is head
    cont_act = cont.activity
    assert cont_act is not None and cont_act.timeline is not None
    assert cont_act.timeline.updates.interval == 20
    assert cont_act.timeline.updates.last_visible == 123.0
    assert cont_act.timeline.updates._last_finding == '已确认目录结构'
    assert [m.text() for m in cont_act.timeline.resume_markers] == ['已从中断处继续']
    assert cont_act.timeline.resume_markers[0].isVisible()
    assert head_act._seamless_tail is True
    assert cont._row_top_gap == 2

    cont_act.tool_event(ToolEvent('t3', 'run', {'command': 'pytest -q'}, ToolPhase.START))
    cont_act.tool_event(ToolEvent('t3', 'run', {'command': 'pytest -q'}, ToolPhase.END, Result('passed', False)))
    cont.append('项目结构清晰，核心测试已通过。')
    window.messages.put(events.Finished())
    window._drain()
    qapp.processEvents()

    # 收尾后折叠态：无用户插话间隔的纯重试续跑应与单段回合一致，收起开场白且保持标题到正文的紧凑间距。
    assert head_act.process_content.isHidden() and cont_act.process_content.isHidden()
    assert head_act._collapsed_opening is None or head_act._collapsed_opening.isHidden()
    assert cont._row_top_gap == 6

    # 展开态：前段操作行 → 2px →「已从中断处继续」→ 后段操作行无缝衔接。
    head_act.summary_toggle.click()
    qapp.processEvents()
    assert head_act.process_content.isVisible() and cont_act.process_content.isVisible()
    assert head_act._seamless_tail is True
    assert cont._row_top_gap == 2
    b1 = head_act.timeline.batches[0].button
    marker = cont_act.timeline.resume_markers[0]
    b1_bottom = b1.mapTo(window.transcript.viewport(), b1.rect().bottomLeft()).y() + 1
    marker_top = marker.mapTo(window.transcript.viewport(), marker.rect().topLeft()).y()
    assert marker_top - b1_bottom == 2


def test_retry_after_reopening_failed_session_creates_timeline_and_marker(window, qapp, monkeypatch):
    """重开已失败会话后点「从中断处继续」：即使旧段无 presentation 也应创建 TurnTimeline 并标明中断续跑。"""
    from codepulse.llm import ToolUseBlock

    conv = Conversation()
    conv.add_user('检查 README.md 并总结')
    conv.add_assistant('我先读取文件。', tool_uses=[ToolUseBlock('t1', 'read', {'path': 'README.md'})])
    conv.add_tool_result('t1', 'hello')
    conv.add_assistant(ERROR_NOTICE, turn_status='failed', turn_error='网络连接失败')
    save_session(str(window.project), 'retry-reopen-timeline', conv)
    window._open_session_by_id('retry-reopen-timeline')
    pump(window, lambda: bool(window.transcript.messages)
         and hasattr(window.transcript.messages[-1], 'failure_card'))

    head = window.transcript.messages[-1]
    assert head.activity.presentation is None
    monkeypatch.setattr(window.session_runs, 'start', lambda *_a, **_kw: None)
    window.retry_notice.retry_button.click()
    qapp.processEvents()

    cont = window.transcript.current
    assert cont is not head and cont.turn_head is head
    assert cont.activity is not None and cont.activity.timeline is not None
    assert cont.activity._history_prompt == '检查 README.md 并总结'
    assert [m.text() for m in cont.activity.timeline.resume_markers] == ['已从中断处继续']
    assert cont._row_top_gap == 2


def test_double_retry_collapses_empty_middle_segment_without_extra_gap(window, qapp, monkeypatch):
    """连续两次断网重试收尾后：中间纯过程续段在折叠态下不叠加额外垂直间距，展开态三段均保持 2px 无缝衔接。"""
    import time
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.llm import ToolUseBlock
    from codepulse.tool import Result

    prompt = '连续两次断网测试'
    window._set_chat_mode(True)
    window._start_message('user', prompt)
    window.conversation.add_user(prompt)
    window.conversation.add_assistant('开始排查。', tool_uses=[ToolUseBlock('t1', 'find', {'pattern': '*'})])
    window.conversation.add_tool_result('t1', 'ok')
    window.conversation.add_assistant('', turn_status='failed', turn_error='网络连接失败')

    head = window._start_message('assistant')
    window.transcript.start_activity(time.monotonic(), prompt=prompt)
    head.append('开始排查。')
    head.activity.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.START))
    head.activity.tool_event(ToolEvent('t1', 'find', {'pattern': '*'}, ToolPhase.END, Result('ok', False)))
    head.stream.finish('error', {'code': 'NetworkError', 'message': '网络连接失败'})
    head.activity.finish(error='网络连接失败', elapsed_seconds=10)
    qapp.processEvents()

    monkeypatch.setattr(window.session_runs, 'start', lambda *_a, **_kw: None)
    window.retry_notice.retry_button.click()
    qapp.processEvents()
    cont1 = window.transcript.current
    cont1.activity.tool_event(ToolEvent('t2', 'read', {'path': 'README.md'}, ToolPhase.START))
    cont1.activity.tool_event(ToolEvent('t2', 'read', {'path': 'README.md'}, ToolPhase.END, Result('ok', False)))
    window.conversation.add_assistant('', tool_uses=[ToolUseBlock('t2', 'read', {'path': 'README.md'})])
    window.conversation.add_tool_result('t2', 'ok')
    window.conversation.add_assistant('', turn_status='failed', turn_error='网络连接失败')
    cont1.stream.finish('error', {'code': 'NetworkError', 'message': '网络连接失败'})
    window._last_error = '网络连接失败'
    window.messages.put(events.Finished())
    window._drain()
    qapp.processEvents()
    assert not window.busy
    assert window.retry_notice.isVisible()

    window.retry_notice.retry_button.click()
    qapp.processEvents()
    cont2 = window.transcript.current
    assert cont2 is not cont1 and cont2.turn_head is head
    assert head.activity.phase_label.isHidden()
    assert cont1.activity.phase_label.isHidden()
    assert cont1.activity._outcome == '已完成'
    cont2.activity.tool_event(ToolEvent('t3', 'run', {'command': 'pytest -q'}, ToolPhase.START))
    cont2.activity.tool_event(ToolEvent('t3', 'run', {'command': 'pytest -q'}, ToolPhase.END, Result('passed', False)))
    cont2.append('已全部完成。')
    window._last_error = ''
    window.messages.put(events.Finished())
    window._drain()
    qapp.processEvents()

    assert head.activity.process_content.isHidden()
    assert cont1.activity.process_content.isHidden()
    assert cont2.activity.process_content.isHidden()
    assert cont1._row_top_gap == 0
    assert cont2._row_top_gap == 6

    head.activity.summary_toggle.click()
    qapp.processEvents()
    assert head.activity._seamless_tail is True
    assert cont1.activity._seamless_tail is True
    assert cont1._row_top_gap == 2
    assert cont2._row_top_gap == 2
    assert [m.text() for m in cont1.activity.timeline.resume_markers] == ['已从中断处继续']
    assert [m.text() for m in cont2.activity.timeline.resume_markers] == ['已从中断处继续']





