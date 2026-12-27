"""Presentation policy only; error results and recovery rules stay unchanged."""

import json

from .toolnames import canonical_tool_name

QUIET_FAILURE_CODES = frozenset({
    'nonzero_exit',
    'match_count', 'file_not_found', 'not_a_file', 'file_exists',
    'size_limit', 'binary_file', 'unsupported_image', 'invalid_image',
    'read_error', 'document_read_error', 'search_error', 'search_temp_error', 'search_irrelevant',
    'search_empty', 'invalid_regex',
    'web_fetch_error', 'network_error', 'network_timeout', 'weather_data_unavailable',
    'location_not_found', 'search_configuration',
    'image_generation_not_configured', 'image_generation_config_error',
    'video_generation_not_configured', 'video_generation_config_error',
    'skill_budget_exceeded', 'tool_name_conflict', 'preview_timeout',
    # 用户插话导致的中止不是「这一步做错了」：按提示级别显示，失败样式留给真错误。
    'user_steering_interrupted',
    # 补充到达时还没轮到执行的步骤同理：它不是失败，是没做。
    'user_steering_pending',
})


# 只读、幂等、无副作用的调用：失败只说明"这一次没拿到"，不证明这件事做不到，
# 也不会留下半成品。同一个回合里往往已经用别的方式拿到了结果，逐条留痕的成本
# （每次问答拖三四行失败样式）远大于收益——展示上折成一行计数。
READ_ONLY_TRIALS = frozenset({
    'read', 'read_image', 'read_document_image', 'find', 'search',
    'web_search', 'web_fetch', 'get_weather', 'browser_snapshot',
    'task_executions', 'schedule_list',
})


def is_read_only_trial(tool_name: str) -> bool:
    return canonical_tool_name(tool_name) in READ_ONLY_TRIALS


def is_visible_failure(code: str) -> bool:
    """Whether an unresolved error needs the explicit failure style."""
    return code not in QUIET_FAILURE_CODES


def failure_presentation(tool_name: str, code: str, execution_status: str = '') -> str:
    """这条失败在界面上该去哪：``'aggregate'`` 折成计数，``'row'`` 逐条保留。

    只读尝试里的"普通失败"（来源不可达、文件不存在、搜索超时、策略拦截……）不单独占行；
    权限拒绝、规则拦截、以及任何有副作用、结果不确定的调用，仍旧逐条留在过程区——
    那些正是"以为改了其实没改"的来源。
    """
    if execution_status == 'uncertain' or not is_read_only_trial(tool_name):
        return 'row'
    return 'aggregate' if failure_state(True, code, execution_status, tool_name=tool_name) == 'notice' else 'row'


_READ_ONLY_TOOL_QUIET_CODES = {
    'find': frozenset({'timeout', 'search_error', 'file_not_found', 'tool_filtered', 'tool_budget_exceeded', 'invalid_arguments'}),
    'search': frozenset({'timeout', 'search_error', 'search_temp_error', 'file_not_found', 'tool_filtered', 'tool_budget_exceeded', 'invalid_arguments'}),
    'discover_tools': frozenset({'timeout', 'search_error', 'file_not_found', 'tool_filtered', 'tool_budget_exceeded', 'invalid_arguments'}),
    'web_search': frozenset({'timeout', 'search_irrelevant', 'search_empty', 'invalid_arguments'}),
    'web_fetch': frozenset({'timeout', 'invalid_arguments'}),
    'read': frozenset({
        'is_a_directory', 'decode_error', 'unsupported_format',
        'invalid_column', 'non_numeric_column', 'csv_parse_error', 'empty_table', 'invalid_arguments',
    }),
}


def failure_state(is_error: bool, code: str, execution_status: str = '', *, tool_name: str = '') -> str:
    """Unresolved errors stay visible; uncertainty takes precedence over styling."""
    if not is_error:
        return 'end'
    canonical = canonical_tool_name(tool_name)
    if code in _READ_ONLY_TOOL_QUIET_CODES.get(canonical, ()):
        return 'notice'  # Read-only trial has no uncertain external mutation.
    if execution_status == 'uncertain':
        return 'uncertain'
    if not is_visible_failure(code):
        return 'notice'
    return 'failed'


def _attempt_key(arguments) -> str:
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def resolved_nonzero_run_retries(attempts) -> set[str]:
    """Identify earlier nonzero-exit ``run`` attempts whose exact command later passed.

    Timeline rows stay visible so mutation boundaries remain auditable, while the
    turn-level disclosure drops the resolved alert once a clean re-run succeeds.
    """
    pending: dict[str, list[str]] = {}
    resolved: set[str] = set()
    for attempt in attempts:
        result = attempt.result
        if result is None or canonical_tool_name(attempt.name) != 'run':
            continue
        key = _attempt_key(attempt.arguments)
        if result.is_error:
            if result.code == 'nonzero_exit':
                pending.setdefault(key, []).append(attempt.tool_id)
        elif result.code == 'ok' and key in pending:
            resolved.update(pending.pop(key))
    return resolved


def recovered_tool_failures(attempts) -> set[str]:
    """Hide only confirmed, ordinary failures followed by the same successful call.

    Callers supply one user turn in chronological order. Matching is deliberately
    exact: another command/path, an approval failure, or an uncertain operation
    cannot establish recovery. Model results and execution journals are untouched.
    """
    pending = {}
    recovered = set()
    for attempt in attempts:
        result = attempt.result
        if result is None:
            continue
        name = canonical_tool_name(attempt.name)
        if result.is_error:
            if (attempt.execution_status != 'failed'
                    or failure_state(True, result.code, attempt.execution_status, tool_name=name) != 'notice'):
                continue
        elif result.code != 'ok' or name not in pending:
            continue
        key = _attempt_key(attempt.arguments)
        if result.is_error:
            pending.setdefault(name, {}).setdefault(key, []).append(attempt.tool_id)
        else:
            recovered.update(pending[name].pop(key, []))
    return recovered
