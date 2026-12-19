"""预算方言（百炼通义）与"思考占用输出额度"的回归。

背景：qwen3.6-flash 是混合思考模型，服务端默认开思考，思考长度用
``extra_body.thinking_budget`` 表达，且与 ``reasoning_effort`` 互斥。
等级选择器此前只认 effort 白名单，这个模型直接显示"不支持"；快速档又把
max_tokens 压到 1024，思考一开就被截断。
"""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from codepulse.capability import apply_output_budget
from codepulse.compact import ContextManager, new_session_runtime
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import new_provider, summary_provider_for
from codepulse.reasoning import (
    background_config,
    effective_reasoning_level,
    generation_parameters,
    output_budget,
    reasoning_options,
    reasoning_reserve,
    reasoning_active,
    reasoning_title,
    sampling_policy,
    with_reasoning_level,
)


def qwen(**overrides) -> ProviderConfig:
    base = dict(name="dashscope", protocol="openai-compat", api_key="k",
                model="qwen3.6-flash", provider="dashscope", context_window=200_000)
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


# ── 等级选择器 ────────────────────────────────────────────

def test_hybrid_qwen_exposes_all_three_levels():
    """混合思考模型走预算方言，三档都该出现在选择器里。"""
    assert [level for level, _api in reasoning_options(qwen())] == ["low", "high", "max"]


def test_level_maps_to_thinking_budget_and_never_to_reasoning_effort():
    config = qwen(max_output_tokens=32_768)
    changed = with_reasoning_level(config, "high")
    assert changed.params["extra_body"] == {"thinking_budget": 16_384}
    # thinking_budget 与 reasoning_effort 互斥，后者会被端点拒绝。
    assert "reasoning_effort" not in generation_parameters(changed)
    assert "reasoning_effort" not in changed.params.get("extra_body", {})
    assert effective_reasoning_level(changed) == "high"
    # 预算方言不改 thinking 开关：服务端默认思考开启，写 True 反而会走 effort 分支。
    assert changed.thinking is None
    assert config.params == {}


def test_levels_scale_the_thinking_budget_and_keep_room_for_the_answer():
    total = 32_768
    budgets = [with_reasoning_level(qwen(max_output_tokens=total), level).params["extra_body"]["thinking_budget"]
               for level in ("low", "high", "max")]
    assert budgets == sorted(budgets) and len(set(budgets)) == 3
    assert all(budget <= total - 2_048 for budget in budgets)


def test_untouched_budget_shows_the_model_default_instead_of_a_fake_level():
    """没配 thinking_budget 时显示"默认"，不能瞎猜一个档位。"""
    assert effective_reasoning_level(qwen()) == ""


def test_disabled_thinking_keeps_the_preference_out_of_the_wire():
    config = qwen(thinking=False, max_output_tokens=32_768)
    assert with_reasoning_level(config, "high") is config
    assert effective_reasoning_level(config) == ""
    assert generation_parameters(config)["extra_body"] == {"enable_thinking": False}


# ── 采样参数 ─────────────────────────────────────────────

def test_hybrid_qwen_keeps_temperature_while_thinking():
    """百炼在思考模式下仍接受采样参数（官方推荐 0.6 / 0.95）。"""
    config = qwen(temperature=.6, top_p=.95)
    assert sampling_policy(config).temperature is True
    params = generation_parameters(config)
    assert (params["temperature"], params["top_p"]) == (.6, .95)


def test_explicit_effort_counts_as_reasoning_for_sampling():
    """只设了 effort、没开 thinking 的模型同样不能带 temperature。"""
    config = ProviderConfig("o", "openai", "k", "gpt-5.1", temperature=.7,
                            params={"reasoning": {"effort": "high"}})
    params = generation_parameters(config)
    assert "temperature" not in params
    assert params["reasoning"] == {"effort": "high"}


# ── 输出预算 ─────────────────────────────────────────────

def test_output_budget_follows_the_official_qwen_tiers():
    assert output_budget(qwen()) == 65_536
    assert output_budget(qwen(thinking=False)) == 32_768
    assert output_budget(qwen(max_output_tokens=8_192)) == 8_192


def test_fast_mode_stops_at_the_reasoning_floor():
    """快速档压到 1024 会只剩思考、没有正文，必须停在推理下限。"""
    provider = SimpleNamespace(_max_output_tokens=32_768, _reasoning_floor=18_432)
    apply_output_budget(provider, "fast")
    assert provider._max_output_tokens == 18_432
    apply_output_budget(provider, "balanced", base_budget=32_768)
    assert provider._max_output_tokens == 32_768


def test_thorough_mode_never_drops_below_the_floor_either():
    provider = SimpleNamespace(_max_output_tokens=4_096, _reasoning_floor=10_240)
    apply_output_budget(provider, "thorough")
    assert provider._max_output_tokens == 10_240


def test_reasoning_reserve_leaves_half_of_a_large_base_for_thinking():
    """effort 方言没有可写的思考预算，按基预算的一半估，并受经验值上限约束。"""
    config = ProviderConfig("d", "openai-compat", "k", "deepseek-v4-pro")
    assert output_budget(config) == 65_536
    assert reasoning_reserve(config) == 16_384


# ── 后台链路 ─────────────────────────────────────────────

def test_background_config_disables_hybrid_thinking_and_keeps_a_small_budget():
    background = background_config(qwen(max_output_tokens=32_768), max_output_tokens=2_048)
    assert (background.max_output_tokens, background.thinking) == (2_048, False)
    params = generation_parameters(background)
    assert params["extra_body"] == {"enable_thinking": False}
    assert "thinking_budget" not in params["extra_body"]


def test_background_config_raises_the_budget_when_thinking_cannot_be_disabled():
    background = background_config(
        ProviderConfig("o", "openai", "k", "gpt-5-pro"), max_output_tokens=2_048)
    assert background.max_output_tokens == 16_384


def test_summary_provider_does_not_inherit_the_chat_reasoning_level():
    config = with_reasoning_level(qwen(summary_model="qwen3.5-flash", max_output_tokens=32_768), "max")
    provider = summary_provider_for(config)
    assert provider is not None
    assert provider._max_output_tokens == 2_048
    extra = provider._gen_options.get("extra_body", {})
    assert extra.get("enable_thinking") is False
    assert "thinking_budget" not in extra


def test_summary_budget_reserves_room_for_reasoning(tmp_path):
    provider = SimpleNamespace(context_window=200_000, _reasoning_reserve=16_384,
                               stream=lambda request: None)
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    assert manager.summary_output_budget == 20_000 + 16_384


def test_mandatory_reasoning_summary_budget_stays_within_the_window(tmp_path):
    provider = SimpleNamespace(context_window=20_000, _reasoning_reserve=16_384)
    manager = ContextManager(provider, new_session_runtime(tmp_path))
    assert manager.summary_output_budget == 10_000


# ── 请求体（真实 SDK 调用路径） ───────────────────────────

@pytest.mark.parametrize('model,level,expected_extra,expected_effort,title', [
    ('qwen3.6-flash', 'low', {'thinking_budget': 8_192}, None, 'Low'),
    ('qwen3.8-max-0902', 'low', {}, 'low', 'Low'),
    ('qwen3.8-max-0902', 'high', {}, 'medium', 'High'),
    ('qwen3.8-max-0902', 'max', {}, 'xhigh', 'Max'),
    ('qwen3.8-omni-flash', 'low', {}, 'low', 'Low'),
    ('qwen3.8-omni-flash', 'high', {}, 'medium', 'High'),
    ('qwen3.8-omni-flash', 'max', {}, 'xhigh', 'Max'),
])
def test_qwen_request_carries_distinct_supported_levels(model, level, expected_extra, expected_effort, title):
    from test_provider_tools import FakeResponses, FakeStream

    config = qwen(model=model, max_output_tokens=32_768)
    provider = new_provider(with_reasoning_level(config, level))
    chunk = SimpleNamespace(usage=None, choices=[SimpleNamespace(
        delta=SimpleNamespace(content="ok", tool_calls=[]), finish_reason="stop")])
    client = FakeResponses(FakeStream([chunk]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=client))
    conversation = Conversation()
    conversation.add_user("hi")

    async def collect():
        return [event async for event in provider.stream(conversation)]

    asyncio.run(collect())
    assert client.kwargs.get('extra_body', {}) == expected_extra
    assert client.kwargs.get('reasoning_effort') == expected_effort
    assert client.kwargs["max_tokens"] == 32_768
    assert reasoning_title(config, level) == title


@pytest.mark.parametrize('model', [
    'custom-model', 'qwen-turbo', 'qwen-1.8b-chat', 'qwen-plus-2024-12-20',
    'qwen3-coder-plus', 'qwen3-32b-instruct', 'qwen-audio-turbo',
    'qwen3-omni-flash', 'qwen-image', 'kimi/kimi-k2.5',
])
def test_sharing_dashscope_endpoint_does_not_imply_budget_support(model):
    config = qwen(model=model)
    assert reasoning_options(config) == ()
    assert with_reasoning_level(config, 'max') is config
    assert generation_parameters(config) == {}
    assert not reasoning_active(config)


@pytest.mark.parametrize('model', ['qwen3.6-flash', 'qwen3.8-plus'])
def test_selected_level_overrides_stale_extension_controls_without_mutating_config(model):
    config = qwen(model=model, params={
        'thinking_budget': 2_048,
        'extra_body': {'enable_thinking': False, 'reasoning_effort': 'low', 'vendor': True},
    })
    original = deepcopy(config)
    effective = with_reasoning_level(config, 'max')
    values = generation_parameters(effective)
    assert values['extra_body']['enable_thinking'] is True
    assert values['extra_body']['vendor'] is True
    assert 'thinking_budget' not in values and 'enable_thinking' not in values
    if model.startswith('qwen3.8'):
        assert values['reasoning_effort'] == 'xhigh'
        assert 'thinking_budget' not in values['extra_body']
    else:
        assert values['extra_body']['thinking_budget'] > 2_048
        assert 'reasoning_effort' not in values and 'reasoning_effort' not in values['extra_body']
    assert reasoning_active(effective)
    assert config == original


def test_raw_off_control_is_respected_and_never_displayed_as_an_active_budget():
    config = qwen(params={'enable_thinking': False, 'thinking_budget': 16_384})
    assert effective_reasoning_level(config) == ''
    assert not reasoning_active(config)
    assert output_budget(config) == 32_768
    assert generation_parameters(config) == {'extra_body': {'enable_thinking': False}}
    explicit_on = qwen(thinking=True, params=config.params)
    assert reasoning_active(explicit_on)
    assert generation_parameters(explicit_on)['extra_body']['enable_thinking'] is True


def test_explicit_on_cannot_be_disabled_by_a_stale_none_effort():
    config = qwen(model='qwen3.8-plus', thinking=True,
                  params={'extra_body': {'reasoning_effort': 'none', 'enable_thinking': False}})
    assert generation_parameters(config) == {'extra_body': {'enable_thinking': True}}
    assert reasoning_active(config)


def test_selecting_a_level_enables_thinking_on_an_alias_that_defaults_to_off():
    config = qwen(model='qwen-plus')
    assert not reasoning_active(config)
    effective = with_reasoning_level(config, 'high')
    assert reasoning_active(effective)
    assert generation_parameters(effective)['extra_body']['enable_thinking'] is True


@pytest.mark.parametrize('model', ['qwen3.8-2.4t-a95b', 'kimi-k2.7'])
def test_mandatory_reasoners_reject_an_explicit_disable(model):
    with pytest.raises(ValueError, match='不支持关闭思考'):
        generation_parameters(qwen(model=model, thinking=False))


def test_dashscope_deepseek_uses_the_gateway_toggle():
    from test_thinking_mode import payload
    values = payload(with_reasoning_level(qwen(model='deepseek-v4-flash'), 'max'))
    assert values['reasoning_effort'] == 'max'
    assert values['extra_body'] == {'enable_thinking': True}


@pytest.mark.parametrize('params', [
    {'reasoning': {'effort': 'xhigh', 'summary': 'auto'}},
    {'extra_body': {'reasoning': {'effort': 'high'}, 'enable_thinking': True,
                    'thinking_budget': 32_768, 'vendor': True}},
])
def test_switching_to_a_plain_summary_model_drops_chat_only_reasoning_controls(params):
    config = ProviderConfig('o', 'openai', 'key', 'gpt-5.5', summary_model='gpt-4.1',
                            thinking=True, params=params)
    original = deepcopy(config)
    provider = summary_provider_for(config)
    assert provider.model == 'gpt-4.1'
    assert 'reasoning' not in provider._gen_options
    assert provider._gen_options.get('extra_body', {}) == (
        {'vendor': True} if 'extra_body' in params else {})
    assert provider._max_output_tokens == 2_048
    assert config == original


@pytest.mark.parametrize("model,vendor_cap", [
    ("glm-5.3", 32_768),
    ("kimi-k3.1", 32_768),
    ("qwen-plus", 38_912),
    ("qwen3.6-flash", 81_920),
])
def test_budget_dialect_respects_vendor_caps_without_collapsing_levels(model, vendor_cap):
    budgets = [
        with_reasoning_level(qwen(model=model), level).params["extra_body"]["thinking_budget"]
        for level in ("low", "high", "max")
    ]
    assert budgets == sorted(budgets) and len(set(budgets)) == 3
    assert all(2_048 <= b <= vendor_cap for b in budgets)
    assert all(b % 1_024 == 0 for b in budgets)
