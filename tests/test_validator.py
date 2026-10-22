"""validator 单测：上下文窗口解析的回退链。"""

import pytest

from codepulse.llm.validator import resolve_context_window


def test_explicit_config_wins():
    assert resolve_context_window(500_000, "claude-sonnet-4-6") == 500_000


@pytest.mark.parametrize('model', [
    'qwen3.6-flash', 'qwen3.6-flash-2026-04-16',
    ' QWEN3.6-FLASH ', 'alibaba/qwen3.6-flash', 'qwen3.6-flash-us',
])
def test_qwen_flash_window_is_recognized_through_compatible_endpoints(model):
    assert resolve_context_window(None, model, 'openai-compat') == 1_000_000
    assert resolve_context_window(200_000, model, 'openai-compat') == 200_000


@pytest.mark.parametrize('model', ['qwen3.6-flash-custom', 'qwen3.6-flash-lite', 'my-qwen3.6-flash'])
def test_qwen_custom_variants_keep_the_conservative_fallback(model):
    assert resolve_context_window(None, model, 'openai-compat') == 128_000


def test_substring_map_hits():
    assert resolve_context_window(None, "gpt-4.1-mini") == 1_000_000
    assert resolve_context_window(None, "gpt-4o-2024") == 128_000
    assert resolve_context_window(None, "claude-sonnet-4-6") == 200_000


def test_unknown_model_falls_back_to_default():
    assert resolve_context_window(None, "gpt-5.5") == 200_000


def test_unknown_model_depends_on_protocol():
    """未知模型不是固定 200K：openai 系回退 128K，其余 200K。"""
    assert resolve_context_window(None, "gpt-5.5", "openai") == 128_000
    assert resolve_context_window(None, "gpt-5.5", "openai-compat") == 128_000
    assert resolve_context_window(None, "gpt-5.5", "anthropic") == 200_000
    assert resolve_context_window(None, "gpt-5.5") == 200_000   # 不传协议按保守默认


def test_one_m_token_needs_a_boundary_not_a_bare_substring():
    """`1m` 必须自成一段；裸子串匹配会误伤含 "1m" 的无关 id。"""
    assert resolve_context_window(None, "qwen3-1m") == 1_000_000
    assert resolve_context_window(None, "glm-4.6_1m", "openai") == 1_000_000
    assert resolve_context_window(None, "claude-3-5-1m", "anthropic") == 1_000_000
    # 这几个只是"恰好包含 1m 两个字符"，不该被当成 1M 窗口
    assert resolve_context_window(None, "some-1model", "openai") == 128_000
    assert resolve_context_window(None, "vision-1mini", "openai") == 128_000


def test_more_specific_families_win_over_the_generic_one_m_rule():
    assert resolve_context_window(None, "gpt-4o-1m-variant", "openai") == 1_000_000  # 1m 后缀优先
    assert resolve_context_window(None, "gpt-4.1-mini", "openai") == 1_000_000       # 4.1 系列
    assert resolve_context_window(None, "gpt-4o-2024-11-20", "openai") == 128_000
