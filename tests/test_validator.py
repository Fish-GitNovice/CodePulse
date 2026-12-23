"""validator 单测：上下文窗口解析的回退链。"""

import pytest

from codepulse.llm.validator import resolve_context_window


def test_explicit_config_wins():
    assert resolve_context_window(500_000, "claude-sonnet-4-6") == 500_000


@pytest.mark.parametrize('model', [
    'qwen3.6-flash', 'qwen3.6-flash-2026-04-16',
    ' QWEN3.6-FLASH ', 'alibaba/qwen3.6-flash', 'qwen3.6-flash-us',
    'qwen3.7-flash', 'dashscope/qwen3.7-flash-2026-09-01',
    'gemini-2.5-pro', 'gemini-3-flash-preview', 'google/gemini-2.5-flash',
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
    assert resolve_context_window(None, "gpt-5.5") == 128_000


def test_unknown_model_fallback_is_uniform():
    """未知模型统一回退 128K，不再按协议区分。"""
    assert resolve_context_window(None, "gpt-5.5", "openai") == 128_000
    assert resolve_context_window(None, "gpt-5.5", "openai-compat") == 128_000
    assert resolve_context_window(None, "gpt-5.5", "anthropic") == 128_000
    assert resolve_context_window(None, "gpt-5.5") == 128_000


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


@pytest.mark.parametrize('model', [
    'deepseek-v4.1-flash-1017', 'deepseek-v4.1-flash', ' DEEPSEEK-V4.1-FLASH-1017 ',
    'alibaba/deepseek-v4.1-flash-1017',
])
def test_deepseek_flash_v4_1_window_is_recognized(model):
    """百炼帮助页：deepseek-v4.1-flash 上下文 1M。之前它没进映射表，
    没有显式配置的工作区会静默回落到默认兜底。"""
    assert resolve_context_window(None, model, 'openai-compat') == 1_000_000
    assert resolve_context_window(300_000, model, 'openai-compat') == 300_000


@pytest.mark.parametrize('model', ['deepseek-v4-pro-0813', 'deepseek-v3', 'deepseek-v4.1-flash-lite'])
def test_unverified_deepseek_variants_keep_the_conservative_fallback(model):
    """只认核实过的型号：写成 "deepseek" 全家匹配会给未核实的模型虚报 1M。"""
    assert resolve_context_window(None, model, 'openai-compat') == 128_000


def test_o1_is_an_independent_model_segment():
    assert resolve_context_window(None, "openai/o1-mini") == 200_000
    assert resolve_context_window(None, "studio10") == 128_000


def test_512k_token_needs_a_boundary_and_wins_over_family_defaults():
    """`512k` 独立分段识别为 512_000，不被误伤也优先于基础家族默认值。"""
    assert resolve_context_window(None, "qwen3-512k") == 512_000
    assert resolve_context_window(None, "glm-4.6_512k", "openai") == 512_000
    assert resolve_context_window(None, "claude-sonnet-4-5-512k", "anthropic") == 512_000
    assert resolve_context_window(None, "gpt-4o-512k-variant", "openai") == 512_000
    assert resolve_context_window(None, "org/512k-model", "openai-compat") == 512_000
    assert resolve_context_window(None, "gpt-4o-512kb", "openai") == 128_000
    assert resolve_context_window(None, "claude-512key", "anthropic") == 200_000
    assert resolve_context_window(300_000, "qwen3-512k", "openai-compat") == 300_000
