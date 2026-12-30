"""Small per-turn summaries; never retain prompts, tool arguments or outputs."""
from __future__ import annotations

from collections import Counter
import json
import math
import os
from pathlib import Path
import statistics
import threading
import time

_METRICS_PRUNE_LOCK = threading.Lock()
_METRICS_WRITE_COUNTERS: dict[str, int] = {}
_METRICS_PRUNE_INTERVAL = 64
_MAX_TRACKED_METRIC_DIRS = 128
MAX_TURN_METRIC_FILES = 2000


def _configured_max_turn_metrics() -> int:
    raw = os.environ.get('CODEPULSE_MAX_TURN_METRICS', '').strip()
    if not raw:
        return MAX_TURN_METRIC_FILES
    try:
        val = int(raw)
    except ValueError:
        return MAX_TURN_METRIC_FILES
    return max(1, val)


def _prune_turn_metrics(directory: Path, *, max_files: int | None = None) -> None:
    """Keep turn metric files bounded so 7x24 runs do not degrade directory I/O (BUG-13)."""
    limit = _configured_max_turn_metrics() if max_files is None else max(1, int(max_files))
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
        if len(entries) <= limit:
            return
        entries.sort(key=lambda item: item[0])
        for _, stale in entries[:-limit]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass

CATEGORIES = ('system', 'environment', 'tools', 'reminder', 'history', 'skill_block')
AUXILIARY_PURPOSES = frozenset({
    'reply_review',
    'reply_calibration',
    'decision_check',
    'compact',
    'ui_review',
    'memory',
})
KNOWN_PURPOSES = frozenset({'main', *AUXILIARY_PURPOSES})
KNOWN_OUTCOMES = frozenset({'answered', 'blocked', 'failed', 'interrupted', 'needs_input'})
KNOWN_STOP_REASONS = (
    'turn_deadline',
    'no_progress',
    'max_iterations',
    'cancelled',
    'persistence_failed',
    'empty_reply',
    'clarification_limit',
    'unknown_tool_limit',
    'approval_budget_exhausted',
    'timeout',
    'stream_idle_timeout',
    'rate_limit',
    'upstream_error',
    'network_error',
    'authentication_error',
    'prompt_too_long',
    'response_incomplete',
)
KNOWN_COMPLETION_STATUSES = frozenset({
    'completed',
    'partial',
    'failed',
    'needs_input',
    'answered',
    'interrupted',
    'blocked',
    'needs_attention',
})
_MAX_TOOL_METRIC_KEYS = 32
_MAX_LATENCY_SAMPLES = 64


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
    def __init__(
        self,
        directory,
        turn_id,
        *,
        provider='',
        model='',
        origin='main',
        session_id='',
        trace_id='',
        execution_id='',
        parent_turn_id='',
        parent_execution_id='',
    ):
        self.directory = directory
        # A caller-supplied diagnostic ID is data, never a filesystem path.
        from hashlib import sha256
        self.filename = sha256(turn_id.encode('utf-8')).hexdigest() + '.json'
        now = time.time()
        self.data = {
            'version': 1, 'turn_id': turn_id, 'provider': provider, 'model': model, 'origin': origin,
            'status': 'in_progress', 'started_at': now, 'updated_at': now,
            'requests': 0, 'responses': 0, 'request_errors': 0, 'usage_unavailable': 0,
            'input_tokens': 0, 'output_tokens': 0, 'compactions': 0, 'compaction_errors': 0,
            'main_requests': 0, 'main_responses': 0, 'main_input_tokens': 0, 'main_output_tokens': 0,
            'auxiliary_requests': 0, 'auxiliary_responses': 0,
            'auxiliary_input_tokens': 0, 'auxiliary_output_tokens': 0,
            'usage_by_purpose': {},
            'tool_calls': 0, 'tool_errors': 0, 'model_ms': 0, 'tool_ms': 0,
            'direct_tool_ms': 0, 'delegated_tool_ms': 0, 'tool_stats': {},
            'request_latencies_ms': [], 'ttft_samples_ms': [], 'tool_queue_ms': [],
            'context_estimate': {},
        }
        self._finished_requests: set[str] = set()
        self._seen_ttft_requests: set[str] = set()
        if session_id:
            self.data['session_id'] = session_id
        if trace_id:
            self.data['trace_id'] = trace_id
        if execution_id:
            self.data['execution_id'] = execution_id
        if parent_turn_id:
            self.data['parent_turn_id'] = parent_turn_id
        if parent_execution_id:
            self.data['parent_execution_id'] = parent_execution_id

    def _purpose_bucket(self, purpose: str) -> dict[str, int | float]:
        buckets = self.data.setdefault('usage_by_purpose', {})
        bucket = buckets.get(purpose)
        if bucket is None:
            bucket = _empty_purpose_bucket()
            buckets[purpose] = bucket
        return bucket

    def _tool_bucket(self, name: str) -> dict[str, int | float] | None:
        cleaned = str(name or '').strip()[:64]
        if not cleaned:
            return None
        stats = self.data.setdefault('tool_stats', {})
        bucket = stats.get(cleaned)
        if bucket is None:
            if len(stats) >= _MAX_TOOL_METRIC_KEYS:
                return None
            bucket = {'calls': 0, 'errors': 0, 'run_ms': 0.0}
            stats[cleaned] = bucket
        return bucket

    def observe(self, event, values):
        data = self.data
        purpose = normalize_purpose(values.get('purpose'))
        is_aux = purpose in AUXILIARY_PURPOSES
        should_checkpoint = False
        if event == 'request':
            data['requests'] += 1
            data['auxiliary_requests' if is_aux else 'main_requests'] += 1
            self._purpose_bucket(purpose)['requests'] += 1
            if not is_aux:
                estimate = categories(values.get('usage_by_category'))
                if estimate:
                    data['context_estimate'] = estimate
            should_checkpoint = True
        elif event in ('response', 'request_error'):
            req_id = str(values.get('request_id') or '')
            if req_id and req_id in self._finished_requests:
                return
            if req_id:
                self._finished_requests.add(req_id)
            elapsed = number(values.get('elapsed_ms'))
            data['model_ms'] += elapsed
            bucket = self._purpose_bucket(purpose)
            bucket['model_ms'] += elapsed
            if event == 'response':
                data['responses'] += 1
                data['auxiliary_responses' if is_aux else 'main_responses'] += 1
                bucket['responses'] += 1
            else:
                data['request_errors'] += 1
                bucket['request_errors'] += 1
                if values.get('is_timeout') is True:
                    data['timeouts'] = data.get('timeouts', 0) + 1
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
            if event == "response" and not is_aux and elapsed > 0:
                lat = data.setdefault('request_latencies_ms', [])
                if len(lat) < _MAX_LATENCY_SAMPLES:
                    lat.append(round(elapsed, 3))
            should_checkpoint = True
        elif event == 'first_output':
            req_id = str(values.get('request_id') or '')
            is_first = values.get('is_first')
            if is_first is True or (is_first is None and req_id and req_id not in self._seen_ttft_requests):
                if req_id:
                    self._seen_ttft_requests.add(req_id)
                ttft = number(values.get('elapsed_ms'))
                if ttft > 0:
                    samples = data.setdefault('ttft_samples_ms', [])
                    if len(samples) < _MAX_LATENCY_SAMPLES:
                        samples.append(round(ttft, 3))
        elif event == 'compaction':
            data['compactions'] += 1
            if values.get('ok') is False or values.get('status') == 'failed':
                data['compaction_errors'] = data.get('compaction_errors', 0) + 1
            should_checkpoint = True
        elif event == 'tool_result':
            data['tool_calls'] += 1
            is_err = values.get('is_error') is True
            data['tool_errors'] += is_err
            tool_bucket = self._tool_bucket(values.get('tool_name'))
            if tool_bucket is not None:
                tool_bucket['calls'] += 1
                if is_err:
                    tool_bucket['errors'] += 1
            should_checkpoint = True
        elif event == 'tool_timing':
            run_ms = number(values.get('run_ms'))
            queue_ms = number(values.get('queue_ms'))
            data['tool_ms'] += run_ms
            if queue_ms >= 0:
                q_samples = data.setdefault('tool_queue_ms', [])
                if len(q_samples) < _MAX_LATENCY_SAMPLES:
                    q_samples.append(round(queue_ms, 3))
            tool_name = str(values.get('tool_name') or '')
            if tool_name == 'Agent':
                data['delegated_tool_ms'] = data.get('delegated_tool_ms', 0) + run_ms
            else:
                data['direct_tool_ms'] = data.get('direct_tool_ms', 0) + run_ms
            tool_bucket = self._tool_bucket(tool_name)
            if tool_bucket is not None:
                tool_bucket['run_ms'] = round(number(tool_bucket.get('run_ms')) + run_ms, 3)
        elif event == 'outcome':
            outcome = values.get('outcome')
            normalized_outcome = outcome if outcome in KNOWN_OUTCOMES else 'unknown'
            data['outcome'] = normalized_outcome
            reason = values.get('stop_reason')
            data['stop_reason'] = reason if reason in KNOWN_STOP_REASONS else ''
            status = values.get('completion_status')
            normalized_status = status if status in KNOWN_COMPLETION_STATUSES else 'unknown'
            if normalized_outcome in ('failed', 'interrupted', 'blocked') and normalized_status in ('answered', 'completed', 'unknown', ''):
                normalized_status = normalized_outcome
            elif normalized_outcome == 'needs_input':
                normalized_status = 'needs_input'
            data['completion_status'] = normalized_status
            now = time.time()
            data['status'] = 'finished'
            data['updated_at'] = now
            data['finished_at'] = now
            for key in ('duration_ms', 'iterations', 'retries'):
                data[key] = number(values.get(key))
            # Atomic files isolate concurrent sessions; reports cannot see a
            # half-written JSON record and retries replace rather than duplicate.
            self._save()
            return
        if should_checkpoint and data.get('status') != 'finished':
            data['updated_at'] = time.time()
            self._save()

    def _save(self):
        from .mutations import atomic_write

        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(self.directory / self.filename, json.dumps(self.data, ensure_ascii=False), durable=False)
        limit = _configured_max_turn_metrics()
        dir_key = os.path.normcase(str(self.directory.resolve()))
        should_prune = False
        with _METRICS_PRUNE_LOCK:
            count = _METRICS_WRITE_COUNTERS.pop(dir_key, 0) + 1
            if limit < _METRICS_PRUNE_INTERVAL or count >= _METRICS_PRUNE_INTERVAL:
                _METRICS_WRITE_COUNTERS[dir_key] = 0
                should_prune = True
            else:
                _METRICS_WRITE_COUNTERS[dir_key] = count
            while len(_METRICS_WRITE_COUNTERS) > _MAX_TRACKED_METRIC_DIRS:
                oldest = next(iter(_METRICS_WRITE_COUNTERS))
                _METRICS_WRITE_COUNTERS.pop(oldest, None)
        if should_prune:
            _prune_turn_metrics(self.directory, max_files=limit)


def distribution(values, *, include_p99: bool = False):
    values = sorted(values)
    if not values:
        base = {'samples': 0, 'p50': None, 'p95': None}
        if include_p99:
            base['p99'] = None
        return base
    out = {'samples': len(values), 'p50': round(statistics.median(values), 3),
           'p95': round(values[math.ceil(len(values) * .95) - 1], 3)}
    if include_p99:
        out['p99'] = round(values[math.ceil(len(values) * .99) - 1], 3)
    return out


def report(directory: Path, *, days: float = 7, now: float | None = None):
    if not math.isfinite(days) or days <= 0:
        raise ValueError('统计天数必须为有限正数。')
    end = time.time() if now is None else now
    cutoff = end - days * 86400
    records, incomplete_records, skipped = [], [], 0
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
            if not isinstance(item, dict) or item.get('version') != 1:
                raise ValueError('invalid record')
            finished_at = item.get('finished_at')
            if type(finished_at) in (int, float) and math.isfinite(finished_at):
                if cutoff <= finished_at <= end:
                    records.append(item)
            elif (
                item.get('status') == 'in_progress'
                and type(item.get('started_at')) in (int, float)
                and math.isfinite(item['started_at'])
            ):
                stamp = item.get('updated_at') if type(item.get('updated_at')) in (int, float) else item['started_at']
                if cutoff <= stamp <= end:
                    incomplete_records.append(item)
            else:
                raise ValueError('invalid record')
        except (OSError, ValueError, UnicodeError):
            skipped += 1
    totals_by_purpose: dict[str, dict[str, int | float]] = {}
    by_tool: dict[str, dict[str, int | float]] = {}
    for item in records:
        by_purpose = item.get('usage_by_purpose')
        if isinstance(by_purpose, dict):
            for raw_purpose, bucket in by_purpose.items():
                if raw_purpose not in KNOWN_PURPOSES or not isinstance(bucket, dict):
                    continue
                agg = totals_by_purpose.setdefault(raw_purpose, _empty_purpose_bucket())
                for field in agg:
                    agg[field] += number(bucket.get(field))
        tool_stats = item.get('tool_stats')
        if isinstance(tool_stats, dict):
            for tool_name, bucket in tool_stats.items():
                if not isinstance(tool_name, str) or not isinstance(bucket, dict):
                    continue
                agg_tool = by_tool.setdefault(tool_name, {'calls': 0, 'errors': 0, 'run_ms': 0.0})
                agg_tool['calls'] += int(number(bucket.get('calls')))
                agg_tool['errors'] += int(number(bucket.get('errors')))
                agg_tool['run_ms'] = round(agg_tool['run_ms'] + number(bucket.get('run_ms')), 3)
    for agg_tool in by_tool.values():
        calls = agg_tool['calls']
        agg_tool['avg_ms'] = round(agg_tool['run_ms'] / calls, 3) if calls else 0.0
    req_latencies = [number(v) for item in records for v in (item.get('request_latencies_ms') or ()) if isinstance(v, (int, float))]
    ttft_samples = [number(v) for item in records for v in (item.get('ttft_samples_ms') or ()) if isinstance(v, (int, float))]
    queue_samples = [number(v) for item in records for v in (item.get('tool_queue_ms') or ()) if isinstance(v, (int, float))]
    totals_dict = {key: sum(number(item.get(key)) for item in records) for key in (
        'requests', 'responses', 'request_errors', 'input_tokens', 'output_tokens', 'usage_unavailable',
        'compactions', 'compaction_errors', 'timeouts', 'tool_calls', 'tool_errors', 'retries')}
    top_level_records = [item for item in records if not item.get('parent_turn_id')]
    return {
        'days': days, 'turns': len(records), 'incomplete_turns': len(incomplete_records),
        'top_level_turns': len(top_level_records),
        'subagent_turns': len(records) - len(top_level_records),
        'skipped_files': skipped,
        'outcomes': dict(Counter(str(item.get('outcome', 'unknown')) for item in records)),
        'stop_reasons': dict(Counter(str(item.get('stop_reason')) for item in records if item.get('stop_reason'))),
        'completion_statuses': dict(Counter(str(item.get('completion_status', 'unknown')) for item in records)),
        'stop_rates': {reason: round(sum(item.get('stop_reason') == reason for item in records) / len(records), 4)
                      if records else None for reason in KNOWN_STOP_REASONS},
        'error_rate': round(totals_dict['request_errors'] / totals_dict['requests'], 4) if totals_dict['requests'] else 0.0,
        'tool_error_rate': round(totals_dict['tool_errors'] / totals_dict['tool_calls'], 4) if totals_dict['tool_calls'] else 0.0,
        'totals': totals_dict,
        'request_distribution': {
            'elapsed_ms': distribution(req_latencies, include_p99=True),
            'ttft_ms': distribution(ttft_samples, include_p99=True),
            'tool_queue_ms': distribution(queue_samples, include_p99=True),
        },
        'top_level_totals': {
            key: sum(number(item.get(key)) for item in top_level_records)
            for key in ('duration_ms', 'model_ms', 'tool_ms', 'direct_tool_ms', 'delegated_tool_ms', 'requests', 'request_errors')
        },
        'incomplete_totals': {
            key: sum(number(item.get(key)) for item in incomplete_records)
            for key in ('requests', 'responses', 'request_errors', 'input_tokens', 'output_tokens', 'tool_calls', 'tool_errors')
        },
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
        'by_tool': by_tool,
        'distribution': {key: distribution([number(item.get(key)) for item in records]) for key in (
            'duration_ms', 'iterations', 'model_ms', 'tool_ms', 'direct_tool_ms', 'delegated_tool_ms')},
        'context_estimate': {key: distribution([estimate[key] for item in records
            if key in (estimate := categories(item.get('context_estimate')))]) for key in CATEGORIES},
        'notes': '上下文分类为每轮最后一次主请求的估算，不是计费 token；totals 为全量实测账单（含 main 与 compact/reply_review/ui_review/memory 辅助调用），main_totals 与 auxiliary_totals 分别拆账，缺失 usage 不视为零消耗。并发工具耗时会重叠，父 Agent 的 tool_ms 含子 Agent（delegated_tool_ms），排重请参考 direct_tool_ms 与 top_level_totals。',
    }
