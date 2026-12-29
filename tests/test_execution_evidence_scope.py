"""Unrelated successful operations must not discharge earlier obligations."""
import json

import pytest

from codepulse.llm import ToolCallComplete
from codepulse.tool import Result
from codepulse.verification import CompletionTracker, task_status


@pytest.fixture
def receipts(tmp_path):
    tracker = CompletionTracker(tmp_path)

    def add(name, args, data=None, *, error=''):
        key = str(tracker.position + 1)
        tracker.observe(
            ToolCallComplete(key, name, args),
            Result(json.dumps(data or {}), bool(error), error or 'ok'),
            read_only=name in {'web_search', 'web_fetch', 'git_status', 'git_log', 'git_diff', 'verify_task'},
        )
        return key

    return tracker, add


def confirm(add, key):
    add('verify_task', {}, {'status': 'passed', 'checks': [
        {'kind': 'tool_result', 'passed': True, 'evidence': {'tool_id': key, 'scope': 'command_output'}},
    ]})


@pytest.mark.parametrize('cmd,skipped,passing', [
    ('mvn test', 'Tests run: 8, Failures: 0, Errors: 0, Skipped: 8',
     'Tests run: 8, Failures: 0, Errors: 0, Skipped: 7'),
    ('python -m unittest', 'Ran 2 tests in 0.01s\nOK (skipped=2)', 'Ran 2 tests in 0.01s\nOK (skipped=1)'),
    ('pytest', '8 skipped in 0.5s', '1 passed, 7 skipped in 0.5s'),
])
def test_all_skipped_cannot_discharge_test_obligation(receipts, cmd, skipped, passing):
    t, add = receipts
    fail = add('run', {'command': cmd}, {'exit_code': 1}, error='nonzero_exit')
    skip = add('run', {'command': cmd}, {'exit_code': 0, 'stdout': skipped})
    confirm(add, skip)
    report = t.assessment()
    assert task_status(report) == 'partial'
    assert [op['tool_id'] for op in report['failed_operations']] == [fail]
    assert [op['tool_id'] for op in report['unverified_operations']] == [skip]
    add('run', {'command': cmd}, {'exit_code': 0, 'stdout': passing})
    assert task_status(t.assessment()) == 'completed'


@pytest.mark.parametrize('cmd,cwd,covered', [
    ('pytest -q', '.', {'api', 'other'}),
    ('pytest -q', 'api', {'api'}),
    ('pytest api/tests/test_logging.py', '.', set()),
    ('pytest -k login', '.', set()),
    ('npm test', 'client', {'client'}),
])
def test_suite_scope_is_bounded_by_language_directory_and_filters(receipts, cmd, cwd, covered):
    t, add = receipts
    paths = {'api': 'api/logging.py', 'other': 'other/utils.py', 'client': 'client/checkout.ts'}
    ids = {add('edit', {'path': path}): name for name, path in paths.items()}
    test = add('run', {'command': cmd}, {'cwd': cwd, 'exit_code': 0, 'stdout': '1 passed'})
    confirm(add, test)
    assert {ids[op['tool_id']] for op in t.assessment()['unverified_operations']} == paths.keys() - covered


def test_explicit_url_failure_survives_unrelated_success_in_either_order(receipts):
    t, add = receipts
    add('web_search', {'query': 'something else'})
    b = {'url': 'https://example.org/b'}
    bad = add('web_fetch', b, error='network_timeout')
    add('web_fetch', {'url': 'https://example.org/a'})
    assert [op['tool_id'] for op in t.assessment()['failed_operations']] == [bad]
    add('web_fetch', b)
    assert task_status(t.assessment()) == 'completed'


def test_git_checks_require_same_repo_and_commit(receipts):
    t, add = receipts
    add('git_stage', {'path': 'api', 'paths': ['file']})
    add('git_commit', {'path': 'api'}, {'commit': 'abc123'})
    add('git_status', {'path': 'client'}, {'head': 'abc123'})
    add('git_diff', {'path': 'api'})
    add('git_log', {'path': 'api'}, {'commits': [{'hash': 'def456'}]})
    assert len(t.assessment()['unverified_operations']) == 2
    add('git_status', {'path': 'api'}, {'head': 'abc123'})
    assert t.assessment()['status'] == 'completed'


@pytest.mark.parametrize('cmd', ['python build.py', 'git status', 'pytest -q'])
def test_command_recovery_is_local_to_cwd(receipts, cmd):
    t, add = receipts
    bad = add('run', {'command': cmd}, {'cwd': 'api', 'exit_code': 1}, error='nonzero_exit')
    for cwd in ('client', './api'):
        key = add('run', {'command': cmd}, {'cwd': cwd, 'exit_code': 0, 'stdout': '1 passed'})
        confirm(add, key)
        failed = t.assessment()['failed_operations']
        assert [op['tool_id'] for op in failed] == ([bad] if cwd == 'client' else [])


def test_four_test_receipt_states_and_go_recursive_suite_scope(receipts):
    from codepulse.verification import _test_receipt_info

    assert _test_receipt_info('Tests run: 8, Failures: 0, Errors: 0, Skipped: 0')['test_state'] == 'passed'
    assert _test_receipt_info('Tests run: 8, Failures: 0, Errors: 0, Skipped: 3')['test_state'] == 'partial_skipped'
    assert _test_receipt_info('Tests run: 8, Failures: 0, Errors: 0, Skipped: 8')['test_state'] == 'all_skipped'
    assert _test_receipt_info('Tests run: 8, Failures: 1, Errors: 0, Skipped: 0')['test_state'] == 'failed'
    assert _test_receipt_info('Ran 3 tests in 0.01s\n\nFAILED (failures=1)')['test_state'] == 'failed'
    assert _test_receipt_info('Ran 3 tests in 0.01s\n\nOK (skipped=3)')['test_state'] == 'all_skipped'
    assert _test_receipt_info('Ran 3 tests in 0.01s\n\nOK (skipped=1)')['test_state'] == 'partial_skipped'
    assert _test_receipt_info('test result: ok. 0 passed; 0 failed; 4 ignored; 0 measured')['test_state'] == 'all_skipped'
    assert _test_receipt_info('test result: ok. 2 passed; 0 failed; 1 ignored; 0 measured')['test_state'] == 'partial_skipped'
    assert _test_receipt_info('? example.com/pkg [no test files]')['test_state'] == 'all_skipped'
    assert _test_receipt_info('2 passed, 0 skipped in 0.1s')['test_state'] == 'passed'
    assert _test_receipt_info('2 passed, 1 skipped in 0.1s')['test_state'] == 'partial_skipped'
    assert _test_receipt_info('== 1 passed, 0 failed, 0 errors in 0.1s ==')['test_state'] == 'passed'
    assert _test_receipt_info('== 1 passed, 0 failed, 0 errors, 2 skipped in 0.1s ==')['test_state'] == 'partial_skipped'

    t, add = receipts
    go_file = add('edit', {'path': 'pkg/server.go'})
    partial = add('run', {'command': 'go test ./pkg/auth'}, {'cwd': '.', 'exit_code': 0, 'stdout': '1 passed'})
    confirm(add, partial)
    assert [op['tool_id'] for op in t.assessment()['unverified_operations']] == [go_file]

    full = add('run', {'command': 'go test ./...'}, {'cwd': '.', 'exit_code': 0, 'stdout': '1 passed, 2 skipped'})
    confirm(add, full)
    report = t.assessment()
    assert task_status(report) == 'completed'
    assert any('部分测试被跳过' in item for item in report['not_checked'])


def test_git_commit_prefix_match_root_resolution_and_stage_isolation(receipts, tmp_path):
    t, add = receipts
    repo_root = str((tmp_path / 'api').resolve())
    bad_stage = add('git_stage', {'path': 'api', 'paths': ['a.py']}, error='git_error')
    add('git_stage', {'path': 'api', 'paths': ['b.py']}, {'status': {'root': repo_root}})
    assert [op['tool_id'] for op in t.assessment()['failed_operations']] == [bad_stage]

    add('git_stage', {'path': 'api', 'paths': ['./a.py']}, {'status': {'root': repo_root}})
    add('git_commit', {'path': 'api/sub'}, {'commit': 'abc1234', 'status': {'root': repo_root}})
    # Different repo with same short hash must not verify commit in api.
    add('git_log', {'path': 'client'}, {'root': str((tmp_path / 'client').resolve()),
                                         'commits': [{'hash': 'abc1234deadbeef0000'}]})
    assert len(t.assessment()['unverified_operations']) == 3

    add('git_log', {'path': 'api/sub'}, {'root': repo_root, 'commits': [{'hash': 'abc1234deadbeef0000'}]})
    assert t.assessment()['status'] == 'completed'


def test_command_recovery_isolates_shell_and_env(receipts):
    t, add = receipts
    bad = add('run', {'command': 'python build.py', 'shell': 'cmd', 'env': {'MODE': 'prod'}},
              {'cwd': 'api', 'exit_code': 1, 'shell': 'cmd', 'env': {'MODE': 'prod'}}, error='nonzero_exit')
    add('run', {'command': 'python build.py', 'shell': 'powershell', 'env': {'MODE': 'prod'}},
        {'cwd': 'api', 'exit_code': 0, 'shell': 'powershell', 'env': {'MODE': 'prod'}})
    add('run', {'command': 'python build.py', 'shell': 'cmd', 'env': {'MODE': 'dev'}},
        {'cwd': 'api', 'exit_code': 0, 'shell': 'cmd', 'env': {'MODE': 'dev'}})
    assert [op['tool_id'] for op in t.assessment()['failed_operations']] == [bad]

    add('run', {'command': 'python build.py', 'shell': 'cmd', 'env': {'MODE': 'prod'}},
        {'cwd': 'api', 'exit_code': 0, 'shell': 'cmd', 'env': {'MODE': 'prod'}})
    assert t.assessment()['failed_operations'] == []


def test_encoding_fix_requires_same_environment_and_direct_verification(receipts):
    t, add = receipts
    cmd = {'command': 'python check.py', 'env': {'MODE': 'private-value'}}
    bad = add('run', cmd, {'stderr': 'UnicodeEncodeError: gbk'}, error='nonzero_exit')
    other = add('run', {**cmd, 'env': {'MODE': 'different', 'PYTHONIOENCODING': 'utf8'}})
    confirm(add, other)
    retry = add('run', {**cmd, 'env': {**cmd['env'], 'PYTHONIOENCODING': 'utf8'}})
    report = t.assessment()
    assert [op['tool_id'] for op in report['failed_operations']] == [bad]
    assert 'private-value' not in str(report)
    confirm(add, retry)
    assert t.assessment()['failed_operations'] == []


def test_encoding_change_cannot_clear_unrelated_failure(receipts):
    t, add = receipts
    cmd = {'command': 'python check.py'}
    bad = add('run', cmd, {'stderr': 'AssertionError'}, error='nonzero_exit')
    retry = add('run', {**cmd, 'env': {'PYTHONIOENCODING': 'utf8'}})
    confirm(add, retry)
    assert [op['tool_id'] for op in t.assessment()['failed_operations']] == [bad]
