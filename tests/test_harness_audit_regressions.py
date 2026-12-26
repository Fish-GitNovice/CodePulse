"""End-to-end invariants for CodePulse's agent, journal and task boundaries."""
import asyncio
from contextlib import aclosing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from codepulse.agent import Agent
from codepulse.agent.headless_runtime import CoreSessionService, HeadlessProtocolServer
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, RecoveryBlocked
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.tool import new_default_registry


class Responses:
    name = model = 'offline'
    context_window = 128000

    def __init__(self, *rounds):
        self.rounds = rounds
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        response = self.rounds[min(len(self.requests), len(self.rounds)) - 1]
        if isinstance(response, BaseException):
            raise response
        if isinstance(response, str):
            yield TextDelta(response)
            yield StreamEnd('stop')
        else:
            for call in response:
                yield call
            yield StreamEnd('tool_calls')


def build(root, *rounds, **kw):
    async def allow(req):
        return 'allow_once'
    return Agent(Responses(*rounds), new_default_registry(root, include_vertical_tools=False),
                 'audit', include_environment=False, permission_prompt=allow, tool_loading='full',
                 max_iterations=5, max_unknown_tool_rounds=2, **kw)


def write(name='a.txt', value='OK'):
    return ToolCallComplete('w', 'write', {'path': name, 'content': value})


def verify(name='a.txt', value='OK'):
    return ToolCallComplete('v', 'verify_task', {'checks': [
        {'kind': 'file_contains', 'path': name, 'contains': value}]})


async def run(agent, goal='执行任务'):
    conv = Conversation()
    conv.add_user(goal)
    events = [e async for e in agent.run(conv)]
    assert not [e.err for e in events if e.err]
    return events[-1], conv


def test_owner_registration_allows_gc_and_racing_open(tmp_path):
    # Keep the deadlock test bounded even when running against a broken build.
    program = """
import gc, sys, filelock
from pathlib import Path
from codepulse.execution import ExecutionJournal, owner_token
from concurrent.futures import ThreadPoolExecutor
root = Path(sys.argv[1])
gc.disable()
old = ExecutionJournal(root/'old')
old.cycle = old
del old
journal = ExecutionJournal(root/'active')
original = filelock.FileLock.acquire
def collect(self, *args, **kwargs):
    if '.journal-owners' in str(self.lock_file):
        gc.collect()
    return original(self, *args, **kwargs)
filelock.FileLock.acquire = collect
with ThreadPoolExecutor(max_workers=4) as pool:
    tokens = list(pool.map(owner_token, [journal.path]*12))
assert len(set(tokens)) == 1
assert len(list((journal.path.parent/'.journal-owners').glob('*.lock'))) == 1
journal.close()
assert not list((journal.path.parent/'.journal-owners').glob('*.lock'))
"""
    subprocess.run([sys.executable, '-c', program, str(tmp_path)], check=True, timeout=12)


@pytest.mark.asyncio
async def test_running_claim_is_exclusive_and_duplicate_mutates_once(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        rid = journal.begin([Message('user', 'test')], {})
        grants = await asyncio.gather(*(asyncio.to_thread(journal.intent, rid, write(), False)
                                        for _ in range(4)))
        assert sorted(grants) == [False, False, False, True]
        call = write()
        agent = build(tmp_path, [call, call], '已执行一次')
        agent.execution_journal = journal
        _, conv = await run(agent, '只写入 a.txt 一次')
        assert (tmp_path / 'a.txt').read_text() == 'OK'
        results = [r for m in conv.history for r in m.tool_results]
        assert [r.is_error for r in results] == [False, True]
        assert len({r.tool_use_id for r in results}) == 2
        assert sum(s['status'] == 'completed' for s in journal.get(agent.execution_id)['steps']) == 1
    finally:
        journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [True, False])
async def test_missing_required_input_is_not_cleared_by_other_read(tmp_path, reverse):
    (tmp_path / 'b.txt').write_text('B')
    reads = [[ToolCallComplete(i, 'read', {'path': i+'.txt'})] for i in 'ab']
    agent = build(tmp_path, *(reads[::-1] if reverse else reads), 'MISSING')
    end, _ = await run(agent, '两份输入都必须存在')
    assert end.task_status == 'partial'
    assert [Path(op['target']).name for op in agent.completion_report['failed_operations']] == ['a.txt']


@pytest.mark.asyncio
async def test_subagent_blocked_followup_cannot_return_old_answer(tmp_path):
    agent = build(tmp_path, 'OLD', [ToolCallComplete('bad', 'no_such_tool', {})], origin='definition')
    conv = Conversation()
    assert await agent.run_to_completion(conv, 'first') == 'OLD'
    with pytest.raises(RuntimeError, match='子任务未交付') as error:
        await agent.run_to_completion(conv, 'second')
    assert 'OLD' not in str(error.value)
    assert conv.history[-1].turn_status == 'blocked'


@pytest.mark.asyncio
async def test_no_effect_and_incorrect_self_verification(tmp_path):
    agent = build(tmp_path, '已创建文件，测试已通过')
    end, _ = await run(agent, '创建 a.txt 并运行测试')
    assert end.task_status == 'partial'
    assert not (tmp_path / 'a.txt').exists()
    for expected, status in [('wrong', 'partial'), ('OK', 'completed')]:
        agent = build(tmp_path, [write()], [verify()], '通过')
        end, _ = await run(agent, '写入 a.txt，必须恰好包含 ' + expected)
        assert end.task_status == status


@pytest.mark.asyncio
async def test_patch_all_targets_and_changed_receipt(tmp_path):
    patch = '*** Begin Patch\n*** Add File: a.txt\n+OK\n*** Add File: b.txt\n+OTHER\n*** End Patch'
    call = ToolCallComplete('patch', 'apply_patch', {'patch': patch})
    journal = ExecutionJournal(tmp_path)
    try:
        agent = build(tmp_path, [call], [verify()], '完成')
        agent.execution_journal = journal
        end, _ = await run(agent, '分别核验两个文件')
        assert end.task_status == 'partial'
        assert {Path(x).name for x in agent.completion_report['delivery']['artifacts']} == {'a.txt', 'b.txt'}
        (tmp_path / 'b.txt').write_text('newer')
        conv, _ = journal.restore(agent.execution_id)
        conv.add_user('继续')
        nxt = build(tmp_path, [call], 'done')
        nxt.execution_journal, nxt.resume_execution_id = journal, agent.execution_id
        events = [e async for e in nxt.run(conv)]
        assert any(e.tool and e.tool.result and e.tool.result.code == 'local_state_changed' for e in events)
        assert (tmp_path / 'b.txt').read_text() == 'newer'
    finally:
        journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('change,fail', [(False, False), (True, False), (False, True)])
async def test_terminal_is_durable_even_if_consumer_breaks(tmp_path, change, fail, monkeypatch):
    agent = build(tmp_path, [write()], [verify()], 'done')
    journal = agent.execution_journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('写入 a.txt')
    checkpoint = journal.checkpoint

    def commit(*args, **kwargs):
        if fail and kwargs.get('status') == 'completed':
            raise sqlite3.OperationalError('simulated disk failure')
        return checkpoint(*args, **kwargs)

    monkeypatch.setattr(journal, 'checkpoint', commit)
    try:
        async with aclosing(agent.run(conv)) as events:
            async for event in events:
                if change and event.tool and event.tool.name == 'verify_task' and event.tool.result:
                    (tmp_path / 'a.txt').write_text('NEW')
                if event.done:
                    break
        stored = journal.get(agent.execution_id)
        if fail:
            assert event.err and event.stop_reason == 'persistence_failed'
            assert conv.history[-1].turn_status == 'failed'
            assert stored['status'] == 'interrupted'
        else:
            assert event.outcome == conv.history[-1].turn_status == 'answered'
            assert event.task_status == stored['status'] == ('partial' if change else 'completed')
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_rpc_failure_and_journal_mask_secrets(tmp_path):
    from codepulse.llm.errors import AuthenticationError
    marker = 'sk-' + 'FAKE1234' * 5
    agent = build(tmp_path, AuthenticationError('Authorization: Bearer ' + marker))
    frames = []
    server = HeadlessProtocolServer(CoreSessionService(agent, Conversation()), frames.append)
    await server.handle_line(json.dumps({'op': 'run_turn', 'id': 1, 'prompt': 'test'}))
    assert not frames[-1]['ok'] and frames[-1]['outcome'] == 'failed'
    assert marker not in str(frames)
    agent = build(tmp_path, [write(value=marker)], 'done')
    journal = agent.execution_journal = ExecutionJournal(tmp_path)
    try:
        await run(agent)
        assert (tmp_path / 'a.txt').read_text() == marker
        assert marker not in str(journal.get(agent.execution_id))
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_cancel_is_owned_by_one_round_only(tmp_path):
    started = asyncio.Event()
    agent = build(tmp_path, 'ignored')

    async def wait(request):
        started.set()
        await asyncio.sleep(5)
        yield StreamEnd()

    agent.provider.stream = wait
    conv = Conversation()
    conv.add_user('slow')
    service = CoreSessionService(agent, conv)

    async def cancel():
        await started.wait()
        with pytest.raises(RuntimeError):
            await anext(service.run_turn())
        assert service.cancel()

    other = asyncio.create_task(cancel())
    events = [e async for e in service.run_turn()]
    await other
    assert events[-1].stop_reason == 'cancelled'
    assert not asyncio.current_task().cancelling()
    end, _ = await run(build(tmp_path, [write()], [verify()], 'done'))
    assert end.task_status == 'completed'


@pytest.mark.asyncio
async def test_single_resume_preserves_parent_failure_and_goal(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        messages = [Message('user', 'one')]
        rid = journal.begin(messages, {})
        report = {'goal': {'updates': ['keep']}, 'failed_operations': [
            {'tool_id': 'denied', 'tool': 'read', 'target': 'X', 'code': 'permission_denied', 'failed': True}]}
        journal.checkpoint(rid, messages, status='partial', report=report)
        results = await asyncio.gather(*(asyncio.to_thread(journal.begin, messages, {'resumed_from': rid})
                                         for _ in range(2)), return_exceptions=True)
        assert sum(isinstance(x, RecoveryBlocked) for x in results) == 1
        child = next(x for x in results if isinstance(x, str))
        assert journal.get(rid)['report'] == {**report, 'resumed_by': child}
        assert len(journal.restore_completion(rid).assessment()['failed_operations']) == 1
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_throttle_then_successful_stream_end_recovers(tmp_path):
    from codepulse.llm.concurrency import _get_gate
    from codepulse.llm.errors import RateLimitError
    agent = build(tmp_path, RateLimitError('limited', .01), 'ok')
    agent.provider._endpoint_host = 'fixture'
    agent.provider._max_concurrency = 8
    gate = _get_gate(agent.provider)
    for _ in range(8):
        assert (await run(agent))[0].outcome == 'answered'
    assert gate.limit == 6 and gate.in_flight == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('quote,content', [
    ('以后请用中文回复。', '以后用法语回复。'),
    ('我以后不要自动提交任何修改。', '以后自动提交任何修改。'),
])
async def test_automatic_memory_cannot_invert_user_instructions(tmp_path, quote, content):
    from codepulse.memory.extractor import MemoryExtractor
    from codepulse.memory.manager import MemoryManager
    manager = MemoryManager(tmp_path, user_dir=tmp_path / 'user')
    action = dict(action='create', type='project', title='语言', slug='language',
                  content=content, evidence=quote)
    extractor = MemoryExtractor(Responses(json.dumps([action], ensure_ascii=False)), manager)
    await extractor.extract(json.dumps([dict(role='user', content=quote)]), raise_errors=True)
    assert not manager.load_all()


def test_contended_gate_does_not_keep_closed_event_loops_alive():
    import gc
    import weakref
    from codepulse.llm.concurrency import provider_slot

    async def use():
        provider = Responses('ok')
        provider._max_concurrency = 1
        provider._endpoint_host = 'fixture'
        async def work():
            async with provider_slot(provider):
                await asyncio.sleep(.002)
        await asyncio.gather(work(), work())
        return weakref.ref(asyncio.get_running_loop())

    loops = [asyncio.run(use()) for _ in range(4)]
    gc.collect()
    assert not any(ref() for ref in loops)


@pytest.mark.asyncio
async def test_explicit_steering_clears_format_and_wins_over_empty_retry(tmp_path):
    from codepulse.llm.output import OutputContract, updated_output_contract
    contract = OutputContract()
    assert updated_output_contract(contract, '请继续') is contract
    assert updated_output_contract(contract, '引用“取消 JSON”') is contract
    assert updated_output_contract(contract, '改目标，取消 JSON 格式') is None
    agent = build(tmp_path, 'ignored')
    goals = []

    async def stream(request):
        goals.append(any('NEW' in str(m.content) for m in request.messages))
        if len(goals) == 1:
            assert agent.steer('NEW')
        else:
            yield TextDelta('NEW')
        yield StreamEnd('stop')

    agent.provider.stream = stream
    end, conv = await run(agent, 'OLD')
    assert goals == [False, True] and conv.history[-1].content == 'NEW'
    assert end.task_status == 'completed'


@pytest.mark.asyncio
async def test_glm_catalog_and_response_identity():
    from types import SimpleNamespace
    from codepulse.config import _config_from_mapping
    from codepulse.llm import Request, new_provider
    from test_provider_tools import FakeResponses, FakeStream
    cfg = _config_from_mapping({'providers': [
        {'use': 'zhipu', 'api_key': 'offline', 'model': 'glm-5.3-flash'}]}).providers[0]
    provider = new_provider(cfg)
    assert provider.context_window == 1_000_000 and 'vision' in provider.capabilities
    chunk = SimpleNamespace(model='server-returned-id', usage=None, choices=[SimpleNamespace(
        delta=SimpleNamespace(content='ok', tool_calls=[]), finish_reason='stop')])
    client = FakeResponses(FakeStream([chunk]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    events = [e async for e in provider.stream(Request(messages=[Message('user', 'hello')]))]
    assert events[-1].response_model == 'server-returned-id'


@pytest.mark.asyncio
async def test_abnormal_worker_exit_is_propagated_without_queue_hang(tmp_path, monkeypatch):
    from codepulse.agent.types import PlanMode
    class WorkerExit(BaseException):
        pass

    async def fail(*args, **kwargs):
        raise WorkerExit()

    agent = build(tmp_path, 'unused')
    monkeypatch.setattr(agent, '_execute_one', fail)
    with pytest.raises(WorkerExit):
        async with asyncio.timeout(2):
            async for _ in agent._execute([write()], PlanMode.NORMAL, Conversation()):
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize('command,status', [
    ('echo pytest', 'partial'),
    ('python check.py', 'completed'),
])
async def test_delivery_requires_an_actual_test_command(tmp_path, command, status):
    (tmp_path / 'check.py').write_text("print('pytest')", encoding='utf-8')
    process = ToolCallComplete('proc', 'run', {'command': command})
    receipt = ToolCallComplete('proof', 'verify_task', {'checks': [
        {'kind': 'tool_result', 'tool_id': 'proc', 'contains': 'pytest'}]})
    agent = build(tmp_path, [process], [receipt], '测试通过')
    end, conv = await run(agent, '运行测试，验证输出。')
    assert [r.is_error for m in conv.history for r in m.tool_results] == [False, False]
    assert end.task_status == status
    assert 'tool_result' in agent.provider.requests[1].reminder
    assert '文件检查不能代替命令验收' in agent.provider.requests[1].reminder


@pytest.mark.asyncio
async def test_existing_input_replaced_after_check(tmp_path):
    path = tmp_path / 'a.txt'
    path.write_text('OK')
    agent = build(tmp_path, [verify()], '文件有效')
    conv = Conversation()
    conv.add_user('核验已有文件 a.txt')
    async for event in agent.run(conv):
        if event.tool and event.tool.name == 'verify_task' and event.tool.result:
            assert not event.tool.result.is_error
            path.write_text('not the checked input')
    assert event.done and event.task_status == 'partial'
    assert agent.completion_report['evidence_gaps']


@pytest.mark.asyncio
@pytest.mark.parametrize('update', ['继续', '另外用中文回复。'])
async def test_steering_supplement_preserves_required_test(tmp_path, update):
    agent = build(tmp_path, 'unused')

    async def stream(request):
        if not agent._task_updates:
            assert agent.steer(update)
        yield TextDelta('好的。')
        yield StreamEnd('stop')

    agent.provider.stream = stream
    end, _ = await run(agent, '运行测试')
    assert end.task_status == 'partial'
    assert '缺少本轮测试执行回执' in agent.completion_report['evidence_gaps']

@pytest.mark.asyncio
async def test_write_only_subagent_does_not_claim_success(tmp_path):
    agent = build(tmp_path, [write()], 'done', origin='definition', allowed_tools=['write'])
    with pytest.raises(RuntimeError, match='partial'):
        await agent.run_to_completion(Conversation(), '写入 a.txt')
    assert (tmp_path / 'a.txt').read_text() == 'OK'
    assert agent.completion_report['status'] == 'partial'

def test_late_checkpoint_cannot_erase_continuation_or_claim_missing_run(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        history = [Message('user', 'task')]
        original = journal.begin(history, {})
        journal.checkpoint(original, history, status='partial', report={'goal': 'keep'})
        child = journal.begin(history, {'resumed_from': original})
        for invalid in (original, 'missing'):
            with pytest.raises(RecoveryBlocked):
                journal.checkpoint(invalid, history, status='completed')
        with pytest.raises(RecoveryBlocked):
            journal.begin(history, {'resumed_from': original})
        assert journal.get(original)['report'] == {'goal': 'keep', 'resumed_by': child}
        assert journal.get(original)['status'] == 'continued'
    finally:
        journal.close()

def test_projection_counts_distinguish_new_reused_and_inline(tmp_path):
    from codepulse.compact import new_session_runtime
    from codepulse.compact.layer1 import offload_and_snip
    from codepulse.llm import ToolResultBlock, ToolUseBlock
    runtime = new_session_runtime(tmp_path)
    body = 'detail\n' * 20000

    def exchange(number, path, **kw):
        call = ToolUseBlock(number, 'read', {'path': str(path)})
        result = ToolResultBlock(number, body, **kw)
        return [Message('assistant', '', tool_uses=[call]), Message('user', '', tool_results=[result])]

    first, count = offload_and_snip(exchange('a', tmp_path / 'input'), runtime)
    saved = first[1].tool_results[0]
    assert count == 1 and Path(saved.archive_path).is_file()
    reused = exchange('b', tmp_path / 'input', raw_hash=saved.raw_hash, archive_path=saved.archive_path)
    excerpt = exchange('c', saved.archive_path)
    _, count = offload_and_snip(reused + excerpt, runtime)
    assert count == 2
    assert runtime.replacements.projection_counts == {
        'archive_created': 1, 'archive_reused': 1, 'inline_excerpt': 1}
    assert len(list(runtime.tool_results_dir.iterdir())) == 1

def test_projection_preview_and_reopened_session_do_not_report_writes(tmp_path):
    from dataclasses import replace
    from codepulse.compact import new_session_runtime
    from codepulse.compact.layer1 import offload_and_snip
    from codepulse.compact.state import ReplacementState
    from codepulse.llm import ToolResultBlock
    session = new_session_runtime(tmp_path)
    item = Message('user', '', tool_results=[ToolResultBlock('same', 'data' * 50000)])
    preview = session.projection_preview()
    offload_and_snip([item], preview)
    assert preview.replacements.projection_counts == {'archive_preview': 1}
    assert not session.replacements.projection_counts
    assert not list(preview.tool_results_dir.glob('*'))
    offload_and_snip([item], session)
    assert session.replacements.projection_counts == {'archive_created': 1}
    reopened = replace(session, replacements=ReplacementState())
    offload_and_snip([item], reopened)
    assert reopened.replacements.projection_counts == {'archive_reused': 1}
    assert len(list(session.tool_results_dir.iterdir())) == 1
