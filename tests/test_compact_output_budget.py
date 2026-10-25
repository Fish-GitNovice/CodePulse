"""摘要输出预算下发的回归测试。

背景：``SUMMARY_OUTPUT_RESERVE`` 此前只用来**扣减输入预算**，摘要请求本身不带
输出预算，实际吃 provider 的 ``max_output_tokens``（默认 4096）。长历史写不完就被
截断，而 openai-compat 遇到 ``length`` 是直接抛异常、不是降级——于是每次压缩都失败，
连续三次把整个会话的自动压缩停掉。

这里守两件事：

1. 请求级预算真的进了请求体（三种协议各自的字段名）；
2. **没传**请求级预算时沿用 provider 配置——桌面端每一轮都走这条默认路径，
   行为必须一字不变。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import Message, Request
from codepulse.llm.anthropic_provider import AnthropicProvider
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.llm.openai_provider import OpenAIProvider


class _Captured(Exception):
    """哨兵：桩拿到请求体就抛出来，省得为每种协议造完整事件流。"""


def _config(protocol: str, **overrides) -> ProviderConfig:
    base = dict(name="t", protocol=protocol, api_key="k", model="gpt-test", max_output_tokens=4096)
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


def _compat(captured: dict) -> OpenAICompatProvider:
    class _Completions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise _Captured("stop")

    provider = OpenAICompatProvider(_config("openai-compat"))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    return provider


def _responses(captured: dict) -> OpenAIProvider:
    class _Responses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise _Captured("stop")

    provider = OpenAIProvider(_config("openai"))
    provider._client = SimpleNamespace(responses=_Responses())
    return provider


def _anthropic(captured: dict, **overrides) -> AnthropicProvider:
    def _stream(**kwargs):
        captured.update(kwargs)
        raise _Captured("stop")

    provider = AnthropicProvider(_config("anthropic", **overrides))
    provider._client = SimpleNamespace(messages=SimpleNamespace(stream=_stream))
    return provider


def _capture(provider, request) -> None:
    async def drain():
        async for _ in provider.stream(request):
            pass

    with pytest.raises(_Captured):
        asyncio.run(drain())


BUILDERS = [
    pytest.param(_compat, "max_tokens", id="openai-compat"),
    pytest.param(_responses, "max_output_tokens", id="openai"),
    pytest.param(_anthropic, "max_tokens", id="anthropic"),
]


@pytest.mark.parametrize("build, field", BUILDERS)
def test_request_level_budget_reaches_every_protocol(build, field):
    captured: dict = {}
    _capture(build(captured), Request(messages=[Message("user", "hi")], max_output_tokens=20_000))
    assert captured[field] == 20_000


@pytest.mark.parametrize("build, field", BUILDERS)
def test_provider_default_budget_is_kept_when_the_request_has_none(build, field):
    """桌面端每一轮都不带这个字段，必须仍然用 provider 配置的 4096。"""
    captured: dict = {}
    _capture(build(captured), Request(messages=[Message("user", "hi")]))
    assert captured[field] == 4096


def test_anthropic_thinking_budget_follows_the_effective_max_tokens():
    """thinking 预算必须小于 max_tokens。

    请求级预算把 max_tokens 压低时，若 thinking 预算还按 provider 配置推导，
    就会发出 ``budget_tokens > max_tokens`` 的非法组合，被 API 直接拒。
    """
    captured: dict = {}
    _capture(_anthropic(captured, thinking=True), Request(messages=[Message("user", "hi")], max_output_tokens=2_048))
    assert captured["max_tokens"] == 2_048
    assert captured["thinking"]["budget_tokens"] < captured["max_tokens"]


def test_anthropic_thinking_budget_unchanged_without_an_override():
    captured: dict = {}
    _capture(_anthropic(captured, thinking=True), Request(messages=[Message("user", "hi")]))
    assert captured["max_tokens"] == 4096
    # 固定思考预算给正文留一半：此前 max_tokens - 1 会让长思考吃光输出额度，
    # 正文被截断、整轮按"响应不完整"作废（见 _fixed_thinking_budget）。
    assert captured["thinking"]["budget_tokens"] == 2048
