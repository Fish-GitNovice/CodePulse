"""Bound desktop model waits and close HTTP clients before their loop exits."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from .llm import Request
from .llm.errors import UpstreamError


MODEL_IDLE_TIMEOUT = 75.0
# 看门狗只负责「检测」：断流必须归入 UpstreamError（NetworkError 家族），
# Agent 循环的自动重试才会接管——指数退避、可见的重试提示、干净重放
# （工具结果已在对话里，图像生成这类长任务不会重跑）。归成基类 LLMError
# 会被当作终态失败直接判死整轮，长工具调用之后的中转站抖动就没救了。


def idle_timeout(config) -> float:
    """空闲看门狗的预算。

    默认 75 秒；用户显式配置的 timeout 表达的是「愿意等多久」，预算随之
    放大到其 0.9 倍——略先于 SDK 的读超时触发，保住更可读的错误文案与
    自动重试路径，而不是让底层抛出一堆裸的协议异常。
    """
    configured = getattr(config, "timeout", None)
    if configured is None:
        return MODEL_IDLE_TIMEOUT
    return max(MODEL_IDLE_TIMEOUT, float(configured) * 0.9)


class DesktopProvider:
    def __init__(self, provider, config, attachment_context=""):
        self.provider = provider
        self.attachment_context = attachment_context
        self._idle_timeout = idle_timeout(config)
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
                    event = await asyncio.wait_for(anext(events), self._idle_timeout)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    raise UpstreamError(
                        f"模型接口连续 {self._idle_timeout:g} 秒没有返回数据。"
                        "本轮已完成的工具结果仍保留在对话中，发送新消息即可接着进行；"
                        "也可以检查中转站状态、稍后再试或切换可用模型。"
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
