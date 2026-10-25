"""provider_catalog 单测：能力归一、三层解析、目录查询。"""

import pytest

from codepulse.provider_catalog import (
    CAP_JSON_MODE,
    CAP_PROMPT_CACHE,
    CAP_THINKING,
    CAP_TOOL_USE,
    CAP_VISION,
    PROVIDERS,
    normalize_capabilities,
    ordered_provider_keys,
    protocol_default_capabilities,
    provider_keys,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
    suggested_models,
)


# ── 能力名归一 ──────────────────────────────────────────────

def test_normalize_accepts_alias_and_case():
    """Continue 管视觉叫 image_input——别名要能收，大小写也不该敏感。"""
    assert normalize_capabilities(["image_input", "TOOL_USE"]) == frozenset({CAP_VISION, CAP_TOOL_USE})


def test_normalize_accepts_single_string():
    assert normalize_capabilities("vision") == frozenset({CAP_VISION})


def test_normalize_none_is_empty():
    assert normalize_capabilities(None) == frozenset()


def test_normalize_rejects_unknown_name():
    """静默丢弃拼错的能力名会让人以为声明生效了——必须报错。"""
    with pytest.raises(ValueError, match="未知的能力名"):
        normalize_capabilities(["visoin"])


def test_normalize_rejects_non_sequence():
    with pytest.raises(ValueError):
        normalize_capabilities(123)


# ── 三层解析：显式 > 预设 > 协议默认 ─────────────────────────

def test_explicit_replaces_instead_of_merging():
    """显式声明是"以我为准"，不该再悄悄并进协议默认的 vision。"""
    caps = resolve_capabilities("anthropic", explicit=["tool_use"])
    assert caps == frozenset({CAP_TOOL_USE})


def test_protocol_default_used_when_nothing_else():
    caps = resolve_capabilities("openai-compat")
    assert caps == protocol_default_capabilities("openai-compat")
    assert CAP_VISION not in caps  # 兼容端点的视觉能力无法从协议推断


def test_model_preset_adds_capability():
    caps = resolve_capabilities("openai-compat", provider="deepseek", model="deepseek-flash")
    assert CAP_JSON_MODE in caps  # 来自模型预设
    assert CAP_TOOL_USE in caps   # 来自协议默认


def test_unknown_protocol_falls_back_conservatively():
    caps = resolve_capabilities("some-future-protocol")
    assert caps == frozenset({CAP_TOOL_USE, "streaming"})


def test_anthropic_declares_thinking_and_cache():
    caps = protocol_default_capabilities("anthropic")
    assert {CAP_THINKING, CAP_PROMPT_CACHE, CAP_VISION} <= caps


def test_openai_declares_thinking_for_reasoning_summaries():
    """Responses 适配器 thinking 打开时会发 reasoning 摘要，所以协议级就有 thinking。"""
    assert CAP_THINKING in protocol_default_capabilities("openai")


# ── 目录查询 ────────────────────────────────────────────────

def test_resolve_provider_is_case_insensitive():
    assert resolve_provider("  DeepSeek ") is PROVIDERS["deepseek"]


def test_resolve_provider_unknown_is_none():
    assert resolve_provider("nope") is None


def test_resolve_model_exact_and_prefix():
    assert resolve_model("deepseek", "deepseek-flash").context_window == 1_000_000
    # 带日期戳的变体走前缀匹配
    assert resolve_model("deepseek", "deepseek-flash-1017") is not None


def test_deepseek_catalog_drops_retired_model_names():
    """`deepseek-chat` / `deepseek-reasoner` 已于 2026-07-24 下线，不能再挂在目录里。"""
    retired = {"deepseek-chat", "deepseek-reasoner"}
    assert retired.isdisjoint(PROVIDERS["deepseek"].models)
    assert resolve_model("deepseek", "deepseek-chat") is None


def test_deepseek_declares_thinking_and_vision():
    """思考默认开启、flash 收图——不声明 thinking 会让配置层把 thinking 悄悄关掉。"""
    flash = resolve_capabilities("openai-compat", provider="deepseek", model="deepseek-flash")
    pro = resolve_capabilities("openai-compat", provider="deepseek", model="deepseek-v4-pro")
    assert {CAP_THINKING, CAP_VISION, CAP_JSON_MODE} <= flash
    assert CAP_THINKING in pro
    assert CAP_VISION not in pro  # v4-pro 官方不支持视觉


def test_dashscope_vision_is_per_model():
    """同一兼容端点上，只给已验证识图的模型声明 vision。"""
    qwen = resolve_capabilities("openai-compat", provider="dashscope", model="qwen3.6-flash")
    deepseek = resolve_capabilities("openai-compat", provider="dashscope", model="deepseek-v4-flash-0731")
    assert CAP_VISION in qwen
    assert CAP_VISION not in deepseek
    assert CAP_VISION in resolve_capabilities(
        "openai-compat", provider="moonshot", model="kimi-k2.7-code")


def test_resolve_model_unknown_is_none():
    assert resolve_model("deepseek", "gpt-4o") is None
    assert resolve_model("nope", "x") is None


def test_ollama_needs_no_api_key():
    """本地端点不校验 key，但要能被标记出来，否则配置层会强制用户填一个假 key。"""
    assert resolve_provider("ollama").api_key_required is False


def test_selfhosted_is_a_keyless_generic_endpoint():
    """自托管端点（vLLM / SGLang / DeepInfer）同样不校验 key，且不预设模型名。"""
    preset = resolve_provider("selfhosted")
    assert preset.api_key_required is False
    assert preset.protocol == "openai-compat"
    assert preset.base_url
    assert preset.models == {}  # 跑什么模型只有端点自己的 /v1/models 知道


def test_every_preset_has_usable_metadata():
    for key, preset in PROVIDERS.items():
        assert preset.key == key
        assert preset.protocol in {"anthropic", "openai", "openai-compat"}
        assert preset.api_key_env
        assert preset.label


def test_provider_keys_sorted():
    keys = provider_keys()
    assert keys == sorted(keys)
    assert {"anthropic", "openai", "deepseek", "ollama"} <= set(keys)


# ── 界面用到的两个查询 ──────────────────────────────────────

def test_ordered_provider_keys_keeps_the_curated_order():
    """界面上的服务商列表按 DISPLAY_ORDER 排：常用的国内服务商排前面。"""
    ordered = ordered_provider_keys()
    assert ordered[0] == "deepseek"
    assert ordered.index("anthropic") < ordered.index("ollama")


def test_ordered_provider_keys_never_drops_a_new_entry():
    """新加目录项时忘了更新 DISPLAY_ORDER 也不会消失——只会排到末尾。"""
    ordered = ordered_provider_keys()
    assert set(ordered) == set(PROVIDERS)
    assert len(ordered) == len(PROVIDERS)


def test_suggested_models_lists_the_catalog_entries():
    assert suggested_models("deepseek") == ["deepseek-flash", "deepseek-v4-pro"]


def test_suggested_models_is_empty_for_unknown_provider():
    assert suggested_models("nope") == []


def test_suggested_models_ignores_case_and_padding():
    assert suggested_models("  DeepSeek ") == suggested_models("deepseek")

