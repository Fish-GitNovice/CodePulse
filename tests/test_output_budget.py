"""单轮输出预算：按 DeepSeek 官方档位推导，而不是一个固定 4096。

背景：DeepSeek V4 的思考默认开启，官方口径（deepseek-recipe 的
``resolve_max_tokens``）是不思考 8192、思考 65536、max effort 131072。
沿用 4096 时推理过程会把预算吃光，正文还没开始就撞 ``length``——
openai-compat 遇到 ``length`` 直接抛异常，用户看到的是"一开思考就报错"。

这里守三件事：
1. 只对 DeepSeek 家族推导，别家模型一个字都不改；
2. 用户显式配了预算就照用（4096 是"没配过"的哨兵）；
3. 推导结果真的进了请求体，且极致档不会把预算调小。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from codepulse.capability import apply_output_budget
from codepulse.config import ProviderConfig
from codepulse.llm import Message, Request
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.llm.openai_provider import OpenAIProvider
from codepulse.reasoning import output_budget


def cfg(**overrides) -> ProviderConfig:
    base = dict(name="d", protocol="openai-compat", api_key="k", model="deepseek-flash")
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


# ── 纯函数：档位推导 ────────────────────────────────────────

@pytest.mark.parametrize("profile,default", [("legacy", 4096), ("slim", 16_384)])
def test_non_deepseek_keeps_the_configured_budget(monkeypatch, profile, default):
    """别家模型的思考成本差异太大，放大预算属于瞎猜。"""
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", profile)
    assert output_budget(cfg(model="gpt-test")) == default
    assert output_budget(cfg(model="gpt-test", max_output_tokens=2048)) == 2048


def test_deepseek_defaults_to_the_thinking_tier():
    """服务端思考默认开启，所以默认就该给思考档的预算。"""
    assert output_budget(cfg(model="deepseek-flash")) == 65_536
    assert output_budget(cfg(model="deepseek-v4-pro")) == 65_536


def test_deepseek_without_thinking_uses_the_smaller_tier():
    config = cfg(params={"extra_body": {"thinking": {"type": "disabled"}}})
    assert output_budget(config) == 8192


def test_deepseek_max_effort_gets_the_top_tier():
    assert output_budget(cfg(model="deepseek-v4.1-flash-1017", params={"reasoning_effort": "max"})) == 131_072
    assert output_budget(cfg(context_window=1_000_000, params={"reasoning_effort": "max"})) == 131_072
    assert output_budget(cfg(model="deepseek-v4-pro", params={"reasoning_effort": "max"})) == 131_072
    # An unknown dated variant has the 128K fallback window unless explicitly set.
    assert output_budget(cfg(model="deepseek-v4-pro-0813", params={"reasoning_effort": "max"})) == 64_000
    assert output_budget(cfg(model="deepseek-v4-pro-0813", context_window=1_000_000,
                             params={"reasoning_effort": "max"})) == 131_072
    # 显式 200K 窗口的模型同样受 window // 2 约束，避免 131K 输出预留把 200K 可用输入压垮。
    assert output_budget(cfg(model="deepseek-v4-pro-0813", context_window=200_000,
                             params={"reasoning_effort": "max"})) == 100_000


def test_explicit_budget_wins():
    assert output_budget(cfg(max_output_tokens=2048)) == 2048
    assert output_budget(cfg(max_output_tokens=40_000)) == 40_000


@pytest.mark.parametrize("profile,default", [("legacy", 4096), ("slim", 16_384)])
def test_unset_budget_derives_from_the_model(monkeypatch, profile, default):
    """None 才是"没配过"：交给模型官方档位推导。"""
    assert output_budget(cfg(max_output_tokens=None)) == 65_536
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", profile)
    assert output_budget(cfg(model="gpt-test")) == default


def test_explicit_4096_is_honored():
    """4096 不再当哨兵：用户写了 4096，发出去的就是 4096。"""
    assert output_budget(cfg(max_output_tokens=4096)) == 4096


def test_budget_never_exceeds_half_the_window():
    """另一半要留给输入，否则请求会被 API 直接拒绝。"""
    assert output_budget(cfg(context_window=8_000)) == 4_000


def test_clamp_keeps_a_usable_floor():
    assert output_budget(cfg(context_window=1_000)) == 1024


# ── 请求体：推导结果真的发出去了 ────────────────────────────

class _Captured(Exception):
    """桩拿到请求体就抛出来，省得造完整事件流。"""


def _compat(captured: dict, config: ProviderConfig) -> OpenAICompatProvider:
    class _Completions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise _Captured("stop")

    provider = OpenAICompatProvider(config)
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    return provider


def _responses(captured: dict, config: ProviderConfig) -> OpenAIProvider:
    class _Responses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            raise _Captured("stop")

    provider = OpenAIProvider(config)
    provider._client = SimpleNamespace(responses=_Responses())
    return provider


def _capture(provider) -> None:
    async def drain():
        async for _ in provider.stream(Request(messages=[Message("user", "hi")])):
            pass

    with pytest.raises(_Captured):
        asyncio.run(drain())


def test_compat_sends_the_derived_budget():
    captured: dict = {}
    _capture(_compat(captured, cfg()))
    assert captured["max_tokens"] == 65_536


def test_responses_sends_the_derived_budget():
    captured: dict = {}
    _capture(_responses(captured, cfg(protocol="openai")))
    assert captured["max_output_tokens"] == 65_536


@pytest.mark.parametrize("profile,default", [("legacy", 4096), ("slim", 16_384)])
def test_anthropic_provider_uses_the_derived_budget(monkeypatch, profile, default):
    """anthropic 协议同样要按 DeepSeek 档位推导，而不是固定 4096。"""
    from codepulse.llm.anthropic_provider import AnthropicProvider

    assert AnthropicProvider(cfg(protocol="anthropic"))._max_output_tokens == 65_536
    disabled = cfg(protocol="anthropic", params={"extra_body": {"thinking": {"type": "disabled"}}})
    assert AnthropicProvider(disabled)._max_output_tokens == 8_192
    claude = cfg(protocol="anthropic", model="claude-sonnet-4-6")
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", profile)
    assert AnthropicProvider(claude)._max_output_tokens == default


def test_request_level_budget_still_overrides_the_derived_one():
    """压缩摘要走请求级覆盖，不能被推导值盖掉。"""
    captured: dict = {}
    provider = _compat(captured, cfg())

    async def drain():
        async for _ in provider.stream(Request(messages=[Message("user", "hi")], max_output_tokens=20_000)):
            pass

    with pytest.raises(_Captured):
        asyncio.run(drain())
    assert captured["max_tokens"] == 20_000


# ── 与能力档位的相互作用 ────────────────────────────────────

def test_thorough_never_shrinks_a_larger_base_budget():
    """基预算 65536 时，极致档的 8192 是下限而不是固定值。"""
    provider = SimpleNamespace(_max_output_tokens=65_536)
    apply_output_budget(provider, "thorough")
    assert provider._max_output_tokens == 65_536

    apply_output_budget(provider, "fast")
    assert provider._max_output_tokens == 1024

    apply_output_budget(provider, "balanced")
    assert provider._max_output_tokens == 65_536


@pytest.mark.parametrize("model", ["o1", "o3", "o4", "gpt-5-pro", "gpt-6.1-sol"])
def test_foreground_mandatory_reasoning_models_get_mandatory_budget_floor(model):
    config = cfg(protocol="openai", model=model)
    assert output_budget(config) == 16_384
    assert OpenAIProvider(config)._max_output_tokens == 16_384


def test_active_optional_reasoning_raises_foreground_budget_above_4096():
    from codepulse.reasoning import with_reasoning_level

    config = with_reasoning_level(cfg(protocol="anthropic", model="claude-opus-4-6"), "max")
    assert output_budget(config) == 18_432


def test_zhipu_glm53_forced_reasoning_budget_and_effort():
    from codepulse.reasoning import (
        budget_dialect,
        can_disable_thinking,
        effective_thinking,
        reasoning_active,
        reasoning_options,
        with_reasoning_level,
    )

    config = cfg(provider="zhipu", model="glm-5.3-flash", context_window=512_000)
    assert not budget_dialect(config)
    assert not can_disable_thinking(config)
    assert effective_thinking(config) is True
    assert reasoning_active(config) is True
    assert reasoning_options(config) == (("low", "low"), ("high", "high"), ("max", "max"))
    assert output_budget(config) == 65_536

    high_cfg = with_reasoning_level(config, "high")
    assert high_cfg.params["reasoning_effort"] == "high"
    assert output_budget(high_cfg) == 65_536

    max_cfg = with_reasoning_level(config, "max")
    assert max_cfg.params["reasoning_effort"] == "max"
    assert output_budget(max_cfg) == 131_072

    assert output_budget(cfg(provider="zhipu", model="glm-5.3-flash", max_output_tokens=16_384)) == 16_384

    # DashScope 渠道仍走既有 budget 方言，不受影响
    ds_cfg = cfg(provider="dashscope", model="glm-5.3")
    assert budget_dialect(ds_cfg) is True


def test_moonshot_kimi_k3_and_prefixed_deepseek_variants():
    from codepulse.reasoning import (
        budget_dialect,
        can_disable_thinking,
        effective_thinking,
        reasoning_active,
        reasoning_options,
        with_reasoning_level,
    )

    kimi = cfg(provider="moonshot", model="kimi-k3", context_window=512_000)
    assert not budget_dialect(kimi)
    assert not can_disable_thinking(kimi)
    assert effective_thinking(kimi) is True
    assert reasoning_active(kimi) is True
    assert reasoning_options(kimi) == (("low", "low"), ("high", "high"), ("max", "max"))
    assert output_budget(kimi) == 131_072
    assert with_reasoning_level(kimi, "high").params["reasoning_effort"] == "high"

    prefixed = cfg(provider="", model="raccoon/sn-deepseek-v4-1-flash-1214", context_window=512_000)
    assert effective_thinking(prefixed) is True
    assert reasoning_active(prefixed) is True
    assert reasoning_options(prefixed) == (("low", "low"), ("high", "high"), ("max", "max"))
    assert output_budget(prefixed) == 65_536
    assert with_reasoning_level(prefixed, "high").params["reasoning_effort"] == "high"
