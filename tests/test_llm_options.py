"""`client_options` / `generation_options` 单测：配置字段 → SDK kwargs。

这是"从填配置到成功调用模型"的**最后一米**：用户在设置页填的东西，
最终就是靠这两个函数变成构造参数和请求体参数的。填了不生效、或生效了却
把不该发的参数发出去（思考轮次里的 temperature），都是这里的问题。
"""

from __future__ import annotations

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import client_options, generation_options


def cfg(**overrides) -> ProviderConfig:
    base = dict(name="c", protocol="openai-compat", api_key="k", model="m",
                base_url="https://example.test/v1")
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


# ── 客户端构造参数 ──────────────────────────────────────────

def test_client_options_empty_when_nothing_is_configured():
    """没配就什么都不发，让 SDK 用自己的默认值。"""
    assert client_options(cfg()) == {}


def test_client_options_forwards_timeout_retries_and_headers():
    options = client_options(cfg(timeout=42.0, max_retries=5, headers={"X-Tenant": "acme"}))
    assert options == {"timeout": 42.0, "max_retries": 5, "default_headers": {"X-Tenant": "acme"}}


def test_client_options_copies_headers_so_callers_cannot_mutate_the_config():
    original = {"X-A": "1"}
    options = client_options(cfg(headers=original))
    options["default_headers"]["X-A"] = "mutated"
    assert original == {"X-A": "1"}


# ── 请求体采样参数 ──────────────────────────────────────────

def test_generation_options_empty_by_default():
    assert generation_options(cfg()) == {}


def test_generation_options_forwards_sampling():
    assert generation_options(cfg(temperature=0.3, top_p=0.9)) == {"temperature": 0.3, "top_p": 0.9}


def test_sampling_is_dropped_when_not_allowed():
    """思考轮次里 temperature 必须被略过——两家 API 都拒绝它和 thinking 同时出现。"""
    assert generation_options(cfg(temperature=0.3, top_p=0.9), allow_sampling=False) == {}


def test_params_are_passed_through():
    """目录和协议没预料到的参数走 `params` 逃生舱。"""
    options = generation_options(cfg(params={"reasoning_effort": "low", "seed": 7}))
    assert options == {"reasoning_effort": "low", "seed": 7}


def test_params_win_over_the_typed_fields():
    """`params` 最后合并，是明确的"以我为准"。"""
    options = generation_options(cfg(temperature=0.3, params={"temperature": 1.2}))
    assert options["temperature"] == 1.2


def test_params_are_still_sent_when_sampling_is_not_allowed():
    """略过的是采样字段，不是用户的逃生舱——否则思考模型就完全不可调了。"""
    options = generation_options(cfg(temperature=0.3, params={"seed": 7}), allow_sampling=False)
    assert options == {"seed": 7}


def test_params_are_copied_not_aliased():
    original = {"seed": 7}
    options = generation_options(cfg(params=original))
    options["seed"] = 99
    assert original == {"seed": 7}


# ── 三个适配器都真的用了这些参数 ────────────────────────────

@pytest.mark.parametrize("protocol", ["anthropic", "openai", "openai-compat"])
def test_every_adapter_consumes_the_options(protocol, monkeypatch):
    """三个适配器都必须把 options 传进 SDK，否则用户填了也不生效。"""
    from codepulse.llm import new_provider

    seen: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen["client"] = kwargs

    import codepulse.llm.anthropic_provider as ap
    import codepulse.llm.openai_compat_provider as ocp
    import codepulse.llm.openai_provider as op

    if protocol == "anthropic":
        monkeypatch.setattr(ap, "AsyncAnthropic", FakeClient)
    elif protocol == "openai":
        monkeypatch.setattr(op, "AsyncOpenAI", FakeClient)
    else:
        monkeypatch.setattr(ocp, "AsyncOpenAI", FakeClient)

    provider = new_provider(cfg(protocol=protocol, timeout=42.0, max_retries=5,
                                headers={"X-Tenant": "acme"}, temperature=0.3,
                                capabilities=frozenset({"tool_use", "vision"})))
    assert provider is not None
    assert seen["client"]["timeout"] == 42.0
    assert seen["client"]["max_retries"] == 5
    assert seen["client"]["default_headers"] == {"X-Tenant": "acme"}
    # 能力声明要一路挂到适配器上，上层才能问 provider.supports(...)
    assert provider.capabilities == frozenset({"tool_use", "vision"})
