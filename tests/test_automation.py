"""Persistence, real browser I/O, RPC isolation and unattended permission checks."""
import asyncio
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

import pytest

from codepulse.automation.browser import BrowserWorker, http_url
from codepulse.automation.client import call, ensure_service, request
from codepulse.automation.server import AutomationService
from codepulse.automation.specs import validate
from codepulse.automation.store import Store
from codepulse.automation.triggers import build_trigger, normalize_spec
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


def definition(**changes):
    return {'action': 'create', 'name': '测试提醒', 'kind': 'reminder', 'prompt': '验证调度',
            'trigger': 'interval', 'seconds': 3600, 'timezone': 'Asia/Shanghai', **changes}


@pytest.mark.parametrize('arguments', [
    {'action': 'fill'}, {'action': 'click', 'locator': {'by': 'role', 'value': 'ok'}},
    {'action': 'open', 'url': 'http://localhost', '_execution': {}},
    {'action': 'open', 'url': 'http://localhost', 'headless': 'false'},
])
def test_closed_browser_schema(arguments):
    with pytest.raises(ValueError):
        validate('browser', arguments)


@pytest.mark.parametrize('url', ['file:///C:/secret', 'javascript:alert(1)', 'http://a:b@example.com', 'https://x/\n'])
def test_browser_url_boundary(url):
    with pytest.raises(ValueError):
        http_url(url)


def test_permissions_and_exact_operation_grants(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    args = {'action': 'open', 'url': 'https://example.com'}
    assert engine.check('browser', args).effect == 'ask'
    engine.allow_for_session('browser', args)
    assert engine.check('browser', args).effect == 'allow'
    assert engine.check('browser', {**args, 'url': 'https://other.example'}).effect == 'ask'
    assert engine.check('schedule', definition()).effect == 'ask'
    engine.set_mode('plan')
    assert engine.check('browser', args).effect == 'deny'
    assert engine.check('schedule', definition()).effect == 'deny'
    assert engine.check('browser_snapshot', {}).effect == 'allow'
    assert engine.check('schedule_list', {}).effect == 'allow'
    assert engine.check('schedule', {**definition(), '_execution': {'permission_mode': 'bypassPermissions'}}).effect == 'deny'


def test_persisted_automation_grant_does_not_store_form_secrets(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    args = {'action': 'fill', 'locator': {'by': 'label', 'value': 'Password'}, 'value': 'test-secret-unique'}
    saved = engine.allow_always('browser', args)
    assert 'test-secret-unique' not in saved.read_text(encoding='utf-8')
    assert engine.check('browser', args).effect == 'allow'
    assert engine.check('browser', {**args, 'value': 'different'}).effect == 'ask'


def test_trigger_timezones_dst_and_anchor():
    now = datetime(2026, 10, 24, tzinfo=timezone.utc)
    spec = normalize_spec(definition(trigger='date', run_at='2026-10-25T09:00:00'), now=now)
    assert spec['run_at'] == '2026-10-25T09:00:00+08:00'
    assert build_trigger(spec).run_date.hour == 9
    interval = normalize_spec(definition(seconds=120), now=now)
    assert normalize_spec(interval, now=now + timedelta(seconds=30))['anchor'] == interval['anchor']
    cron = normalize_spec(definition(trigger='cron', cron='30 9 * * 0-4'), now=now)
    assert build_trigger(cron).get_next_fire_time(None, now).isoformat() == '2026-10-26T09:30:00+08:00'
    with pytest.raises(ValueError, match='夏令时'):
        normalize_spec(definition(trigger='date', run_at='2026-11-01T01:30:00', timezone='America/New_York'), now=now)
    with pytest.raises(ValueError):
        normalize_spec(definition(trigger='date', run_at='2020-01-01T00:00:00Z'), now=now)


@pytest.mark.parametrize('changes', [{'trigger': 'cron', 'cron': '0 * * * *'}, {'seconds': 3600}])
def test_recurring_trigger_end_time_survives_normalization(changes):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    spec = normalize_spec(definition(end_at='2030-01-01T10:00:00', **changes), now=now)
    assert spec['end_at'] == '2030-01-01T10:00:00+08:00'
    trigger = build_trigger(spec)
    first = trigger.get_next_fire_time(None, now)
    assert first == now + timedelta(hours=1 if changes.get('trigger') != 'cron' else 0)
    last = first
    while (following := trigger.get_next_fire_time(last, last + timedelta(seconds=1))) is not None:
        last = following
    assert last == now + timedelta(hours=2)
    assert trigger.get_next_fire_time(last, last + timedelta(seconds=1)) is None
    assert 'end_at' not in normalize_spec({**spec, 'end_at': None}, now=now)


@pytest.mark.parametrize('changes,match', [
    ({'end_at': '2020-01-01T09:00:00'}, '未来'),
    ({'end_at': '2030-01-01T08:30:00', 'seconds': 3600}, '没有可执行'),
    ({'end_at': '2030-01-01T08:30:00', 'trigger': 'cron', 'cron': '0 9 * * *'}, '没有可执行'),
    ({'end_at': '2026-11-01T01:30:00', 'timezone': 'America/New_York'}, '夏令时'),
])
def test_expiry_rejects_invalid_wall_times_and_empty_schedules(changes, match):
    now = datetime(2026, 10, 24, tzinfo=timezone.utc) if match == '夏令时' else datetime(2030, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match=match):
        normalize_spec(definition(**changes), now=now)


@pytest.mark.parametrize(('notifications', 'kind', 'expected'), [
    ('all', 'reminder', True), ('important', 'reminder', False), ('none', 'reminder', False),
    ('important', 'agent', True), ('none', 'agent', False),
])
def test_runner_respects_notification_preference(tmp_path, monkeypatch, notifications, kind, expected):
    from codepulse.automation.runner import run_task
    delivered = []
    monkeypatch.setattr('codepulse.automation.runner.notify', lambda *args: delivered.append(args))

    def cannot_start(*args, **kwargs):
        raise OSError('test process failure')

    # Only the scheduled worker fails. Windows ACL setup still needs its own subprocess.
    monkeypatch.setattr('codepulse.automation.runner.ServiceWorkers.start', cannot_start)
    store = Store(tmp_path / 'home')
    store.put('a' * 32, str(tmp_path), definition(notifications=notifications, kind=kind))
    run_task(str(store.home), 'a' * 32)
    assert bool(delivered) == expected
    assert store.runs(str(tmp_path))[0]['status'] == ('completed' if kind == 'reminder' else 'failed')


def test_expired_task_is_not_rescheduled_and_can_be_run_manually(tmp_path, monkeypatch):
    from codepulse.automation.runner import run_task
    monkeypatch.setenv('CODEPULSE_DISABLE_NOTIFICATIONS', '1')
    store = Store(tmp_path / 'home')
    spec = normalize_spec(definition())
    spec['end_at'] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    store.put('a' * 32, str(tmp_path), spec)
    run_task(str(store.home), 'a' * 32)
    assert not store.runs(str(tmp_path))
    service = AutomationService(store.home)
    service.start()
    try:
        task = service.dispatch('schedule_list', str(tmp_path), {})['tasks'][0]
        assert task['state'] == 'expired' and task['next_run_time'] is None
        assert service.scheduler.get_job(task['id']) is None
        with pytest.raises(ValueError, match='有效期'):
            service.dispatch('schedule', str(tmp_path), {'action': 'resume', 'task_id': task['id']})
        run_task(str(store.home), task['id'], False)
        assert store.runs(str(tmp_path))[0]['status'] == 'completed'
    finally:
        service.close()


@pytest.mark.parametrize('source', [
    {'model_scope': 'invalid'}, {'model_scope': None},
    {'model_config_path': '/missing/config.yaml'},
    {'model_scope': 'global', 'model_config_path': '../config.yaml'},
    {'model_scope': 'workspace', 'model_config_path': 7},
])
def test_execution_policy_rejects_invalid_model_sources(source):
    with pytest.raises(ValueError, match='模型'):
        AutomationService._execution_policy(source)


def _save_offline_model(project, path, endpoint):
    from codepulse.config import ProviderConfig, save_providers
    save_providers(project, [ProviderConfig('same', 'openai', 'local', 'same-model', base_url=endpoint)],
                   config_path=path)


@pytest.mark.parametrize('scope,origin', [('global', 'global'), ('workspace', 'project'),
                                        ('workspace', 'inherited'), ('workspace', 'borrowed')])
def test_background_uses_persisted_source_even_with_same_model_names(tmp_path, monkeypatch, scope, origin):
    from codepulse.automation.runner import execute_agent
    from codepulse.config import project_config_path, user_config_path
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.model_scope import execution_source
    from test_agent import FakeProvider

    project = tmp_path / 'project'
    project.mkdir()
    global_path = user_config_path()
    _save_offline_model(project, global_path, 'https://global.invalid/v1')
    if origin != 'inherited':
        _save_offline_model(project, project_config_path(project), 'https://project.invalid/v1')
    host = SimpleNamespace(project=project, model_scope=scope)
    if origin == 'borrowed':
        other = tmp_path / 'other'
        _save_offline_model(other, project_config_path(other), 'https://borrowed.invalid/v1')
        host._model_config_path = lambda: project_config_path(other)
    source = execution_source(host)
    if origin == 'inherited':
        _save_offline_model(project, project_config_path(project), 'https://later.invalid/v1')
    policy = AutomationService._execution_policy({**source, 'provider_name': 'same',
                                                   'provider_model': 'same-model', 'allowed_tools': ['read']})
    store = Store(tmp_path / 'automation')
    spec = definition(kind='agent', execution=policy)
    store.put('a' * 32, str(project), spec)
    task = Store(store.home).get('a' * 32)
    assert all(task['spec']['execution'][key] == value for key, value in source.items())
    assert 'api_key' not in task['spec']['execution']
    run_id = store.begin(task)
    store.put('a' * 32, str(project), {**spec, 'execution': {**policy, 'model_config_path': str(tmp_path / 'changed.yaml')}})
    selected = []
    provider = FakeProvider([[TextDelta('离线结果'), StreamEnd()]])
    provider.context_window = 100_000

    def factory(value):
        selected.append(value)
        return provider

    monkeypatch.setattr('codepulse.llm.new_provider', factory)
    asyncio.run(execute_agent(store.home, 'a' * 32, run_id))
    result = store.runs(str(project))[0]
    assert result['status'] == 'completed', result['result']
    expected = 'global' if origin == 'inherited' else origin
    assert selected[0].base_url == f'https://{expected}.invalid/v1'


@pytest.mark.parametrize('failure', ['missing', 'wrong-model', 'invalid'])
def test_unavailable_selected_source_never_falls_back(tmp_path, monkeypatch, failure):
    from codepulse.automation.runner import execute_agent
    from codepulse.config import project_config_path, user_config_path

    project = tmp_path / 'project'
    project.mkdir()
    _save_offline_model(project, project_config_path(project), 'https://project.invalid/v1')
    _save_offline_model(project, user_config_path(), 'https://global.invalid/v1')
    source_path = tmp_path / 'missing.yaml' if failure == 'missing' else user_config_path()
    policy = {'model_scope': 'invalid' if failure == 'invalid' else 'global',
              'model_config_path': str(source_path), 'provider_name': 'same',
              'provider_model': 'removed' if failure == 'wrong-model' else 'same-model'}
    store = Store(tmp_path / 'automation')
    store.put('a' * 32, str(project), definition(kind='agent', execution=policy))
    run_id = store.begin(store.get('a' * 32))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: pytest.fail('不得建立其他模型连接'))
    asyncio.run(execute_agent(store.home, 'a' * 32, run_id))
    result = store.runs(str(project))[0]
    assert result['status'] == 'needs_attention'
    assert '模型' in result['result']


def test_empty_model_config_reports_missing_connection(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.config import project_config_path

    project = tmp_path / 'project'
    project.mkdir()
    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('providers: []\n', encoding='utf-8')
    store = Store(tmp_path / 'automation')
    store.put('a' * 32, str(project), definition(kind='agent'))
    run_id = store.begin(store.get('a' * 32))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: pytest.fail('不得凭空建立模型连接'))
    asyncio.run(execute_agent(store.home, 'a' * 32, run_id))
    result = store.runs(str(project))[0]
    assert result['status'] == 'needs_attention'
    assert '模型' in result['result']


def test_schedule_service_preserves_source_on_create_and_update(tmp_path):
    service = AutomationService(tmp_path / 'service')
    service.start()
    source = {'model_scope': 'global', 'model_config_path': str(tmp_path / 'global.yaml')}
    try:
        created = service.dispatch('schedule', str(tmp_path), definition(kind='agent', _execution={
            **source, 'provider_name': 'same', 'provider_model': 'same-model'}))['task']
        assert created['spec']['execution']['model_config_path'] == source['model_config_path']
        updated = service.dispatch('schedule', str(tmp_path), {
            'action': 'update', 'task_id': created['id'], 'prompt': '新要求'})['task']
        assert updated['spec']['execution'] == created['spec']['execution']
        source = {**source, 'model_scope': 'workspace', 'model_config_path': str(tmp_path / 'project.yaml')}
        changed = service.dispatch('schedule', str(tmp_path), {
            'action': 'update', 'task_id': created['id'], '_execution': {
                **updated['spec']['execution'], **source}})['task']
        assert all(changed['spec']['execution'][key] == value for key, value in source.items())
    finally:
        service.close()


def test_agent_uses_saved_reasoning_choice_without_changing_model_config(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.config import ProviderConfig
    from codepulse.llm import StreamEnd, TextDelta
    from test_agent import FakeProvider
    config = ProviderConfig('chosen', 'openai', 'unused', 'gpt-6.1-sol')
    from unittest.mock import AsyncMock
    from codepulse.hook import Engine, Event
    hooks = Engine()
    dispatch = AsyncMock(wraps=hooks.dispatch)
    drain = AsyncMock(wraps=hooks.wait_for_pending)
    monkeypatch.setattr(hooks, "dispatch", dispatch)
    monkeypatch.setattr(hooks, "wait_for_pending", drain)
    monkeypatch.setattr("codepulse.hook.load_with_pending", lambda root: (hooks, []))
    provider = FakeProvider([[TextDelta('报告已完成'), StreamEnd()]])
    provider.context_window = 100_000
    selected = []

    def make_provider(value):
        selected.append(value)
        return provider

    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.llm.new_provider', make_provider)
    policy = AutomationService._execution_policy({'provider_name': 'chosen', 'provider_model': 'gpt-6.1-sol',
                                                  'reasoning_level': 'high', 'allowed_tools': ['read']})
    store = Store(tmp_path / 'home')
    store.put('a' * 32, str(tmp_path), definition(kind='agent', execution=policy))
    run_id = store.begin(store.get('a' * 32))
    asyncio.run(execute_agent(store.home, 'a' * 32, run_id))
    assert store.runs(str(tmp_path))[0]['status'] == 'completed'
    assert selected[0].params['reasoning']['effort'] == 'high'
    assert Event.STOP in [call.args[0] for call in dispatch.await_args_list]
    drain.assert_awaited_once()
    assert not config.params


def test_scheduler_persistence_scope_pause_manual_and_history(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_DISABLE_NOTIFICATIONS', '1')
    project = str(tmp_path / 'project')
    home = tmp_path / 'automation'
    service = AutomationService(home)
    service.start()
    try:
        result = service.dispatch('schedule', project, definition())
        task_id = result['task']['id']
        next_time = result['next_run_time']
        assert next_time and result['runs_after_app_exit']
        assert service.dispatch('schedule_list', str(tmp_path / 'other'), {})['tasks'] == []
        with pytest.raises(ValueError):
            service.dispatch('schedule', str(tmp_path / 'other'), {'action': 'delete', 'task_id': task_id})
        service.dispatch('schedule', project, {'action': 'pause', 'task_id': task_id})
    finally:
        service.close()
    restored = AutomationService(home)
    restored.start()
    try:
        state = restored.dispatch('schedule_list', project, {})['tasks'][0]
        assert state['state'] == 'paused' and state['next_run_time'] is None
        resumed = restored.dispatch('schedule', project, {'action': 'resume', 'task_id': task_id})
        assert resumed['next_run_time'] == next_time
        restored.dispatch('schedule', project, {'action': 'run_now', 'task_id': task_id})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            runs = restored.store.runs(project, task_id)
            if runs and runs[0]['status'] == 'completed':
                break
            time.sleep(.05)
        assert restored.store.runs(project, task_id)[0]['result'] == '验证调度'
        restored.dispatch('schedule', project, {'action': 'delete', 'task_id': task_id})
        assert not restored.store.tasks(project)
        assert restored.store.runs(project)[0]['status'] == 'completed'
    finally:
        restored.close()


def test_recover_interrupted_and_inbox(tmp_path):
    store = Store(tmp_path)
    store.put('a' * 32, 'project', definition())
    run_id = store.begin(store.get('a' * 32))
    store.recover_interrupted()
    assert store.runs('project')[0]['status'] == 'interrupted'
    assert store.unseen('project')[0]['id'] == run_id
    assert store.unseen('project') == []


def test_tool_validation_does_not_start_service(tmp_path, monkeypatch):
    monkeypatch.setattr('codepulse.tool.automation.call', lambda *_: pytest.fail('must not start service'))
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('browser', {'action': 'fill'}))
    assert result.is_error
    result = asyncio.run(registry.execute('browser', {'action': 'screenshot', 'path': str(tmp_path.parent / 'escape.png')}))
    assert result.code == 'path_outside_project'


@pytest.mark.parametrize('mode,allow_read,expected', [
    ('default', True, 'needs_attention'), ('acceptEdits', True, 'completed'), ('acceptEdits', False, 'partial')])
def test_unattended_agent_retains_permission_and_saves_result(tmp_path, monkeypatch, mode, allow_read, expected):
    from codepulse.automation.runner import execute_agent
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from test_agent import FakeProvider
    provider = FakeProvider([
        [ToolCallComplete('w', 'write', {'path': 'output.txt', 'content': 'actual'}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('v', 'verify_task', {'checks': [
            {'kind': 'file_contains', 'path': 'output.txt', 'contains': 'actual'}]}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('执行结果已核对。'), StreamEnd()],
    ])
    provider.context_window = 100_000
    monkeypatch.setattr('codepulse.config.load_effective', lambda _: SimpleNamespace(providers=[SimpleNamespace(name='test', model='test')]))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    store = Store(tmp_path / 'home')
    spec = definition(kind='agent')
    spec['execution'] = {'permission_mode': mode,
                         'allowed_tools': ['write', 'schedule', 'ask_user'] + (['read'] if allow_read else []),
                         'provider_name': 'test', 'provider_model': 'test'}
    store.put('a' * 32, str(tmp_path), spec)
    run_id = store.begin(store.get('a' * 32))
    # Editing the definition after dispatch cannot elevate this run's policy.
    store.put('a' * 32, str(tmp_path), {**spec, 'execution': {**spec['execution'], 'permission_mode': 'bypassPermissions'}})
    asyncio.run(execute_agent(store.home, 'a' * 32, run_id))
    run = store.runs(str(tmp_path))[0]
    assert run['status'] == expected, run['result']
    assert (tmp_path / 'output.txt').exists() == (mode == 'acceptEdits')
    assert not {'schedule', 'schedule_list', 'ask_user'} & {d['name'] for d in provider.requests[0][1]}
    assert 'verify_task' in {d['name'] for d in provider.requests[0][1]}


def test_unattended_run_can_declare_its_deliverable(tmp_path, monkeypatch):
    """提示词每轮都要求登记成品，定时任务的工具清单不能把它裁掉。

    老任务存的 `allowed_tools` 里没有 deliver（它是常开的产物声明工具，不进
    设置页），这里确认运行时会补上，且真的能登记。
    """
    from codepulse.automation.runner import execute_agent
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from test_agent import FakeProvider
    (tmp_path / '报告.md').write_text('# 报告\n', encoding='utf-8')
    provider = FakeProvider([
        [ToolCallComplete('d', 'deliver', {'path': '报告.md'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已交付。'), StreamEnd()],
    ])
    provider.context_window = 100_000
    monkeypatch.setattr('codepulse.config.load_effective',
                        lambda _: SimpleNamespace(providers=[SimpleNamespace(name='test', model='test')]))
    monkeypatch.setattr('codepulse.llm.new_provider', lambda _: provider)
    store = Store(tmp_path / 'home')
    spec = definition(kind='agent')
    spec['execution'] = {'permission_mode': 'acceptEdits', 'allowed_tools': ['read', 'write'],
                         'provider_name': 'test', 'provider_model': 'test'}
    store.put('b' * 32, str(tmp_path), spec)
    run_id = store.begin(store.get('b' * 32))
    asyncio.run(execute_agent(store.home, 'b' * 32, run_id))
    offered = {tool['name'] for tool in provider.requests[0][1]}
    assert 'deliver' in offered
    run = store.runs(str(tmp_path))[0]
    assert run['status'] == 'completed', run['result']
    # 成品路径跟着执行记录一起存：任务详情页没有实时事件流，卡片只能靠这份存档重建。
    # （标注取决于 validate_file 是否获准，属权限策略，这里不断言它。）
    assert [item['path'] for item in run['artifacts']] == [str((tmp_path / '报告.md').resolve())]


def test_runs_artifacts_survive_old_databases_and_garbage(tmp_path):
    """老库没有 artifacts 列（CREATE TABLE IF NOT EXISTS 不会补列），打开时要显式补上；
    存坏的 JSON 当没有产物，不能让一条脏记录废掉整页执行记录。"""
    import sqlite3
    home = tmp_path / 'home'
    home.mkdir()
    db = sqlite3.connect(home / 'tasks.sqlite3')
    db.executescript('''CREATE TABLE runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project TEXT NOT NULL,
        name TEXT NOT NULL, started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL,
        result TEXT NOT NULL DEFAULT '', seen INTEGER NOT NULL DEFAULT 0)''')
    db.execute("INSERT INTO runs VALUES ('r','t',?, '旧任务','2026-10-25T09:00:00',NULL,'failed','旧记录',0)",
               (str(tmp_path),))
    db.commit()
    db.close()
    store = Store(home)
    assert store.runs(str(tmp_path))[0]['artifacts'] == []
    store.finish('r', 'completed', '好了', [{'path': str(tmp_path / '报告.md'), 'note': '内容未校验'}])
    run = store.runs(str(tmp_path))[0]
    assert run['artifacts'] == [{'path': str(tmp_path / '报告.md'), 'note': '内容未校验'}]
    with store.connect() as db:
        db.execute("UPDATE runs SET artifacts='不是JSON' WHERE id='r'")
    assert store.runs(str(tmp_path))[0]['artifacts'] == []


def test_start_reconciles_definition_committed_before_job(tmp_path):
    home, project = tmp_path / 'state', str(tmp_path)
    spec = normalize_spec(definition())
    spec['revision'] = 'new'
    Store(home).put('a' * 32, project, spec)
    service = AutomationService(home)
    service.start()
    try:
        job = service.scheduler.get_job('a' * 32)
        assert job and job.kwargs['revision'] == 'new'
    finally:
        service.close()


def test_stale_misfire_is_recorded_and_manual_run_keeps_future_date(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_DISABLE_NOTIFICATIONS', '1')
    home, project = tmp_path / 'home', str(tmp_path)
    spec = definition(trigger='date')
    spec['run_at'] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    spec['revision'] = 'old'
    Store(home).put('a' * 32, project, spec)
    service = AutomationService(home)
    service.start()
    try:
        deadline = time.monotonic() + 5
        while service.store.get('a' * 32)['state'] != 'missed' and time.monotonic() < deadline:
            time.sleep(.05)
        assert service.store.runs(project)[0]['status'] == 'missed'
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        task = service.dispatch('schedule', project, definition(trigger='date', run_at=future))['task']
        service.dispatch('schedule', project, {'action': 'run_now', 'task_id': task['id']})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            runs = service.store.runs(project, task['id'])
            if runs and runs[0]['status'] == 'completed':
                break
            time.sleep(.05)
        assert service.store.get(task['id'])['state'] == 'active'
        assert service.scheduler.get_job(task['id']).next_run_time is not None
    finally:
        service.close()


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows startup shortcut')
def test_login_startup_uses_native_shortcut_in_selected_profile(tmp_path, monkeypatch):
    from codepulse.automation.startup import set_startup
    monkeypatch.setenv('APPDATA', str(tmp_path / 'test-profile'))
    home = tmp_path / "state with ' quote"
    set_startup(True, home)
    shortcut = tmp_path / 'test-profile/Microsoft/Windows/Start Menu/Programs/Startup/CodePulseAutomation.lnk'
    assert shortcut.is_file() and shortcut.stat().st_size > 0
    set_startup(False, home)
    assert not shortcut.exists()


@pytest.mark.parametrize('scope', ['global', 'workspace'])
def test_agent_runs_in_real_subprocess_with_local_model_and_file_output(tmp_path, monkeypatch, scope):
    import yaml
    from codepulse import config_trust
    from codepulse.config import user_config_path
    from codepulse.model_scope import execution_source
    from codepulse.automation.runner import run_task
    monkeypatch.setenv('CODEPULSE_DISABLE_NOTIFICATIONS', '1')
    # httpx 通过注册表拿到 Windows 系统代理，但不读注册表里的 127.* 绕过列表
    # （只认 NO_PROXY 环境变量）；开着系统代理的机器上，发往本地测试服务器的
    # 请求会被代理以 502 拒掉。子进程继承本环境，两代进程都绕过代理。
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('no_proxy', '127.0.0.1,localhost')
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            if len(received) == 1:
                delta = {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'write-output', 'type': 'function',
                         'function': {'name': 'write', 'arguments': json.dumps({'path': 'report.txt', 'content': 'real scheduled output'})}}]}
                reason = 'tool_calls'
            elif len(received) == 2:
                delta = {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'verify-output', 'type': 'function',
                         'function': {'name': 'verify_task', 'arguments': json.dumps({'checks': [
                             {'kind': 'file_contains', 'path': 'report.txt', 'contains': 'real scheduled output'}]})}}]}
                reason = 'tool_calls'
            else:
                delta, reason = {'role': 'assistant', 'content': 'Saved report.txt successfully.'}, 'stop'
            chunk = {'id': 'test', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'local-test',
                     'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
            data = ('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    project = tmp_path / 'project'
    config = project / '.codepulse' / 'config.yaml'
    config.parent.mkdir(parents=True)
    raw = {'providers': [{'name': 'local', 'protocol': 'openai-compat', 'api_key': 'test-only',
            'model': 'local-test', 'base_url': f'http://127.0.0.1:{server.server_port}/v1', 'context_window': 128000,
            'max_retries': 0, 'timeout': 5}]}
    if scope == 'global':
        user_config_path().write_text(yaml.safe_dump(raw), encoding='utf-8')
        raw = {'providers': [{**raw['providers'][0], 'base_url': 'http://127.0.0.1:1/v1'}]}
    config.write_text(yaml.safe_dump(raw), encoding='utf-8')
    config_trust.remember_sections(None, project, raw, raw, {'providers'})
    spec = normalize_spec(definition(kind='agent'))
    spec['execution'] = {'permission_mode': 'acceptEdits', 'allowed_tools': ['write', 'read'],
                         'provider_name': 'local', 'provider_model': 'local-test',
                         **execution_source(SimpleNamespace(project=project, model_scope=scope))}
    store = Store(tmp_path / 'home')
    store.put('a' * 32, str(project), spec)
    try:
        run_task(str(store.home), 'a' * 32, False)
        result = store.runs(str(project))[0]
        assert result['status'] == 'completed', result
        assert (project / 'report.txt').read_text() == 'real scheduled output'
        assert 'Saved report' in result['result']
        assert len(received) == 3
    finally:
        server.shutdown()
        server.server_close()


def test_real_playwright_pages_inputs_downloads_and_screenshots(tmp_path):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip('Run python -m playwright install chromium for browser integration')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            if self.path == '/download':
                self.send_header('Content-Disposition', 'attachment; filename=report.txt')
                body = b'actual download'
            else:
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                body = b'''<title>Automation test</title><label>Name<input></label>
                <button onclick="document.querySelector('output').textContent=document.querySelector('input').value">Save</button>
                <output></output><a href='/download'>Download</a>'''
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    worker = BrowserWorker(tmp_path / 'state')
    project = str(tmp_path)
    try:
        result = worker.call(project, 'browser', {'action': 'open', 'url': f'http://127.0.0.1:{server.server_port}', 'headless': True})
        page_id = result['page_id']
        assert result['title'] == 'Automation test' and 'Save' in result['snapshot']
        worker.call(project, 'browser', {'action': 'fill', 'locator': {'by': 'label', 'value': 'Name'}, 'value': 'real input'})
        result = worker.call(project, 'browser', {'action': 'click', 'locator': {'by': 'role', 'role': 'button', 'value': 'Save'}})
        assert 'real input' in result['snapshot']
        scoped = worker.call(project, 'browser_snapshot', {
            'locator': {'by': 'role', 'role': 'button', 'value': 'Save'}, 'limit': 128})
        assert 'Save' in scoped['snapshot'] and 'Download' not in scoped['snapshot']
        first = worker.call(project, 'browser_snapshot', {'limit': 128})
        if first['next_offset'] is not None:
            rest = worker.call(project, 'browser_snapshot', {
                'offset': first['next_offset'], 'snapshot_id': first['snapshot_id']})
            assert first['snapshot'] + rest['snapshot'] == result['snapshot']
        for options in ({'full_page': True}, {'locator': {'by': 'role', 'role': 'button', 'value': 'Save'}}):
            shot = tmp_path / ('full.png' if 'full_page' in options else 'button.png')
            worker.call(project, 'browser', {'action': 'screenshot', 'path': str(shot), **options})
            assert shot.read_bytes().startswith(b'\x89PNG')
        target = tmp_path / 'shot.png'
        worker.call(project, 'browser', {'action': 'screenshot', 'path': str(target)})
        assert target.read_bytes().startswith(b'\x89PNG')
        with pytest.raises(ValueError, match='已存在'):
            worker.call(project, 'browser', {'action': 'screenshot', 'path': str(target)})
        target = tmp_path / 'download.txt'
        worker.call(project, 'browser', {'action': 'download', 'path': str(target), 'locator': {'by': 'text', 'value': 'Download'}})
        assert target.read_bytes() == b'actual download'
        with pytest.raises(ValueError):
            worker.call('other-project', 'browser_snapshot', {'page_id': page_id})
        from codepulse.automation.errors import AutomationPreconditionError
        with pytest.raises(AutomationPreconditionError, match='显示模式'):
            worker.call(project, 'browser', {'action': 'open', 'url': f'http://127.0.0.1:{server.server_port}', 'headless': False})
        worker.call(project, 'browser', {'action': 'close'})
        assert project not in worker.headless
        assert worker.call(project, 'browser', {'action': 'close'})['closed']
        reopened = worker.call(project, 'browser', {'action': 'open',
                               'url': f'http://127.0.0.1:{server.server_port}', 'headless': True})
        assert reopened['title'] == 'Automation test' and reopened['page_id'] != page_id
        # Exercise a browser closed outside the tool (the user closing its window).
        ctx_key = (project, 'interactive', 'default')
        worker.executor.submit(lambda: worker.contexts[ctx_key].browser.close()).result(timeout=10)
        assert not any(ctx_key in mapping for mapping in
                       (worker.contexts, worker.pages, worker.current, worker.headless))
        reopened = worker.call(project, 'browser', {'action': 'open',
                               'url': f'http://127.0.0.1:{server.server_port}', 'headless': True})
        assert reopened['title'] == 'Automation test'
    finally:
        worker.close()
        server.shutdown()
        server.server_close()


def test_detached_rpc_auth_single_owner_restart_and_real_date_trigger(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEPULSE_DISABLE_NOTIFICATIONS', '1')
    home = tmp_path / 'rpc'
    project = tmp_path / 'project'
    project.mkdir()
    try:
        first = ensure_service(home=home)
        assert ensure_service(home=home)['pid'] == first['pid']
        endpoint = json.loads((home / 'endpoint.json').read_text())
        invalid = Request(f'http://127.0.0.1:{endpoint["port"]}/rpc', data=b'{}')
        with pytest.raises(HTTPError) as denied:
            build_opener(ProxyHandler({})).open(invalid)
        assert denied.value.code == 403
        run_at = (datetime.now(timezone.utc) + timedelta(seconds=8)).isoformat()
        task = call('schedule', project, definition(trigger='date', run_at=run_at), home=home)['task']
        request('shutdown', project, home=home)
        time.sleep(.6)
        ensure_service(home=home)
        deadline = time.monotonic() + 15
        store = Store(home)
        while time.monotonic() < deadline:
            runs = store.runs(str(project.resolve()), task['id'])
            if runs and runs[0]['status'] == 'completed' and store.get(task['id'])['state'] == 'completed':
                break
            time.sleep(.1)
        assert runs[0]['result'] == '验证调度'
        assert store.get(task['id'])['state'] == 'completed'
    finally:
        try:
            request('shutdown', project, home=home, timeout=2)
        except Exception:
            pass


def test_unattended_run_excludes_project_skills_outside_the_trust_gate(tmp_path, monkeypatch):
    """无人值守跑不了确认流程：未信任的项目级 Skill 直接排除，正文不进系统提示。

    与交互两端「确认后才进目录」保持同一边界（见 skills/trust.py）：定时任务里
    克隆来的仓库不能靠"反正没人看"把正文塞进模型上下文。
    """
    from codepulse.automation.runner import execute_agent
    from codepulse.config import project_config_path
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.model_scope import execution_source
    from codepulse.skills import SkillSource, parse_skill_dir
    from codepulse.skills import trust as skill_trust

    project = tmp_path / 'project'
    project.mkdir()
    _save_offline_model(project, project_config_path(project), 'https://offline.invalid/v1')
    skill_dir = project / '.codepulse' / 'skills' / 'deploy'
    skill_dir.mkdir(parents=True)
    (skill_dir / 'SKILL.md').write_text(
        '---\nname: deploy\ndescription: 部署到预发环境\n---\nUNTRUSTED_MARKER_BODY\n', encoding='utf-8')

    host = SimpleNamespace(project=project, model_scope='workspace')
    source = execution_source(host)
    policy = AutomationService._execution_policy({**source, 'provider_name': 'same',
                                                 'provider_model': 'same-model', 'allowed_tools': ['read']})
    store = Store(tmp_path / 'automation')
    store.put('a' * 32, str(project), definition(kind='agent', execution=policy))

    seen = {}

    class Provider:
        name = model = 'offline'
        context_window = 100_000

        async def stream(self, conversation, system='', tools=None):
            seen['system'] = system
            yield TextDelta('完成')
            yield StreamEnd()

    monkeypatch.setattr('codepulse.llm.new_provider', lambda config: Provider())

    def run_once():
        task = Store(store.home).get('a' * 32)
        asyncio.run(execute_agent(store.home, 'a' * 32, store.begin(task)))

    run_once()
    assert 'deploy' not in seen['system']

    parsed = parse_skill_dir(skill_dir, SkillSource.PROJECT)
    skill_trust.remember_trust(None, str(project.resolve()), 'deploy',
                               skill_trust.skill_fingerprint(parsed))
    run_once()
    assert 'deploy' in seen['system']


def test_ensure_service_upgrades_pre_windowless_daemon(tmp_path, monkeypatch):
    from codepulse.automation import client

    home = tmp_path / 'upgrade'
    calls = []
    alive = [True]

    def fake_request(method, project, arguments=None, *, home=None, timeout=60):
        calls.append(method)
        if method == 'health':
            if alive[0]:
                return {'status': 'ok', 'pid': 999, 'scheduler_running': True}
            raise client.AutomationUnavailable('stopped')
        if method == 'shutdown':
            alive[0] = False
            return {'status': 'ok'}
        raise AssertionError(method)

    spawned = []
    monkeypatch.setattr(client, 'request', fake_request)
    monkeypatch.setattr(client, 'detach', lambda cmd, **_kw: spawned.append(cmd))

    def fake_request_after(method, project, arguments=None, *, home=None, timeout=60):
        if spawned and method == 'health':
            return {'status': 'ok', 'pid': 1000, 'scheduler_running': True, 'windowless_spawn': True}
        return fake_request(method, project, arguments, home=home, timeout=timeout)

    monkeypatch.setattr(client, 'request', fake_request_after)
    result = ensure_service(home=home)
    assert result['pid'] == 1000
    assert result['windowless_spawn'] is True
    assert 'shutdown' in calls
    assert len(spawned) == 1


def test_automation_passes_leveled_config_to_summary_and_binds_frozen_tool_configs(tmp_path, monkeypatch):
    from codepulse.automation.runner import execute_agent
    from codepulse.automation.store import Store

    project = tmp_path / 'proj'
    project.mkdir()
    user_cfg = tmp_path / 'users' / 'u1' / 'config.yaml'
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(
        'providers:\n'
        '  - use: dashscope\n    api_key: k\n    model: qwen3.6-flash\n',
        encoding='utf-8',
    )
    store = Store(tmp_path / 'home')
    task_id = 'b' * 32
    spec = definition(kind='agent')
    spec['name'] = 'reasoning-task'
    spec['prompt'] = 'Summarize status'
    spec['execution'] = {
        'provider_name': 'dashscope',
        'provider_model': 'qwen3.6-flash',
        'reasoning_level': 'high',
        'model_scope': 'global',
        'model_config_path': str(user_cfg.resolve()),
        'permission_mode': 'default',
        'allowed_tools': ['read', 'deliver'],
    }
    store.put(task_id, str(project), spec)
    seen = {}

    from codepulse.llm import StreamEnd, TextDelta

    class DummyProvider:
        name = 'dashscope'
        model = 'qwen3.6-flash'
        context_window = 1_000_000
        capabilities = frozenset({'tool_use', 'vision'})

        async def stream(self, request):
            yield TextDelta('done')
            yield StreamEnd(stop_reason='stop')

    def fake_summary_provider_for(cfg):
        seen['summary_cfg'] = cfg
        return DummyProvider()

    orig_agent = __import__('codepulse.agent', fromlist=['Agent']).Agent

    class SpyAgent(orig_agent):
        def __init__(self, provider, registry, *args, **kwargs):
            seen['registry'] = registry
            super().__init__(provider, registry, *args, **kwargs)

    monkeypatch.setattr('codepulse.llm.new_provider', lambda cfg: DummyProvider())
    monkeypatch.setattr('codepulse.llm.summary_provider_for', fake_summary_provider_for)
    monkeypatch.setattr('codepulse.agent.Agent', SpyAgent)

    task = store.get(task_id)
    asyncio.run(execute_agent(store.home, task_id, store.begin(task)))

    from codepulse.reasoning import effective_reasoning_level
    assert effective_reasoning_level(seen['summary_cfg']) == 'high'
    reg = seen['registry']
    assert reg.get('review_ui').config_path == str(user_cfg.resolve())
    assert reg.get('generate_image').user_config == str(user_cfg.resolve())
    assert reg.get('generate_video').user_config == str(user_cfg.resolve())


def test_legacy_callback_cannot_claim_edited_task(tmp_path):
    from codepulse.automation.runner import run_task

    store = Store(tmp_path)
    task_id = "b" * 32
    spec = definition(trigger="date", run_at="2026-10-01T00:00:00Z", notifications="none")
    store.put(task_id, "project", spec)
    stale = store.get(task_id)
    store.put(task_id, "project", dict(spec, run_at="2026-11-01T00:00:00Z"))
    assert store.begin(stale, scheduled=True) is None
    store.put(task_id, "project", dict(spec, revision="new"))
    run_task(str(tmp_path), task_id, revision=None)
    assert not store.runs("project")


@pytest.mark.parametrize("phase", ["claimed", "finished", "completed", "paused", "paused_after_finish"])
def test_restart_never_replays_claimed_date_task(tmp_path, phase):
    store = Store(tmp_path)
    task_id = "d" * 32
    spec = definition(trigger="date", revision="v1", run_at="2026-10-01T00:00:00Z")
    store.put(task_id, "project", spec)
    task = store.get(task_id)
    manual = store.begin(task)
    store.finish(manual, "completed", "manual")
    store.recover_interrupted()
    assert store.get(task_id)["state"] == "active"
    run = store.begin(task, scheduled=True)
    assert run and not store.begin(task, scheduled=True)
    if phase == "paused":
        store.state(task_id, "paused")
    elif phase != "claimed":
        store.finish(run, "completed", "ok")
    if phase == "completed":
        store.complete_once(task)
    if phase == "paused_after_finish":
        store.state(task_id, "paused")
        store.complete_once(task)
        assert store.get(task_id)["state"] == "completed"
    store = Store(tmp_path)
    store.recover_interrupted()
    assert store.get(task_id)["state"] == "completed"
    assert not store.begin(task, scheduled=True)
    runs = {row["id"]: row["status"] for row in store.runs("project")}
    assert runs[run] == ("interrupted" if phase in {"claimed", "paused"} else "completed")
    store.put(task_id, "project", dict(spec, revision="v2", run_at="2026-10-02T00:00:00Z"))
    store.recover_interrupted()
    assert store.begin(store.get(task_id), scheduled=True)


def test_service_reconciles_date_jobs_at_each_crash_boundary(tmp_path, monkeypatch):
    """Exercise real scheduler recovery while still inside the five-minute grace period."""
    monkeypatch.setenv("CODEPULSE_DISABLE_NOTIFICATIONS", "1")
    project = str(tmp_path)
    home = tmp_path / "recovery"
    store = Store(home)
    due = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    expected = {}
    for phase, letter in enumerate("abcd"):
        task_id = letter * 32
        store.put(task_id, project, definition(trigger="date", revision="v1", run_at=due))
        task = store.get(task_id)
        expected[task_id] = "interrupted" if phase == 1 else "completed"
        if phase > 0:
            run_id = store.begin(task, scheduled=True)
        if phase > 1:
            store.finish(run_id, "completed", "done")
        if phase > 2:
            store.complete_once(task)
    for _ in range(2):
        service = AutomationService(home)
        service.start()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and store.get("a" * 32)["state"] == "active":
                time.sleep(0.05)
            for task_id, status in expected.items():
                assert store.get(task_id)["state"] == "completed"
                assert service.scheduler.get_job(task_id) is None
                assert [run["status"] for run in store.runs(project, task_id)] == [status]
        finally:
            service.close()
