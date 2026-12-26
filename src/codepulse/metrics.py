"""Small per-turn summaries; never retain prompts, tool arguments or outputs."""
from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import statistics
import threading
import time

_METRICS_PRUNE_LOCK = threading.Lock()
_METRICS_WRITE_COUNTER = 0
_METRICS_PRUNE_INTERVAL = 64
MAX_TURN_METRIC_FILES = 2000


def _prune_turn_metrics(directory: Path, *, max_files: int = MAX_TURN_METRIC_FILES) -> None:
    """Keep turn metric files bounded so 7x24 runs do not degrade directory I/O (BUG-13)."""
    import os

    try:
        entries: list[tuple[float, Path]] = []
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.name.endswith('.json'):
                    continue
                try:
                    entries.append((entry.stat().st_mtime, Path(entry.path)))
                except OSError:
                    continue
        if len(entries) <= max_files:
            return
        entries.sort(key=lambda item: item[0])
        for _, stale in entries[:-max_files]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass

CATEGORIES = ('system', 'environment', 'tools', 'reminder', 'history', 'skill_block')
AUXILIARY_PURPOSES = frozenset({'reply_review', 'compact', 'ui_review', 'memory'})
KNOWN_PURPOSES = frozenset({'main', *AUXILIARY_PURPOSES})


def normalize_purpose(raw: object) -> str:
    value = str(raw or '').strip()
    return value if value in KNOWN_PURPOSES else 'main'


def billable_input_tokens(values: dict) -> int:
    """Normalize Anthropic uncached input vs OpenAI inclusive input into billable input tokens."""
    base = number(values.get('input_tokens'))
    if values.get('input_includes_cache') is True:
        return int(base)
    return int(base + number(values.get('cache_read')) + number(values.get('cache_write')))


def categories(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in CATEGORIES if type(value.get(key)) is int and value[key] >= 0}


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else 0


def _empty_purpose_bucket() -> dict[str, int | float]:
    return {
        'requests': 0,
        'responses': 0,
        'request_errors': 0,
        'usage_unavailable': 0,
        'input_tokens': 0,
        'output_tokens': 0,
        'cache_read': 0,
        'cache_write': 0,
        'model_ms': 0,
    }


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
            'main_requests': 0, 'main_responses': 0, 'main_input_tokens': 0, 'main_output_tokens': 0,
            'auxiliary_requests': 0, 'auxiliary_responses': 0,
            'auxiliary_input_tokens': 0, 'auxiliary_output_tokens': 0,
            'usage_by_purpose': {},
            'tool_calls': 0, 'tool_errors': 0, 'model_ms': 0, 'tool_ms': 0,
            'context_estimate': {},
        }

    def _purpose_bucket(self, purpose: str) -> dict[str, int | float]:
        buckets = self.data.setdefault('usage_by_purpose', {})
        bucket = buckets.get(purpose)
        if bucket is None:
            bucket = _empty_purpose_bucket()
            buckets[purpose] = bucket
        return bucket

    def observe(self, event, values):
        data = self.data
        purpose = normalize_purpose(values.get('purpose'))
        is_aux = purpose in AUXILIARY_PURPOSES
        if event == 'request':
            data['requests'] += 1
            data['auxiliary_requests' if is_aux else 'main_requests'] += 1
            self._purpose_bucket(purpose)['requests'] += 1
            if not is_aux:
                estimate = categories(values.get('usage_by_category'))
                if estimate:
                    data['context_estimate'] = estimate
        elif event == 'response':
            elapsed = number(values.get('elapsed_ms'))
            data['responses'] += 1
            data['auxiliary_responses' if is_aux else 'main_responses'] += 1
            data['model_ms'] += elapsed
            bucket = self._purpose_bucket(purpose)
            bucket['responses'] += 1
            bucket['model_ms'] += elapsed
            if values.get('usage_available') is True:
                in_tok = billable_input_tokens(values)
                out_tok = int(number(values.get('output_tokens')))
                cache_read = int(number(values.get('cache_read')))
                cache_write = int(number(values.get('cache_write')))
                data['input_tokens'] += in_tok
                data['output_tokens'] += out_tok
                if is_aux:
                    data['auxiliary_input_tokens'] += in_tok
                    data['auxiliary_output_tokens'] += out_tok
                else:
                    data['main_input_tokens'] += in_tok
                    data['main_output_tokens'] += out_tok
                bucket['input_tokens'] += in_tok
                bucket['output_tokens'] += out_tok
                bucket['cache_read'] += cache_read
                bucket['cache_write'] += cache_write
            else:
                data['usage_unavailable'] += 1
                bucket['usage_unavailable'] += 1
        elif event == 'compaction':
            data['compactions'] += 1
        elif event == 'request_error':
            elapsed = number(values.get('elapsed_ms'))
            data['request_errors'] += 1
            data['model_ms'] += elapsed
            bucket = self._purpose_bucket(purpose)
            bucket['request_errors'] += 1
            bucket['model_ms'] += elapsed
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
        global _METRICS_WRITE_COUNTER
        from .mutations import atomic_write

        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(self.directory / self.filename, json.dumps(self.data, ensure_ascii=False), durable=False)
        should_prune = False
        with _METRICS_PRUNE_LOCK:
            _METRICS_WRITE_COUNTER += 1
            if _METRICS_WRITE_COUNTER >= _METRICS_PRUNE_INTERVAL:
                _METRICS_WRITE_COUNTER = 0
                should_prune = True
        if should_prune:
            _prune_turn_metrics(self.directory)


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
    totals_by_purpose: dict[str, dict[str, int | float]] = {}
    for item in records:
        by_purpose = item.get('usage_by_purpose')
        if not isinstance(by_purpose, dict):
            continue
        for raw_purpose, bucket in by_purpose.items():
            if raw_purpose not in KNOWN_PURPOSES or not isinstance(bucket, dict):
                continue
            agg = totals_by_purpose.setdefault(raw_purpose, _empty_purpose_bucket())
            for field in agg:
                agg[field] += number(bucket.get(field))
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
        'main_totals': {
            'requests': sum(number(item.get('main_requests', item.get('requests'))) for item in records),
            'responses': sum(number(item.get('main_responses', item.get('responses'))) for item in records),
            'input_tokens': sum(number(item.get('main_input_tokens', item.get('input_tokens'))) for item in records),
            'output_tokens': sum(number(item.get('main_output_tokens', item.get('output_tokens'))) for item in records),
        },
        'auxiliary_totals': {
            'requests': sum(number(item.get('auxiliary_requests')) for item in records),
            'responses': sum(number(item.get('auxiliary_responses')) for item in records),
            'input_tokens': sum(number(item.get('auxiliary_input_tokens')) for item in records),
            'output_tokens': sum(number(item.get('auxiliary_output_tokens')) for item in records),
        },
        'totals_by_purpose': totals_by_purpose,
        'distribution': {key: distribution([number(item.get(key)) for item in records]) for key in (
            'duration_ms', 'iterations', 'model_ms', 'tool_ms')},
        'context_estimate': {key: distribution([estimate[key] for item in records
            if key in (estimate := categories(item.get('context_estimate')))]) for key in CATEGORIES},
        'notes': '上下文分类为每轮最后一次主请求的估算，不是计费 token；totals 为全量实测账单（含 main 与 compact/reply_review/ui_review/memory 辅助调用），main_totals 与 auxiliary_totals 分别拆账，缺失 usage 不视为零消耗。并发工具耗时会重叠。',
    }
