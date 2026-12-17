import json

import pytest

from codepulse.execution import mutation_uncertain, result_status
from codepulse.failure_visibility import QUIET_FAILURE_CODES, failure_state, is_visible_failure
from codepulse.llm import Message, ToolResultBlock
from codepulse.sessions import _message_from_dict, _message_to_dict
from codepulse.tool import Result


@pytest.mark.parametrize('code', sorted(QUIET_FAILURE_CODES))
def test_quiet_results_do_not_change_model_errors_or_recovery(code):
    result = Result('diagnostic output', True, code)
    payload = json.loads(result.to_content())
    assert payload == {'content': result.content, 'code': code, 'is_error': True}
    status = result_status(result)
    assert failure_state(True, code, 'failed') == 'notice'
    assert failure_state(True, code, 'uncertain') == 'uncertain'
    assert not is_visible_failure(code)
    assert result.is_error
    assert mutation_uncertain(result) == (status == 'uncertain')


@pytest.mark.parametrize('code', [
    '', 'ok', 'unrecognized_new_error', 'invalid_arguments', 'unknown_tool',
    'invalid_tool_schema', 'permission_denied', 'rule', 'tool_filtered',
    'path_outside_project', 'plan_mode_blocked', 'shell_unavailable',
    'shell_start_error', 'process_protected', 'automation_precondition',
    'automation_error', 'execution_error', 'timeout', 'recovery_required',
])
def test_unrecognized_precondition_and_uncertain_errors_remain_visible(code):
    assert is_visible_failure(code)
    assert failure_state(True, code, 'failed') == 'failed'
    assert failure_state(True, code, 'uncertain') == 'uncertain'
    assert failure_state(False, code) == 'end'


def test_nonzero_exit_remains_uncertain_for_mutation_recovery():
    result = Result('{"exit_code":3}', True, 'nonzero_exit')
    assert mutation_uncertain(result) and result_status(result) == 'uncertain'
    assert failure_state(True, result.code, result_status(result)) == 'uncertain'
    assert not mutation_uncertain(Result('denied', True, 'automation_precondition'))


@pytest.mark.parametrize('status', ['failed', 'uncertain', 'completed', ''])
def test_execution_status_round_trips_without_changing_result_content(status):
    original = Result('TargetClosedError：操作未确认成功', True, 'automation_error')
    block = ToolResultBlock('call', original.to_content(), True, execution_status=status)
    message = Message('user', '', tool_results=[block])
    saved = _message_to_dict(message)
    restored = _message_from_dict(saved).tool_results[0]
    assert restored == block
    assert restored.content == original.to_content() and restored.is_error
    assert ('execution_status' in saved['tool_results'][0]) == bool(status)


def test_tui_uses_quiet_body_but_retains_stderr_and_exit_code():
    from codepulse.tui.view import FAINT, tool_result_summary
    result = Result(json.dumps({'stdout': '2 failed', 'stderr': 'assertion failed', 'exit_code': 3}),
                    True, 'nonzero_exit')
    text = tool_result_summary(result)
    assert '2 failed' in text.plain and 'assertion failed' in text.plain
    assert 'exit 3' in text.plain and text.style == FAINT
    assert result.is_error


@pytest.mark.parametrize('code,status,same_args,success,recovered', [
    ('file_not_found', 'failed', True, True, True),
    ('file_not_found', 'failed', False, True, False),
    ('file_not_found', 'failed', True, False, False),
    ('file_not_found', 'uncertain', True, True, False),
    ('file_not_found', '', True, True, False),
    ('permission_denied', 'failed', True, True, False),
    ('nonzero_exit', 'uncertain', True, True, False),
    ('new_error', 'failed', True, True, False),
])
def test_only_confirmed_ordinary_failures_with_an_exact_successful_retry_are_hidden(code, status, same_args, success, recovered):
    from types import SimpleNamespace
    from codepulse.failure_visibility import recovered_tool_failures
    first = SimpleNamespace(tool_id='first', name='read_file', arguments={'path': 'a.txt'},
                            result=Result('diagnostic', True, code), execution_status=status)
    second = SimpleNamespace(tool_id='second', name='read',
                             arguments={'path': 'a.txt' if same_args else 'b.txt'},
                             result=Result('content') if success else None, execution_status='completed')
    assert recovered_tool_failures([first, second]) == ({'first'} if recovered else set())
    assert recovered_tool_failures([second, first]) == set()
    assert first.result.is_error and first.execution_status == status


def test_discovery_timeout_folds_while_exact_nonzero_run_rerun_is_resolved_for_summary():
    from types import SimpleNamespace
    from codepulse.failure_visibility import failure_presentation, resolved_nonzero_run_retries

    assert failure_presentation('find', 'timeout', 'failed') == 'aggregate'
    assert failure_presentation('search', 'timeout', 'failed') == 'aggregate'
    assert failure_presentation('run', 'nonzero_exit', 'uncertain') == 'row'

    first = SimpleNamespace(tool_id='r1', name='run', arguments={'command': 'pytest'},
                            result=Result('{"exit_code":1}', True, 'nonzero_exit'), execution_status='uncertain')
    other_ok = SimpleNamespace(tool_id='r2', name='run', arguments={'command': 'git status'},
                               result=Result('{"exit_code":0}', False, 'ok'), execution_status='completed')
    same_ok = SimpleNamespace(tool_id='r3', name='run', arguments={'command': 'pytest'},
                              result=Result('{"exit_code":0}', False, 'ok'), execution_status='completed')
    assert resolved_nonzero_run_retries([first, other_ok]) == set()
    assert resolved_nonzero_run_retries([first, other_ok, same_ok]) == {'r1'}
    assert resolved_nonzero_run_retries([same_ok, first]) == set()


def test_read_only_search_misses_and_read_probes_fold_while_mutations_stay_visible():
    from codepulse.failure_visibility import failure_presentation

    for code in ('search_irrelevant', 'search_empty', 'timeout'):
        assert failure_state(True, code, 'failed', tool_name='web_search') == 'notice'
        assert failure_presentation('web_search', code, 'failed') == 'aggregate'
    assert failure_presentation('web_fetch', 'timeout', 'failed') == 'aggregate'
    for code in ('is_a_directory', 'decode_error', 'unsupported_format', 'empty_table'):
        assert failure_state(True, code, 'failed', tool_name='read') == 'notice'
        assert failure_presentation('read', code, 'failed') == 'aggregate'
    # 有副作用工具（写/改）或权限/规则拦截仍保持醒目报错行，绝不静默折叠。
    assert failure_state(True, 'is_a_directory', 'failed', tool_name='write') == 'failed'
    assert failure_presentation('write', 'is_a_directory', 'failed') == 'row'
    assert failure_state(True, 'decode_error', 'failed', tool_name='edit') == 'failed'
    assert failure_presentation('edit', 'decode_error', 'failed') == 'row'
    assert failure_presentation('web_search', 'permission_denied', 'failed') == 'row'
    # 只读工具参数笔误静默折叠，不向界面刷屏；写操作参数错误仍保留。
    assert failure_presentation('search', 'invalid_arguments', 'failed') == 'aggregate'
    assert failure_presentation('read', 'invalid_arguments', 'failed') == 'aggregate'
    assert failure_presentation('write', 'invalid_arguments', 'failed') == 'row'

