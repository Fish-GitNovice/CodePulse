"""上下文超限的判定只有一处（`llm/errors.looks_like_prompt_too_long`）。

三家协议、各家 SDK、以及中转站对同一件事的措辞都不一样：`context_length_exceeded`、
`maximum context length`、`prompt is too long`、`too many tokens`……以前每个
provider 各抄一份关键词表，改一家忘一家就会出现"同一份对话在 A 家自动压缩、
在 B 家直接红字报错"。这里钉住两件事：

1. 关键词表本身能认出这些写法、也不会把普通 4xx 误判成超限；
2. 三个 provider 真的都走这一份判定。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import anthropic as _anthropic
import httpx
import openai as _openai
import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import Message, Request
from codepulse.llm.anthropic_provider import AnthropicProvider
from codepulse.llm.errors import PromptTooLongError, looks_like_prompt_too_long
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.llm.openai_provider import OpenAIProvider


@pytest.mark.parametrize("detail", [
    "Error code: 400 - {'error': {'code': 'context_length_exceeded'}}",
    "This model's maximum context length is 8192 tokens",
    "prompt is too long: 210000 tokens > 200000 maximum",
    "too many tokens in the request",
    "the request exceeds the model's context window",
    "prompttoolong",
    "conversation is too long",
])
def test_known_wording_is_recognised(detail):
    assert looks_like_prompt_too_long(detail)


@pytest.mark.parametrize("detail", [
    "",
    None,
    "invalid api key",
    "permission denied for this model",
    "rate limit reached",
    "内容审核未通过",
])
def test_unrelated_failures_are_not_mistaken_for_overflow(detail):
    assert not looks_like_prompt_too_long(detail)


def _openai_error(message: str, status: int = 400):
    request = httpx.Request("POST", "https://upstream.test/v1/responses")
    return _openai.APIStatusError(message, response=httpx.Response(status, request=request), body=None)


def _anthropic_error(message: str, status: int = 400):
    request = httpx.Request("POST", "https://upstream.test/v1/messages")
    return _anthropic.APIStatusError(message, response=httpx.Response(status, request=request), body=None)


def _config(protocol: str) -> ProviderConfig:
    return ProviderConfig(name="t", protocol=protocol, api_key="k", model="gpt-5.5")


def _provider(protocol: str, error: Exception):
    """构造一个 stream() 一开口就抛 ``error`` 的 provider。"""
    if protocol == "openai":
        class _Responses:
            async def create(self, **kwargs):
                raise error

        provider = OpenAIProvider(_config("openai"))
        provider._client = SimpleNamespace(responses=_Responses())
        return provider

    if protocol == "openai-compat":
        class _Completions:
            async def create(self, **kwargs):
                raise error

        provider = OpenAICompatProvider(_config("openai-compat"))
        provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
        return provider

    def _stream(**kwargs):
        raise error

    provider = AnthropicProvider(_config("anthropic"))
    provider._client = SimpleNamespace(messages=SimpleNamespace(stream=_stream))
    return provider


def _drain(provider):
    async def run():
        return [event async for event in provider.stream(Request(messages=[Message(role="user", content="hi")]))]

    return asyncio.run(run())


@pytest.mark.parametrize("protocol", ["openai", "openai-compat", "anthropic"])
@pytest.mark.parametrize("message", [
    "Error code: 400 - context_length_exceeded",
    "prompt is too long",
])
def test_every_protocol_maps_overflow_to_prompt_too_long(protocol, message):
    make_error = _anthropic_error if protocol == "anthropic" else _openai_error
    provider = _provider(protocol, make_error(message))

    with pytest.raises(PromptTooLongError) as caught:
        _drain(provider)
    # 上层靠这条异常决定"自动压缩"，文案要能直接给用户看。
    assert "上下文窗口" in str(caught.value)


@pytest.mark.parametrize("protocol", ["openai", "openai-compat", "anthropic"])
def test_plain_bad_request_stays_a_generic_llm_error(protocol):
    make_error = _anthropic_error if protocol == "anthropic" else _openai_error
    provider = _provider(protocol, make_error("invalid request: unknown field"))

    with pytest.raises(Exception) as caught:
        _drain(provider)
    assert not isinstance(caught.value, PromptTooLongError)
