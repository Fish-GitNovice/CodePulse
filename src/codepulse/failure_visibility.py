"""Presentation policy only; error results and recovery rules stay unchanged."""

import json

from .toolnames import canonical_tool_name

QUIET_FAILURE_CODES = frozenset({
    'nonzero_exit',
    'match_count', 'file_not_found', 'not_a_file', 'file_exists',
    'size_limit', 'binary_file', 'unsupported_image', 'invalid_image',
    'read_error', 'document_read_error', 'search_error', 'invalid_regex',
    'web_fetch_error', 'network_error', 'network_timeout', 'weather_data_unavailable',
    'location_not_found', 'search_configuration',
    'image_generation_not_configured', 'image_generation_config_error',
    'video_generation_not_configured', 'video_generation_config_error',
    'skill_budget_exceeded', 'tool_name_conflict', 'preview_timeout',
})


def is_visible_failure(code: str) -> bool:
    """Whether an unresolved error needs the explicit failure style."""
    return code not in QUIET_FAILURE_CODES


def failure_state(is_error: bool, code: str, execution_status: str = '', *, tool_name: str = '') -> str:
    """Unresolved errors stay visible; uncertainty takes precedence over styling."""
    if not is_error:
        return 'end'
    if canonical_tool_name(tool_name) in {'find', 'search', 'discover_tools'} and code in {
            'timeout', 'search_error', 'file_not_found', 'tool_filtered'}:
        return 'notice'  # Read-only discovery has no uncertain external mutation.
    if execution_status == 'uncertain':
        return 'uncertain'
    if not is_visible_failure(code):
        return 'notice'
    return 'failed'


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
                    or failure_state(True, result.code, attempt.execution_status) != 'notice'):
                continue
        elif result.code != 'ok' or name not in pending:
            continue
        key = json.dumps(attempt.arguments, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        if result.is_error:
            pending.setdefault(name, {}).setdefault(key, []).append(attempt.tool_id)
        else:
            recovered.update(pending[name].pop(key, []))
    return recovered
