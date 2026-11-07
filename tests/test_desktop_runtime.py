import asyncio
from types import SimpleNamespace

import pytest

from codepulse.desktop.shell import desktop_runtime
from codepulse.llm import Message, Request, TextDelta
from codepulse.llm.errors import NetworkError, UpstreamError


def test_silent_model_stream_times_out_and_is_closed(monkeypatch):
    monkeypatch.setattr(desktop_runtime, "MODEL_FIRST_EVENT_TIMEOUT", .02)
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
        with pytest.raises(UpstreamError, match="没有收到可显示事件") as caught:
            async for _ in provider.stream(object()):
                pass
        assert isinstance(caught.value, NetworkError)
        assert "仍保留在对话中" in str(caught.value)
    asyncio.run(run())
    assert closed


def test_first_event_budget_covers_upload_but_later_silence_still_fails(monkeypatch):
    # 首包允许长上传/排队；收到第一个事件后按更短的空闲预算收尾。
    monkeypatch.setattr(desktop_runtime, "MODEL_FIRST_EVENT_TIMEOUT", .2)
    monkeypatch.setattr(desktop_runtime, "MODEL_IDLE_TIMEOUT", .02)
    class Provider:
        async def stream(self, request):
            await asyncio.sleep(.05)   # 比空闲预算长，但仍在首包预算内
            yield TextDelta("首字")
            await asyncio.sleep(.05)   # 首个事件之后的静默：应被空闲预算截断
            yield TextDelta("不应到达")
    async def run():
        provider = desktop_runtime.DesktopProvider(Provider(), SimpleNamespace())
        with pytest.raises(UpstreamError, match="连续 0.02 秒没有收到可显示事件") as caught:
            async for _ in provider.stream(object()):
                pass
        return caught.value
    error = asyncio.run(run())
    assert "图片上传" not in str(error)


def test_deadline_resets_for_each_visible_stream_event(monkeypatch):
    monkeypatch.setattr(desktop_runtime, "MODEL_FIRST_EVENT_TIMEOUT", .2)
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


def test_budgets_follow_explicitly_configured_timeout():
    # 未配置 timeout：首包 300 秒、后续空闲 120 秒；显式配置表达「愿意等
    # 多久」，预算随之放大，且略小于 SDK 读超时（0.9 倍），让看门狗先一步
    # 给出可读错误并触发重试。
    assert desktop_runtime.first_event_timeout(SimpleNamespace()) == desktop_runtime.MODEL_FIRST_EVENT_TIMEOUT
    assert desktop_runtime.first_event_timeout(SimpleNamespace(timeout=None)) == desktop_runtime.MODEL_FIRST_EVENT_TIMEOUT
    assert desktop_runtime.first_event_timeout(SimpleNamespace(timeout=300)) == 300.0
    assert desktop_runtime.first_event_timeout(SimpleNamespace(timeout=600)) == 540.0
    assert desktop_runtime.idle_timeout(SimpleNamespace()) == desktop_runtime.MODEL_IDLE_TIMEOUT
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=None)) == desktop_runtime.MODEL_IDLE_TIMEOUT
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=300)) == 270.0
    # 配置得比默认还短时由 SDK 读超时兜底，看门狗不缩水、保持原有灵敏度。
    assert desktop_runtime.idle_timeout(SimpleNamespace(timeout=30)) == desktop_runtime.MODEL_IDLE_TIMEOUT
    provider = desktop_runtime.DesktopProvider(SimpleNamespace(), SimpleNamespace(timeout=600))
    assert provider._first_event_timeout == 540.0
    assert provider._idle_timeout == 540.0


def test_sdk_hidden_retries_disabled_and_http_client_closed():
    from codepulse.config import ProviderConfig
    from codepulse.llm.openai_provider import OpenAIProvider
    cfg = ProviderConfig("test", "openai", "test-key", "test-model")
    provider = desktop_runtime.DesktopProvider(OpenAIProvider(cfg), cfg)
    assert provider.provider._client.max_retries == 0
    # HTTP 读超时只做兜底，必须宽于首包看门狗和图片上传路径。
    assert provider.provider._client.timeout == 600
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
