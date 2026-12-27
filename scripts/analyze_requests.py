"""Summarize a session's request timings and measured cache usage; standard library only."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import statistics


def distribution(values):
    values = sorted(values)
    if not values:
        return {'samples': 0, 'p50': None, 'p95': None}
    return {'samples': len(values), 'p50': round(statistics.median(values), 3),
            'p95': round(values[math.ceil(len(values) * .95) - 1], 3)}


def ui_workflows(records):
    """Separate visual tool availability from execution, including old traces."""
    turns = {}
    for item in records:
        if item.get('event') not in {'request', 'tool_result'}:
            continue
        turn = turns.setdefault(item.get('turn_id', ''), {'requests': [], 'results': []})
        turn['requests' if item['event'] == 'request' else 'results'].append(item)
    summaries = []
    for turn_id, turn in turns.items():
        if not turn['requests']:
            continue
        # A tool-free closing request does not mean tools were never available.
        requests = [item for item in turn['requests'] if item.get('tools')]
        request = (requests or turn['requests'])[-1]
        tools = {tool.get('name') for tool in request.get('tools', []) if isinstance(tool, dict)}
        workflow = request.get('ui_workflow', {})
        channel = ('direct' if 'read_image' in tools else 'review_ui' if 'review_ui' in tools else 'unavailable')
        reviews = [item for item in turn['results'] if item.get('tool_name') in {'read_image', 'review_ui'}]
        successes = sum(item.get('is_error') is False and item.get('code') == 'ok' for item in reviews)
        summaries.append({
            'turn_id': turn_id, 'active': workflow.get('active'), 'visual_channel': channel,
            'visual_tool_calls': len(reviews), 'visual_tool_successes': successes,
            'visual_tool_errors': sum(item.get('is_error') is True for item in reviews),
            'visual_status': ('tool_completed' if successes else 'attempt_failed' if reviews
                              else 'unavailable' if channel == 'unavailable' else 'not_attempted'),
            'pending_screenshots': workflow.get('pending_screenshots'),
            'scope': '工具成功仅证明读取或审查工具已完成；不代表全部截图已检查、设计美观或已修复问题',
        })
    return summaries


def _prefix_stability(records):
    """Track adjacent main-request prefix continuity across tools, system, and message history."""
    by_turn = {}
    for item in records:
        if item.get('event') != 'transport':
            continue
        if item.get('purpose') not in (None, '', 'main'):
            continue
        by_turn.setdefault(item.get('turn_id', ''), []).append(item)
    adjacent_pairs = 0
    tools_changes = 0
    system_changes = 0
    prefix_breaks = 0
    zero_shared_inputs = 0
    for items in by_turn.values():
        for prev, curr in zip(items, items[1:]):
            adjacent_pairs += 1
            if prev.get('tools_hash') and curr.get('tools_hash') and prev['tools_hash'] != curr['tools_hash']:
                tools_changes += 1
            if (prev.get('system_stable_hash') and curr.get('system_stable_hash')
                    and prev['system_stable_hash'] != curr['system_stable_hash']):
                system_changes += 1
            if prev.get('prefix_hash') != curr.get('prefix_hash'):
                prefix_breaks += 1
            if curr.get('shared_input_items') == 0:
                zero_shared_inputs += 1
    return {
        'adjacent_main_pairs': adjacent_pairs,
        'tools_hash_changes': tools_changes,
        'system_stable_hash_changes': system_changes,
        'prefix_breaks': prefix_breaks,
        'zero_shared_inputs': zero_shared_inputs,
    }


def _tokens_by_purpose(responses):
    buckets = {}
    for item in responses:
        purpose = str(item.get('purpose') or 'main')
        bucket = buckets.setdefault(purpose, {
            'responses': 0,
            'measured_requests': 0,
            'input_tokens': 0,
            'output_tokens': 0,
            'cache_read_tokens': 0,
            'cache_write_tokens': 0,
        })
        bucket['responses'] += int(item.get('event') == 'response')
        if item.get('usage_available'):
            bucket['measured_requests'] += 1
            in_tok = item.get('input_tokens', 0) + (
                0 if item.get('input_includes_cache') else
                item.get('cache_read', 0) + item.get('cache_write', 0)
            )
            bucket['input_tokens'] += in_tok
            bucket['output_tokens'] += item.get('output_tokens', 0)
            bucket['cache_read_tokens'] += item.get('cache_read', 0)
            bucket['cache_write_tokens'] += item.get('cache_write', 0)
    return buckets


def analyze(records):
    records = [item for item in records if isinstance(item, dict)]
    # Keep error receipts with provider-reported usage, including failed retries.
    # Older traces have no request IDs. Each of those events stands on its own.
    responses = []
    finished = set()
    for item in records:
        if item.get('event') not in ('response', 'request_error'):
            continue
        request_id = str(item.get('request_id') or '')
        if request_id:
            if request_id in finished:
                continue
            finished.add(request_id)
        responses.append(item)
    cache = [item for item in responses if item.get('cache_read_available') and item.get('usage_available')]
    inputs = sum(item.get('input_tokens', 0) + (0 if item.get('input_includes_cache') else
                 item.get('cache_read', 0) + item.get('cache_write', 0)) for item in cache)
    hits = sum(item.get('cache_read', 0) for item in cache)
    measured = [item for item in responses if item.get('usage_available')]
    reasoning = [item for item in measured if item.get('reasoning_tokens_available')]
    token_totals = {
        'measured_requests': len(measured),
        'input_tokens': sum(item.get('input_tokens', 0) + (0 if item.get('input_includes_cache') else
                            item.get('cache_read', 0) + item.get('cache_write', 0)) for item in measured),
        'output_tokens': sum(item.get('output_tokens', 0) for item in measured),
        # Only known cache measurements can support the fresh/cached split.
        'cache_measured_requests': len(cache),
        'cache_read_tokens': hits,
        'cache_write_tokens': sum(item.get('cache_write', 0) for item in cache),
        'fresh_input_tokens': sum(max(0, item.get('input_tokens', 0) - (
            item.get('cache_read', 0) + item.get('cache_write', 0)
            if item.get('input_includes_cache') else 0)) for item in cache),
        'reasoning_measured_requests': len(reasoning),
        'reasoning_tokens': sum(item.get('reasoning_tokens', 0) for item in reasoning),
        'non_reasoning_output_tokens': sum(max(0, item.get('output_tokens', 0) -
                                              item.get('reasoning_tokens', 0)) for item in reasoning),
    }
    def timings(event, field, **filters):
        return distribution([item[field] for item in records if item.get('event') == event and
                             all(item.get(key) == value for key, value in filters.items()) and
                             isinstance(item.get(field), (int, float))])
    return {
        'requests': sum(item.get('event') == 'request' for item in records),
        'completed_requests': sum(item.get('event') == 'response' for item in responses),
        'request_errors': sum(item.get('event') == 'request_error' for item in responses),
        'usage_unavailable': sum(not item.get('usage_available') for item in responses),
        'cache_measured_requests': len(cache),
        'cache_hit_fraction': round(hits / inputs, 4) if inputs else None,
        'tokens': token_totals,
        'tokens_by_purpose': _tokens_by_purpose(responses),
        'prefix_stability': _prefix_stability(records),
        'ui_workflows': ui_workflows(records),
        'timings_ms': {
            'mcp_connect': timings('startup', 'mcp_connect_ms'),
            'prepare': timings('prepare', 'duration_ms'),
            'first_thinking': timings('first_output', 'elapsed_ms', kind='thinking'),
            'first_text': timings('first_output', 'elapsed_ms', kind='text'),
            'model_response': timings('response', 'elapsed_ms'),
            'tool_queue': timings('tool_timing', 'queue_ms'),
            'tool_run': timings('tool_timing', 'run_ms'),
            'compaction': timings('compaction', 'duration_ms'),
            'turn': timings('outcome', 'duration_ms'),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path, help='Session directory or requests.jsonl file')
    args = parser.parse_args()
    path = args.path / 'requests.jsonl' if args.path.is_dir() else args.path
    records = []
    skipped = 0
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError('not a record')
                records.append(item)
            except ValueError:
                skipped += 1
    print(json.dumps({**analyze(records), 'skipped_lines': skipped}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
