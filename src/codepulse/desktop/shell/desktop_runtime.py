"""Bound desktop model waits and close HTTP clients before their loop exits."""
from __future__ import annotations

import asyncio
from dataclasses import is_dataclass, replace

from codepulse.llm import Request
from codepulse.llm.errors import UpstreamError
from codepulse.request_trace import digest


# 首包阶段包含建连、图片上传和上游排队，不能按普通空闲计算；真正拿到第一个
# 可显示事件之后，继续沉默就说明流已经断开，按更短的空闲预算收尾。
MODEL_FIRST_EVENT_TIMEOUT = 300.0
MODEL_IDLE_TIMEOUT = 120.0
# 看门狗只负责「检测」：断流必须归入 UpstreamError（NetworkError 家族），
# Agent 循环的自动重试才会接管——指数退避、可见的重试提示、干净重放
# （工具结果已在对话里，图像生成这类长任务不会重跑）。归成基类 LLMError
# 会被当作终态失败直接判死整轮，长工具调用之后的中转站抖动就没救了。


def _budget(config, default: float) -> float:
    """预算取默认值与用户超时配置 0.9 倍的较大者。

    默认值本身就是产品预算。用户显式配置的 timeout 表达「愿意等多久」，
    看门狗略早于 SDK 的读超时触发（0.9 倍），保住更可读的错误文案与自动
    重试路径，而不是让底层抛出一堆裸的协议异常。配置得比默认还短时不缩水：
    那种场景交给 SDK 读超时兜底，看门狗保持自己的灵敏度。
    """
    configured = getattr(config, "timeout", None)
    if configured is None:
        return default
    return max(default, float(configured) * 0.9)


def first_event_timeout(config) -> float:
    """等第一个可显示事件的预算（含建连、上传与排队）。"""
    return _budget(config, MODEL_FIRST_EVENT_TIMEOUT)


def idle_timeout(config) -> float:
    """首事件之后，两个可显示事件之间允许的最长静默。"""
    return _budget(config, MODEL_IDLE_TIMEOUT)


async def pool_provider_client(provider, config, pool, leases):
    """Borrow a transport for any model role with identical connection settings.

    Providers retain their own model/output options; only their HTTP client is
    shared. The project pool owns borrowed clients until shutdown or retirement.
    """
    client = getattr(provider, '_client', None)
    if pool is None or client is None:
        return False
    key = digest({name: getattr(config, name, None) for name in
                  ('protocol', 'api_key', 'base_url', 'headers', 'timeout', 'max_retries')})
    async def create():
        return client
    try:
        lease = await pool.acquire('llm', key, create, reusable=lambda resource: not resource.is_closed())
    except BaseException:
        await client.close()
        raise
    leases.append(lease)
    provider._client = lease.resource
    if lease.resource is not client:
        await client.close()
    return True


def desktop_transport_config(config):
    """Apply desktop SDK transport defaults before client creation and pooling.

    Keep watchdog budgets bound to the caller's original ``config`` while
    constructing and pooling ``openai``/``openai-compat`` SDK clients with the
    exact ``timeout``/``max_retries`` they will run with.
    """
    if getattr(config, "protocol", "") not in {"openai", "openai-compat"} or not is_dataclass(config):
        return config
    updates = {}
    if getattr(config, "timeout", None) is None:
        updates["timeout"] = 600.0
    if getattr(config, "max_retries", None) is None:
        updates["max_retries"] = 0
    return replace(config, **updates) if updates else config


class DesktopProvider:
    def __init__(self, provider, config, attachment_context=""):
        self.provider = provider
        self.attachment_context = attachment_context
        self._first_event_timeout = first_event_timeout(config)
        self._idle_timeout = idle_timeout(config)
        client = getattr(provider, "_client", None)
        if getattr(config, "protocol", "") in {"openai", "openai-compat"} and client is not None:
            # The agent owns visible retries; SDK retries would silently hold
            # the desktop at "thinking" for several minutes after a relay 502.
            defaults = {}
            if getattr(config, 'timeout', None) is None and getattr(client, 'timeout', None) != 600.0:
                # The watchdog is the user-facing guard (300s first byte, 120s
                # mid-stream silence). The HTTP read timeout is only a backstop
                # for a truly hung socket, so it must not be tighter than the
                # image upload / upstream queueing path we intentionally allow.
                defaults['timeout'] = 600.0
            if getattr(config, 'max_retries', None) is None and getattr(client, 'max_retries', None) != 0:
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
        first_event = True
        try:
            while True:
                budget = self._first_event_timeout if first_event else self._idle_timeout
                try:
                    event = await asyncio.wait_for(anext(events), budget)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    if first_event:
                        detail = f"模型接口在 {budget:g} 秒内没有收到可显示事件（含连接、图片上传与排队时间）。"
                    else:
                        detail = f"模型接口连续 {budget:g} 秒没有收到可显示事件。"
                    raise UpstreamError(
                        detail
                        + "本轮已完成的工具结果仍保留在对话中，发送新消息即可接着进行；"
                        "也可以稍后重试或切换可用模型。"
                    ) from None
                first_event = False
                yield event
        finally:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()

    async def close(self):
        client = getattr(self.provider, "_client", None)
        if client is not None:
            await client.close()
