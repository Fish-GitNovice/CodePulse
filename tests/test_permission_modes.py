"""Default permissions support routine research without becoming full access."""
import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml

from codepulse.agent import Agent
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        self.requests.append(request)
        for event in self.scripts[len(self.requests)-1]:
            yield event

    async def close(self):
        pass


@pytest.mark.parametrize('mode', ['default', 'acceptEdits', 'plan', 'bypassPermissions'])
@pytest.mark.parametrize('tool,args', [
    ('get_weather', {'province': '广西', 'city': '玉林'}),
    ('web_search', {'query': '玉林 天气', 'focus': '玉林', 'intent': 'general'}),
    ('web_fetch', {'url': 'https://example.com/forecast'}),
])
def test_builtin_readonly_network_queries_do_not_require_approval(tmp_path, mode, tool, args):
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path / 'user')
    assert engine.check(tool, args).effect == 'allow'
    assert not engine.session_grants()


@pytest.mark.parametrize('mode', ['default', 'bypassPermissions'])
def test_explicit_network_denies_still_apply(tmp_path, mode):
    user = tmp_path / 'user'
    user.mkdir()
    (user / 'permissions.yaml').write_text(yaml.safe_dump({'rules': [
        {'rule': tool, 'effect': 'deny'} for tool in ('get_weather', 'web_search', 'web_fetch')]}), encoding='utf-8')
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=user)
    for tool, args in [('get_weather', {'city': '玉林'}), ('web_search', {'query': 'weather'}),
                       ('web_fetch', {'url': 'https://example.com'})]:
        engine.allow_for_session(tool, args)
        assert engine.check(tool, args).effect == 'deny'


@pytest.mark.parametrize('tool,args', [
    ('write', {'path': 'report.txt', 'content': 'hello'}),
    ('run', {'command': 'python build_report.py'}),
    ('browser', {'action': 'click', 'locator': {'by': 'text', 'value': 'Submit'}}),
    ('schedule', {'action': 'create', 'name': 'test', 'kind': 'reminder', 'prompt': 'test',
                  'trigger': 'interval', 'seconds': 3600, 'timezone': 'Asia/Shanghai'}),
    ('mcp__mail__send', {'recipient': 'person@example.com'}),
])
def test_default_and_full_access_retain_distinct_mutation_policies(tmp_path, tool, args):
    engine = PermissionEngine(tmp_path, mode='default', user_dir=tmp_path / 'user')
    engine.register_external_tool('mcp__mail__send')
    assert engine.check(tool, args).effect == 'ask'
    engine.set_mode('bypassPermissions')
    assert engine.check(tool, args).effect == 'allow'
    engine.set_mode('default')
    assert engine.check(tool, args).effect == 'ask'


def test_full_access_does_not_leak_into_default_file_or_mcp_reads(tmp_path):
    engine = PermissionEngine(tmp_path / 'project', mode='default', user_dir=tmp_path / 'user')
    outside = {'path': str(tmp_path / 'private.txt')}
    engine.register_external_tool('mcp__untrusted__lookup', read_only=True)
    for mode, effect in [('default', 'ask'), ('bypassPermissions', 'allow'), ('default', 'ask')]:
        engine.set_mode(mode)
        assert engine.check('read', outside).effect == effect
        assert engine.check('mcp__untrusted__lookup', {}).effect == effect


@pytest.mark.parametrize('mode,disabled', [('default', False), ('plan', False), ('bypassPermissions', False),
                                         ('default', True), ('bypassPermissions', True)])
def test_weather_agent_round_uses_backend_policy_without_a_permission_dialog(tmp_path, monkeypatch, mode, disabled):
    invoked = []
    async def weather(self, args):
        invoked.append(args)
        return Result(json.dumps({'status': 'ok', 'city': args['city'], 'weather': 'cloudy'}))
    monkeypatch.setattr('codepulse.tool.weather.GetWeather._execute', weather)
    registry = new_default_registry(tmp_path)
    if disabled:
        registry.disable('get_weather')
    engine = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path / 'user', sandbox=registry.sandbox)
    async def unexpected_prompt(request):
        pytest.fail('Routine weather lookup opened a permission dialog')
    provider = Provider([[ToolCallComplete('weather', 'get_weather', {'province': '广西', 'city': '玉林'}),
                          StreamEnd(stop_reason='tool_calls')], [TextDelta('完成查询'), StreamEnd()]])
    agent = Agent(provider, registry, permission_engine=engine, permission_prompt=unexpected_prompt)
    conv = Conversation()
    conv.add_user('今天玉林的天气怎么样')
    async def collect():
        return [event async for event in agent.run(conv)]
    events = asyncio.run(collect())
    result = next(event.tool.result for event in events if event.tool and event.tool.result)
    assert result.is_error is disabled
    assert bool(invoked) is not disabled
    assert not any(event.err for event in events)


def test_scheduled_default_weather_query_is_not_blocked_for_missing_interactive_approval(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store
    invoked = []
    async def weather(self, args):
        invoked.append(args)
        return Result('玉林天气：多云')
    async def close():
        pass
    async def connect(*args):
        return SimpleNamespace(close=close), []
    provider = Provider([[ToolCallComplete('weather', 'get_weather', {'city': '玉林'}),
                          StreamEnd(stop_reason='tool_calls')], [TextDelta('玉林多云'), StreamEnd()]])
    config = ProviderConfig('offline', 'openai', 'unused', 'offline')
    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    monkeypatch.setattr('codepulse.runtime_services.connect_background_mcp', connect)
    monkeypatch.setattr('codepulse.memory.manager.MemoryManager.build_system_reminder', lambda _: '')
    monkeypatch.setattr('codepulse.tool.weather.GetWeather._execute', weather)
    store = Store(tmp_path / 'automation')
    task_id = 'a' * 32
    store.put(task_id, str(tmp_path), {'name': 'weather', 'kind': 'agent', 'prompt': '查玉林天气',
              'execution': {'permission_mode': 'default', 'allowed_tools': ['get_weather']}})
    run_id = store.begin(store.get(task_id))
    asyncio.run(execute_agent(store.home, task_id, run_id))
    assert len(invoked) == 1
    assert store.runs(str(tmp_path), task_id)[0]['status'] == 'completed'
