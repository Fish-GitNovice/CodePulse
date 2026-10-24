"""Bound desktop model waits and close HTTP clients before their loop exits."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from .llm import Request
from .llm.errors import LLMError


MODEL_IDLE_TIMEOUT = 75.0


class DesktopProvider:
    def __init__(self, provider, config, attachment_context=""):
        self.provider = provider
        self.attachment_context = attachment_context
        client = getattr(provider, "_client", None)
        if getattr(config, "protocol", "") in {"openai", "openai-compat"} and client is not None:
            # The agent owns visible retries; SDK retries would silently hold
            # the desktop at "thinking" for several minutes after a relay 502.
            defaults = {}
            if getattr(config, 'timeout', None) is None:
                defaults['timeout'] = 90.0
            if getattr(config, 'max_retries', None) is None:
                defaults['max_retries'] = 0
            if defaults:
                provider._client = client.with_options(**defaults)

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def stream(self, request, **kwargs):
        if self.attachment_context and isinstance(request, Request):
            messages = list(request.messages)
            for index in range(len(messages) - 1, -1, -1):
                message = messages[index]
                if message.role == "user" and not message.tool_results:
                    if message.attachment_context:
                        break  # The serializers already send persisted attachments.
                    messages[index] = replace(
                        message,
                        content=message.content + "\n\n用户提供的附加上下文：\n" + self.attachment_context,
                    )
                    request = replace(request, messages=messages)
                    break
        events = self.provider.stream(request, **kwargs).__aiter__()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(anext(events), MODEL_IDLE_TIMEOUT)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    raise LLMError(
                        f"模型接口连续 {MODEL_IDLE_TIMEOUT:g} 秒没有返回数据。"
                        "请检查中转站状态，稍后重新发送，或切换可用模型。"
                    ) from None
                yield event
        finally:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()

    async def close(self):
        client = getattr(self.provider, "_client", None)
        if client is not None:
            await client.close()
