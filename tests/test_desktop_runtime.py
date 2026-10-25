import asyncio
from types import SimpleNamespace

import pytest

from codepulse import desktop_runtime
from codepulse.llm import Message, Request, TextDelta
from codepulse.llm.errors import NetworkError, UpstreamError


def test_silent_model_stream_times_out_and_is_closed(monkeypatch):
    monkeypatch.setattr(desktop_runtime, "MODEL_IDLE_TIMEOUT", .02)
    closed = []
    class Provider:
        async def stream(self, request):
            try:
                await asyncio.sleep(10)
                yield TextDelta("unreachable")
            finally:
                closed.append(True)
    async def run():
        provider = desktop_runtime.DesktopProvider(Provider(), SimpleNamespace())
        # 必须是 UpstreamError（NetworkError 家族）：Agent 循环的自动重试只认
        # 这一组。归成基类 LLMError 会绕过重试、直接判死整轮。
        with pytest.raises(UpstreamError, match="没有返回数据") as caught:
            async for _ in provider.stream(object()):
                pass
        assert isinstance(caught.value, NetworkError)
        assert "仍保留在对话中" in str(caught.value)
    asyncio.run(run())
    assert closed


def test_deadline_resets_for_each_visible_stream_event(monkeypatch):
    monkeypatch.setattr(desktop_runtime, "MODEL_IDLE_TIMEOUT", .2)
    class Provider:
        async def stream(self, request):
            for _ in range(4):
                await asyncio.sleep(.08)
                yield TextDelta("字")
    async def run():
        provider = desktop_runtime.DesktopProvider(Provider(), SimpleNamespace())
        return [event.text async for event in provider.stream(object())]
    assert asyncio.run(run()) == ["字"]*4


def test_idle_budget_follows_explicitly_configured_timeout():
    # 未配置 timeout：默认 75 秒；显式配置表达「愿意等多久」，预算随之放大，
    # 且略小于 SDK 读超时（0.9 倍），让看门狗先一步给出可读错误并触发重试。
    assert desktop_runtime.idle_timeout(SimpleNamespace()) == desktop_runtime.MODEL_IDLE_TIMEOUT
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=None)) == desktop_runtime.MODEL_IDLE_TIMEOUT
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=300)) == 270.0
    # 配置得比默认还短时由 SDK 读超时兜底，看门狗不缩水、保持原有灵敏度。
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=30)) == desktop_runtime.MODEL_IDLE_TIMEOUT
    provider = desktop_runtime.DesktopProvider(SimpleNamespace(), SimpleNamespace(timeout=300))
    assert provider._idle_timeout == 270.0


def test_sdk_hidden_retries_disabled_and_http_client_closed():
    from codepulse.config import ProviderConfig
    from codepulse.llm.openai_provider import OpenAIProvider
    cfg = ProviderConfig("test", "openai", "test-key", "test-model")
    provider = desktop_runtime.DesktopProvider(OpenAIProvider(cfg), cfg)
    assert provider.provider._client.max_retries == 0
    assert provider.provider._client.timeout == 90
    asyncio.run(provider.close())
    assert provider.provider._client.is_closed()


def test_attachment_content_reaches_model_without_changing_saved_messages():
    seen = []
    class Provider:
        async def stream(self, request):
            seen.append(request)
            yield TextDelta("ok")
    original = Request(messages=[Message(role="user", content="解释这个文件")])
    async def run():
        provider = desktop_runtime.DesktopProvider(Provider(), SimpleNamespace(),
                                                   attachment_context='[{"path":"brief.txt","content":"需求"}]')
        return [event.text async for event in provider.stream(original)]
    assert asyncio.run(run()) == ["ok"]
    assert "brief.txt" in seen[0].messages[0].content
    assert "需求" in seen[0].messages[0].content
    assert original.messages[0].content == "解释这个文件"
