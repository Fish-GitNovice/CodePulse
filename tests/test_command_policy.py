"""Routine work runs automatically within the selected permission mode."""
import asyncio
import json

import pytest
import yaml

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.shell_runtime import native_shell
from codepulse.tool import new_default_registry


@pytest.mark.parametrize('command', [
    'git status --short && git log -5 --oneline',
    'git diff --no-ext-diff --no-textconv --stat',
    'git ls-files --cached --others --exclude-standard',
    'git rev-parse --show-toplevel',
    'git -C "." status --short',
    'python --version', 'node --version',
])
def test_routine_checks_need_no_approval(tmp_path, command):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    assert engine.check('run', {'command': command}).code == 'safe_command'


@pytest.mark.parametrize('command', [
    'python -m pytest -q tests', 'pytest -q', '.venv/Scripts/python.exe -m pytest tests',
    'npm run build', 'npm test -- --runInBand', 'pnpm run typecheck', 'yarn lint',
    'ruff check src', 'git status && npm run build',
])
def test_project_tasks_use_explicit_trust_mode(tmp_path, command):
    from codepulse.permission.task_trust import trust_tasks

    user_dir = tmp_path / 'user'
    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    assert engine.check('run', {'command': command}).effect == 'ask'
    engine.set_mode('acceptEdits')
    # Untrusted repositories must never auto-run repo-controlled tasks.
    assert engine.check('run', {'command': command}).code == 'untrusted_project_task'
    trust_tasks(tmp_path, user_dir)
    assert engine.check('run', {'command': command}).code == 'project_command'
    # Modifying an execution config invalidates trust and forces confirmation.
    (tmp_path / 'pyproject.toml').write_text('[tool.pytest.ini_options]\n', encoding='utf-8')
    assert engine.check('run', {'command': command}).code == 'untrusted_project_task'


@pytest.mark.parametrize('command', [
    'git status && echo changed', 'git status && npm publish',
    'git status; npm publish', 'git status | sh', 'git status > out.txt',
    'git status\nnpm publish', 'git status & npm publish',
    'git status $(touch out)', 'git status %INJECTED%',
    'git -c alias.status=anything status', 'git -C .. status',
    'git diff', 'Git Diff', 'git log --exec=anything',
    'npm install', 'npm audit fix', 'npm run deploy', 'npm run build --prefix ..',
    'python -c "print(1)"', 'pytest --basetemp=../data', 'pytest ../outside',
    'pytest --override-ini=anything', 'ruff check --fix src',
    '../bin/python.exe -m pytest', 'other/python.exe -m pytest',
])
def test_unknown_or_sensitive_commands_still_require_approval(tmp_path, command):
    engine = PermissionEngine(tmp_path, 'acceptEdits', user_dir=tmp_path / 'user')
    assert engine.check('run', {'command': command}).effect == 'ask'


def test_explicit_denial_applies_to_every_segment_and_shell(tmp_path):
    folder = tmp_path / '.codepulse'
    folder.mkdir()
    (folder / 'permissions.yaml').write_text(yaml.safe_dump({'rules': [
        {'rule': 'run(npm run build)', 'effect': 'deny'},
    ]}), encoding='utf-8')
    engine = PermissionEngine(tmp_path, 'acceptEdits', user_dir=tmp_path / 'user')
    for shell in ('cmd', 'powershell', 'sh'):
        result = engine.check('run', {'command': 'git status && npm run build', 'shell': shell})
        assert result.effect == 'deny'


def test_command_grants_are_scoped_to_interpreter(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    args = {'command': 'echo hello'}
    other_shell = 'powershell' if native_shell() != 'powershell' else 'sh'
    engine.allow_for_session('run', args)
    assert engine.check('run', {**args, 'shell': native_shell()}).allowed
    assert engine.check('run', {**args, 'shell': other_shell}).effect == 'ask'
    engine.allow_always('run', {**args, 'shell': other_shell})
    fresh = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    assert fresh.check('run', {**args, 'shell': other_shell}).allowed
    assert fresh.check('run', args).effect == 'ask'


def test_exact_grant_covers_the_whole_chained_command(tmp_path):
    """确认面板的「始终允许」存的是整串精确规则，链式命令下次必须直接放行。"""
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    args = {'command': 'python -m pytest -q && echo done'}
    assert engine.check('run', args).effect == 'ask'
    engine.allow_always('run', args)
    fresh = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    assert fresh.check('run', args).allowed
    # 整串授权不能外溢：同一前缀接别的命令仍要询问。
    assert fresh.check('run', {'command': 'python -m pytest -q && echo other'}).effect == 'ask'
    assert fresh.check('run', {'command': 'python -m pytest -q'}).effect == 'ask'


def test_plan_and_hard_denials_still_win(tmp_path):
    engine = PermissionEngine(tmp_path, 'plan', user_dir=tmp_path / 'user')
    assert engine.check('run', {'command': 'python --version'}).code == 'plan_mode_blocked'
    engine.set_mode('acceptEdits')
    assert engine.check('run', {'command': 'rm -rf /'}).code == 'dangerous_command'
    assert engine.check('run', {'command': 'pwd', 'shell': 'unknown'}).code == 'invalid_arguments'


def test_agent_executes_routine_command_and_continues_without_prompt(tmp_path):
    class Provider:
        name = model = 'offline'
        context_window = 128_000

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                # Approval/continuation is the contract here; shell startup may
                # include the user's Windows cmd AutoRun environment hook.
                yield ToolCallComplete('version', 'run', {'command': 'python --version', 'timeout': 30})
                yield StreamEnd('tool_calls')
            else:
                yield TextDelta('检查完成')
                yield StreamEnd()

    async def unexpected_prompt(_request):
        pytest.fail('routine command unexpectedly asked for approval')

    provider = Provider()
    conv = Conversation()
    conv.add_user('检查运行环境')
    agent = Agent(provider, new_default_registry(tmp_path), permission_prompt=unexpected_prompt,
                  permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / 'user'))

    async def exercise():
        return [event async for event in agent.run(conv)]

    events = asyncio.run(exercise())
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert len(results) == 1 and not results[0].is_error
    assert 'Python' in json.loads(results[0].content)['stdout']
    assert conv.history[-1].content == '检查完成'
