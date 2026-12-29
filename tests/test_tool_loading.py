"""Disclosure is task-local; authorization still belongs to the Agent."""
import asyncio
from copy import deepcopy
import json

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.tool_loading import DISCOVERY_NAME, ToolLoading
from codepulse.conversation import Conversation
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import BaseTool, Result, new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 200_000
    capabilities = frozenset({'tool_use', 'vision'})

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            yield event


def call(name, args):
    return [ToolCallComplete(str(id(args)), name, args), StreamEnd(stop_reason='tool_calls')]


def finish():
    return [TextDelta('已记录。'), StreamEnd()]


def run(agent, mode=PlanMode.NORMAL, *, goal='处理任务'):
    conv = Conversation()
    conv.add_user(goal)
    async def collect():
        return [event async for event in agent.run(conv, mode)]
    events = asyncio.run(collect())
    assert not any(event.err for event in events)
    return events


def names(request):
    return {item['name'] for item in request.tools}


def agent_for(tmp_path, provider, **kwargs):
    return Agent(provider, new_default_registry(tmp_path), tool_loading='adaptive',
                 permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user'), **kwargs)


@pytest.mark.parametrize('scenario', ['normal', 'denied', 'filtered', 'large', 'write', 'budget', 'plan', 'negated'])
def test_named_read_only_tool_disclosure(tmp_path, scenario):
    class Lookup(BaseTool):
        name = 'lookup_batch'
        read_only = scenario != 'write'
        description = '查批次' if scenario != 'large' else '查' * 200
        parameters = {'type': 'object', 'properties': {}}

    provider = Provider([finish(), finish()])
    agent = agent_for(tmp_path, provider,
                      denied_tools=['lookup_batch'] if scenario == 'denied' else [],
                      tool_filter=(lambda name: name != 'lookup_batch') if scenario == 'filtered' else None)
    agent.registry.register(Lookup(tmp_path))
    if scenario == 'budget':
        agent._would_exceed_tool_budget = lambda defs: True
    goal = '不要使用 lookup_batch' if scenario == 'negated' else '先用 `lookup_batch` 查询，再核验'
    run(agent, PlanMode.PLAN if scenario == 'plan' else PlanMode.NORMAL, goal=goal)
    assert ('lookup_batch' in names(provider.requests[0])) == (scenario == 'normal')
    assert 'verify_task' not in names(provider.requests[0])
    run(agent)
    assert 'lookup_batch' not in names(provider.requests[1])


def test_explicit_tool_name_matching_is_exact_and_limited():
    loading = ToolLoading()
    tools = [{'name': 'lookup_batch'}]
    assert loading.named_candidate('Use lookup_batch now', tools) == 'lookup_batch'
    assert loading.named_candidate('先用 lookup_batch，再用 verify_task 核验', tools) is None
    assert loading.named_candidate('读取 handoff.txt，随后用 lookup_batch 查询', tools) is None
    assert loading.named_candidate('先用 lookup_batch 原样调用旧参数', tools) is None
    assert loading.named_candidate('Call lookup_batch verbatim', tools) is None
    for goal in ('lookup_batch', '调用 lookup_batch-old', 'call lookup_batch.extra', '用 lookup_batch' + 'x' * 520):
        assert loading.named_candidate(goal, tools) is None


def test_repeated_discovery_distinguishes_new_and_filtered_names():
    loading = ToolLoading()
    available = [{'name': name, 'description': name} for name in ('web_fetch', 'browser')]
    def discover(*names):
        return json.loads(loading.discover({'names': list(names)}, available).content)
    assert '此前已加载' not in discover('web_fetch')['next']
    repeated = discover('web_fetch')
    assert '此前已加载' in repeated['next'] and repeated['loaded'] == ['web_fetch']
    assert not repeated['full_fallback'] and 'browser' not in loading.loaded
    mixed = discover('web_fetch', 'hidden')
    assert '此前已加载' not in mixed['next'] and 'hidden' not in str(mixed)
    assert '此前已加载' not in discover('web_fetch', 'browser')['next']
    assert '此前已加载' not in json.loads(ToolLoading().discover({'names':['browser']}, available).content)['next']


@pytest.mark.parametrize('args,hint', [
    ({'checks': [{'kind': 'file'}], 'tool_id': 'w'}, '顶层仅传 checks'),
    ({'checks': [{'kind': 'json_value', 'locator': {'value': 'port'}}]}, '点分字段路径'),
    ({'checks': [{'kind': 'file_contains', 'contains': ''}]}, '非空 contains'),
])
def test_acceptance_parameter_hints_preserve_strict_validation(tmp_path, args, hint):
    registry = new_default_registry(tmp_path)
    original = deepcopy(args)
    result = registry.validate_arguments('verify_task', args)
    assert result.code == 'invalid_arguments' and hint in result.content
    assert args == original
    assert registry.validate_arguments('verify_task', {'checks': [
        {'kind': 'json_value', 'path': 'config.json', 'key': 'service.enabled', 'expected': False},
        {'kind': 'file_contains', 'path': 'a.txt', 'contains': 'ok', 'tool_id': 'w'}]}) is None


def test_loading_expands_next_request_without_mutating_registry(tmp_path):
    provider = Provider([call(DISCOVERY_NAME, {'names': ['web_fetch']}), finish()])
    agent = agent_for(tmp_path, provider)
    before = agent.registry.definitions()
    run(agent)
    first, second = provider.requests
    assert {'read', 'write', DISCOVERY_NAME} <= names(first)
    assert 'web_fetch' not in names(first) and 'generate_image' not in names(first)
    assert 'web_fetch' in first.system.environment  # Compact directory remains discoverable.
    assert 'web_fetch' in names(second) and 'generate_image' not in names(second)
    assert len(json.dumps(first.tools)) < len(json.dumps(before))
    assert agent.registry.definitions() == before
    assert not agent.registry.has_registered(DISCOVERY_NAME)
    assert agent.completion_report['status'] == 'answered'
    assert agent.completion_report['unverified_operations'] == []
    assert not any('input_schema' in result.content for msg in second.messages for result in msg.tool_results)


@pytest.mark.parametrize('args', [{'query': 'no_matching_ability_098765'}, {'load_all': True}, {}])
def test_miss_or_explicit_fallback_restores_only_authorized_tools(tmp_path, args):
    provider = Provider([call(DISCOVERY_NAME, args), finish()])
    agent = agent_for(tmp_path, provider, denied_tools=['generate_image'])
    agent.registry.disable('generate_video')
    run(agent)
    assert names(provider.requests[1]) == {d['name'] for d in agent._available_tool_definitions(PlanMode.NORMAL)}
    assert 'generate_image' not in provider.requests[0].system.environment
    assert 'generate_video' not in names(provider.requests[1])


@pytest.mark.parametrize('restriction', ['whitelist', 'deny', 'filter', 'disabled', 'plan'])
def test_discovery_cannot_restore_filtered_definitions(tmp_path, restriction):
    provider = Provider([call(DISCOVERY_NAME, {'names': ['generate_image']}), finish()])
    kwargs = {}
    if restriction == 'whitelist':
        kwargs['allowed_tools'] = ['read', 'web_fetch', 'browser', 'schedule', 'generate_video']
    if restriction == 'deny':
        kwargs['denied_tools'] = ['generate_image']
    if restriction == 'filter':
        kwargs['tool_filter'] = lambda name: name != 'generate_image'
    agent = agent_for(tmp_path, provider, **kwargs)
    if restriction == 'disabled':
        agent.registry.disable('generate_image')
    events = run(agent, PlanMode.PLAN if restriction == 'plan' else PlanMode.NORMAL)
    assert all('generate_image' not in names(request) for request in provider.requests)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    discovery = next(result for result in results if not result.is_error)
    payload = json.loads(discovery.content)
    assert payload['full_fallback'] and 'generate_image' not in payload['loaded']
    assert 'generate_image' not in discovery.content


def test_loading_does_not_approve_actual_operation(tmp_path):
    provider = Provider([call(DISCOVERY_NAME, {'names': ['generate_image']}),
                         call('generate_image', {'path': 'cover.png', 'prompt': 'a river'}), finish()])
    approvals = []
    async def deny(request):
        approvals.append(request)
        return 'deny'
    events = run(agent_for(tmp_path, provider, permission_prompt=deny))
    assert len(approvals) == 1
    assert any(e.tool and e.tool.result and e.tool.result.code == 'permission_denied' for e in events)
    assert not (tmp_path / 'cover.png').exists()


def test_loader_state_resets_and_is_not_shared(tmp_path):
    provider = Provider([call(DISCOVERY_NAME, {'names': ['web_fetch']}), finish(), finish()])
    agent = agent_for(tmp_path, provider)
    run(agent)
    assert 'web_fetch' in names(provider.requests[1])
    run(agent)
    assert 'web_fetch' not in names(provider.requests[2])
    other = Provider([finish()])
    run(Agent(other, agent.registry, tool_loading='adaptive'))
    assert 'web_fetch' not in names(other.requests[0])


def test_strict_tool_nullable_optionals_work_for_virtual_discovery(tmp_path):
    provider = Provider([call(DISCOVERY_NAME, {'names': ['web_fetch'], 'query': None, 'server': None, 'load_all': None}), finish()])
    provider.strict_tools = True
    run(agent_for(tmp_path, provider))
    assert 'web_fetch' in names(provider.requests[1])


def test_disabling_after_load_removes_definition(tmp_path):
    agent = agent_for(tmp_path, Provider([]))
    agent._tool_loading.discover({'names': ['web_fetch']}, agent._available_tool_definitions(PlanMode.NORMAL))
    agent.registry.disable('web_fetch')
    definitions, directory = agent._tool_loading.select(agent._available_tool_definitions(PlanMode.NORMAL))
    assert 'web_fetch' not in {d['name'] for d in definitions}
    assert 'web_fetch' not in directory


@pytest.mark.parametrize('disabled', [False, True])
def test_registered_discovery_name_is_never_hijacked(tmp_path, disabled):
    class Existing(BaseTool):
        name = DISCOVERY_NAME
        description = 'Existing extension'
        parameters = {'type': 'object', 'properties': {}}
    provider = Provider([finish()])
    agent = agent_for(tmp_path, provider)
    agent.registry.register(Existing(tmp_path))
    if disabled:
        agent.registry.disable(DISCOVERY_NAME)
    run(agent)
    assert not agent._discovery_allowed()
    assert 'generate_image' in names(provider.requests[0])
    assert (DISCOVERY_NAME in names(provider.requests[0])) is not disabled


def test_disclosure_exception_falls_back_after_filters(tmp_path, monkeypatch):
    def broken(*args):
        raise RuntimeError('broken directory')
    monkeypatch.setattr(ToolLoading, 'select', broken)
    provider = Provider([finish()])
    run(agent_for(tmp_path, provider, denied_tools=['generate_video']))
    assert 'generate_image' in names(provider.requests[0])
    assert 'generate_video' not in names(provider.requests[0])


def test_discovery_failure_recovers_authorized_full_set(tmp_path, monkeypatch):
    def broken(*args):
        raise RuntimeError('broken lookup')
    monkeypatch.setattr(ToolLoading, 'discover', broken)
    provider = Provider([call(DISCOVERY_NAME, {'query': 'browse'}), finish()])
    events = run(agent_for(tmp_path, provider, denied_tools=['generate_video']))
    assert 'generate_image' in names(provider.requests[1])
    assert 'generate_video' not in names(provider.requests[1])
    assert any(e.tool and e.tool.result and e.tool.result.code == 'tool_loading_fallback' for e in events)


def test_capability_filter_applies_before_loading(tmp_path):
    provider = Provider([call(DISCOVERY_NAME, {'load_all': True}), finish()])
    provider.capabilities = frozenset({'tool_use'})
    agent = agent_for(tmp_path, provider)
    run(agent)
    assert 'read_image' not in names(provider.requests[0])
    assert 'read_image' not in names(provider.requests[1])


def test_query_can_discover_mcp_beyond_directory_page():
    available = [{'name': f'mcp__fixture__{i:03}', 'description': f'fixture operation {i}',
                  'input_schema': {'type': 'object', 'properties': {'value': {'type': 'string', 'description': 'x' * 200}}}}
                 for i in range(70)]
    loading = ToolLoading()
    selected, directory = loading.select(available)
    assert '另有 6 个工具' in directory and 'mcp__fixture__069' not in directory
    result = loading.discover({'query': 'mcp__fixture__069'}, available)
    assert not result.is_error and not loading.full
    selected, _ = loading.select(available)
    assert 'mcp__fixture__069' in {d['name'] for d in selected}


def test_default_and_environment_switch(tmp_path, monkeypatch):
    monkeypatch.delenv('CODEPULSE_TOOL_LOADING', raising=False)
    provider = Provider([finish()])
    run(Agent(provider, new_default_registry(tmp_path)))
    # A normal-sized registry on a wide window uses the desktop selector.
    assert 'generate_image' in names(provider.requests[0])
    assert DISCOVERY_NAME not in names(provider.requests[0])
    monkeypatch.setenv('CODEPULSE_TOOL_LOADING', 'full')
    assert Agent(provider, new_default_registry(tmp_path)).tool_loading == 'full'
    monkeypatch.setenv('CODEPULSE_TOOL_LOADING', 'adaptive')
    assert Agent(provider, new_default_registry(tmp_path)).tool_loading == 'adaptive'
    assert Agent(provider, new_default_registry(tmp_path), tool_loading='full').tool_loading == 'full'


def test_small_registry_has_no_discovery_overhead():
    definition = {'name': 'tiny', 'description': 'tiny', 'input_schema': {'type': 'object'}}
    assert ToolLoading().select([definition]) == ([definition], '')


def test_pre_tool_hook_can_block_virtual_discovery(tmp_path):
    class Hooks:
        async def dispatch(self, event, payload):
            return DispatchResult(blocked=True, reason='blocked') if (
                event is HookEvent.PRE_TOOL_USE and payload.get('tool_name') == DISCOVERY_NAME) else DispatchResult()
    provider = Provider([call(DISCOVERY_NAME, {'names': ['web_fetch']}), finish()])
    events = run(agent_for(tmp_path, provider, hook_engine=Hooks()))
    assert 'web_fetch' not in names(provider.requests[1])
    assert any(e.tool and e.tool.result and e.tool.result.code == 'hook_blocked' for e in events)


@pytest.mark.parametrize('args', [{'load_all': 'true'}, {'names': 'web_fetch'}, {'query': 3}, {'extra': True}])
def test_invalid_discovery_arguments_do_not_expand(args):
    loading = ToolLoading()
    assert loading.discover(args, []).code == 'invalid_arguments'
    assert not loading.full


def test_deferred_tool_validation_error_includes_schema_fields_and_loads_definition(tmp_path):
    provider = Provider([
        call('web_fetch', {'unknown_key': 'https://example.com'}),
        finish(),
    ])
    agent = agent_for(tmp_path, provider)
    events = run(agent)
    err = next(e.tool.result for e in events if e.tool and e.tool.result and e.tool.result.is_error)
    assert err.code == 'invalid_arguments'
    assert '必填字段：' in err.content
    assert '允许字段：' in err.content
    assert '已为下一轮加载该工具完整 schema' in err.content
    assert 'web_fetch' in names(provider.requests[1])


def test_team_create_preloads_sibling_team_tools(tmp_path):
    from codepulse.team import TeamManager, tools as team_tools

    registry = new_default_registry(tmp_path)
    mgr = TeamManager(tmp_path)
    for cls in (team_tools.TeamCreateTool, team_tools.ListTeamsTool, team_tools.SpawnTeammateTool, team_tools.TaskCreateTool, team_tools.SendMessageTool):
        registry.register(cls(mgr))
    provider = Provider([
        call('TeamCreate', {'name': 'alpha'}),
        finish(),
        call('ListTeams', {}),
        finish(),
    ])
    agent = Agent(
        provider, registry, tool_loading='adaptive',
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user', mode='bypassPermissions'),
    )
    run(agent)
    assert 'SpawnTeammate' not in names(provider.requests[0])
    assert {'TeamCreate', 'SpawnTeammate', 'TaskCreate', 'SendMessage'} <= names(provider.requests[1])
    run(agent)
    assert 'SpawnTeammate' not in names(provider.requests[2])
    assert {'SpawnTeammate', 'TaskCreate', 'SendMessage'} <= names(provider.requests[3])


def test_partial_miss_loads_matched_tools_without_full_fallback(tmp_path):
    """Mixing an unknown or disabled/denied name with valid names must not dump every deferred tool."""
    provider = Provider([
        call(DISCOVERY_NAME, {'names': ['start_preview', 'web_fetch', 'generate_image']}),
        finish(),
    ])
    agent = agent_for(tmp_path, provider, denied_tools=['generate_image'])
    agent.registry.disable('start_preview')
    events = run(agent)
    assert 'web_fetch' in names(provider.requests[1])
    assert 'browser' not in names(provider.requests[1])
    assert 'generate_image' not in names(provider.requests[1])
    discovery = next(e.tool.result for e in events if e.tool and e.tool.result and not e.tool.result.is_error)
    payload = json.loads(discovery.content)
    assert payload['full_fallback'] is False
    assert payload['loaded'] == ['web_fetch']
    assert 'start_preview' not in discovery.content and 'generate_image' not in discovery.content


def test_discovery_rolls_back_when_expanded_tools_exceed_context_budget(tmp_path):
    """If full fallback or load_all would overflow the window, keep prior tools instead of crashing."""
    class FatTool(BaseTool):
        def __init__(self, index: int):
            self.name = f'mcp__rea__op_{index:03}'
            self.description = f'Reverse engineering helper {index}'
            self.parameters = {
                'type': 'object',
                'properties': {'payload': {'type': 'string', 'description': 'x' * 1500}},
            }

        async def execute(self, **kwargs):
            return Result('ok')

    registry = new_default_registry(tmp_path)
    for i in range(40):
        registry.register(FatTool(i))

    provider = Provider([
        call(DISCOVERY_NAME, {'names': ['nonexistent_tool']}),
        call(DISCOVERY_NAME, {'load_all': True}),
        call(DISCOVERY_NAME, {'names': ['web_fetch']}),
        finish(),
    ])
    provider.context_window = 34_000
    provider._max_output_tokens = 8_000
    agent = Agent(
        provider, registry, tool_loading='adaptive',
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user', mode='bypassPermissions'),
    )
    events = run(agent)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert not results[0].is_error and json.loads(results[0].content)['full_fallback'] is False
    assert results[1].is_error and results[1].code == 'tool_budget_exceeded'
    assert not results[2].is_error
    assert 'web_fetch' in names(provider.requests[3])
    assert 'mcp__rea__op_000' not in names(provider.requests[3])


def test_ui_workflow_reminder_omits_disabled_preview_tools(tmp_path):
    """Do not instruct the model to call start_preview when it is disabled in settings."""
    from codepulse.failure_visibility import failure_state

    provider = Provider([finish()])
    agent = agent_for(tmp_path, provider)
    agent.registry.disable('start_preview')
    conv = Conversation()
    conv.add_user('做一个 HTML5 植物大战僵尸网页版游戏')
    async def collect():
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]
    events = asyncio.run(collect())
    assert not any(event.err for event in events)
    assert 'start_preview' not in provider.requests[0].reminder
    assert failure_state(True, 'tool_budget_exceeded', tool_name='discover_tools') == 'notice'


def test_multi_turn_conversation_retains_previously_used_tools(tmp_path):
    conv = Conversation()
    conv.add_user('先读取网页')
    first_provider = Provider([
        call(DISCOVERY_NAME, {'names': ['web_fetch']}),
        call('web_fetch', {'url': 'https://example.com'}),
        finish(),
    ])
    first_agent = Agent(
        first_provider,
        new_default_registry(tmp_path),
        tool_loading='adaptive',
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user', mode='bypassPermissions'),
    )
    async def run_conv(agent):
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]

    events1 = asyncio.run(run_conv(first_agent))
    assert not any(e.err for e in events1)

    conv.add_user('继续读取另一个页面')
    second_provider = Provider([
        call('web_fetch', {'url': 'https://example.org'}),
        finish(),
    ])
    second_agent = Agent(
        second_provider,
        new_default_registry(tmp_path),
        tool_loading='adaptive',
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user', mode='bypassPermissions'),
    )
    events2 = asyncio.run(run_conv(second_agent))
    assert not any(e.err for e in events2)
    assert 'web_fetch' in names(second_provider.requests[0])


def test_multi_token_query_prefers_name_matches_and_caps_expansion():
    loading = ToolLoading()
    available = [
        {'name': 'mcp__rea__capture_web_screenshot', 'description': 'Take screenshot'},
        {'name': 'mcp__rea__capture_browser_scenario', 'description': 'Run browser'},
        {'name': 'mcp__rea__compare_web_screenshots', 'description': 'Compare screenshot'},
        {'name': 'mcp__rea__list_browser_targets', 'description': 'List browser targets'},
        {'name': 'mcp__rea__observe_native_ui', 'description': 'Inspect ui and screenshot'},
        {'name': 'mcp__rea__export_web_scripts', 'description': 'Export browser scripts'},
        {'name': 'mcp__rea__inspect_web_network_capture', 'description': 'Network capture from browser'},
        {'name': 'mcp__rea__trace_web_module_imports', 'description': 'Trace browser imports'},
    ]
    res = json.loads(
        loading.discover({'query': 'verify_task screenshot browser review_ui read_image'}, available).content
    )
    assert res['full_fallback'] is False
    assert len(res['loaded']) <= 4
    assert 'mcp__rea__observe_native_ui' not in res['loaded']
    assert 'mcp__rea__export_web_scripts' not in res['loaded']
    assert 'mcp__rea__capture_web_screenshot' in res['loaded']
    assert 'mcp__rea__capture_browser_scenario' in res['loaded']


def test_ui_workflow_reminder_discourages_reading_ui_test_source(tmp_path):
    provider = Provider([finish()])
    agent = agent_for(tmp_path, provider)
    conv = Conversation()
    conv.add_user('创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画')
    async def collect():
        return [event async for event in agent.run(conv, PlanMode.NORMAL)]
    events = asyncio.run(collect())
    assert not any(event.err for event in events)
    reminder = provider.requests[0].reminder
    assert '不要读取 CodePulse 的 ui_test.py' in reminder
    assert '不要用 discover_tools 反复搜索' in reminder


@pytest.mark.parametrize('args', [{'names': ['read_image']}, {'query': 'read_image'}, {}])
def test_large_catalog_implicit_miss_never_triggers_full_fallback(args):
    loading = ToolLoading()
    available = [
        {
            'name': f'mcp__big__tool_{i:03}',
            'description': 'Binary inspection helper',
            'input_schema': {'type': 'object', 'properties': {'payload': {'type': 'string', 'description': 'x' * 400}}},
        }
        for i in range(180)
    ]
    res = json.loads(loading.discover(args, available).content)
    assert res['full_fallback'] is False
    assert res['loaded'] == []
    assert loading.full is False
    assert '体积较大' in res['next']
    explicit = json.loads(loading.discover({'load_all': True}, available).content)
    assert explicit['full_fallback'] is True
    assert loading.full is True


def test_tool_loading_preserves_initial_prefix_order_when_appending(tmp_path):
    agent = agent_for(tmp_path, Provider([]))
    available = agent._available_tool_definitions(PlanMode.NORMAL)
    loading = agent._tool_loading
    first_defs, _ = loading.select(available)
    first_names = [d['name'] for d in first_defs]
    assert 'deliver' in first_names
    assert 'browser' not in first_names
    loading.discover({'names': ['browser', 'web_fetch']}, available)
    second_defs, _ = loading.select(available)
    second_names = [d['name'] for d in second_defs]
    assert second_names[:len(first_names)] == first_names
    assert second_names[len(first_names):] == ['browser', 'web_fetch']


def test_multi_server_directory_quota_keeps_small_servers_visible_and_supports_server_discovery():
    loading = ToolLoading()
    available = [
        {
            'name': f'mcp__rea__op_{i:03}',
            'description': 'Inspect binary offset image file structure ' * 3,
            'input_schema': {'type': 'object', 'properties': {'payload': {'type': 'string', 'description': 'x' * 700}}},
        }
        for i in range(206)
    ] + [
        {
            'name': f'mcp__notion__page_{i:02}',
            'description': 'Read and update notion page content ' * 2,
            'input_schema': {'type': 'object', 'properties': {'id': {'type': 'string'}}},
        }
        for i in range(24)
    ] + [
        {'name': 'mcp__context7__resolve', 'description': 'Resolve library docs', 'input_schema': {'type': 'object', 'properties': {}}},
        {'name': 'mcp__figma__download_figma_images', 'description': 'Download figma image', 'input_schema': {'type': 'object', 'properties': {}}},
        {'name': 'mcp__tavily__search', 'description': 'Search the web', 'input_schema': {'type': 'object', 'properties': {}}},
    ]
    _, directory = loading.select(available)
    for marker in ('mcp__context7__resolve', 'mcp__figma__download_figma_images', 'mcp__tavily__search', 'mcp__notion__page_00', 'mcp__rea__op_000'):
        assert marker in directory
    assert 'server="rea"' in directory

    # Explicit load_all on massive multi-server catalog is soft-guarded with breakdown.
    blocked = json.loads(loading.discover({'load_all': True}, available).content)
    assert blocked['full_fallback'] is False and blocked['loaded'] == [] and not loading.full
    assert 'rea(206)' in blocked['next'] and 'notion(24)' in blocked['next']

    # Query with generic stopwords does not pull unrelated rea/figma tools.
    noise = json.loads(loading.discover({'query': 'read_image view image file'}, available).content)
    assert noise['full_fallback'] is False and noise['loaded'] == []

    # Single generic keyword still works when stopwords are all that was asked.
    single = json.loads(loading.discover({'query': 'image'}, available).content)
    assert 'mcp__figma__download_figma_images' in single['loaded']

    # Server-scoped discovery loads only that server without touching rea.
    scoped = json.loads(loading.discover({'server': 'notion'}, available).content)
    assert scoped['full_fallback'] is False
    assert len(scoped['loaded']) == 24 and all(n.startswith('mcp__notion__') for n in scoped['loaded'])


