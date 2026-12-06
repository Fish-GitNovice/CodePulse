"""Bounded automatic memory updates, independent of a foreground model lease."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from .extractor import MemoryExtractor

SIGNALS = ('记住', '记忆', '别忘', '以后', '偏好', 'remember', 'memo', 'prefer', '不要再', '下次',
           '纠正', '更正', '说错', 'correction')
_SIGNALS_RE = re.compile('|'.join(re.escape(word) for word in SIGNALS), re.IGNORECASE)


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
        if (m.content and m.role in {'user', 'assistant'}
                and not m.tool_results and not m.tool_uses and m.turn_status != 'steering_pending'):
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
    def __init__(self, manager, provider_config, *, provider_factory=None):
        self.manager, self.config = manager, provider_config
        self.provider_factory = provider_factory
        self.turns = 0
        self.pending = None
        self.task = None
        self.closed = False
        self.last_error = ''

    def submit(self, conversation):
        if self.closed:
            return None
        self.turns += 1
        user = next((m.content for m in reversed(conversation.messages()) if m.role == 'user' and m.content), '')
        if self.turns % 5 and not any(word in user.lower() for word in SIGNALS):
            return None
        # Capture immutable text and the project-specific manager now. Switching
        # projects or clearing the foreground conversation cannot retarget it.
        self.pending = snapshot(conversation)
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
            try:
                # Re-resolve model capabilities and discard foreground reasoning.
                config = background_config(
                    self.config.for_background_model(getattr(self.config, 'summary_model', '') or self.config.model),
                    max_output_tokens=2048, reset_reasoning=True,
                )
                provider = (self.provider_factory or new_provider)(config)
                extractor = MemoryExtractor(provider, self.manager)
                async with asyncio.timeout(45):
                    await extractor.extract(context, raise_errors=True)
                    while self.pending is not None and not self.closed:
                        context, self.pending = self.pending, None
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
