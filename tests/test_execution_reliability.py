import asyncio
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.agent.context import active_agent
from codepulse.config import MCPServerConfig, ProviderConfig
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal, RecoveryBlocked
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete, ToolUseBlock
from codepulse.memory.automatic import AutomaticMemory
from codepulse.memory.manager import MemoryManager
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests, self.closed = scripts, [], False

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        self.closed = True


def run(agent, conversation):
    async def collect():
        async with aclosing(agent.run(conversation)) as events:
            return [event async for event in events]
    return asyncio.run(collect())


def make_agent(root, provider, **kwargs):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode='bypassPermissions', sandbox=registry.sandbox, user_dir=root / 'rules')
    return Agent(provider, registry, 'test system', permission_engine=engine, **kwargs)


def pending(journal, tool='browser', arguments=None, *, read_only=False):
    call = ToolCallComplete('step-1', tool, arguments or {'action': 'click'})
    conversation = Conversation()
    conversation.add_user('完成任务')
    conversation.add_assistant('', tool_uses=[ToolUseBlock(call.tool_id, call.tool_name, call.arguments)])
    ident = journal.begin(conversation.messages(), {'allowed_tools': [tool], 'permission_mode': 'bypassPermissions'})
    journal.intent(ident, call, read_only)
    return ident, call, conversation


def test_journal_crash_before_result_blocks_mutation_and_requires_human_reconciliation(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, call, _ = pending(journal)
    reloaded = ExecutionJournal(tmp_path)
    with pytest.raises(RecoveryBlocked, match='结果待核对'):
        reloaded.restore(ident)
    reloaded.resolve(ident, call.tool_id, 'not_applied')
    conversation, record = reloaded.restore(ident)
    assert conversation.history[-1].tool_results[0].is_error
    assert record['steps'][0]['status'] == 'not_applied'


def test_journal_complete_boundary_repairs_protocol_without_repeating_call(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, call, _ = pending(journal)
    journal.complete(ident, call, Result('remote receipt #123'))
    conversation, _ = ExecutionJournal(tmp_path).restore(ident)
    result = conversation.history[-1].tool_results[0]
    assert result.tool_use_id == call.tool_id and result.content == 'remote receipt #123'
    assert not result.is_error


def test_active_execution_cannot_be_resolved_or_resumed_concurrently(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, call, _ = pending(journal)
    with journal.claim(ident):
        with pytest.raises(RecoveryBlocked, match='运行'):
            ExecutionJournal(tmp_path).restore(ident)
        with pytest.raises(RecoveryBlocked):
            journal.resolve(ident, call.tool_id, 'completed')


def test_readonly_interruption_can_be_retried_and_project_scope_is_enforced(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, _, _ = pending(journal, 'read', {'path': 'a.txt'}, read_only=True)
    assert journal.restore(ident)[0].history[-1].tool_results[0].is_error
    with pytest.raises(ValueError, match='工作区'):
        ExecutionJournal(tmp_path / 'other', directory=journal.path.parent).get(ident)


def test_incremental_journal_does_not_rewrite_all_history_at_each_tool_boundary(tmp_path, monkeypatch):
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    for i in range(100):
        conv.add_user(str(i) * 1000)
    ident = journal.begin(conv.messages(), {})
    writes = []
    original = journal.messages._put
    monkeypatch.setattr(journal.messages, '_put', lambda value: (writes.append(value), original(value))[1])
    conv.add_assistant('new')
    journal.checkpoint(ident, conv.messages())
    assert len(writes) <= 4
    assert len(ExecutionJournal(tmp_path).get(ident)['messages']) == 101
    with journal.connect() as db:
        assert len(db.execute('SELECT messages FROM executions').fetchone()[0]) < 100


def test_agent_commits_intent_before_mutation_and_preserves_result_before_next_model_request(tmp_path, monkeypatch):
    provider = Provider([
        [ToolCallComplete('write-1', 'write', {'path': 'a.txt', 'content': '完成'}), StreamEnd(stop_reason='tool_calls')],
        [RuntimeError('model offline')],
    ])
    agent = make_agent(tmp_path, provider)
    journal = agent.execution_journal = ExecutionJournal(tmp_path)
    tool = agent.registry.get('write')
    original = tool.execute
    async def execute(args):
        assert journal.get(agent.execution_id)['steps'][0]['status'] == 'running'
        return await original(args)
    monkeypatch.setattr(tool, 'execute', execute)
    conv = Conversation()
    conv.add_user('写入文件')
    events = run(agent, conv)
    assert any(event.err for event in events)
    saved = journal.get(agent.execution_id)
    assert saved['status'] == 'failed'
    assert saved['steps'][0]['status'] == 'completed'
    assert json.loads(saved['steps'][0]['result'])['verification']['status'] == 'passed'
    assert (tmp_path / 'a.txt').read_text(encoding='utf-8') == '完成'


def test_continuation_reuses_completed_mutation_and_rejects_old_record_after_handoff(tmp_path, monkeypatch):
    journal = ExecutionJournal(tmp_path)
    old, call, conv = pending(journal, 'write', {'path': 'a.txt', 'content': 'data'})
    (tmp_path / 'a.txt').write_text('data', encoding='utf-8')
    journal.complete(old, call, Result('saved'))
    journal.checkpoint(old, conv.messages(), status='interrupted')
    provider = Provider([[ToolCallComplete('new-id', 'write', call.arguments), StreamEnd(stop_reason='tool_calls')],
                         [ToolCallComplete('accept', 'verify_task', {'checks': [
                             {'kind': 'file_contains', 'path': 'a.txt', 'contains': 'data'}]}),
                          StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('完成'), StreamEnd()]])
    agent = make_agent(tmp_path, provider)
    agent.execution_journal, agent.resume_execution_id = journal, old
    async def forbidden(_):
        pytest.fail('已完成写入被重复执行')
    monkeypatch.setattr(agent.registry.get('write'), 'execute', forbidden)
    resumed, _ = journal.restore(old)
    resumed.add_user('继续')
    events = run(agent, resumed)
    assert not any(event.err for event in events)
    assert journal.get(agent.execution_id)['policy']['resumed_from'] == old
    assert journal.get(agent.execution_id)['status'] == 'completed'
    with pytest.raises(RecoveryBlocked, match='已续做'):
        journal.restore(old)


def test_recovered_mutation_does_not_bypass_current_tool_filter(tmp_path):
    journal = ExecutionJournal(tmp_path)
    old, call, conv = pending(journal, 'write', {'path': 'a.txt', 'content': 'data'})
    journal.complete(old, call, Result('saved'))
    journal.checkpoint(old, conv.messages(), status='interrupted')
    provider = Provider([[ToolCallComplete('new-id', 'write', call.arguments), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('无权限'), StreamEnd()]])
    agent = make_agent(tmp_path, provider, denied_tools=['write'])
    agent.execution_journal, agent.resume_execution_id = journal, old
    resumed, _ = journal.restore(old)
    events = run(agent, resumed)
    result = next(event.tool.result for event in events if event.tool and event.tool.result)
    assert result.code == 'tool_filtered' and result.is_error
    assert not (tmp_path / 'a.txt').exists()


def test_unchecked_shell_result_is_partial_even_if_model_says_completed(tmp_path, monkeypatch):
    provider = Provider([[ToolCallComplete('cmd', 'run', {'command': 'echo data'}), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('全部完成'), StreamEnd()]])
    agent = make_agent(tmp_path, provider)
    async def execute(_):
        return Result('exit_code=0')
    monkeypatch.setattr(agent.registry.get('run'), 'execute', execute)
    conv = Conversation()
    conv.add_user('处理数据')
    events = run(agent, conv)
    assert events[-1].outcome == 'answered'
    assert agent.completion_report['status'] == 'partial'
    assert any(event.notice_kind == 'verification' for event in events)


@pytest.mark.parametrize('kind,extra,passes', [
    ('file_contains', {'contains': '成功'}, True),
    ('file_contains', {'contains': '不存在'}, False),
    ('json_value', {'key': 'total', 'expected': 42}, True),
    ('json_value', {'key': 'total', 'expected': 41}, False),
])
def test_acceptance_reads_actual_content_and_values(tmp_path, kind, extra, passes):
    (tmp_path / 'result.json').write_text('{"total":42,"status":"成功"}', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('verify_task', {'checks': [{'kind': kind, 'path': 'result.json', **extra}]}))
    assert not result.is_error if passes else result.is_error
    assert json.loads(result.content)['status'] == ('passed' if passes else 'failed')


def test_corrupt_delivery_is_rejected_and_outside_artifact_does_not_gain_read_access(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'broken.docx').write_text('not a docx')
    registry = new_default_registry(root)
    result = asyncio.run(registry.execute('deliver', {'path': 'broken.docx'}))
    assert result.is_error and result.code == 'verification_failed'
    outside = tmp_path / 'outside.txt'
    outside.write_text('secret')
    result = asyncio.run(registry.execute('deliver', {'path': str(outside)}))
    assert not result.is_error and result.verification['status'] == 'unverified'
    assert 'secret' not in result.content


def test_verifier_obeys_file_deny_rules_and_disabled_tools(tmp_path):
    (tmp_path / 'secret.txt').write_text('secret')
    agent = make_agent(tmp_path, Provider([]), denied_tools=['read'])
    conv = Conversation()
    async def execute():
        with active_agent(agent, conv):
            return await agent.registry.execute('verify_task', {'checks': [
                {'kind': 'file_contains', 'path': 'secret.txt', 'contains': 'secret'}]})
    result = asyncio.run(execute())
    assert result.is_error
    assert '不允许' in result.content


def test_automatic_memory_uses_owned_provider_and_correct_project_snapshot(tmp_path):
    config = ProviderConfig('offline', 'openai', 'unused', 'main', summary_model='cheap')
    manager = MemoryManager(tmp_path / 'project-a', user_dir=tmp_path / 'memory-user')
    actions = [{'action': 'create', 'type': 'project', 'title': '响应语言', 'slug': 'language',
                'description': '使用中文', 'content': '本项目用户希望以后用中文回复。',
                'evidence': '本项目以后用中文回复'}]
    provider = Provider([[TextDelta(json.dumps(actions, ensure_ascii=False)), StreamEnd()]])
    configs = []
    def factory(cfg):
        configs.append(cfg)
        return provider
    service = AutomaticMemory(manager, config, provider_factory=factory)
    conv = Conversation()
    conv.add_user('请记住，本项目以后用中文回复')
    async def execute():
        task = service.submit(conv)
        conv.history.clear()
        await task
        await service.close()
    asyncio.run(execute())
    assert configs[0].model == 'cheap' and configs[0].max_output_tokens <= 2048
    assert provider.closed
    assert '以后用中文回复' in provider.requests[0].messages[0].content
    assert manager.load_all()
    assert not (tmp_path / 'project-b' / '.codepulse').exists()


def test_automatic_memory_no_extra_request_for_normal_turn_and_shutdown_cancels(tmp_path):
    manager = MemoryManager(tmp_path, user_dir=tmp_path / 'memory-user')
    service = AutomaticMemory(manager, ProviderConfig('offline', 'openai', 'unused', 'main'))
    conv = Conversation()
    conv.add_user('写一句通知')
    async def execute():
        assert service.submit(conv) is None
        service.task = asyncio.create_task(asyncio.sleep(100))
        await service.close()
        assert service.task.cancelled()
    asyncio.run(execute())


def test_mcp_snapshot_rechecks_fingerprint_and_project_trust(tmp_path, monkeypatch):
    from codepulse import runtime_services as runtime
    from codepulse.mcp.trust import remember_trust, server_fingerprint
    config = MCPServerConfig('external', 'http', url='http://localhost:1234/mcp', headers={'Authorization': 'secret'})
    monkeypatch.setattr(runtime, 'load_mcp_servers', lambda _: [config])
    monkeypatch.setattr(runtime, 'project_mcp_server_names', lambda _: {'external'})
    trust = tmp_path / 'mcp-trust.yaml'
    assert runtime.snapshot_mcp(tmp_path, trust_path=trust) == {}
    remember_trust(trust, str(tmp_path.resolve()), 'external', server_fingerprint(config))
    approved = runtime.snapshot_mcp(tmp_path, trust_path=trust)
    assert 'secret' not in json.dumps(approved)
    connected = []
    class Manager:
        errors = {}
        def __init__(self, servers, **_):
            connected.extend(servers)
        async def connect_all(self):
            return []
        async def close(self):
            pass
    monkeypatch.setattr(runtime, 'MCPManager', Manager)
    async def execute():
        _, problems = await runtime.connect_background_mcp(tmp_path, {'mcp_servers': approved},
                                                          new_default_registry(tmp_path), trust_path=trust)
        assert not problems and connected == [config]
        connected.clear()
        changed = replace(config, url='http://localhost:5678/mcp')
        monkeypatch.setattr(runtime, 'load_mcp_servers', lambda _: [changed])
        _, problems = await runtime.connect_background_mcp(tmp_path, {'mcp_servers': approved},
                                                          new_default_registry(tmp_path), trust_path=trust)
        assert not connected and '改变' in problems[0]
    asyncio.run(execute())


def test_policy_retains_fingerprints_but_never_copies_credentials():
    from codepulse.automation.server import AutomationService
    servers = {'external': 'a' * 64}
    policy = AutomationService._execution_policy({'mcp_servers': servers, 'mcp_tool_scope': 'servers'})
    assert policy['mcp_servers'] == servers and policy['mcp_tool_scope'] == 'servers'
    with pytest.raises(ValueError, match='授权快照'):
        AutomationService._execution_policy({'mcp_servers': {'external': 'plain-secret'}})


def test_schedule_tool_carries_frozen_model_source_without_credentials(tmp_path, monkeypatch):
    from codepulse.automation.server import AutomationService

    agent = make_agent(tmp_path, Provider([]))
    agent.model_source = {'model_scope': 'global', 'model_config_path': str(tmp_path / 'models.yaml')}
    captured = []

    def call(_method, _project, arguments):
        captured.append(AutomationService._execution_policy(arguments['_execution']))
        return {'status': 'ok'}

    monkeypatch.setattr('codepulse.tool.automation.call', call)

    async def execute():
        with active_agent(agent, Conversation()):
            return await agent.registry.get('schedule').execute({
                'action': 'create', 'name': '离线任务', 'kind': 'agent', 'prompt': '检查',
                'trigger': 'interval', 'seconds': 3600, 'timezone': 'UTC'})

    result = asyncio.run(execute())
    assert not result.is_error, result.content
    assert all(captured[0][key] == value for key, value in agent.model_source.items())
    assert 'api_key' not in captured[0]


def test_timeout_confirmed_completed_stays_deduplicated(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, call, _ = pending(journal)
    journal.complete(ident, call, Result('timeout', True, 'timeout'))
    journal.resolve(ident, call.tool_id, 'completed')
    conv, _ = journal.restore(ident)
    assert not conv.history[-1].tool_results[0].is_error
    assert len(journal.completed_mutations(ident)) == 1


def test_human_reconciliation_replaces_stale_timeout_in_saved_conversation(tmp_path):
    from codepulse.llm import ToolResultBlock
    journal = ExecutionJournal(tmp_path)
    ident, call, conversation = pending(journal)
    error = Result('timeout', True, 'timeout')
    journal.complete(ident, call, error)
    conversation.add_tool_results([ToolResultBlock(call.tool_id, error.to_content(), True)])
    journal.checkpoint(ident, conversation.messages(), status='interrupted')
    journal.resolve(ident, call.tool_id, 'completed')
    restored, _ = journal.restore(ident)
    receipt = restored.history[-1].tool_results[0]
    assert not receipt.is_error and '用户已核对' in receipt.content


def test_continue_tool_runs_original_context_with_intersection_of_grants(tmp_path):
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('原来的目标是把数字 42 保存下来')
    old = journal.begin(conv.messages(), {'allowed_tools': ['write', 'verify_task', 'read'],
                                         'permission_mode': 'bypassPermissions', 'system_prompt': '原任务角色：只负责保存数字',
                                         'origin': 'fork', 'max_iterations': 2})
    journal.checkpoint(old, conv.messages(), status='interrupted')
    provider = Provider([[ToolCallComplete('write', 'write', {'path': 'result.txt', 'content': '42'}), StreamEnd(stop_reason='tool_calls')],
                         [ToolCallComplete('accept', 'verify_task', {'checks': [
                             {'kind': 'file_contains', 'path': 'result.txt', 'contains': '42'}]}),
                          StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('已保存 42'), StreamEnd()]])
    parent = make_agent(tmp_path, provider)
    parent.execution_journal = journal
    async def execute():
        with active_agent(parent, Conversation()):
            return await parent.registry.execute('continue_task', {'execution_id': old})
    result = asyncio.run(execute())
    assert not result.is_error, result.content
    assert (tmp_path / 'result.txt').read_text() == '42'
    assert '原来的目标' in provider.requests[0].messages[0].content
    assert '原任务角色' in provider.requests[0].system.stable
    saved = journal.get(json.loads(result.content)['execution_id'])
    assert saved['policy']['origin'] == 'fork' and saved['policy']['max_iterations'] == 2
    assert {tool['name'] for tool in provider.requests[0].tools} <= {
        'write', 'verify_task', 'read', 'ask_user', 'update_plan', 'discover_tools',
    }


@pytest.mark.parametrize('verify', [False, True])
def test_continuation_retains_pending_verification_until_actual_check(tmp_path, verify):
    journal = ExecutionJournal(tmp_path)
    old, call, conv = pending(journal, 'run', {'command': 'submit once'})
    journal.complete(old, call, Result('receipt=42'))
    # Exercise actual compaction before the parent becomes immutable.
    compacted = Conversation()
    compacted.add_user('原始操作已压缩，保留任务目标')
    journal.checkpoint(old, compacted.messages(), status='interrupted')
    assert journal.restore_completion(old).assessment()['status'] == 'partial'
    journal.checkpoint(old, conv.messages(), status='interrupted')
    scripts = ([[ToolCallComplete('check', 'verify_task', {'checks': [
        {'kind': 'tool_result', 'tool_id': call.tool_id, 'contains': 'receipt=42'}]}),
        StreamEnd(stop_reason='tool_calls')]] if verify else [])
    provider = Provider(scripts + [[TextDelta('完成'), StreamEnd()]])
    agent = make_agent(tmp_path, provider)
    agent.execution_journal, agent.resume_execution_id = journal, old
    restored, _ = journal.restore(old)
    run(agent, restored)
    assert agent.completion_report['status'] == ('completed' if verify else 'partial')
    with pytest.raises(RecoveryBlocked):
        journal.checkpoint(old, compacted.messages(), status='interrupted')
    assert journal.get(old)['report']['resumed_by'] == agent.execution_id
    assert journal.restore_completion(old).assessment()['status'] == 'partial'


def test_completion_keeps_distinct_external_calls_and_resolves_project_paths(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('a', 'mcp__mail__send', {'recipient': 'a'}), Result('ok'), read_only=False)
    tracker.observe(ToolCallComplete('b', 'mcp__mail__send', {'recipient': 'b'}), Result('ok'), read_only=False)
    assert len(tracker.assessment()['unverified_operations']) == 2
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete('download', 'browser', {'action': 'download', 'path': 'report.txt'}),
                    Result('ok'), read_only=False)
    tracker.observe(ToolCallComplete('check', 'verify_task', {}), Result(json.dumps({'status': 'passed', 'checks': [
        {'kind': 'file', 'passed': True, 'evidence': {'path': str(tmp_path / 'report.txt')}}]})), read_only=True)
    assert tracker.assessment()['status'] == 'completed'


def test_scheduled_continue_preflights_uncertain_steps_and_preserves_resume_id(tmp_path):
    from codepulse.automation.server import AutomationService
    from codepulse.automation.triggers import normalize_spec
    service = AutomationService(tmp_path / 'automation')
    submitted = []
    service.scheduler = SimpleNamespace(get_job=lambda _: None,
                                        add_job=lambda *args, **kwargs: submitted.append((args, kwargs)))
    spec = normalize_spec({'name': 'scheduled', 'kind': 'agent', 'prompt': '完成原目标',
                           'trigger': 'interval', 'seconds': 3600, 'timezone': 'Asia/Shanghai'})
    task_id = 'a' * 32
    service.store.put(task_id, str(tmp_path), spec)
    old = service.store.begin(service.store.get(task_id))
    service.store.finish(old, 'interrupted', 'interrupted')
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('完成原目标')
    journal.begin(conv.messages(), {}, old)
    call = ToolCallComplete('submit', 'run', {'command': 'submit once'})
    journal.intent(old, call, False)
    arguments = {'action': 'continue_run', 'task_id': task_id}
    with pytest.raises(RecoveryBlocked):
        service.dispatch('schedule', str(tmp_path), arguments)
    assert not submitted
    journal.resolve(old, call.tool_id, 'completed')
    service.dispatch('schedule', str(tmp_path), arguments)
    assert submitted[0][1]['kwargs'] == {'resume_from': old, 'revision': spec.get('revision') or ''}
    assert submitted[0][1]['args'] == [str(service.home), task_id, False]


def test_human_continue_command_resolves_before_asking_model_to_resume(tmp_path):
    from codepulse.command.builtin_continue import handle_continue
    journal = ExecutionJournal(tmp_path)
    old, call, _ = pending(journal)
    output, errors, requests = [], [], []
    ui = SimpleNamespace(cwd=lambda: str(tmp_path), println=output.append, error=errors.append,
                         inject_and_send=lambda *args: requests.append(args))
    asyncio.run(handle_continue(ui, old))
    assert errors and not requests
    asyncio.run(handle_continue(ui, f'resolve {old} {call.tool_id} not_applied'))
    asyncio.run(handle_continue(ui, old))
    assert len(requests) == 1 and 'continue_task' in requests[0][1]


def test_scheduler_uses_mcp_memory_and_closes_all_connections(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store
    from codepulse.automation.server import AutomationService
    from codepulse.tool.base import BaseTool, schema
    provider = Provider([[TextDelta('根据记忆完成文本报告'), StreamEnd()]])
    config = ProviderConfig('offline', 'openai', 'unused', 'offline')
    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    monkeypatch.setattr(MemoryManager, 'build_system_reminder', lambda _: '用户长期偏好：项目 A 的报告用中文')
    state = {}
    class MCPTool(BaseTool):
        name = 'mcp__external__lookup'
        parameters = schema([])
    class Manager:
        async def close(self):
            state['closed'] = True
    async def connect(project, policy, registry):
        state['policy'] = policy
        registry.register(MCPTool(project))
        return Manager(), []
    monkeypatch.setattr('codepulse.runtime_services.connect_background_mcp', connect)
    store = Store(tmp_path / 'automation')
    policy = AutomationService._execution_policy({'permission_mode': 'default', 'allowed_tools': ['read'],
                                                 'mcp_servers': {'external': 'b' * 64}, 'mcp_tool_scope': 'servers'})
    spec = {'name': 'report', 'kind': 'agent', 'prompt': '写报告', 'execution': policy}
    store.put('a' * 32, str(tmp_path), spec)
    ident = store.begin(store.get('a' * 32))
    asyncio.run(execute_agent(store.home, 'a' * 32, ident))
    assert store.runs(str(tmp_path))[0]['status'] == 'completed'
    assert '用户长期偏好' in provider.requests[0].system.stable
    assert 'mcp__external__lookup' in {tool['name'] for tool in provider.requests[0].tools}
    assert state['policy']['mcp_servers'] == {'external': 'b' * 64}
    assert state['closed'] and provider.closed
    assert ExecutionJournal(tmp_path).get(ident)['status'] == 'answered'


def test_scheduler_continues_original_run_without_replaying_a_completed_write(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store
    config = ProviderConfig('offline', 'openai', 'unused', 'offline')
    provider = Provider([[TextDelta('接着原任务的目标完成后续分析'), StreamEnd()]])
    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    store = Store(tmp_path / 'automation')
    spec = {'name': 'original', 'kind': 'agent', 'prompt': '写目标文件并分析',
            'execution': {'permission_mode': 'default', 'allowed_tools': ['read']}}
    store.put('a' * 32, str(tmp_path), spec)
    old = store.begin(store.get('a' * 32))
    store.finish(old, 'interrupted', 'interrupted')
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('写目标文件并分析，这是已经完成的第一部分')
    journal.begin(conv.messages(), spec['execution'], old)
    journal.checkpoint(old, conv.messages(), status='interrupted')
    new = store.begin(store.get('a' * 32))
    asyncio.run(execute_agent(store.home, 'a' * 32, new, resume_from=old))
    assert store.runs(str(tmp_path))[0]['status'] == 'completed'
    assert '已经完成的第一部分' in provider.requests[0].messages[0].content
    assert journal.get(new)['policy']['resumed_from'] == old
    assert journal.get(old)['status'] == 'continued'


def test_scheduler_resume_rejects_changed_model_source(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store
    from codepulse.config import save_providers, user_config_path

    save_providers(tmp_path, [ProviderConfig('offline', 'openai', 'local', 'offline')], config_path=user_config_path())
    source = {'model_scope': 'global', 'model_config_path': str(user_config_path())}
    store = Store(tmp_path / 'automation')
    spec = {'name': 'original', 'kind': 'agent', 'prompt': '离线任务', 'execution': {
        **source, 'permission_mode': 'default', 'allowed_tools': ['read'],
        'provider_name': 'offline', 'provider_model': 'offline'}}
    store.put('a' * 32, str(tmp_path), spec)
    task = store.get('a' * 32)
    old = store.begin(task)
    store.finish(old, 'interrupted', 'interrupted')
    journal = ExecutionJournal(tmp_path)
    conv = Conversation()
    conv.add_user('离线任务')
    journal.begin(conv.messages(), spec['execution'], old)
    journal.checkpoint(old, conv.messages(), status='interrupted')
    store.put('a' * 32, str(tmp_path), {**spec, 'execution': {**spec['execution'], 'model_scope': 'workspace'}})
    new = store.begin(task)
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: pytest.fail('来源改变后不能自动续做'))
    asyncio.run(execute_agent(store.home, 'a' * 32, new, resume_from=old))
    result = next(run for run in store.runs(str(tmp_path)) if run['id'] == new)
    assert result['status'] == 'needs_attention'
    assert '模型来源已改变' in result['result']


def test_browser_verification_reads_live_state_and_does_not_clear_unrelated_page(tmp_path, monkeypatch):
    agent = make_agent(tmp_path, Provider([]))
    async def snapshot(_):
        return Result(json.dumps({'url': 'https://example.test/done', 'page_id': 'page-2', 'snapshot': '提交成功'}))
    monkeypatch.setattr(agent.registry.get('browser_snapshot'), 'execute', snapshot)
    async def execute():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('verify_task', {'checks': [{'kind': 'browser', 'contains': '提交成功'}]})
    result = asyncio.run(execute())
    assert not result.is_error
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('click', 'browser', {'action': 'click', 'page_id': 'page-1'}), Result('{}'), read_only=False)
    tracker.observe(ToolCallComplete('check', 'verify_task', {}), result, read_only=True)
    assert tracker.assessment()['status'] == 'partial'


def test_browser_verification_forwards_scoped_page_and_continuation_guard(tmp_path, monkeypatch):
    agent = make_agent(tmp_path, Provider([]))
    requested = []
    async def snapshot(arguments):
        requested.append(arguments)
        return Result(json.dumps({'page_id': 'page-2', 'snapshot': '目标已保存',
                                  'snapshot_id': 'known-state', 'offset': 18000}))
    monkeypatch.setattr(agent.registry.get('browser_snapshot'), 'execute', snapshot)
    arguments = {'page_id': 'page-2', 'offset': 18000, 'limit': 2000, 'snapshot_id': 'known-state',
                 'locator': {'by': 'role', 'role': 'main', 'value': 'results'}}
    async def execute():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute('verify_task', {'checks': [
                {'kind': 'browser', 'contains': '目标已保存', **arguments}]})
    result = asyncio.run(execute())
    assert not result.is_error, result.content
    assert requested == [arguments]
    assert json.loads(result.content)['checks'][0]['evidence']['offset'] == 18000


@pytest.mark.parametrize('code', ['mcp_error', 'nonzero_exit', 'video_generation_error'])
def test_external_errors_remain_uncertain_after_restart(tmp_path, code):
    journal = ExecutionJournal(tmp_path)
    ident, call, _ = pending(journal)
    journal.complete(ident, call, Result('remote failure', True, code))
    with pytest.raises(RecoveryBlocked, match='待核对'):
        journal.restore(ident)


def test_timeout_is_not_automatically_resubmitted_within_same_turn(tmp_path, monkeypatch):
    args = {'command': 'submit'}
    provider = Provider([[ToolCallComplete('one', 'run', args), StreamEnd(stop_reason='tool_calls')],
                         [ToolCallComplete('two', 'run', args), StreamEnd(stop_reason='tool_calls')],
                         [TextDelta('结果待核对'), StreamEnd()]])
    agent = make_agent(tmp_path, provider)
    submissions = []
    async def submit(args):
        submissions.append(args)
        return Result('timeout', True, 'timeout')
    monkeypatch.setattr(agent.registry.get('run'), 'execute', submit)
    conv = Conversation()
    conv.add_user('提交一次')
    events = run(agent, conv)
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert len(submissions) == 1
    assert results[-1].code == 'recovery_required'


def test_verified_file_edit_allows_rerunning_previously_nonzero_exit_command(tmp_path, monkeypatch):
    cmd = {'command': 'python -m pytest -q'}
    provider = Provider([
        [ToolCallComplete('t1', 'run', cmd), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('w1', 'write', {'path': 'app.py', 'content': 'x = 1\n'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('t2', 'run', cmd), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('测试已通过'), StreamEnd()],
    ])
    agent = make_agent(tmp_path, provider)
    runs = []
    async def fake_run(args):
        runs.append(args)
        if len(runs) == 1:
            return Result('1 failed', True, 'nonzero_exit')
        return Result('1 passed', False, 'ok')
    monkeypatch.setattr(agent.registry.get('run'), 'execute', fake_run)
    conv = Conversation()
    conv.add_user('修复代码并重跑测试')
    events = run(agent, conv)
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert len(runs) == 2
    assert results[0].code == 'nonzero_exit'
    assert not results[2].is_error and results[2].content == '1 passed'


def test_fixed_verification_can_pass_but_stale_browser_check_cannot_cover_later_click():
    tracker = CompletionTracker()
    call = ToolCallComplete('check', 'verify_task', {})
    tracker.observe(call, Result('{"status":"failed"}', True, 'verification_failed'), read_only=True)
    tracker.observe(call, Result('{"status":"passed"}'), read_only=True)
    assert tracker.assessment()['status'] == 'completed'
    report = {'status': 'passed', 'checks': [{'kind': 'browser', 'passed': True, 'evidence': {'page_id': 'p'}}]}
    tracker.observe(call, Result(json.dumps(report)), read_only=True)
    tracker.observe(ToolCallComplete('click', 'browser', {'action': 'click', 'page_id': 'p'}), Result('{}'), read_only=False)
    assert tracker.assessment()['status'] == 'partial'


def test_outside_delivery_is_completed_with_the_caveat_on_the_card():
    """交付到授权范围外只能登记、读不到内容：那不代表没做完。

    标注走产物卡片（`desktop_artifacts.artifact_note` 显示「内容未校验」），
    不再把整轮结论拉成「部分完成」——否则桌面上的作业每次交付都要挂一条提示。
    """
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('deliver', 'deliver', {'path': 'outside.txt'}),
                    Result('{"path":"outside.txt","verification":{"status":"unverified"}}'), read_only=False)
    assert tracker.assessment()['status'] == 'answered'


def test_outside_delivery_keeps_the_shell_step_pending_verification():
    """只登记项目外成品不构成此前命令的内容验收证据。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('cmd', 'run', {'command': 'python build_docx.py'}),
                    Result('exit_code=0'), read_only=False)
    tracker.observe(ToolCallComplete('d', 'deliver', {'path': 'C:/Users/x/Desktop/作业.docx'}),
                    Result(json.dumps({'path': 'C:/Users/x/Desktop/作业.docx',
                                       'verification': {'status': 'unverified'}}, ensure_ascii=False)),
                    read_only=False)
    assert tracker.assessment()['status'] == 'partial'


def test_failed_delivery_is_still_partial():
    """校验没通过是真失败：交付工具会把 is_error 一起返回，结论不能是完成。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('deliver', 'deliver', {'path': 'broken.docx'}),
                    Result('写入后的文件核验失败', True, 'verification_failed'), read_only=False)
    assert tracker.assessment()['status'] == 'partial'


def test_passing_validation_needs_an_explicit_link_to_the_producing_step():
    """命令以步骤 ID 关联实际成品条件，不能由无关格式检查一概覆盖。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('cmd', 'run', {'command': 'python build_docx.py'}),
                    Result('exit_code=0'), read_only=False)
    assert tracker.assessment()['status'] == 'partial'      # 只有命令成功，还没有证据
    tracker.observe(ToolCallComplete('v', 'validate_file', {'path': 'report.docx'}),
                    Result('{"status":"structure_valid"}'), read_only=True)
    assert tracker.assessment()['status'] == 'partial'
    tracker.observe(ToolCallComplete('linked', 'verify_task', {}),
                    Result(json.dumps({'status': 'passed', 'checks': [
                        {'kind': 'file', 'passed': True, 'evidence': {'path': 'report.docx', 'tool_id': 'cmd'}}]})),
                    read_only=True)
    assert tracker.assessment()['status'] == 'completed'
    tracker.observe(ToolCallComplete('cmd2', 'run', {'command': 'python other.py'}),
                    Result('exit_code=0'), read_only=False)
    assert tracker.assessment()['status'] == 'partial'      # 验收之后又跑的命令仍算未核验


def test_generated_asset_carries_its_own_evidence():
    """生图/生视频本身就是成品：文件落盘、能按目标格式编码，就是这一轮的证据。

    它们既不属于 administrative，以前也没有 verification，于是每轮生图都会被
    判成「部分完成」——用户看到的正文说「图片已生成」，下面挂着一条未核验。
    """
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('img', 'generate_image', {'path': 'cover.png'}),
                    Result(json.dumps({'status': 'ok', 'path': 'cover.png', 'width': 1024,
                                       'height': 1024, 'bytes': 4096}),
                           verification={'status': 'passed', 'path': 'cover.png',
                                         'scope': 'generated_asset',
                                         'checks': [{'kind': 'file', 'passed': True,
                                                     'evidence': {'path': 'cover.png', 'bytes': 4096,
                                                                  'width': 1024, 'height': 1024}}]}),
                    read_only=False)
    assessment = tracker.assessment()
    assert assessment['status'] == 'completed'
    assert assessment['unverified_operations'] == []


def test_generated_video_evidence_uses_the_duration_it_reports():
    """视频的证据要能对上它自己报的时长，否则「已生成」和核验各说各话。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('vid', 'generate_video', {'path': 'clip.mp4'}),
                    Result(json.dumps({'status': 'ok', 'path': 'clip.mp4', 'bytes': 8192,
                                       'duration_seconds': 3.2}),
                           verification={'status': 'passed', 'path': 'clip.mp4',
                                         'scope': 'generated_asset',
                                         'checks': [{'kind': 'file', 'passed': True,
                                                     'evidence': {'path': 'clip.mp4', 'bytes': 8192,
                                                                  'duration_seconds': 3.2}}]}),
                    read_only=False)
    assert tracker.assessment()['status'] == 'completed'


def test_delivery_preserves_unchecked_generation_steps():
    """脚本落盘核验与最终报告验收分别保留，交付不能掩盖缺失的证据。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('w', 'write', {'path': 'build_docx.py'}),
                    Result('已写入 build_docx.py', verification={'status': 'passed', 'scope': 'written_content'}), read_only=False)
    tracker.observe(ToolCallComplete('r', 'run', {'command': 'python build_docx.py'}),
                    Result('exit_code=0'), read_only=False)
    tracker.observe(ToolCallComplete('d', 'deliver', {'path': 'C:/Users/x/Desktop/作业.docx'}),
                    Result(json.dumps({'path': 'C:/Users/x/Desktop/作业.docx',
                                       'verification': {'status': 'unverified'}}, ensure_ascii=False)),
                    read_only=False)
    assessment = tracker.assessment()
    assert assessment['status'] == 'partial'
    assert [operation['tool_id'] for operation in assessment['unverified_operations']] == ['w', 'r']


def test_editing_after_delivery_is_still_unverified():
    """交付之后再动源码，不能靠前面那次交付洗白。"""
    tracker = CompletionTracker()
    tracker.observe(ToolCallComplete('d', 'deliver', {'path': 'C:/Users/x/Desktop/作业.docx'}),
                    Result(json.dumps({'path': 'C:/Users/x/Desktop/作业.docx',
                                       'verification': {'status': 'unverified'}}, ensure_ascii=False)),
                    read_only=False)
    tracker.observe(ToolCallComplete('e', 'edit', {'path': 'app.py'}),
                    Result('已替换 1 处'), read_only=False)
    assert tracker.assessment()['status'] == 'partial'


def test_reliability_tools_migrate_once_and_keep_subsequent_desktop_optout(tmp_path):
    from PySide6.QtCore import QSettings
    from codepulse.desktop.shell.desktop_panels import _apply_stored_preferences, _preference_key
    from codepulse.preferences import Preferences
    added = {'verify_task', 'task_executions', 'continue_task'}
    settings = QSettings(str(tmp_path / 'settings.ini'), QSettings.Format.IniFormat)
    old = [name for name in Preferences.enabled_tools if name not in added]
    settings.setValue(_preference_key('enabled_tools'), old)
    updated = _apply_stored_preferences(Preferences(), settings, 1)
    assert added <= set(updated.enabled_tools)
    settings.setValue(_preference_key('enabled_tools'), old)
    assert not (added & set(_apply_stored_preferences(Preferences(), settings, 1).enabled_tools))


def test_desktop_turn_wires_automatic_memory_without_reusing_chat_provider(tmp_path, monkeypatch):
    import time
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell import desktop_loop
    config = ProviderConfig('offline', 'openai', 'unused', 'offline', context_window=200_000)
    monkeypatch.setattr(desktop_glass, 'load', lambda *_args, **_kwargs: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.desktop.settings.desktop_mcp.load_mcp_servers', lambda *_args, **_kwargs: [])
    # Trigger the existing local screen so this test exercises the semantic
    # review provider rather than the intentionally skipped ordinary-reply path.
    chat = Provider([[TextDelta('记住了。如需帮助，随时告诉我。'), StreamEnd()]])
    review = Provider([[TextDelta('{"suffix":""}'), StreamEnd()]])
    memory = Provider([[TextDelta(json.dumps([{'action': 'create', 'type': 'project', 'title': '语言',
                    'slug': 'language', 'description': '使用中文', 'content': '以后用中文回复',
                    'evidence': '本项目以后用中文回复'}], ensure_ascii=False)), StreamEnd()]])
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda cfg, **_kwargs: review if cfg.max_output_tokens == 1024 else chat)
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _cfg, **_kwargs: memory)
    app = QApplication.instance() or QApplication([])
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / 'missing-config.yaml'
    window.memory_manager = MemoryManager(tmp_path, user_dir=tmp_path / 'memory-user')
    try:
        window.input.setPlainText('记住，本项目以后用中文回复')
        window.send()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and (window.busy or not memory.closed):
            app.processEvents()
            window._drain()
            time.sleep(.01)
        assert not window.busy and not window._last_error
        assert memory.closed and window.memory_manager.load_all()
        assert len(chat.requests) == 1 and len(memory.requests) == 1
        assert len(review.requests) == 1 and review.requests[0].tools == []
        assert ExecutionJournal(tmp_path).list()
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_precondition_tool_error_not_marked_uncertain_while_transport_and_nonzero_stay_uncertain():
    from codepulse.execution import mutation_uncertain

    assert not mutation_uncertain(Result('{"error": "echo: cannot write to \'summary.txt\': No such file"}', True, 'tool_error'))
    assert not mutation_uncertain(Result("cannot write to 'reset_notes.txt': No such file", True, 'tool_error'))
    assert not mutation_uncertain(Result('目标文件不存在，未写入', True, 'tool_error'))
    assert not mutation_uncertain(Result('missing target dir', True, 'precondition_failed'))

    assert mutation_uncertain(Result('request timed out after 30s', True, 'tool_error'))
    assert mutation_uncertain(Result('UpstreamError: 502 Bad Gateway', True, 'tool_error'))
    assert mutation_uncertain(Result('[SSL: UNEXPECTED_EOF_WHILE_READING]', True, 'tool_error'))
    assert mutation_uncertain(Result('Connection reset by peer', True, 'tool_error'))
    assert mutation_uncertain(Result('exit 1', True, 'nonzero_exit'))
    assert mutation_uncertain(Result('remote error', True, 'mcp_error'))
    assert mutation_uncertain(Result('timeout', True, 'timeout'))


def test_external_tool_retry_after_state_change_preserves_timeout_lock(tmp_path, monkeypatch):
    from codepulse.tool import BaseTool, Registry

    state = {'files': set(), 'logged_in': False}

    class FakeEcho(BaseTool):
        name = 'echo'
        description = 'write text to an existing virtual file'
        parameters = {'type': 'object', 'properties': {'file_name': {'type': 'string'}, 'content': {'type': 'string'}}}
        read_only = False

        async def _execute(self, args):
            fname = args['file_name']
            if fname not in state['files']:
                return Result(f'{{"error": "echo: cannot write to \'{fname}\': No such file"}}', True, 'tool_error')
            return Result('ok')

    class FakeTouch(BaseTool):
        name = 'touch'
        description = 'create a virtual file'
        parameters = {'type': 'object', 'properties': {'file_name': {'type': 'string'}}}
        read_only = False

        async def _execute(self, args):
            state['files'].add(args['file_name'])
            return Result('created')

    class FakeTrade(BaseTool):
        name = 'place_order'
        description = 'submit order when logged in'
        parameters = {'type': 'object', 'properties': {'symbol': {'type': 'string'}}}
        read_only = False

        async def _execute(self, args):
            if not state['logged_in']:
                return Result('{"error": "account not logged in"}', True, 'tool_error')
            return Result(f"filled {args['symbol']}")

    class FakeLogin(BaseTool):
        name = 'trading_login'
        description = 'log in'
        parameters = {'type': 'object', 'properties': {}}
        read_only = False

        async def _execute(self, args):
            state['logged_in'] = True
            return Result('logged in')

    # 1) BFCL sequence: deterministic No such file -> touch -> identical echo retry succeeds.
    registry = Registry(tmp_path)
    for tool in (FakeEcho(tmp_path), FakeTouch(tmp_path), FakeTrade(tmp_path), FakeLogin(tmp_path)):
        registry.register(tool)
    echo_args = {'file_name': 'summary.txt', 'content': 'Hello'}
    provider = Provider([
        [ToolCallComplete('e1', 'echo', echo_args), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('t1', 'touch', {'file_name': 'summary.txt'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('e2', 'echo', echo_args), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('o1', 'place_order', {'symbol': 'AAPL'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('o2', 'place_order', {'symbol': 'AAPL'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('l1', 'trading_login', {}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('o3', 'place_order', {'symbol': 'AAPL'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('done'), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode='bypassPermissions', user_dir=tmp_path / 'u')
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading='full')
    conv = Conversation()
    conv.add_user('execute sequence')
    events = run(agent, conv)
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert [r.code for r in results] == [
        'tool_error', 'ok', 'ok',                 # echo fails -> touch -> echo retry passes
        'tool_error', 'recovery_required', 'ok',  # generic tool_error blocks blind immediate retry -> login succeeds
        'ok',                                     # retry after mutating login succeeds
    ]

    # 2) Critical invariant: a subsequent mutating tool must NEVER clear a real timeout lock.
    timeout_cmd = {'command': 'submit-payment'}
    provider2 = Provider([
        [ToolCallComplete('r1', 'run', timeout_cmd), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('w1', 'write', {'path': 'note.txt', 'content': 'hi\n'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('r2', 'run', timeout_cmd), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('stopped'), StreamEnd()],
    ])
    agent2 = make_agent(tmp_path, provider2)
    run_calls = []

    async def fake_timeout(args):
        run_calls.append(args)
        return Result('timeout', True, 'timeout')

    monkeypatch.setattr(agent2.registry.get('run'), 'execute', fake_timeout)
    conv2 = Conversation()
    conv2.add_user('提交并写说明')
    events2 = run(agent2, conv2)
    results2 = [event.tool.result for event in events2 if event.tool and event.tool.result]
    assert len(run_calls) == 1
    assert [r.code for r in results2] == ['timeout', 'ok', 'recovery_required']


@pytest.mark.parametrize('code,allowed', [('nonzero_exit', 2), ('timeout', 1)])
def test_probe_retry_authorization_is_bounded(tmp_path, monkeypatch, code, allowed):
    (tmp_path / 'check_health.py').write_text('pass')
    cmd = {'command': 'python check_health.py'}
    provider = Provider([
        *[[ToolCallComplete(str(i), 'run', cmd), StreamEnd(stop_reason='tool_calls')] for i in range(3)],
        [TextDelta('结果待核对'), StreamEnd()],
    ])
    agent = make_agent(tmp_path, provider)
    runs = []

    async def fake_run(args):
        runs.append(args)
        return Result('transient error: service warming up', True, code)

    monkeypatch.setattr(agent.registry.get('run'), 'execute', fake_run)
    conv = Conversation()
    conv.add_user('运行 `python check_health.py` 检查服务健康；如果首次返回临时预热失败（transient error），无需改代码，直接再运行一次相同的命令确认恢复。')
    events = run(agent, conv)
    assert len(runs) == allowed, [e.tool.result.code for e in events if e.tool and e.tool.result]
    assert any(e.tool and e.tool.result and e.tool.result.code == 'recovery_required' for e in events)
