"""Per-turn diagnostic records with an allowlist, never raw prompt/tool data."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from .llm.errors import LLMError
from .llm.serialization import image_payload_counts
from .metrics import TurnMetrics, categories
from .mutations import win_long_path
from .secret_guard import redact, redact_json_value

_MAX_PAYLOAD_TRACE_BYTES = 10 * 1024 * 1024
_REDACTED_HEADER_KEYS = frozenset({'api_key', 'authorization', 'proxy-authorization', 'x-api-key', 'cookie', 'set-cookie'})


def _sanitize_payload_value(value: object, depth: int = 0) -> object:
    """Strip base64 pixels and credential-like fields for opt-in payload debug traces."""
    if depth > 24:
        return '<max_depth>'
    if isinstance(value, str):
        if value.startswith('data:') and ';base64,' in value[:128]:
            header, _, b64 = value.partition(';base64,')
            return {
                'omitted_data_url': True,
                'media_type': header[5:],
                'base64_chars': len(b64),
                'sha256': hashlib.sha256(b64.encode('utf-8')).hexdigest()[:16],
            }
        return redact(value)[0]
    if isinstance(value, list):
        return [_sanitize_payload_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        kind = value.get('type')
        if kind == 'base64' and isinstance(value.get('data'), str):
            data = value['data']
            return {
                **{k: _sanitize_payload_value(v, depth + 1) for k, v in value.items() if k != 'data'},
                'data': f'<omitted base64: {len(data)} chars, sha256={hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]}>',
            }
        out: dict[str, object] = {}
        for k, v in value.items():
            key = str(k)
            if key.casefold() in _REDACTED_HEADER_KEYS:
                out[key] = '<redacted>'
            else:
                out[key] = _sanitize_payload_value(v, depth + 1)
        return out
    return redact_json_value(value)


def _write_payload_trace(trace: TurnTrace, protocol: str, request: object, effective: dict) -> None:
    if os.getenv('CODEPULSE_TRACE_PAYLOAD', '').strip() != '1':
        return
    try:
        path = win_long_path(trace.path.parent / 'payload-trace.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= _MAX_PAYLOAD_TRACE_BYTES:
            return
        safe_kwargs = {
            k: _sanitize_payload_value(v)
            for k, v in effective.items()
            if str(k).casefold() not in _REDACTED_HEADER_KEYS
        }
        record = {
            'version': 1,
            'time': time.time(),
            'turn_id': trace.turn_id,
            'provider': trace.provider,
            'model': trace.model,
            'origin': trace.origin,
            'protocol': protocol,
            'routine_continuation': bool(getattr(request, 'routine_continuation', False)),
            'payload': safe_kwargs,
        }
        encoded = json.dumps(record, ensure_ascii=False) + '\n'
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, encoded.encode('utf-8'))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        logging.getLogger(__name__).warning('调试 Payload 记录无法写入；任务继续执行')


def digest(value):
    encoded = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def effective_generation(kwargs):
    """Only these effective generation controls may enter an audit record."""
    values = {key: kwargs[key] for key in ('max_tokens', 'max_output_tokens', 'temperature', 'top_p', 'thinking_budget')
              if isinstance(kwargs.get(key), (int, float)) and not isinstance(kwargs.get(key), bool)}
    if kwargs.get('reasoning_effort') in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
        values['reasoning_effort'] = kwargs['reasoning_effort']
    if isinstance(kwargs.get('enable_thinking'), bool):
        values['enable_thinking'] = kwargs['enable_thinking']
    for container, keys in (('reasoning', ('effort', 'summary')), ('thinking', ('type', 'budget_tokens'))):
        raw = kwargs.get(container)
        if isinstance(raw, dict):
            safe = {}
            for key in keys:
                value = raw.get(key)
                if key == 'budget_tokens' and isinstance(value, int):
                    safe[key] = value
                elif value in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'auto', 'concise', 'detailed', 'adaptive', 'enabled', 'disabled'):
                    safe[key] = value
            if safe:
                values[container] = safe
    return values


def _same_value(left, right) -> bool:
    if left is right:
        return True
    try:
        return left == right
    except Exception:
        return False


def record_transport(request, kwargs, protocol):
    # Match the SDK's final body merge, including any late extra_body override.
    extra = kwargs.get('extra_body')
    effective = {**kwargs, **extra} if isinstance(extra, dict) else kwargs
    inputs = effective.get('input', effective.get('messages', []))
    images = image_payload_counts(request.messages, inputs)
    recorder = getattr(request, 'audit', None)
    if recorder is not None:
        # Fingerprint the effective payload; never persist prompt or tool contents.
        trace = getattr(recorder, '_trace', None)
        system_val = effective.get('system', effective.get('instructions', ''))
        tools_val = effective.get('tools', [])
        if trace is not None:
            system_hash, tools_hash, prefix_hash = trace._cached_prefix_digests(system_val, tools_val)
            input_hashes = trace._cached_input_digests(inputs)
        else:
            system_hash = digest(system_val)
            tools_hash = digest(tools_val)
            prefix_hash = digest({'system': system_val, 'tools': tools_val})
            input_hashes = [digest(item) for item in inputs]
        recorder('transport', protocol=protocol, generation=effective_generation(effective),
                 images=images,
                 prefix_hash=prefix_hash,
                 tools_hash=tools_hash,
                 system_stable_hash=system_hash,
                 input_hashes=input_hashes)
        if trace is not None:
            _write_payload_trace(trace, protocol, request, effective)
    # All three adapters call this before issuing their HTTP request. A lost
    # image must be an explicit local error, not an ordinary text-only answer.
    if images['missing']:
        raise LLMError(f"图片未完整传入模型请求（缺少 {images['missing']} 张），本轮已停止发送。")


_ACTIVE_TRACE: ContextVar[TurnTrace | None] = ContextVar('codepulse_active_turn_trace', default=None)


@contextmanager
def active_trace(trace: TurnTrace | None) -> Iterator[None]:
    """Bind the active TurnTrace to the current async task for auxiliary LLM accounting."""
    token = _ACTIVE_TRACE.set(trace)
    try:
        yield
    finally:
        _ACTIVE_TRACE.reset(token)


def current_trace() -> TurnTrace | None:
    """Return the active TurnTrace bound to the current task, if any."""
    return _ACTIVE_TRACE.get()


def begin_auxiliary_trace(
    trace: TurnTrace | None,
    request,
    iteration: int = 0,
    *,
    purpose: str,
    model: str = '',
    provider: str = '',
):
    """Start an auxiliary request trace while remaining compatible with 2-arg ``TurnTrace.begin`` test stubs."""
    if trace is None:
        return None
    try:
        return trace.begin(request, iteration, purpose=purpose, model=model, provider=provider)
    except TypeError:
        return trace.begin(request, iteration)


def record_stream_end(record, end, *, purpose: str | None = None, model: str = '', provider: str = '',
                      elapsed_ms: float | None = None) -> None:
    """Emit a normalized ``response`` diagnostic record for a completed StreamEnd."""
    fields: dict[str, object] = {
        'stop_reason': getattr(end, 'stop_reason', '') or '',
        'response_id': getattr(end, 'response_id', '') or '',
        'response_model': getattr(end, 'response_model', '') or '',
        'input_tokens': int(getattr(end, 'input_tokens', 0) or 0),
        'output_tokens': int(getattr(end, 'output_tokens', 0) or 0),
        'cache_read': int(getattr(end, 'cache_read', 0) or 0),
        'cache_write': int(getattr(end, 'cache_creation', 0) or getattr(end, 'cache_write', 0) or 0),
        'input_includes_cache': bool(getattr(end, 'input_includes_cache', False)),
        'usage_available': bool(getattr(end, 'usage_available', False)),
        'cache_read_available': bool(getattr(end, 'cache_read_available', False)),
        'reasoning_tokens': int(getattr(end, 'reasoning_tokens', 0) or 0),
        'reasoning_tokens_available': bool(getattr(end, 'reasoning_tokens_available', False)),
    }
    if purpose:
        fields['purpose'] = purpose
    if model:
        fields['model'] = model
    if provider:
        fields['provider'] = provider
    if elapsed_ms is not None:
        fields['elapsed_ms'] = round(float(elapsed_ms), 3)
    record('response', **fields)


MAX_TRACE_FILE_BYTES = 16 * 1024 * 1024


class TurnTrace:
    def __init__(self, directory: Path, *, turn_id='', provider='', model='', origin='main', context=None,
                 metrics_directory: Path | None = None):
        self.path = win_long_path(directory / 'requests.jsonl')
        self.turn_id = turn_id or uuid4().hex
        self.provider, self.model, self.origin = provider, model, origin
        self.context = context or {}
        self._lock = threading.RLock()
        self._closed = False
        self._previous_transport = None
        self._dir_ready = False
        self._stream = None
        self._write_count = 0
        self._tools_meta_cache = None
        self._prefix_digest_cache = None
        self._last_input_items = None
        self._last_input_digests = None
        self.metrics = (TurnMetrics(metrics_directory, self.turn_id, provider=provider, model=model, origin=origin)
                        if metrics_directory is not None else None)

    def _rotate_if_oversize(self) -> None:
        """Rotate ``requests.jsonl`` once it exceeds ``MAX_TRACE_FILE_BYTES`` (BUG-13)."""
        try:
            if not self.path.exists() or self.path.stat().st_size <= MAX_TRACE_FILE_BYTES:
                return
            if self._stream is not None:
                try:
                    self._stream.flush()
                    self._stream.close()
                except OSError:
                    pass
                self._stream = None
            backup = self.path.with_name('requests.jsonl.prev')
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass
            self.path.replace(backup)
        except OSError:
            pass

    def close(self) -> None:
        lock = getattr(self, '_lock', None)
        if lock is not None:
            with lock:
                self._closed = True
                stream = getattr(self, '_stream', None)
                self._stream = None
                if stream is not None:
                    try:
                        stream.flush()
                        stream.close()
                    except OSError:
                        pass
            return
        stream = getattr(self, '_stream', None)
        self._stream = None
        if stream is not None:
            try:
                stream.flush()
                stream.close()
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()

    def _cached_prefix_digests(self, system_val, tools_val) -> tuple[str, str, str]:
        with self._lock:
            cached = self._prefix_digest_cache
            if cached is not None and _same_value(cached[0], system_val) and _same_value(cached[1], tools_val):
                return cached[2], cached[3], cached[4]
        system_hash = digest(system_val)
        tools_hash = digest(tools_val)
        combined = digest({'system': system_val, 'tools': tools_val})
        with self._lock:
            self._prefix_digest_cache = (system_val, tools_val, system_hash, tools_hash, combined)
        return system_hash, tools_hash, combined

    def _cached_prefix_digest(self, system_val, tools_val) -> str:
        return self._cached_prefix_digests(system_val, tools_val)[2]

    def _cached_input_digests(self, inputs) -> list[str]:
        if not isinstance(inputs, list):
            return [digest(item) for item in inputs]
        with self._lock:
            prev_items = self._last_input_items
            prev_hashes = self._last_input_digests
        hashes: list[str] = []
        if prev_items is not None and prev_hashes is not None:
            prev_len = len(prev_items)
            for idx, item in enumerate(inputs):
                if idx < prev_len and _same_value(prev_items[idx], item):
                    hashes.append(prev_hashes[idx])
                else:
                    hashes.append(digest(item))
        else:
            hashes = [digest(item) for item in inputs]
        with self._lock:
            self._last_input_items = list(inputs)
            self._last_input_digests = hashes
        return hashes

    def _cached_tools_meta(self, tools) -> list[dict]:
        with self._lock:
            cached = self._tools_meta_cache
            if cached is not None and _same_value(cached[0], tools):
                return cached[1]
        meta = [{'name': t['name'], 'schema_hash': digest(t.get('input_schema', {})),
                 'definition_hash': digest(t)} for t in tools]
        with self._lock:
            self._tools_meta_cache = (list(tools), meta)
        return meta

    def write(self, event, **values):
        record = {'version': 1, 'time': time.time(), 'turn_id': self.turn_id,
                  'provider': self.provider, 'model': self.model, 'origin': self.origin,
                  'event': event, **values}
        with self._lock:
            try:
                if not self._dir_ready:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    self._dir_ready = True
                    self._rotate_if_oversize()
                else:
                    self._write_count += 1
                    if self._write_count >= 128:
                        self._write_count = 0
                        self._rotate_if_oversize()
                encoded = json.dumps(record, ensure_ascii=False) + '\n'
                if self._closed:
                    # Late auxiliary records (e.g. background memory extraction) open-append-close
                    # so no file handle can ever leak after the foreground turn finishes.
                    with self.path.open('a', encoding='utf-8') as stream:
                        stream.write(encoded)
                        stream.flush()
                else:
                    if self._stream is None or self._stream.closed:
                        self._stream = self.path.open('a', encoding='utf-8')
                    self._stream.write(encoded)
                    self._stream.flush()
            except (OSError, TypeError, ValueError):
                stream = self._stream
                self._stream = None
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
                # Observability must not abort a user's task or leak prompt data in errors.
                logging.getLogger(__name__).warning('请求诊断记录无法写入；任务继续执行')
            if self.metrics is not None:
                try:
                    self.metrics.observe(event, values)
                except (OSError, TypeError, ValueError):
                    logging.getLogger(__name__).warning('轮次统计无法写入；任务继续执行')

    def begin(self, request, iteration, *, purpose: str | None = None, model: str = '', provider: str = ''):
        request_id = uuid4().hex
        started = time.perf_counter()
        tools_meta = self._cached_tools_meta(request.tools)
        instructions_hash = digest(request.system.stable)
        tools_hash = digest([{'name': t['name'], 'definition_hash': t['definition_hash']} for t in tools_meta])
        overrides: dict[str, object] = {}
        if purpose:
            overrides['purpose'] = purpose
        if model:
            overrides['model'] = model
        if provider:
            overrides['provider'] = provider
        self.write('request', request_id=request_id, iteration=iteration,
                   usage_by_category=categories(request.usage_by_category),
                   instructions_hash=instructions_hash,
                   system_stable_hash=instructions_hash,
                   tools_hash=tools_hash,
                   environment_hash=digest(request.system.environment), reminder_hash=digest(request.reminder),
                   message_count=len(request.messages),
                   images={'attached': sum(len(m.images) for m in request.messages if m.role == 'user'),
                           'tool_results': sum(r.image is not None for m in request.messages for r in m.tool_results)},
                   tools=tools_meta,
                   tool_policy=self.context.get('tool_policy', {}) if not purpose else {},
                   ui_workflow=({key: value for key, value in self.context.get('ui_workflow', {}).items()
                                 if (key in {'active', 'game'} and type(value) is bool)
                                 or (key in {'screenshots', 'pending_screenshots'} and type(value) is int and value >= 0)
                                 or (key == 'visual_channel' and isinstance(value, str)
                                     and value in {'unknown', 'direct', 'review_ui', 'unavailable'})}
                                if not purpose else {}),
                   mcp_connections=({name: state for name, state in self.context.get('mcp_connections', {}).items()
                                     if state in ('connected', 'failed', 'unavailable')}
                                    if not purpose else {}),
                   generation={**({'max_output_tokens': request.max_output_tokens} if request.max_output_tokens else {}),
                               'routine_continuation': request.routine_continuation},
                   **overrides)

        def record(event, **fields):
            fields.setdefault('elapsed_ms', round((time.perf_counter() - started) * 1000, 3))
            if purpose:
                fields.setdefault('purpose', purpose)
            if model:
                fields.setdefault('model', model)
            if provider:
                fields.setdefault('provider', provider)
            if event == 'transport':
                prefix = fields.get('prefix_hash')
                hashes = fields.pop('input_hashes', [])
                fields['input_hash'] = digest(hashes)
                fields['history_prefix_hash'] = digest(hashes[:-1]) if len(hashes) > 1 else digest([])
                fields['input_items'] = len(hashes)
                fields['shared_input_items'] = None
                # Auxiliary calls (compact / reply_review / ui_review / memory) use separate
                # prompts and must never overwrite the main turn's prompt-cache continuity baseline.
                if not purpose:
                    with self._lock:
                        previous = self._previous_transport
                        if previous is not None:
                            shared = 0
                            if previous[0] == prefix:
                                for old, new in zip(previous[1], hashes):
                                    if old != new:
                                        break
                                    shared += 1
                            fields['shared_input_items'] = shared
                        self._previous_transport = (prefix, hashes)
            self.write(event, request_id=request_id, iteration=iteration, **fields)
        record._trace = self
        request.audit = record
        return record
