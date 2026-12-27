"""Replay an actual Agent tool loop through the desktop's message queue."""
import asyncio
import time

from PySide6.QtTest import QTest

from codepulse.desktop.shell import desktop_loop
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolCallStart
from test_desktop_redesign import app, window  # noqa: F401


def test_model_progress_precedes_tools_and_final_answer_stays_independent(window, monkeypatch, tmp_path):
    (tmp_path / 'first.py').write_text('FIRST_SNAPSHOT', encoding='utf-8')
    (tmp_path / 'second.py').write_text('SECOND_SNAPSHOT', encoding='utf-8')
    introductions = ['我会先检查第一个文件，再核对第二个文件。', '第一个文件已读取，接下来核对第二个文件。']
    final = '两个文件均已检查，检查结果如下。'

    class Provider:
        name, model, context_window = 'offline', 'test-model', 128_000
        requests = []

        async def stream(self, request):
            index = len(self.requests)
            self.requests.append(request)
            assert '执行前说明、过程进展与最终回复' in request.system.stable
            if index < 2:
                yield TextDelta(introductions[index])
                await asyncio.sleep(.03)
                key, path = ('one', 'first.py') if index == 0 else ('two', 'second.py')
                if index == 1:
                    assert any('FIRST_SNAPSHOT' in result.content for message in request.messages for result in message.tool_results)
                yield ToolCallStart(key, 'read')
                yield ToolCallComplete(key, 'read', {'path': path})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                assert any('SECOND_SNAPSHOT' in result.content for message in request.messages for result in message.tool_results)
                yield TextDelta(final)
                yield StreamEnd()

    provider = Provider()
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda _: provider)
    window.input.setPlainText('检查 first.py 和 second.py，最后总结检查结果。')
    window.send()
    deadline = time.monotonic() + 10
    while window.busy and time.monotonic() < deadline:
        QTest.qWait(10)
        time.sleep(.001)  # Let the Python worker run between native Qt waits.
    assert not window.busy and not window._last_error
    row = window.transcript.current
    row.stream.flush()
    activity = row.activity
    assert len(provider.requests) == 3
    assert [run['text'] for run in activity._runs] == introductions
    assert row.body.toPlainText() == final and row.body.isVisible()
    assert activity.phase_label.isHidden() and not activity.phase_label._timer.isActive()
    assert activity.process_content.isHidden() and activity.summary_toggle.isEnabled()
    activity.summary_toggle.click()
    first, second = activity._runs
    left, right = activity.timeline.batches
    widgets = [activity.tools.itemAt(index).widget() for index in range(activity.tools.count())]
    assert [w for w in widgets if w.isVisible()] == [
        first['browser'], left.button, second['browser'], right.button]
    left.button.click()
    assert activity.records['one'].isVisible() and activity.records['two'].isHidden()
    right.button.click()
    left.button.click()
    assert activity.records['one'].isHidden() and activity.records['two'].isVisible()
    assert first['browser'].isVisible() and second['browser'].isVisible()
    assert row.body.isVisible() and row.body.toPlainText() == final
    window._render_conversation()
    restored = window.transcript.current
    assert restored.body.toPlainText() == final
    assert not restored.activity._runs
    restored.activity.summary_toggle.click()
    assert [run['text'] for run in restored.activity._runs] == introductions


def test_long_restored_final_preview_does_not_include_progress(window):
    from codepulse.desktop.chat.desktop_conversations import ASSISTANT_PREVIEW_CHARS
    from codepulse.llm import ToolUseBlock
    introduction = '我会先检查文件，再说明检查结果。'
    final = '这是最终答复。\n' * (ASSISTANT_PREVIEW_CHARS // 8 + 100)
    window.conversation.add_user('检查文件并给出详细说明。')
    window.conversation.add_assistant(introduction, tool_uses=[ToolUseBlock('one', 'read', {'path': 'first.py'})])
    window.conversation.add_tool_result('one', 'captured file content')
    window.conversation.add_assistant(final)
    window._render_conversation()
    restored = window.transcript.current
    assert restored._full_body_text == final
    assert restored.activity.sealed_text() == introduction
    assert introduction not in restored.body.toPlainText()


def test_work_updates_and_continuation_reminders_favor_quiet_batching(tmp_path):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.prompt import build_system_prompt
    from codepulse.prompt.reminder import reply_reminder
    from codepulse.tool import new_default_registry

    system_prompt = build_system_prompt()
    assert '执行前说明、过程进展与最终回复' in system_prompt
    assert '工具续轮默认静默推进' in system_prompt
    assert '准备修改文件前' not in system_prompt
    assert '刚确认了什么 → 下一步准备做什么' not in system_prompt
    assert '默认静默' in reply_reminder()

    target = tmp_path / 'sample.txt'
    target.write_text('hello', encoding='utf-8')
    conv = Conversation()
    conv.add_user('读取 sample.txt 并直接给出内容。')

    class QuietProvider:
        name, model, context_window = 'offline', 'test-model', 128_000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            index = len(self.requests)
            self.requests.append(request)
            if index == 0:
                yield ToolCallStart('r1', 'read')
                yield ToolCallComplete('r1', 'read', {'path': 'sample.txt'})
                yield StreamEnd(stop_reason='tool_calls')
            else:
                yield TextDelta('内容是 hello。')
                yield StreamEnd()

    provider = QuietProvider()
    agent = Agent(provider, new_default_registry(tmp_path), system_prompt, cwd=str(tmp_path))

    async def collect():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(collect())
    assert events[-1].done and events[-1].outcome == 'answered'
    assert len(provider.requests) == 2
    assert '默认静默直接调用下一步工具' not in (provider.requests[0].reminder or '')
    assert '默认静默直接调用下一步工具' in (provider.requests[1].reminder or '')
    assert '默认静默直接调用下一步工具' not in (provider.requests[1].system.stable or '')
    assert all('默认静默直接调用下一步工具' not in (msg.content or '') for msg in conv.history)
    assert conv.history[-1].content == '内容是 hello。'


def test_opening_explanation_policy_present_in_both_slim_and_legacy_profiles():
    from codepulse.harness_profile import harness_profile_scope
    from codepulse.prompt import build_system_prompt

    for profile in ('slim', 'legacy'):
        with harness_profile_scope(profile):
            prompt = build_system_prompt()
            assert '首次调用工具前' in prompt
            assert '1–2 句' in prompt
            assert '工具续轮默认静默推进' in prompt

