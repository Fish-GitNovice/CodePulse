"""Per-turn diagnostic records with an allowlist, never raw prompt/tool data."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import time
from uuid import uuid4


def digest(value):
    encoded = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def effective_generation(kwargs):
    """Only these effective generation controls may enter an audit record."""
    values = {key: kwargs[key] for key in ('max_tokens', 'max_output_tokens', 'temperature', 'top_p')
              if isinstance(kwargs.get(key), (int, float)) and not isinstance(kwargs.get(key), bool)}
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


def record_transport(request, kwargs, protocol):
    recorder = getattr(request, 'audit', None)
    if recorder is not None:
        recorder('transport', protocol=protocol, generation=effective_generation(kwargs))


class TurnTrace:
    def __init__(self, directory: Path, *, turn_id='', provider='', model='', origin='main', context=None):
        self.path = directory / 'requests.jsonl'
        self.turn_id = turn_id or uuid4().hex
        self.provider, self.model, self.origin = provider, model, origin
        self.context = context or {}

    def write(self, event, **values):
        record = {'version': 1, 'time': time.time(), 'turn_id': self.turn_id,
                  'provider': self.provider, 'model': self.model, 'origin': self.origin,
                  'event': event, **values}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False)+'\n')
        except (OSError, TypeError, ValueError):
            # Observability must not abort a user's task or leak prompt data in errors.
            logging.getLogger(__name__).warning('请求诊断记录无法写入；任务继续执行')

    def begin(self, request, iteration):
        request_id = uuid4().hex
        self.write('request', request_id=request_id, iteration=iteration,
                   instructions_hash=digest(request.system.stable),
                   environment_hash=digest(request.system.environment), reminder_hash=digest(request.reminder),
                   message_count=len(request.messages),
                   tools=[{'name': t['name'], 'schema_hash': digest(t.get('input_schema', {}))} for t in request.tools],
                   tool_policy=self.context.get('tool_policy', {}),
                   mcp_connections={name: state for name, state in self.context.get('mcp_connections', {}).items()
                                    if state in ('connected', 'failed', 'unavailable')},
                   generation={'max_output_tokens': request.max_output_tokens} if request.max_output_tokens else {})

        def record(event, **fields):
            self.write(event, request_id=request_id, iteration=iteration, **fields)
        request.audit = record
        return record
