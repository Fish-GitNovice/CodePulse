"""Bounded automatic memory updates, independent of a foreground model lease."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace

from .extractor import MemoryExtractor

SIGNALS = ('记住', '记忆', '别忘', '以后', '偏好', 'remember', 'memo', 'prefer', '不要再', '下次')


def snapshot(conversation):
    messages = [m for m in conversation.messages() if m.content and m.role in {'user', 'assistant'}]
    records = [{'role': m.role, 'content': m.content[-6000:]} for m in messages[-12:]]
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
        provider = None
        try:
            # 记忆提取是后台小请求：额度小、也不该把前台的推理档位带进来——
            # 思考模型会把 2048 全花在推理上，正文一个字都写不出来。
            config = background_config(
                replace(self.config, model=getattr(self.config, 'summary_model', '') or self.config.model),
                max_output_tokens=2048,
            )
            provider = (self.provider_factory or new_provider)(config)
            extractor = MemoryExtractor(provider, self.manager)
            async with asyncio.timeout(45):
                while self.pending is not None:
                    context, self.pending = self.pending, None
                    await extractor.extract(context)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).debug('自动记忆更新未完成', exc_info=True)
        finally:
            try:
                await close_provider(provider)
            except Exception:
                logging.getLogger(__name__).debug('记忆模型连接关闭失败', exc_info=True)
            if self.pending is not None and not self.closed:
                self.task = asyncio.create_task(self._run())

    async def close(self):
        self.closed = True
        self.pending = None
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
