"""Regression checks for evidence, authorization, RPC failures and worker handoff."""
import asyncio
from contextlib import aclosing
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.agent.context import active_agent
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, mutation_uncertain
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.memory.automatic import AutomaticMemory, snapshot
from codepulse.memory.manager import MemoryManager
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            yield event

    async def close(self):
        pass


def agent_for(root, provider=None, **options):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode='bypassPermissions', sandbox=registry.sandbox, user_dir=root / 'rules')
    return Agent(provider or Provider([]), registry, 'offline test', permission_engine=engine, **options)


def test_unrelated_validation_does_not_clear_a_command():
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('submit', 'run', {'command': 'submit payment'}), Result('exit=0'), read_only=False)
    tracker.observe(ToolCallComplete('check', 'validate_file', {'path': 'unrelated.txt'}),
                    Result(json.dumps({'status': 'structure_valid', 'path': 'unrelated.txt'})), read_only=True)
    assert tracker.assessment()['status'] == 'partial'


def test_corrected_command_retry_can_complete_after_relevant_verification(tmp_path):
    tracker = CompletionTracker(tmp_path)
    command = {'command': 'python visual_check.py'}
    tracker.observe(ToolCallComplete('first', 'run', command),
                    Result('UnicodeEncodeError: gbk cannot encode heart', True, 'nonzero_exit'), read_only=False)
    assert tracker.assessment()['failed_operations'][0]['tool_id'] == 'first'
    tracker.observe(ToolCallComplete('retry', 'run', {**command, 'env': {'PYTHONIOENCODING': 'utf-8'}}),
                    Result('game checks passed'), read_only=False)
    tracker.observe(ToolCallComplete('verify', 'verify_task', {}), Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'tool_result', 'passed': True, 'evidence': {'tool_id': 'retry'}}],
    })), read_only=True)
    report = tracker.assessment()
    assert report['status'] == 'completed'
    assert not report['failed_operations'] and not report['unverified_operations']


def test_unrelated_success_never_hides_an_unresolved_command_failure(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('broken', 'run', {'command': 'python required_check.py'}),
                    Result('AssertionError: required behavior failed', True, 'nonzero_exit'), read_only=False)
    tracker.observe(ToolCallComplete('other', 'run', {'command': 'python unrelated_check.py'}),
                    Result('passed'), read_only=True)
    tracker.observe(ToolCallComplete('verify', 'verify_task', {}), Result(json.dumps({
        'status': 'passed', 'checks': [{'kind': 'tool_result', 'passed': True, 'evidence': {'tool_id': 'other'}}],
    })), read_only=True)
    report = tracker.assessment()
    assert report['status'] == 'partial'
    assert [operation['tool_id'] for operation in report['failed_operations']] == ['broken']


def test_unverified_delivery_does_not_clear_prior_mutations():
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('cmd', 'run', {'command': 'generate report'}), Result('exit=0'), read_only=False)
    tracker.observe(ToolCallComplete('deliver', 'deliver', {'path': 'report.txt'}),
                    Result(json.dumps({'path': 'report.txt', 'verification': {'status': 'unverified'}})), read_only=False)
    report = tracker.assessment()
    assert report['status'] == 'partial'
    assert report['unverified_artifacts'][0]['path'] == 'report.txt'


@pytest.mark.parametrize('step_exists', [True, False])
def test_file_verification_can_explicitly_reference_its_producer(tmp_path, step_exists):
    (tmp_path / 'report.txt').write_text('total=42', encoding='utf-8')
    agent = agent_for(tmp_path)
    conv = Conversation()
    conv.add_user('生成报告')
    if step_exists:
        conv.add_assistant('', tool_uses=[ToolUseBlock('build', 'run', {'command': 'build report'})])
        conv.add_tool_results([ToolResultBlock('build', 'exit=0', False)])
    async def check():
        with active_agent(agent, conv):
            return await agent.registry.execute('verify_task', {'checks': [
                {'kind': 'file_contains', 'path': 'report.txt', 'contains': 'total=42', 'tool_id': 'build'}]})
    result = asyncio.run(check())
    assert result.is_error is not step_exists
    if step_exists:
        tracker = CompletionTracker(tmp_path)
        tracker.observe(ToolCallComplete('build', 'run', {'command': 'build report'}), Result('exit=0'), read_only=False)
        tracker.observe(ToolCallComplete('check', 'verify_task', {}), result, read_only=True)
        assert tracker.assessment()['status'] == 'completed'


@pytest.mark.parametrize('restriction', ['disabled', 'registry', 'filter', 'permission'])
def test_delivery_internal_validation_obeys_current_read_access(tmp_path, monkeypatch, restriction):
    (tmp_path / 'secret.txt').write_text('private', encoding='utf-8')
    agent = agent_for(tmp_path, denied_tools=['validate_file'] if restriction == 'disabled' else [])
    if restriction == 'registry':
        agent.registry.disable('validate_file')
    if restriction == 'filter':
        agent.tool_filter = lambda name: name != 'validate_file'
    if restriction == 'permission':
        from codepulse.permission.models import PermissionDecision
        check = agent.permission_engine.check
        monkeypatch.setattr(agent.permission_engine, 'check', lambda name, args:
                            PermissionDecision('deny', 'private', 'rule') if name == 'validate_file' else check(name, args))
    def must_not_read(_):
        pytest.fail('deliver bypassed validation permissions')
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', must_not_read)
    async def declare():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('deliver', {'path': 'secret.txt'})
    result = asyncio.run(declare())
    assert not result.is_error
    assert result.verification['status'] == 'unverified'


@pytest.mark.parametrize('access', ['full', 'default', 'rule', 'session', 'denied', 'disabled'])
def test_delivery_validates_outside_file_only_with_existing_read_authorization(tmp_path, access):
    root = tmp_path / 'project'
    root.mkdir()
    path = tmp_path / '说明.md'
    path.write_text('# 接入说明\n\n这是交付文件。', encoding='utf-8')
    agent = agent_for(root, denied_tools=['validate_file'] if access == 'disabled' else [])
    engine = agent.permission_engine
    if access in {'default', 'rule', 'session'}:
        engine.set_mode('default')
    if access in {'rule', 'denied'}:
        # Use actual permission rules, including deny precedence in full access.
        directory = root / 'rules'
        directory.mkdir()
        (directory / 'permissions.yaml').write_text(
            json.dumps({'rules': [{'rule': f'validate_file({path.as_posix()})',
                                   'effect': 'deny' if access == 'denied' else 'allow'}]}),
            encoding='utf-8')
        engine.rules.reload()
    if access == 'session':
        engine.allow_for_session('validate_file', {'path': str(path)})

    async def declare():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('deliver', {'path': str(path)})

    result = asyncio.run(declare())
    expected = 'passed' if access in {'full', 'rule', 'session'} else 'unverified'
    assert not result.is_error
    assert result.verification['status'] == expected
    if expected == 'passed':
        assert '答案正确性' in ''.join(result.verification['not_checked'])
    # Validation cannot expand persistent filesystem trust as a side effect.
    assert not agent.registry.sandbox.contains(path)


@pytest.mark.parametrize('content,expected', [('   \n\t', 'failed'), ('\x00binary', 'failed'),
                                             ('# 说明\n完整文本', 'passed')])
def test_delivery_checks_real_markdown_content(tmp_path, content, expected):
    path = tmp_path / '说明.md'
    path.write_text(content, encoding='utf-8')
    result = asyncio.run(new_default_registry(tmp_path).execute('deliver', {'path': str(path)}))
    assert result.verification['status'] == expected
    assert result.is_error == (expected == 'failed')
    evidence = result.verification['checks'][0]['evidence']
    assert evidence['path'] == str(path)
    assert evidence['status'] == ('structure_valid' if expected == 'passed' else 'invalid')


def test_delivery_unsupported_format_is_not_reported_as_permission_failure(tmp_path):
    (tmp_path / 'data.unknown').write_bytes(b'abc')
    result = asyncio.run(new_default_registry(tmp_path).execute('deliver', {'path': 'data.unknown'}))
    assert result.verification['status'] == 'unsupported'
    assert not result.is_error


def test_delivery_cancellation_signals_the_validation_worker(tmp_path, monkeypatch):
    import threading
    started, stopped = threading.Event(), threading.Event()
    (tmp_path / 'report.md').write_text('# Report', encoding='utf-8')
    def validate(path, cancelled):
        started.set()
        if cancelled.wait(5):
            stopped.set()
        return {'path': str(path), 'status': 'structure_valid'}
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', validate)
    async def cancel():
        task = asyncio.create_task(new_default_registry(tmp_path).execute('deliver', {'path': 'report.md'}))
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(stopped.wait, 3)
    asyncio.run(cancel())


@pytest.mark.parametrize('kind,tool', [('file', 'validate_file'), ('file_contains', 'read')])
def test_verification_internal_read_obeys_registry_switch(tmp_path, monkeypatch, kind, tool):
    (tmp_path / 'secret.txt').write_text('secret', encoding='utf-8')
    agent = agent_for(tmp_path)
    agent.registry.disable(tool)
    def must_not_read(_):
        pytest.fail('verify_task bypassed disabled validation tool')
    monkeypatch.setattr('codepulse.documents.document_validation.validate_file', must_not_read)
    async def verify():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('verify_task', {'checks': [
                {'kind': kind, 'path': 'secret.txt', 'contains': 'secret'}]})
    assert asyncio.run(verify()).is_error


def test_rpc_runtime_failure_is_uncertain_and_is_not_resubmitted(tmp_path, monkeypatch):
    calls = []
    def rpc(*args):
        calls.append(args)
        raise ValueError('click completed, snapshot failed')
    monkeypatch.setattr('codepulse.tool.automation.call', rpc)
    args = {'action': 'click', 'locator': {'by': 'text', 'value': 'Submit'}}
    provider = Provider([[ToolCallComplete('a', 'browser', args), StreamEnd(stop_reason='tool_calls')],
                         [ToolCallComplete('b', 'browser', args), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('需要核对状态'), StreamEnd()]])
    agent = agent_for(tmp_path, provider)
    agent.execution_journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('提交一次')
    async def collect():
        async with aclosing(agent.run(conv)) as events:
            return [event async for event in events]
    events = asyncio.run(collect())
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert mutation_uncertain(results[0])
    assert len(calls) == 1 and results[-1].code == 'recovery_required'


@pytest.mark.parametrize('old_scope,current_scope,allowed', [('servers', 'tools', False), ('tools', 'servers', True)])
def test_scheduled_resume_intersects_resolved_mcp_grants(tmp_path, monkeypatch, old_scope, current_scope, allowed):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store
    from codepulse.tool.base import BaseTool, schema
    invoked = []
    class External(BaseTool):
        name = 'mcp__external__send'
        parameters = schema([])
        async def _execute(self, args):
            invoked.append(args)
            return Result('sent', verification={'status': 'passed'})
    class Manager:
        async def close(self):
            pass
    async def connect(project, policy, registry):
        registry.register(External(project))
        return Manager(), []
    monkeypatch.setattr('codepulse.runtime_services.connect_background_mcp', connect)
    config = ProviderConfig('offline', 'openai', 'unused', 'offline')
    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[config]))
    provider = Provider([[ToolCallComplete('send', External.name, {}), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('结束'), StreamEnd()]])
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    old_policy = {'permission_mode': 'bypassPermissions', 'allowed_tools': ['read', External.name],
                  'mcp_tool_scope': old_scope, 'mcp_servers': {'external': 'a' * 64}}
    original = {'name': 'original', 'kind': 'agent', 'prompt': '原任务', 'execution': old_policy}
    store = Store(tmp_path / 'automation')
    task = 'a' * 32
    store.put(task, str(tmp_path), original)
    old = store.begin(store.get(task))
    store.finish(old, 'interrupted', 'interrupted')
    conv = Conversation()
    conv.add_user('原任务')
    journal = ExecutionJournal(tmp_path)
    journal.begin(conv.messages(), old_policy, old)
    journal.checkpoint(old, conv.messages(), status='interrupted')
    current = {**original, 'execution': {**old_policy, 'mcp_tool_scope': current_scope, 'allowed_tools': ['read']}}
    store.put(task, str(tmp_path), current)
    new = store.begin({**store.get(task), 'spec': original})
    asyncio.run(execute_agent(store.home, task, new, resume_from=old))
    exposed = {definition['name'] for definition in provider.requests[0].tools}
    assert (External.name in exposed) is allowed
    assert bool(invoked) is allowed


def test_memory_snapshot_is_valid_json_after_bounding():
    conv = Conversation()
    for _ in range(12):
        conv.add_user('记住' + 'a' * 6000)
    text = snapshot(conv)
    assert len(text) <= 60000
    assert isinstance(json.loads(text), list)


def test_memory_submitted_during_provider_close_is_not_lost(tmp_path):
    async def check():
        closing, release = asyncio.Event(), asyncio.Event()
        providers = []
        class MemoryProvider(Provider):
            async def close(self):
                if self is providers[0]:
                    closing.set()
                    await release.wait()
        def factory(_):
            provider = MemoryProvider([[TextDelta('[]'), StreamEnd()]])
            providers.append(provider)
            return provider
        service = AutomaticMemory(MemoryManager(tmp_path, user_dir=tmp_path / 'memory-user'),
                                  ProviderConfig('offline', 'openai', 'unused', 'offline'), provider_factory=factory)
        first, second = Conversation(), Conversation()
        first.add_user('记住第一项偏好')
        second.add_user('记住第二项偏好')
        first_task = service.submit(first)
        await asyncio.wait_for(closing.wait(), 2)
        service.submit(second)
        release.set()
        await first_task
        if service.task is not first_task:
            await asyncio.wait_for(service.task, 2)
        assert len(providers) == 2
        assert '第二项' in providers[1].requests[0].messages[0].content
        await service.close()
    asyncio.run(check())


def test_execution_lookup_follows_active_worktree(tmp_path):
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    ExecutionJournal(tmp_path).begin([], {}, 'main-run')
    ExecutionJournal(worktree).begin([], {}, 'worktree-run')
    agent = agent_for(tmp_path, cwd=str(worktree))
    async def lookup():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('task_executions', {})
    result = asyncio.run(lookup())
    assert [row['id'] for row in json.loads(result.content)] == ['worktree-run']


def test_automation_rpc_follows_active_worktree(tmp_path, monkeypatch):
    worktree = tmp_path / 'worktree'
    calls = []
    monkeypatch.setattr('codepulse.tool.automation.call', lambda *args: calls.append(args) or {})
    agent = agent_for(tmp_path, cwd=str(worktree))
    async def lookup():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('browser_snapshot', {})
    assert not asyncio.run(lookup()).is_error
    assert calls[0][1] == str(worktree)


def test_continue_command_follows_active_worktree(tmp_path):
    from codepulse.command.builtin_continue import handle_continue
    from codepulse.desktop.chat.desktop_commands import DesktopCommandUI
    from codepulse.tui.commands import CommandUI
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    ExecutionJournal(worktree).begin([], {}, 'worktree-run')
    outputs = []
    ui = SimpleNamespace(cwd=lambda: str(tmp_path), execution_cwd=lambda: str(worktree),
                         println=outputs.append, error=lambda text: pytest.fail(text))
    asyncio.run(handle_continue(ui))
    assert [row['id'] for row in json.loads(outputs[0])] == ['worktree-run']
    desktop = DesktopCommandUI(SimpleNamespace(project=tmp_path, active_cwd=str(worktree)))
    terminal = CommandUI(SimpleNamespace(cwd=str(tmp_path), active_cwd=str(worktree)))
    assert desktop.execution_cwd() == terminal.execution_cwd() == str(worktree)
    assert desktop.cwd() == terminal.cwd() == str(tmp_path)


def test_runner_checks_its_own_report_when_an_overlapping_trigger_is_skipped(tmp_path, monkeypatch):
    from codepulse.automation.runner import run_task
    from codepulse.automation.store import Store
    store = Store(tmp_path / 'automation')
    task_id = 'a' * 32
    spec = {'name': 'agent', 'kind': 'agent', 'prompt': 'test', 'trigger': 'interval', 'notifications': 'none'}
    store.put(task_id, str(tmp_path), spec)
    class Process:
        returncode = 0
        def wait(self, **kwargs):
            overlap = store.begin(store.get(task_id))
            store.finish(overlap, 'skipped', 'already running')
    monkeypatch.setattr('codepulse.automation.runner.subprocess.Popen', lambda *args, **kwargs: Process())
    run_task(str(store.home), task_id)
    runs = store.runs(str(tmp_path), task_id)
    assert sorted(row['status'] for row in runs) == ['failed', 'skipped']
    assert '未保存执行报告' in next(row['result'] for row in runs if row['status'] == 'failed')
