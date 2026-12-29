"""Bounded automatic memory updates, independent of a foreground model lease."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from .extractor import MemoryExtractor, is_memory_source

SIGNALS = ('记住', '别忘', '偏好', '不要再', '纠正', '更正', '说错', '请记忆', '保存到记忆')
_SIGNALS_RE = re.compile(
    '|'.join(re.escape(word) for word in SIGNALS)
    + r'|\b(?:remember|memo|prefer|preference|correction)\b'
      r'|(?:以后|今后|下次)[，, \t]*(?:你|请|每|都|别|不要|只|默认|回答|回复|记得|必须|用|优先|按|一律)',
    re.IGNORECASE,
)


def _bounded_content(text, *, user):
    if len(text) <= 6000:
        return text
    ranges = [(0, 1200), (len(text) - 1200, len(text))]
    if user:
        # Preserve explicit preference/correction windows in their source order.
        for match in _SIGNALS_RE.finditer(text):
            ranges.append((max(0, match.start() - 160), min(len(text), match.end() + 440)))
            if len(ranges) >= 7:
                break
    merged = []
    for begin, end in sorted(ranges):
        if merged and begin <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((begin, end))
    return '\n[…省略资料…]\n'.join(text[begin:end] for begin, end in merged)


def snapshot(conversation):
    recent = []
    for m in reversed(conversation.messages()):
        if is_memory_source(m):
            recent.append(m)
            if len(recent) >= 12:
                break
    recent.reverse()
    records = [{'role': m.role, 'content': _bounded_content(m.content, user=m.role == 'user')}
               for m in recent]
    text = json.dumps(records, ensure_ascii=False)
    while len(text) > 60000:
        records.pop(0)
        text = json.dumps(records, ensure_ascii=False)
    return text


class AutomaticMemory:
    def __init__(self, manager, provider_config, *, provider_factory=None, session_dir=None, metrics_dir=None):
        self.manager, self.config = manager, provider_config
        self.provider_factory = provider_factory
        self.session_dir = session_dir
        self.metrics_dir = metrics_dir
        self.turns = 0
        self.pending = None
        self._pending_trace = (None, None, '')
        self.task = None
        self.closed = False
        self.last_error = ''

    def submit(self, conversation, *, session_dir=None, metrics_dir=None, turn_id: str = ''):
        if self.closed:
            return None
        self.turns += 1
        user = next((m.content for m in reversed(conversation.messages()) if m.role == 'user' and is_memory_source(m)), '')
        if self.turns % 5 and not _SIGNALS_RE.search(user):
            return None
        # Capture immutable text and the project-specific manager now. Switching
        # projects or clearing the foreground conversation cannot retarget it.
        self.pending = snapshot(conversation)
        self._pending_trace = (
            session_dir if session_dir is not None else self.session_dir,
            metrics_dir if metrics_dir is not None else self.metrics_dir,
            turn_id,
        )
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())
        return self.task

    async def _run(self):
        from ..llm import new_provider
        from ..reasoning import background_config
        from ..runtime_services import close_provider
        # One owned task drains coalesced snapshots, including submissions made
        # while its connection is closing. Failures never respawn in finally.
        failures = 0
        while self.pending is not None and not self.closed:
            provider = None
            context, self.pending = self.pending, None
            trace_dir, metrics_dir, turn_id = self._pending_trace
            try:
                # Re-resolve model capabilities and discard foreground reasoning.
                config = background_config(
                    self.config.for_background_model(getattr(self.config, 'summary_model', '') or self.config.model),
                    max_output_tokens=2048, reset_reasoning=True,
                )
                provider = (self.provider_factory or new_provider)(config)
                extractor = MemoryExtractor(
                    provider,
                    self.manager,
                    trace_dir=trace_dir,
                    metrics_dir=metrics_dir,
                    turn_id=turn_id,
                )
                async with asyncio.timeout(45):
                    await extractor.extract(context, raise_errors=True)
                    while self.pending is not None and not self.closed:
                        context, self.pending = self.pending, None
                        next_trace_dir, next_metrics_dir, next_turn_id = self._pending_trace
                        extractor.trace_dir = next_trace_dir
                        extractor.metrics_dir = next_metrics_dir
                        extractor.turn_id = next_turn_id
                        await extractor.extract(context, raise_errors=True)
                self.last_error = ''
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from ..llm.errors import NetworkError, RateLimitError
                self.last_error = f'{type(exc).__name__}: {exc}'
                logging.getLogger(__name__).warning('自动记忆更新未完成：%s', type(exc).__name__)
                failures += 1
                # Only retry transient failures, with a finite total budget.
                if isinstance(exc, (NetworkError, RateLimitError, TimeoutError)) and failures < 3:
                    self.pending = self.pending or context
                    delay = max(2 ** failures, float(getattr(exc, 'retry_after', 0) or 0))
                    if delay <= 8:
                        await asyncio.sleep(delay)
                        continue
                return
            finally:
                try:
                    await close_provider(provider)
                except Exception:
                    logging.getLogger(__name__).debug('记忆模型连接关闭失败', exc_info=True)

    async def close(self):
        self.closed = True
        self.pending = None
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
