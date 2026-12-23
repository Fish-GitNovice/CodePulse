"""Small per-turn summaries; never retain prompts, tool arguments or outputs."""
from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import statistics
import time

CATEGORIES = ('system', 'environment', 'tools', 'reminder', 'history', 'skill_block')


def categories(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in CATEGORIES if type(value.get(key)) is int and value[key] >= 0}


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else 0


class TurnMetrics:
    def __init__(self, directory, turn_id, *, provider='', model='', origin='main'):
        self.directory = directory
        # A caller-supplied diagnostic ID is data, never a filesystem path.
        from hashlib import sha256
        self.filename = sha256(turn_id.encode('utf-8')).hexdigest() + '.json'
        self.data = {
            'version': 1, 'turn_id': turn_id, 'provider': provider, 'model': model, 'origin': origin,
            'requests': 0, 'responses': 0, 'request_errors': 0, 'usage_unavailable': 0,
            'input_tokens': 0, 'output_tokens': 0, 'compactions': 0,
            'tool_calls': 0, 'tool_errors': 0, 'model_ms': 0, 'tool_ms': 0,
            'context_estimate': {},
        }

    def observe(self, event, values):
        data = self.data
        if event == 'request':
            data['requests'] += 1
            estimate = categories(values.get('usage_by_category'))
            if estimate:
                data['context_estimate'] = estimate
        elif event == 'response':
            data['responses'] += 1
            data['model_ms'] += number(values.get('elapsed_ms'))
            if values.get('usage_available') is True:
                data['input_tokens'] += number(values.get('input_tokens'))
                if not values.get('input_includes_cache'):
                    data['input_tokens'] += number(values.get('cache_read')) + number(values.get('cache_write'))
                data['output_tokens'] += number(values.get('output_tokens'))
            else:
                data['usage_unavailable'] += 1
        elif event == 'compaction':
            data['compactions'] += 1
        elif event == 'request_error':
            data['request_errors'] += 1
            data['model_ms'] += number(values.get('elapsed_ms'))
        elif event == 'tool_result':
            data['tool_calls'] += 1
            data['tool_errors'] += values.get('is_error') is True
        elif event == 'tool_timing':
            data['tool_ms'] += number(values.get('run_ms'))
        elif event == 'outcome':
            outcome = values.get('outcome')
            data['outcome'] = outcome if outcome in ('answered', 'blocked', 'failed', 'interrupted', 'needs_input') else 'unknown'
            reason = values.get('stop_reason')
            data['stop_reason'] = reason if reason in ('turn_deadline', 'no_progress', 'max_iterations', 'cancelled') else ''
            status = values.get('completion_status')
            data['completion_status'] = status if status in ('completed', 'partial', 'failed', 'needs_input', 'answered') else 'unknown'
            data['finished_at'] = time.time()
            for key in ('duration_ms', 'iterations', 'retries'):
                data[key] = number(values.get(key))
            # Atomic files isolate concurrent sessions; reports cannot see a
            # half-written JSON record and retries replace rather than duplicate.
            self._save()

    def _save(self):
        from .mutations import atomic_write

        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(self.directory / self.filename, json.dumps(self.data, ensure_ascii=False), durable=False)


def distribution(values):
    values = sorted(values)
    if not values:
        return {'samples': 0, 'p50': None, 'p95': None}
    return {'samples': len(values), 'p50': round(statistics.median(values), 3),
            'p95': round(values[math.ceil(len(values) * .95) - 1], 3)}


def report(directory: Path, *, days: float = 7, now: float | None = None):
    if not math.isfinite(days) or days <= 0:
        raise ValueError('统计天数必须为有限正数。')
    end = time.time() if now is None else now
    cutoff = end - days * 86400
    records, skipped = [], 0
    if not directory.is_dir():
        paths = []
    else:
        import os
        paths = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith('.json'):
                    continue
                if now is None:
                    try:
                        if entry.stat().st_mtime < cutoff - 86400:
                            continue
                    except OSError:
                        pass
                paths.append(Path(entry.path))
        paths.sort()
    for path in paths:
        try:
            with path.open('rb') as stream:
                raw = stream.read(32_769)
            if len(raw) > 32_768:
                raise ValueError('oversize record')
            item = json.loads(raw)
            if (not isinstance(item, dict) or item.get('version') != 1
                    or type(item.get('finished_at')) not in (int, float)
                    or not math.isfinite(item['finished_at'])):
                raise ValueError('invalid record')
            if cutoff <= item['finished_at'] <= end:
                records.append(item)
        except (OSError, ValueError, UnicodeError):
            skipped += 1
    return {
        'days': days, 'turns': len(records), 'skipped_files': skipped,
        'outcomes': dict(Counter(str(item.get('outcome', 'unknown')) for item in records)),
        'stop_reasons': dict(Counter(str(item.get('stop_reason')) for item in records if item.get('stop_reason'))),
        'completion_statuses': dict(Counter(str(item.get('completion_status', 'unknown')) for item in records)),
        'stop_rates': {reason: round(sum(item.get('stop_reason') == reason for item in records) / len(records), 4)
                      if records else None for reason in ('turn_deadline', 'no_progress', 'max_iterations', 'cancelled')},
        'totals': {key: sum(number(item.get(key)) for item in records) for key in (
            'requests', 'responses', 'request_errors', 'input_tokens', 'output_tokens', 'usage_unavailable',
            'compactions', 'tool_calls', 'tool_errors', 'retries')},
        'distribution': {key: distribution([number(item.get(key)) for item in records]) for key in (
            'duration_ms', 'iterations', 'model_ms', 'tool_ms')},
        'context_estimate': {key: distribution([estimate[key] for item in records
            if key in (estimate := categories(item.get('context_estimate')))]) for key in CATEGORIES},
        'notes': '上下文分类为每轮最后一次主请求的估算，不是计费 token；实测 token 包含审校请求，缺失 usage 不视为零消耗。并发工具耗时会重叠。',
    }
