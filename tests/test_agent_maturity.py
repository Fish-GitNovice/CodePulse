"""Offline behavioral regressions for acceptance, steering, recovery and memory."""
import asyncio
import hashlib
import json

import pytest

from codepulse.agent.progress import ToolProgress
from codepulse.agent.steering import SteeringInbox
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock
from codepulse.memory.extractor import MemoryExtractor
from codepulse.memory.manager import MemoryManager
from codepulse.tool import Result
from codepulse.verification import CompletionTracker
from test_backend_chain import Provider, agent_for


def seed_recovery(agent, root, name, arguments, result):
    journal = agent.execution_journal = ExecutionJournal(root)
    conv = Conversation()
    conv.add_user('原任务')
    rid = journal.begin(conv.messages(), {})
    call = ToolCallComplete('original', name, arguments)
    assert journal.intent(rid, call, False)
    journal.complete(rid, call, result)
    journal.checkpoint(rid, conv.messages(), status='interrupted')
    agent.resume_execution_id = rid
    return journal


def collect(agent, conv):
    async def run():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(run())
    assert not [event.err for event in events if event.err]
    return events


def test_readback_is_not_acceptance_but_related_content_check_is(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('write', 'write', {'path': 'answer.txt'}),
                    Result('saved', verification={'status': 'passed', 'scope': 'written_content'}), read_only=False)
    assert tracker.assessment()['status'] == 'partial'
    assert 'write' in tracker.reminder()
    tracker.observe(ToolCallComplete('check', 'verify_task', {}), Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'file_contains', 'passed': True,
                                      'evidence': {'path': str(tmp_path / 'answer.txt'), 'contains': '42'}}]})), read_only=True)
    assert tracker.assessment()['status'] == 'completed'
    assert tracker.final_caveat() == ''


def test_unrelated_pass_cannot_erase_failed_content_condition(tmp_path):
    tracker = CompletionTracker(tmp_path)
    condition = {'kind': 'file_contains', 'path': 'answer.txt', 'contains': '42'}
    def observe(identifier, passed, spec):
        tracker.observe(ToolCallComplete(identifier, 'verify_task', {'checks': [spec]}), Result(json.dumps({
            'status': 'passed' if passed else 'failed', 'checks': [
                {'kind': spec['kind'], 'condition': spec, 'passed': passed,
                 'evidence': {'path': str(tmp_path / spec['path'])}}]})), read_only=True)
    observe('failure', False, condition)
    assert 'answer.txt' in tracker.reminder()
    assert '42' not in tracker.reminder()
    observe('other', True, {**condition, 'path': 'unrelated.txt'})
    assert tracker.assessment()['status'] == 'partial'
    assert 'answer.txt' in tracker.reminder()
    assert 'unrelated.txt' not in tracker.reminder()
    observe('fixed', True, {**condition, 'path': str(tmp_path / 'answer.txt'), 'tool_id': 'new-producer'})
    assert tracker.assessment()['status'] == 'completed'
    assert not tracker.reminder()


def test_producer_id_does_not_verify_an_unrelated_file(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('w', 'write', {'path': 'a.txt'}), Result('saved'), read_only=False)
    tracker.observe(ToolCallComplete('v', 'verify_task', {}), Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'file_contains', 'passed': True,
            'evidence': {'path': 'b.txt', 'tool_id': 'w'}}]})), read_only=True)
    assert tracker.assessment()['status'] == 'partial'


@pytest.mark.parametrize('allowed', [True, False])
def test_file_acceptance_disclosure_respects_filter(tmp_path, allowed):
    provider = Provider([
        [ToolCallComplete('w', 'write', {'path': 'result.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已保存。'), StreamEnd()]])
    provider.capabilities = frozenset({'tool_use'})
    conv = Conversation()
    conv.add_user('保存结果并验收')
    agent = agent_for(tmp_path, provider, tool_loading='adaptive', denied_tools=[] if allowed else ['verify_task'])
    collect(agent, conv)
    first, second = provider.requests
    assert 'verify_task' not in {item['name'] for item in first.tools}
    assert ('verify_task' in {item['name'] for item in second.tools}) == allowed
    assert ('合并独立的' in second.reminder) == allowed
    assert agent.completion_report['status'] == 'partial'


def test_partial_acceptance_is_reported_and_persisted_without_rewriting_answer(tmp_path):
    provider = Provider([
        [ToolCallComplete('w', 'write', {'path': 'result.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已保存文件。'), StreamEnd()]])
    conv = Conversation()
    conv.add_user('保存结果并验收')
    agent = agent_for(tmp_path, provider)
    agent.execution_journal = ExecutionJournal(tmp_path)
    events = collect(agent, conv)
    assert agent.completion_report['status'] == 'partial'
    assert conv.history[-1].content == '已保存文件。'
    notice = next(event.notice for event in events if event.notice_kind == 'verification')
    assert '尚未验收' in notice and 'result.txt' in notice
    saved = agent.execution_journal.get(agent.execution_id)
    assert saved['status'] == 'partial' and saved['report']['unverified_operations']
    assert '待核对事实' in provider.requests[1].reminder


def test_partial_notice_preserves_strict_json_output(tmp_path):
    provider = Provider([
        [ToolCallComplete('w', 'write', {'path': 'result.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('{"saved":true}'), StreamEnd()]])
    conv = Conversation()
    conv.add_user('保存结果。最终只输出 JSON')
    agent = agent_for(tmp_path, provider)
    collect(agent, conv)
    assert json.loads(conv.history[-1].content) == {'saved': True}
    assert agent.completion_report['status'] == 'partial'


@pytest.mark.parametrize('content', ['changed by user', None])
def test_resume_never_replays_or_claims_stale_write(tmp_path, monkeypatch, content):
    arguments = {'path': 'result.txt', 'content': 'original'}
    if content is not None:
        (tmp_path / 'result.txt').write_text(content, encoding='utf-8')
    provider = Provider([[ToolCallComplete('retry', 'write', arguments), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('文件状态需要重新核对。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    journal = seed_recovery(agent, tmp_path, 'write', arguments, Result('saved', verification={
        'status': 'passed', 'scope': 'written_content', 'sha256': hashlib.sha256(b'original').hexdigest(),
    }))
    async def forbidden(args):
        pytest.fail('recovery overwrote current file')
    monkeypatch.setattr(agent.registry.get('write'), 'execute', forbidden)
    conv = Conversation()
    conv.add_user('继续原任务')
    try:
        events = collect(agent, conv)
    finally:
        journal.close()
    result = next(event.tool.result for event in events if event.tool and event.tool.result)
    assert result.code == 'local_state_changed'
    assert agent.completion_report['status'] == 'needs_attention'
    if content is not None:
        assert (tmp_path / 'result.txt').read_text(encoding='utf-8') == content
    else:
        assert not (tmp_path / 'result.txt').exists()


def test_inbox_is_bounded_and_cannot_accept_after_finish():
    inbox = SteeringInbox()
    assert not inbox.submit(' ')
    assert not inbox.submit('x' * 32001)
    for i in range(16):
        assert inbox.submit(str(i))
    assert not inbox.submit('overflow')
    assert not inbox.finish_if_empty()
    assert inbox.drain() == [str(i) for i in range(16)]
    assert inbox.finish_if_empty()
    assert not inbox.submit('late')


def test_steering_discards_stale_model_actions_and_keeps_original_goal(tmp_path):
    class SteeredProvider(Provider):
        async def stream(self, request):
            if not self.requests:
                assert agent.steer('把输出文件改成 new.txt，继续完成原任务')
            async for event in super().stream(request):
                yield event
    provider = SteeredProvider([
        [ToolCallComplete('old', 'write', {'path': 'old.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('new', 'write', {'path': 'new.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('v', 'verify_task', {'checks': [
            {'kind': 'file_contains', 'path': 'new.txt', 'contains': '42'}]}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已保存并核对数字 42。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    conv = Conversation()
    conv.add_user('把数字 42 保存到 old.txt 并核对')
    events = collect(agent, conv)
    assert not (tmp_path / 'old.txt').exists()
    assert (tmp_path / 'new.txt').read_text() == '42'
    assert agent.completion_report['status'] == 'completed'
    assert [m.content for m in conv.history if m.role == 'user' and not m.tool_results] == [
        '把数字 42 保存到 old.txt 并核对', '把输出文件改成 new.txt，继续完成原任务']
    assert len([event for event in events if event.user_message]) == 1
    assert '原任务' in provider.requests[1].reminder
    assert '把数字 42 保存到 old.txt 并核对' in provider.requests[1].reminder
    assert not agent.steer('too late')
    assert not any(use.tool_use_id == 'old' for m in conv.history for use in m.tool_uses)


def test_steering_during_tool_batch_preserves_done_step_and_skips_remaining(tmp_path, monkeypatch):
    provider = Provider([
        [ToolCallComplete('one', 'write', {'path': 'one.txt', 'content': '1'}),
         ToolCallComplete('two', 'write', {'path': 'two.txt', 'content': '2'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已保留第一步，第二步尚未执行。'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    original = agent.registry.get('write').execute
    async def execute(args):
        result = await original(args)
        assert agent.steer('先不要写第二个文件，说明已有进度')
        return result
    monkeypatch.setattr(agent.registry.get('write'), 'execute', execute)
    conv = Conversation()
    conv.add_user('依次写两个文件')
    events = collect(agent, conv)
    assert (tmp_path / 'one.txt').exists()
    assert not (tmp_path / 'two.txt').exists()
    second = next(e.tool.result for e in events if e.tool and e.tool.tool_id == 'two' and e.tool.result)
    assert second.code == 'user_steering_pending'
    assert all(op['tool_id'] != 'two' for op in agent.completion_report['failed_operations'])
    uses = [u.tool_use_id for m in conv.history for u in m.tool_uses]
    results = [r.tool_use_id for m in conv.history for r in m.tool_results]
    assert uses == results == ['one', 'two']


def test_cancel_retains_accepted_but_unprocessed_steering(tmp_path):
    class CancelProvider(Provider):
        async def stream(self, request):
            assert agent.steer('下次继续时保留已有文件')
            raise asyncio.CancelledError()
            yield
    agent = agent_for(tmp_path, CancelProvider([]))
    conv = Conversation()
    conv.add_user('执行原任务')
    events = collect(agent, conv)
    assert any(event.outcome == 'interrupted' for event in events)
    assert any(m.role == 'user' and m.content == '下次继续时保留已有文件' for m in conv.history)
    assert '尚未处理' in conv.history[-1].content


def test_steering_still_obeys_user_prompt_hook(tmp_path, monkeypatch):
    agent = agent_for(tmp_path, Provider([[TextDelta('继续原任务。'), StreamEnd()]]))
    async def dispatch(event, **kwargs):
        return DispatchResult(blocked=event is HookEvent.USER_PROMPT_SUBMIT,
                              reason='rejected by policy', hook_name='gate')
    monkeypatch.setattr(agent, '_dispatch_hook', dispatch)
    assert agent.steer('被拒绝的补充要求')
    conv = Conversation()
    conv.add_user('原任务')
    events = collect(agent, conv)
    assert not any(m.role == 'user' and m.content == '被拒绝的补充要求' for m in conv.history)
    assert any('rejected by policy' in e.notice for e in events)


def test_repeated_failures_instruct_diagnosis_and_alternative_not_replay():
    tracker = ToolProgress()
    for i in range(3):
        tracker.observe([ToolCallComplete(str(i), 'web_fetch', {'url': 'https://example.invalid'})],
                        [ToolResultBlock(str(i), 'connection refused', True)])
    assert '其他可用来源' in tracker.continuation_reminder()
    assert '先确认原操作是否生效' in tracker.continuation_reminder()


def memory_extract(tmp_path, actions, messages):
    manager = MemoryManager(tmp_path, user_dir=tmp_path / 'user-memory')
    provider = Provider([[TextDelta(json.dumps(actions, ensure_ascii=False)), StreamEnd()]])
    saved = asyncio.run(MemoryExtractor(provider, manager).extract(json.dumps(messages, ensure_ascii=False)))
    return manager, saved


@pytest.mark.parametrize('evidence', [None, '不存在的用户原文', '以后统一使用英文回复'])
def test_automatic_memory_rejects_missing_forged_or_assistant_only_sources(tmp_path, evidence):
    action = {'action': 'create', 'type': 'user', 'title': '语言', 'slug': 'language', 'content': '偏好英文'}
    if evidence is not None:
        action['evidence'] = evidence
    manager, saved = memory_extract(tmp_path, [action], [
        {'role': 'user', 'content': '请记住，以后用中文回复'},
        {'role': 'assistant', 'content': '以后统一使用英文回复'}])
    assert not saved and not manager.load_all()


def test_correction_updates_same_note_and_records_new_source(tmp_path):
    quote = '纠正一下，这个项目以后用中文回复'
    first = {'action': 'create', 'type': 'project', 'title': '语言', 'slug': 'language', 'content': '使用英文'}
    manager = MemoryManager(tmp_path, user_dir=tmp_path / 'user-memory')
    manager.apply([first])
    action = {'action': 'update', 'level': 'project', 'filename': 'project_language.md',
              'title': '语言', 'content': '使用中文', 'evidence': quote}
    provider = Provider([[TextDelta(json.dumps([action], ensure_ascii=False)), StreamEnd()]])
    asyncio.run(MemoryExtractor(provider, manager).extract(json.dumps([{'role': 'user', 'content': quote}])))
    notes = manager.load_all()
    assert len(notes) == 1 and notes[0].body.strip() == '使用中文'
    source = notes[0].header['provenance']
    assert source['quote'] == quote and source['role'] == 'user'
    assert source['source_sha256'] == hashlib.sha256(quote.encode()).hexdigest()
    assert source['recorded_at']
    manager.apply([{'action': 'update', 'level': 'project', 'filename': 'project_language.md',
                    'title': '语言', 'content': '使用中文，保持简洁'}])
    updated = manager.load_all()[0].header
    assert updated['provenance']['method'] == 'direct_write'
    assert 'quote' not in updated['provenance']
    assert updated['provenance_history'][-1] == source


def test_turn_error_redacts_secrets_in_history(tmp_path):
    class FailingProvider(Provider):
        async def stream(self, request):
            raise RuntimeError('upstream error with sk-secret1234567890abcdef and https://user:pass@h.local/')
            yield

    conv = Conversation()
    conv.add_user('执行检查')
    agent = agent_for(tmp_path, FailingProvider([]))

    async def run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(run())
    assert any(ev.err for ev in events)
    saved_error = conv.history[-1].turn_error
    assert 'sk-secret1234567890abcdef' not in saved_error
    assert 'pass@h.local' not in saved_error
    assert '[redacted]' in saved_error


def test_resume_cached_run_warns_instead_of_stale_ok_and_runs_after_write(tmp_path):
    cmd_args = {'command': 'echo fresh-run'}

    # Without any workspace edit, hitting _recovered_results must not silently return OLD CACHED OUTPUT.
    provider1 = Provider([
        [ToolCallComplete('r1', 'run', cmd_args), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('需先核对'), StreamEnd()],
    ])
    agent1 = agent_for(tmp_path, provider1)
    journal = seed_recovery(agent1, tmp_path, 'run', cmd_args, Result('OLD CACHED OUTPUT'))
    executed1 = []

    async def exec_run1(args):
        executed1.append(args)
        return Result('NEW OUTPUT')

    agent1.registry.get('run').execute = exec_run1
    conv1 = Conversation()
    conv1.add_user('继续')
    try:
        events1 = collect(agent1, conv1)
    finally:
        journal.close()
    res1 = next(ev.tool.result for ev in events1 if ev.tool and ev.tool.result)
    assert not executed1
    assert res1.is_error and res1.code == 'already_executed'
    assert '旧输出可能已过期' in res1.content

    # After a verified write in the resumed turn, the cached run receipt is invalidated and executes fresh.
    provider2 = Provider([
        [ToolCallComplete('w1', 'write', {'path': 'a.txt', 'content': 'v2'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('r2', 'run', cmd_args), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已重跑'), StreamEnd()],
    ])
    agent2 = agent_for(tmp_path, provider2)
    journal = seed_recovery(agent2, tmp_path, 'run', cmd_args, Result('OLD CACHED OUTPUT'))
    executed2 = []

    async def exec_run2(args):
        executed2.append(args)
        return Result('NEW OUTPUT')

    agent2.registry.get('run').execute = exec_run2
    conv2 = Conversation()
    conv2.add_user('改完重跑')
    try:
        events2 = collect(agent2, conv2)
    finally:
        journal.close()
    run_res2 = [ev.tool.result for ev in events2 if ev.tool and ev.tool.result and ev.tool.name == 'run'][0]
    assert len(executed2) == 1
    assert not run_res2.is_error and run_res2.content == 'NEW OUTPUT'


def test_check_write_handles_mid_turn_tool_unregistration_without_crashing(tmp_path):
    provider = Provider([
        [ToolCallComplete('w1', 'write', {'path': 'out.txt', 'content': 'hello'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已完成写入'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    write_tool = agent.registry.get('write')
    orig_execute = write_tool.execute

    async def execute_then_unregister(args):
        res = await orig_execute(args)
        agent.registry._tools.pop('write', None)
        return res

    write_tool.execute = execute_then_unregister
    conv = Conversation()
    conv.add_user('写入 out.txt')
    events = collect(agent, conv)
    tool_result = next(ev.tool.result for ev in events if ev.tool and ev.tool.result)
    assert not tool_result.is_error
    assert (tmp_path / 'out.txt').read_text(encoding='utf-8') == 'hello'
    assert events[-1].done and events[-1].outcome == 'answered'


def test_check_write_missing_tool_returns_verification_failed_instead_of_raising(tmp_path, monkeypatch):
    provider = Provider([
        [ToolCallComplete('w1', 'write', {'path': 'out.txt', 'content': 'hello'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('核验失败'), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider)
    orig_validate = agent.registry.validate_arguments

    def validate_then_remove(name, args):
        res = orig_validate(name, args)
        agent.registry._tools.pop('write', None)
        return res

    async def fake_execute(name, args, **kwargs):
        (tmp_path / args['path']).write_text(args['content'], encoding='utf-8')
        return Result('saved')

    monkeypatch.setattr(agent.registry, 'validate_arguments', validate_then_remove)
    monkeypatch.setattr(agent.registry, 'execute', fake_execute)
    conv = Conversation()
    conv.add_user('写入 out.txt')
    events = collect(agent, conv)
    tool_result = next(ev.tool.result for ev in events if ev.tool and ev.tool.result)
    assert tool_result.is_error and tool_result.code == 'verification_failed'
    assert '不在注册表中' in tool_result.content
    assert events[-1].done and events[-1].outcome == 'answered'
