"""Replay an actual Agent tool loop through the desktop's message queue."""
import asyncio
import time

import pytest
from PySide6.QtTest import QTest

from codepulse.desktop.shell import desktop_loop
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolCallStart
from test_desktop_redesign import app, window  # noqa: F401


@pytest.mark.parametrize('detailed', [False, True])
def test_model_progress_precedes_tools_and_final_answer_stays_independent(window, monkeypatch, tmp_path, detailed):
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
    window.input.setPlainText('检查 first.py 和 second.py，最后总结检查结果。' + ('每步汇报进度。' if detailed else ''))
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
    widgets = [activity.tools.itemAt(index).widget() for index in range(activity.tools.count())]
    if detailed:
        left, right = activity.timeline.batches
        assert [w for w in widgets if w.isVisible()] == [
            first['browser'], left.button, second['browser'], right.button]
        left.button.click()
        assert activity.records['one'].isVisible() and activity.records['two'].isHidden()
        right.button.click()
        left.button.click()
        assert activity.records['one'].isHidden() and activity.records['two'].isVisible()
        assert first['browser'].isVisible() and second['browser'].isVisible()
    else:
        batch, = activity.timeline.batches
        assert [w for w in widgets if w.isVisible()] == [first['browser'], batch.button]
        assert batch.button.text() == '已完成 2 项操作'
        batch.button.click()
        assert [w for w in widgets if w.isVisible()] == [
            first['browser'], batch.button, activity.records['one'], second['browser'], activity.records['two']]
        batch.button.click()
        assert second['browser'].isHidden()
    assert row.body.isVisible() and row.body.toPlainText() == final
    window._render_conversation()
    restored = window.transcript.current
    assert restored.body.toPlainText() == final
    assert not restored.activity._runs
    restored.activity.summary_toggle.click()
    assert [run['text'] for run in restored.activity._runs] == introductions
    assert len(restored.activity.timeline.batches) == (2 if detailed else 1)
    assert restored.activity._runs[1]['browser'].isVisible() == detailed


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


@pytest.mark.parametrize('count', [1, 8])
def test_work_updates_and_continuation_reminders_favor_quiet_batching(tmp_path, count):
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

    paths = [f'sample{i}.txt' for i in range(count)]
    for path in paths:
        (tmp_path / path).write_text('hello', encoding='utf-8')
    conv = Conversation()
    conv.add_user('读取 ' + '、'.join(paths) + ' 并直接给出共同内容。')

    class QuietProvider:
        name, model, context_window = 'offline', 'test-model', 128_000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            index = len(self.requests)
            self.requests.append(request)
            if index == 0:
                for i, path in enumerate(paths):
                    yield ToolCallStart(f'r{i}', 'read')
                    yield ToolCallComplete(f'r{i}', 'read', {'path': path})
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
    receipts = [r for msg in provider.requests[1].messages for r in msg.tool_results]
    assert {r.tool_use_id for r in receipts} == {f'r{i}' for i in range(count)}
    assert all(not r.is_error and 'hello' in r.content for r in receipts)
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
            assert prompt.count('至少间隔 45 秒') == 1
            assert '{{UPDATE_RULE}}' not in prompt
            assert '切入下一阶段' not in prompt


def test_work_updates_clock_and_attention_exceptions():
    from codepulse.work_updates import WorkUpdates

    updates = WorkUpdates('请详细说明项目结构，不用每一步都汇报。')
    assert updates.observe('我先检查目录。', at=0)
    assert not updates.observe('已确认构建失败的原因。', at=44.99)
    assert '默认静默' in updates.reminder(at=44.99)
    assert '实质进展' in updates.reminder(at=45)
    assert '默认静默' in updates.reminder(at=45, has_new_result=False)
    assert '最终答复' in updates.reminder(at=45, closing=True)
    assert updates.observe('已确认构建失败的原因。', at=45)
    assert updates.observe('存在不可逆的数据丢失风险。', at=61)
    assert updates.observe('权限不足，需要你确认。', at=62)
    assert not updates.observe('继续读取配置。', at=63)
    assert '默认静默' in updates.reminder(at=63)
    assert '指定的频率' in WorkUpdates('每 20 秒同步进度').reminder()


def test_repeated_finding_or_next_step_alone_does_not_consume_the_interval():
    from codepulse.work_updates import WorkUpdates

    updates = WorkUpdates()
    assert updates.observe('我先核查测试环境。', at=0)
    assert not updates.observe('接下来我会检查构建。', at=45)
    assert not updates.observe('已完成 4 项操作。', at=46)
    assert updates.observe('已定位构建错误。接下来我会检查环境。', at=47)
    assert not updates.observe('已定位构建错误。下一步我会查看日志。', at=92)
    assert not updates.observe('正在收尾。', at=93)
    assert updates.observe('构建和回归测试都已通过。', at=94)
    assert updates.observe('下一步需要你确认授权。', at=95)
    assert updates.observe('我将继续核对。', at=96, force=True)


def test_elapsed_time_alone_does_not_prompt_for_progress(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse import work_updates
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.prompt import build_system_prompt
    from codepulse.tool import new_default_registry

    now = 0
    monkeypatch.setattr(work_updates, 'time', SimpleNamespace(monotonic=lambda: now))
    for name in ('a.txt', 'b.txt'):
        (tmp_path / name).write_text(name, encoding='utf-8')
    reminders = []

    class Provider:
        name, model, context_window = 'offline', 'test-model', 128_000

        async def stream(self, request):
            nonlocal now
            index = len(reminders)
            reminders.append(request.reminder)
            if index == 0:
                yield TextDelta('我先核查文件内容。')
            if index == 3:
                yield TextDelta('两个文件内容不同。')
                yield StreamEnd()
                return
            now = (0, 46, 47)[index]
            path = ('a.txt', 'a.txt', 'b.txt')[index]
            yield ToolCallComplete(f'r{index}', 'read', {'path': path})
            yield StreamEnd(stop_reason='tool_calls')

    conv = Conversation()
    conv.add_user('核查 a.txt 和 b.txt 内容是否相同。')
    agent = Agent(Provider(), new_default_registry(tmp_path), build_system_prompt(), cwd=str(tmp_path))

    async def collect():
        return [event async for event in agent.run(conv)]

    assert asyncio.run(collect())[-1].outcome == 'answered'
    assert len(reminders) == 4
    assert '默认静默直接调用下一步工具' in reminders[1]
    assert '默认静默直接调用下一步工具' in reminders[2]  # same file at 46 s
    assert '有实质进展' in reminders[3]  # new result at 47 s


def test_restore_uses_original_times_and_preserves_all_51_operations(window):
    from codepulse.llm import ToolUseBlock

    # Fifteen tool rounds, fourteen paragraphs and a final answer. Replaying
    # all at once must preserve the four distinct time windows.
    offsets = [0, 4.4, 10.9, 18, 27, 38, 53, 62.5, 67.7, 78.8, 86.7, 135, 157, 181, 188]
    counts = [2, 4, 4, 4, 4, 4, 4, 4, 3, 4, 4, 2, 3, 2, 3]
    conv = window.conversation
    conv.add_user('评价项目。')
    start = conv.history[-1].created_at
    ids = []
    for i, (offset, count) in enumerate(zip(offsets, counts, strict=True)):
        calls = [ToolUseBlock(f't{i}-{j}', 'read', {'path': f'{i}-{j}.py'}) for j in range(count)]
        conv.add_assistant(f'第 {i} 组测试通过。' if i < 14 else '', tool_uses=calls)
        conv.history[-1].created_at = start + offset
        for call in calls:
            ids.append(call.tool_use_id)
            conv.add_tool_result(call.tool_use_id, 'ok')
            conv.history[-1].created_at = start + offset + .1
    conv.add_assistant('最终评价。')
    conv.history[-1].created_at = start + 212
    window._render_conversation()
    row = window.transcript.current
    act = row.activity
    act.summary_toggle.click()
    deadline = time.monotonic() + 5
    while act._deferred_stream is not None and time.monotonic() < deadline:
        QTest.qWait(10)
    assert [len(b.records) for b in act.timeline.batches] == [22, 19, 5, 5]
    assert [r.tool_id for b in act.timeline.batches for r in b.records] == ids
    assert [i for i, run in enumerate(act._runs) if not run['browser'].isHidden()] == [0, 6, 11, 13]
    for batch in act.timeline.batches:
        batch.button.setChecked(True)
    assert len(act._runs) == 14 and all(not run['browser'].isHidden() for run in act._runs)
    assert row.plain_text() == '最终评价。'


def test_operation_batch_caption_separates_completed_running_and_waiting():
    from types import SimpleNamespace
    from codepulse.desktop.chat.desktop_batches import _caption

    def rec(idx, state, name='read'):
        return SimpleNamespace(
            tool_id=f't{idx}', name=name, activity_name=name, state=state,
            failed=False, result='ok' if state == 'end' else '', exit_code=0,
            _resolved_retry=False, arguments={'path': f'f{idx}.py'},
        )

    assert _caption([rec(i, 'end') for i in range(9)] + [rec(9, 'start')])[1] == '已完成 9 项操作，正在执行 1 项操作'
    assert _caption([rec(i, 'end') for i in range(9)] + [rec(9, 'waiting')])[1] == '已完成 9 项操作，1 项等待授权'
    assert _caption([rec(i, 'end') for i in range(10)])[1] == '已完成 10 项操作'
    assert _caption([rec(i, 'end') for i in range(9)], force_running=True)[1] == '已完成 9 项操作，正在准备下一项操作'


def test_explicit_interval_and_question_marks_in_urls_or_code_do_not_bypass():
    from codepulse.work_updates import WorkUpdates

    for prompt in (
        '每 20 秒汇报一次',
        '每 20 秒，请汇报进度',
        '每20s同步进展',
        '每 20 秒汇报一次，不用每步汇报',
        'Please report progress every 20 seconds',
    ):
        updates = WorkUpdates(prompt)
        assert not updates.detailed and updates.interval == 20, prompt
        assert updates.observe('已开始检查。', at=0)
        assert not updates.observe('已完成步骤 1。', at=1)
        assert not updates.observe('已完成步骤 2。', at=3)
        assert not updates.observe('已完成步骤 3。', at=5)
        assert updates.observe('已完成步骤 4。', at=20)

    negated = WorkUpdates('不要每 20 秒汇报')
    assert not negated.detailed and negated.interval == 45
    assert WorkUpdates("don't report every 20 seconds").interval == 45
    assert WorkUpdates('just give me the final result').quiet
    assert WorkUpdates('请每 20 秒汇报，同时别发过程').quiet
    polling = WorkUpdates('Please check server every 20 seconds until ready')
    assert not polling.detailed and polling.interval == 45

    updates = WorkUpdates()
    assert updates.observe('开始排查。', at=0)
    assert not updates.observe('已检查 URL https://example.org/v1?q=123。', at=5)
    assert not updates.observe('正在确认表达式 `a ? b : c` 的返回值。', at=10)
    assert updates.observe('已检查 https://example.org/v1?q=123）发现高危风险', at=12)
    assert updates.observe('需要你确认是否继续？', at=15)


def test_result_only_mode_hides_truncated_and_empty_batch_commentary(window):
    from codepulse.llm import ToolUseBlock

    conv = window.conversation
    conv.add_user('检查 first.py，只给最终结果。')
    conv.add_assistant('我会先读取 first.py。' * 120, tool_uses=[ToolUseBlock('c1', 'read', {'path': 'first.py'})])
    conv.add_tool_result('c1', 'ok')
    conv.add_assistant('最终结论。')
    window._render_conversation()
    row = window.transcript.current
    act = row.activity
    act.summary_toggle.click()
    deadline = time.monotonic() + 5
    while act._deferred_stream is not None and time.monotonic() < deadline:
        QTest.qWait(10)
    # Limit commentary preview so a historical "查看完整过程说明" button is created.
    act.seal_run('补充过程说明。' * 80, preview_limit=20)
    assert len(act._runs) == 2
    assert act._runs[1]['button'] is not None
    assert all(run['browser'].isHidden() for run in act._runs)
    assert act._runs[1]['button'].isHidden()
    assert row.plain_text() == '最终结论。'

    batch = act.timeline.batches[0]
    batch.button.setChecked(True)
    assert not act._runs[0]['browser'].isHidden()
    assert not act._runs[1]['browser'].isHidden()
    batch.button.setChecked(False)
    assert act._runs[0]['browser'].isHidden()
    assert act._runs[1]['browser'].isHidden()
    assert act._runs[1]['button'].isHidden()
    act._expand_run(act._runs[1])
    act.timeline.batches[-1].button.setChecked(False)
    assert act._runs[1]['button'].isHidden()
    act.timeline.batches[-1].button.setChecked(True)
    assert act._runs[1]['button'].isHidden()

