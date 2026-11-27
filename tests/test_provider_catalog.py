"""provider_catalog 单测：能力归一、三层解析、目录查询。"""

import pytest

from codepulse.provider_catalog import (
    CAP_JSON_MODE,
    CAP_PROMPT_CACHE,
    CAP_THINKING,
    CAP_TOOL_USE,
    CAP_VISION,
    PROVIDER_GROUPS,
    PROVIDERS,
    grouped_provider_keys,
    infer_provider_key,
    is_loopback_url,
    model_options,
    normalize_base_url,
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
    qwen37 = resolve_capabilities("openai-compat", provider="dashscope", model="qwen3.7-flash")
    deepseek = resolve_capabilities("openai-compat", provider="dashscope", model="deepseek-v4-flash-0731")
    v41_flash = resolve_capabilities("openai-compat", provider="dashscope", model="deepseek-v4.1-flash-1017")
    v4_pro = resolve_capabilities("openai-compat", provider="dashscope", model="deepseek-v4-pro-0813")
    assert {CAP_VISION, CAP_THINKING} <= qwen
    assert {CAP_VISION, CAP_THINKING} <= qwen37
    assert CAP_VISION not in deepseek
    assert {CAP_VISION, CAP_THINKING, CAP_JSON_MODE} <= v41_flash
    assert {CAP_THINKING, CAP_JSON_MODE} <= v4_pro and CAP_VISION not in v4_pro
    assert {CAP_VISION, CAP_THINKING} <= resolve_capabilities("openai-compat", provider="gemini", model="gemini-2.5-pro")
    assert resolve_model("dashscope", "deepseek-v4.1-flash-1017").context_window == 1_000_000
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



# ── 分组与表单开关（「添加模型」方案落地） ────────────────────

def test_groups_list_every_provider_exactly_once():
    """分组是下拉框的唯一来源：漏一家就等于界面上少一家。"""
    groups = grouped_provider_keys()
    keys = [key for _group, _label, items in groups for key in items]
    assert len(keys) == len(set(keys)) == len(PROVIDERS)
    assert set(keys) == set(PROVIDERS)


def test_group_order_follows_the_declared_groups():
    """组顺序按使用频率排：常用服务第一，本地端点最后。"""
    order = [group for group, _label, _items in grouped_provider_keys()]
    assert order[:len(PROVIDER_GROUPS)] == [group for group, _label in PROVIDER_GROUPS]
    assert order[-1] == "custom"


def test_every_provider_declares_known_switch_values():
    """六个开关写错一个字母，界面就静默退回默认行为——这里钉住取值域。"""
    for key, preset in PROVIDERS.items():
        assert preset.group in {group for group, _label in PROVIDER_GROUPS}, key
        assert preset.endpoint_mode in {"readonly", "editable"}, key
        assert preset.model_input_mode in {"select_or_input", "input"}, key
        assert preset.advanced_config_mode in {"hidden", "optional"}, key
        assert preset.save_policy in {"auto_from_model", "manual"}, key


def test_manual_save_policy_is_the_only_capability_form():
    """能力勾选只给自建端点：目录驱动的供应商必须继续自动推断。"""
    manual = {key for key, preset in PROVIDERS.items() if preset.show_capabilities_in_form}
    assert manual == {key for key, preset in PROVIDERS.items() if preset.save_policy == "manual"}
    assert "selfhosted" in manual
    assert "deepseek" not in manual


def test_readonly_endpoints_are_the_packaged_plans():
    """套餐网关地址固定；能指向中转站的供应商必须保留可编辑。"""
    readonly = {key for key, preset in PROVIDERS.items() if preset.endpoint_mode == "readonly"}
    assert "tencent-token-plan-pro" in readonly and "glm-coding" in readonly
    assert "deepseek" not in readonly and "selfhosted" not in readonly


def test_model_options_put_recommended_first():
    options = model_options("deepseek")
    assert options[0][0] == "deepseek-flash" and options[0][1].recommended
    assert [name for name, _preset in options] == suggested_models("deepseek")


def test_catalogued_model_carries_reasoning_and_token_limits():
    """目录里的档位/上限是表单默认值的来源，缺了就只能让用户手填。

    GLM 的思考是开关不是档位，所以只声明 high 一档；声明 `medium` 会让界面上
    根本选不到默认值（见 `test_declared_reasoning_tiers_stay_inside_the_supported_levels`）。
    """
    preset = resolve_model("glm-coding", "glm-4.6")
    assert preset.max_output_tokens == 131_072
    assert preset.context_window == 200_000
    assert preset.reasoning.default_effort == "high"
    assert preset.reasoning.supported_efforts == ("high",)
    assert preset.reasoning.can_disable_thinking is True


# ── 地址归一化 / 本地端点 / 供应商反推 ────────────────────────

@pytest.mark.parametrize("given,expected", [
    ("https://x.test/v1/chat/completions", "https://x.test/v1"),
    ("https://x.test/v1/chat/completions/", "https://x.test/v1"),
    ("https://x.test/v1/", "https://x.test/v1"),
    ("https://x.test", "https://x.test"),
    ("https://x.test/v1/chat/completions?api-version=1", "https://x.test/v1"),
    ("", ""),
])
def test_normalize_base_url_strips_the_chat_path(given, expected):
    """粘完整对话地址是最常见的 404 来源：SDK 会再拼一次 /chat/completions。"""
    assert normalize_base_url(given) == expected


def test_normalize_base_url_follows_the_protocol():
    assert normalize_base_url("https://api.anthropic.com/v1/messages", protocol="anthropic") == "https://api.anthropic.com"
    assert normalize_base_url("https://x.test/v1/responses", protocol="openai") == "https://x.test/v1"
    # 非 http(s) 原样返回：交给表单报"地址必须以 http(s) 开头"。
    assert normalize_base_url("file:///tmp/x") == "file:///tmp/x"


@pytest.mark.parametrize("url,expected", [
    ("http://localhost:11434/v1", True),
    ("http://127.0.0.1:8000/v1", True),
    ("http://[::1]:8000/v1", True),
    ("http://box.localhost/v1", True),
    ("https://api.deepseek.com", False),
    ("", False),
])
def test_loopback_detection(url, expected):
    """回环地址免 Key 是本地模型能用的唯一原因。"""
    assert is_loopback_url(url) is expected


def test_infer_provider_key_by_endpoint_and_vendor():
    assert infer_provider_key("https://api.deepseek.com/chat/completions") == "deepseek"
    assert infer_provider_key("https://open.bigmodel.cn/api/coding/paas/v4") == "glm-coding"
    assert infer_provider_key("", vendor="Moonshot") == "moonshot"
    assert infer_provider_key("https://unknown.test/v1") == ""


def test_declared_reasoning_tiers_stay_inside_the_supported_levels():
    """目录里声明的档位必须能被界面选中。

    档位域只有 `REASONING_LEVELS`（low/high/max）。以前 GLM-4.6 声明了
    `medium`：界面上永远选不到它，默认值却指向它，等于给模型写了一个发不出去
    的档位。这类错字只能靠遍历目录守住。
    """
    from codepulse.reasoning import REASONING_LEVELS

    offenders = []
    for key, preset in PROVIDERS.items():
        for name, entry in preset.models.items():
            reasoning = entry.reasoning
            if reasoning is None:
                continue
            unknown = set(reasoning.supported_efforts) - set(REASONING_LEVELS)
            if reasoning.default_effort not in REASONING_LEVELS:
                unknown.add(reasoning.default_effort)
            if unknown:
                offenders.append(f"{key}/{name}: {sorted(unknown)}")
    assert not offenders, "目录声明了界面无法表达的推理档位：" + "; ".join(offenders)


def test_declared_reasoning_default_is_one_of_its_own_tiers():
    """默认档位得在该模型自己声明的档位里，否则"默认"是个选不中的值。"""
    offenders = []
    for key, preset in PROVIDERS.items():
        for name, entry in preset.models.items():
            reasoning = entry.reasoning
            if reasoning is None or not reasoning.supported_efforts:
                continue
            if reasoning.default_effort not in reasoning.supported_efforts:
                offenders.append(f"{key}/{name}: {reasoning.default_effort}")
    assert not offenders, "默认档位不在 supported_efforts 里：" + "; ".join(offenders)


# ── 模型显示名：目录声明优先，其余按 ID 推断 ────────────────

def test_model_titles_follow_the_catalogue_when_it_declares_one():
    from codepulse.provider_catalog import model_title

    assert model_title("deepseek", "deepseek-v4-pro") == "DeepSeek-V4-Pro"
    assert model_title("dashscope", "qwen3.6-flash") == "Qwen3.6-Flash"


def test_humanized_model_ids_keep_the_brand_spelling_users_expect():
    """推断只求"不难看"，但 GLM / Qwen / GPT 这类写法不能猜错。"""
    from codepulse.provider_catalog import humanize_model_id

    assert humanize_model_id("glm-5.2") == "GLM-5.2"
    assert humanize_model_id("qwen3.8-max") == "Qwen3.8-Max"
    assert humanize_model_id("deepseek-v4-pro-0813") == "DeepSeek-V4-Pro-0813"
    assert humanize_model_id("gpt-4o") == "GPT-4o"
    assert humanize_model_id("openai/gpt-4o-mini") == "GPT-4o-Mini"
    assert humanize_model_id("acme-think-v2") == "Acme-Think-V2"


@pytest.mark.parametrize('raw,title', [
    ('deepseek-v4.1-flash', 'DeepSeek-V4.1-Flash'),
    ('glm5.2', 'GLM5.2'),
    ('chatglm3-6b', 'ChatGLM3-6B'),
    ('minimax2.5', 'MiniMax2.5'),
    ('minimax-m2.5', 'MiniMax-M2.5'),
    ('internlm3-8b-instruct', 'InternLM3-8B-Instruct'),
    ('meta-llama/llama-3.3-70b-instruct', 'Llama-3.3-70B-Instruct'),
    ('qwen/qwen3-30b-a3b-instruct', 'Qwen3-30B-A3B-Instruct'),
    ('gpt-oss-120b', 'GPT-OSS-120B'),
    ('gpt-4o-mini', 'GPT-4o-Mini'),
    ('o3-mini', 'o3-Mini'),
    ('gemini-2.5-flash', 'Gemini-2.5-Flash'),
    ('claude-sonnet-4-5', 'Claude-Sonnet-4-5'),
    ('grok-4', 'Grok-4'),
    ('ernie-4.5', 'ERNIE-4.5'),
    ('qwq-32b', 'QwQ-32B'),
    ('allenai/olmo-7b-instruct', 'OLMo-7B-Instruct'),
    ('gpt_4o_mini', 'GPT_4o_Mini'),
    ('my--private-model', 'My--Private-Model'),
    ('my private model', 'My Private Model'),
])
def test_model_family_capitalization_handles_versions_and_parameter_sizes(raw, title):
    from codepulse.provider_catalog import humanize_model_id
    assert humanize_model_id(raw) == title


def test_model_title_falls_back_to_the_id_when_the_catalogue_is_silent():
    from codepulse.provider_catalog import model_title

    assert model_title("", "my-private-model") == "My-Private-Model"
    assert model_title("", "") == ""


@pytest.mark.parametrize('provider,model,short,full', [
    ('', 'deepseek-v4.1-flash-1017', 'DeepSeek-V4.1-Flash', 'DeepSeek-V4.1-Flash-1017'),
    ('deepseek', 'deepseek-flash-1017', 'DeepSeek-V4.1-Flash', 'DeepSeek-V4.1-Flash-1017'),
    ('', 'anthropic/claude-3.5-sonnet-20241022', 'Claude-3.5-Sonnet', 'Claude-3.5-Sonnet-20241022'),
    ('', 'Qwen/Qwen3-32B', 'Qwen3-32B', 'Qwen3-32B'),
    ('', 'deepseek_v4.1_flash_1017', 'DeepSeek_V4.1_Flash', 'DeepSeek_V4.1_Flash_1017'),
    ('', 'deepseek-v4.1-flash-1499', 'DeepSeek-V4.1-Flash-1499', 'DeepSeek-V4.1-Flash-1499'),
])
def test_selector_labels_separate_release_dates_from_names(provider, model, short, full):
    from codepulse.provider_catalog import model_selector_labels
    assert model_selector_labels(provider, model) == (short, full)


def test_selector_labels_respect_custom_aliases_and_normalize_a_raw_id_label():
    from codepulse.provider_catalog import model_selector_labels
    model = 'deepseek-v4.1-flash-1017'
    assert model_selector_labels('', model, '我的主模型') == ('我的主模型', '我的主模型')
    assert model_selector_labels('', model, model) == ('DeepSeek-V4.1-Flash', 'DeepSeek-V4.1-Flash-1017')
