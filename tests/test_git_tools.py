"""Exercise actual Git repositories and a local bare remote, never the user's repository."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from codepulse.git_specs import GIT_TOOL_NAMES, GIT_READ_TOOLS
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry

pytestmark = pytest.mark.skipif(not shutil.which('git'), reason='Git unavailable')


def git(root, *args, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1')
    env.pop('GIT_DIR', None)
    env.pop('GIT_WORK_TREE', None)
    return subprocess.run([shutil.which('git'), '-C', str(root), *args], env=env,
                          capture_output=True, text=True, encoding='utf-8', check=check)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    config = tmp_path / 'test.gitconfig'
    config.write_text('[user]\n name = Test User\n email = test@example.invalid\n[commit]\n gpgsign = false\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(config))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    registry = new_default_registry(tmp_path)

    def call(name, args=None, *, ok=True):
        result = asyncio.run(registry.execute(name, args or {}, 210))
        assert result.is_error is not ok, (name, args, result)
        if result.is_error:
            return result
        return json.loads(result.content)
    return tmp_path, call, registry


def commit_file(root, call, name='文档 空格.txt', content='first\n', message='first commit'):
    (root / name).write_text(content, encoding='utf-8')
    call('git_stage', {'paths': [name]})
    return call('git_commit', {'message': message})


def test_real_lifecycle_and_staged_separation(workspace):
    root, call, registry = workspace
    assert set(GIT_TOOL_NAMES) <= set(registry.names())
    state = call('git_init')['status']
    assert state['branch'] == 'main' and not state['head']
    assert call('git_log') == {'commits': [], 'unborn': True}
    name = '文档 空格.txt'
    (root / name).write_text('one\n', encoding='utf-8')
    assert call('git_status')['untracked_count'] == 2  # includes isolated identity config
    call('git_stage', {'paths': [name]})
    assert call('git_status')['staged_count'] == 1
    call('git_unstage', {'paths': [name]})
    assert (root / name).read_text(encoding='utf-8') == 'one\n'
    assert call('git_status')['staged_count'] == 0
    call('git_stage', {'paths': [name]})
    (root / name).write_text('two\n', encoding='utf-8')
    assert '+one' in call('git_diff', {'staged': True})['patch']
    assert '+two' in call('git_diff')['patch']
    committed = call('git_commit', {'message': '中文提交\n\nonly staged content'})
    assert len(committed['commit']) == 40
    assert git(root, 'show', 'HEAD:' + name).stdout == 'one\n'
    assert committed['status']['unstaged_count'] == 1
    assert call('git_switch', {'name': 'main'}, ok=False).code == 'git_dirty_worktree'
    call('git_stage', {'paths': [name]})
    call('git_unstage', {'paths': [name]})
    assert (root / name).read_text(encoding='utf-8') == 'two\n'
    call('git_stage', {'paths': [name]})
    call('git_commit', {'message': 'second'})
    history = call('git_log')['commits']
    assert [item['subject'] for item in history] == ['second', '中文提交']
    call('git_branch', {'action': 'create', 'name': 'feature/中文'})
    call('git_switch', {'name': 'feature/中文'})
    assert call('git_status')['branch'] == 'feature/中文'
    assert any(b['current'] == '*' and b['name'] == 'feature/中文' for b in call('git_branches')['branches'])
    call('git_switch', {'name': 'main'})
    call('git_branch', {'action': 'delete', 'name': 'feature/中文'})
    assert call('git_commit', {'message': 'empty'}, ok=False).code == 'git_nothing_staged'


def test_real_remote_roundtrip_and_divergence(workspace):
    root, call, _registry = workspace
    source = root / 'source'
    call('git_init', {'path': str(source)})
    local = lambda name, args=None, **kw: call(name, {'path': str(source), **(args or {})}, **kw)
    commit_file(source, local)
    remote = root / 'remote.git'
    git(root, 'init', '--bare', '--initial-branch=main', str(remote))
    # 项目级 Git 工具只收网络 URL（2026-11-17 审计 P2-7：本地路径克隆会把沙箱
    # 外的仓库读进项目）。这里验证的是 push/fetch/pull 的状态计算，origin 由
    # 原生 git 直接配置；remote add 的 URL 校验在 validate_git 的单测里。
    git(source, 'remote', 'add', 'origin', str(remote))
    assert 'origin' in local('git_remotes')['remotes']
    pushed = local('git_push', {'set_upstream': True})
    assert pushed['status']['upstream'] == 'origin/main'
    clone = root / 'clone'
    git(root, 'clone', '--origin', 'origin', str(remote), str(clone))
    other = lambda name, args=None, **kw: call(name, {'path': str(clone), **(args or {})}, **kw)
    commit_file(clone, other, content='remote update\n', message='remote update')
    other('git_push')
    local('git_fetch')
    assert local('git_status')['behind'] == 1
    local('git_pull')
    assert (source / '文档 空格.txt').read_text(encoding='utf-8') == 'remote update\n'
    commit_file(source, local, 'local.txt', message='local diverges')
    head = local('git_status')['head']
    commit_file(clone, other, 'remote.txt', message='remote diverges')
    other('git_push')
    rejected = local('git_pull', ok=False)
    assert rejected.code == 'git_error'
    assert local('git_status')['head'] == head
    assert local('git_push', ok=False).code == 'git_error'
    assert (source / 'local.txt').exists()
    # file_exists 在执行期、连网之前抛出（目标目录非空）；URL 用 validate
    # 接受的 scp 形式，实际不会连出去。
    assert call('git_clone', {'path': str(clone), 'url': 'git@localhost:remote.git'}, ok=False).code == 'file_exists'
    local('git_remote', {'action': 'remove', 'name': 'origin'})
    assert not local('git_remotes')['remotes']


def test_literal_paths_deletion_rename_and_failure(workspace):
    root, call, _ = workspace
    call('git_init')
    commit_file(root, call, '[abc].txt')
    (root / 'a.txt').write_text('do not stage', encoding='utf-8')
    (root / '[abc].txt').write_text('literal\n', encoding='utf-8')
    call('git_stage', {'paths': ['[abc].txt']})
    assert [row['path'] for row in call('git_status')['files'] if row['index'] == 'M'] == ['[abc].txt']
    call('git_commit', {'message': 'literal glob'})
    git(root, 'mv', '[abc].txt', 'renamed.txt')
    row = next(row for row in call('git_status')['files'] if row['index'] == 'R')
    assert row['path'] == 'renamed.txt' and row['original_path'] == '[abc].txt'
    call('git_commit', {'message': 'rename'})
    (root / 'renamed.txt').unlink()
    call('git_stage', {'paths': ['renamed.txt']})
    assert call('git_status')['staged_count'] == 1
    call('git_commit', {'message': 'delete'})
    assert call('git_stage', {'paths': ['missing']}, ok=False).code == 'git_error'
    assert call('git_diff', {'ref': 'missing'}, ok=False).code == 'git_error'


@pytest.mark.parametrize('name,args,code', [
    ('git_stage', {'paths': ['../outside']}, 'path_outside_project'),
    ('git_stage', {'paths': ['.git/config']}, 'path_outside_project'),
    ('git_stage', {'paths': ['.GIT/config']}, 'path_outside_project'),
    ('git_stage', {'paths': []}, 'invalid_arguments'),
    ('git_stage', {'paths': [42]}, 'invalid_arguments'),
    ('git_push', {'force': True}, 'invalid_arguments'),
    ('git_switch', {'name': '--discard-changes'}, 'invalid_arguments'),
    ('git_clone', {'path': 'clone', 'url': 'ext::evil'}, 'invalid_arguments'),
    ('git_status', {'path': '..'}, 'path_outside_project'),
])
def test_no_option_injection_or_workspace_escape(workspace, name, args, code):
    _root, call, _registry = workspace
    call('git_init')
    assert call(name, args, ok=False).code == code


def test_permissions_and_exact_grants(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'home')
    for name in GIT_READ_TOOLS:
        assert engine.check(name, {}).allowed
    args = {'paths': ['a.txt']}
    assert engine.check('git_stage', args).effect == 'ask'
    engine.allow_for_session('git_stage', args)
    assert engine.check('git_stage', args).allowed
    assert engine.check('git_stage', {'paths': ['b.txt']}).effect == 'ask'
    engine.set_mode('plan')
    assert engine.check('git_stage', args).code == 'plan_mode_blocked'
    engine.set_mode('bypassPermissions')
    assert engine.check('git_push', {}).allowed
    assert engine.check('git_push', {'force': True}).effect == 'deny'


def test_git_approval_is_bound_to_effective_worktree_directory(tmp_path):
    from codepulse.tool.ctx import with_cwd
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'home')
    first, second = tmp_path / 'first', tmp_path / 'second'
    args = {'message': 'commit'}
    with with_cwd(str(first)):
        engine.allow_for_session('git_commit', args)
        assert engine.check('git_commit', args).allowed
    with with_cwd(str(second)):
        decision = engine.check('git_commit', args)
        assert decision.effect == 'ask'
        assert str(second) in json.loads(engine.request('git_commit', args, decision).content.split('\n', 1)[1])['path']


def test_agent_can_commit_after_a_definite_precondition_failure(workspace):
    from codepulse.agent import PlanMode
    from codepulse.conversation import Conversation
    from codepulse.llm import ToolCallComplete
    from test_execution_reliability import Provider, make_agent
    root, call, _ = workspace
    call('git_init')
    (root / 'agent.txt').write_text('from actual agent tool pipeline\n', encoding='utf-8')
    agent = make_agent(root, Provider([]))
    conv = Conversation()
    conv.add_user('提交 agent.txt')

    async def execute():
        commit = {'message': 'agent commit'}
        first = await agent._execute_call(ToolCallComplete('empty', 'git_commit', commit), PlanMode.NORMAL, conv)
        assert first.code == 'git_nothing_staged'
        staged = await agent._execute_call(ToolCallComplete('stage', 'git_stage', {'paths': ['agent.txt']}), PlanMode.NORMAL, conv)
        assert not staged.is_error, staged
        result = await agent._execute_call(ToolCallComplete('commit', 'git_commit', commit), PlanMode.NORMAL, conv)
        assert not result.is_error, result
    asyncio.run(execute())
    assert git(root, 'show', 'HEAD:agent.txt').stdout == 'from actual agent tool pipeline\n'


def test_readers_disable_external_diff_and_hooks(workspace):
    root, call, _ = workspace
    call('git_init')
    commit_file(root, call)
    marker = root / 'external-ran'
    git(root, 'config', 'diff.external', f'echo unsafe > "{marker}"')
    (root / '文档 空格.txt').write_text('changed\n', encoding='utf-8')
    assert '+changed' in call('git_diff')['patch']
    assert not marker.exists()


def test_missing_identity_and_rejected_hook_are_real_failures(workspace, monkeypatch):
    root, call, _ = workspace
    call('git_init')
    git(root, 'config', 'user.useConfigOnly', 'true')
    config = root / 'test.gitconfig'
    config.write_text('[commit]\n gpgsign = false\n', encoding='utf-8')
    (root / 'test.txt').write_text('preserve me', encoding='utf-8')
    call('git_stage', {'paths': ['test.txt']})
    assert call('git_commit', {'message': 'without identity'}, ok=False).code == 'git_error'
    assert not call('git_status')['head']
    git(root, 'config', 'user.name', 'Local Test')
    git(root, 'config', 'user.email', 'local@example.invalid')
    hook = root / '.git' / 'hooks' / 'pre-commit'
    hook.write_text('#!/bin/sh\necho rejected-by-test-hook >&2\nexit 1\n', encoding='utf-8', newline='\n')
    hook.chmod(0o755)
    rejected = call('git_commit', {'message': 'must reject'}, ok=False)
    assert 'rejected-by-test-hook' in rejected.content
    assert call('git_status')['staged_count'] == 1
    assert (root / 'test.txt').read_text(encoding='utf-8') == 'preserve me'


@pytest.mark.parametrize('rule,tool,args', [
    ('run(git push *)', 'git_push', {}),
    ('run(git add *)', 'git_stage', {'paths': ['a.txt']}),
    ('git_push', 'git_push', {}),
    ('git_status', 'git_status', {}),
])
def test_existing_deny_rules_cover_git_tools(tmp_path, rule, tool, args):
    import yaml
    user = tmp_path / 'home'
    user.mkdir()
    (user / 'permissions.yaml').write_text(yaml.safe_dump({'rules': [{'rule': rule, 'effect': 'deny'}]}), encoding='utf-8')
    engine = PermissionEngine(tmp_path, 'bypassPermissions', user_dir=user)
    assert engine.check(tool, args).effect == 'deny'


def test_timeout_is_failure_and_output_remains_valid_json(workspace, monkeypatch):
    from codepulse.git_runtime import GitRepository
    from codepulse.process_runtime import ProcessResult
    root, call, _ = workspace
    call('git_init')
    original = GitRepository.call

    async def timeout(self, target, *args, **kwargs):
        if args[0] == 'add':
            return ProcessResult(b'', b'partial', None, True, False, False, False, False)
        return await original(self, target, *args, **kwargs)

    monkeypatch.setattr(GitRepository, 'call', timeout)
    failed = call('git_stage', {'paths': ['test.gitconfig']}, ok=False)
    assert failed.code == 'timeout'
    assert json.loads(failed.content)['cleanup_complete'] is False


def test_discard_only_runs_while_the_repository_is_empty(workspace):
    from codepulse.git_runtime import GitError, GitRepository
    from codepulse.permission.sandbox import PathSandbox
    root, call, _registry = workspace
    service = GitRepository(root, PathSandbox(root))
    with pytest.raises(GitError) as missing:
        asyncio.run(service.discard('.'))
    assert missing.value.code == 'not_a_repository'

    call('git_init')
    (root / 'draft.txt').write_text('draft\n', encoding='utf-8')
    asyncio.run(service.discard('.'))
    assert not (root / '.git').exists()
    assert (root / 'draft.txt').read_text(encoding='utf-8') == 'draft\n'

    call('git_init')
    commit_file(root, call, name='draft.txt')
    with pytest.raises(GitError) as refused:
        asyncio.run(service.discard('.'))
    assert refused.value.code == 'git_has_commits'
    assert (root / '.git').is_dir()
    assert call('git_log')['commits'][0]['subject'] == 'first commit'
