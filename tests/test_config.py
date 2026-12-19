"""config 模块单测：合法加载与各类非法输入。"""

import pytest

from codepulse.config import ConfigError, load, load_effective, resolve_config_path


def _write(tmp_path, content: str):
    f = tmp_path / "config.yaml"
    f.write_text(content, encoding="utf-8")
    return f


def test_load_valid(tmp_path):
    f = _write(
        tmp_path,
        """
providers:
  - name: xiaoni
    protocol: openai
    base_url: https://example.com/v1
    api_key: sk-test
    model: gpt-5.5
  - name: claude
    protocol: anthropic
    api_key: sk-ant-test
    model: claude-sonnet-4-6
    thinking: true
""",
    )
    cfg = load(f)
    assert len(cfg.providers) == 2
    first, second = cfg.providers
    assert first.protocol == "openai"
    assert first.base_url == "https://example.com/v1"
    assert first.thinking is None
    assert second.protocol == "anthropic"
    assert second.thinking is True


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError):
        load(tmp_path / "nope.yaml")


def test_explicit_prompt_cache_roundtrip(tmp_path):
    from codepulse.config import provider_mapping
    f = _write(tmp_path, 'providers:\n  - name: cache\n    protocol: openai-compat\n'
               '    api_key: test\n    model: qwen3.6-flash\n    prompt_cache: ephemeral\n')
    cfg = load(f).providers[0]
    assert cfg.prompt_cache == 'ephemeral'
    assert provider_mapping(cfg)['prompt_cache'] == 'ephemeral'
    assert cfg.for_model('other').prompt_cache == 'ephemeral'


@pytest.mark.parametrize('value,protocol', [('true', 'openai-compat'), ('unknown', 'openai-compat'),
                                           ('ephemeral', 'openai')])
def test_invalid_prompt_cache_is_rejected(tmp_path, value, protocol):
    f = _write(tmp_path, f'providers:\n  - name: cache\n    protocol: {protocol}\n'
               f'    api_key: test\n    model: offline\n    prompt_cache: {value}\n')
    with pytest.raises(ConfigError, match='prompt_cache'):
        load(f)


def test_invalid_yaml(tmp_path):
    f = _write(tmp_path, "providers: [ unclosed")
    with pytest.raises(ConfigError):
        load(f)


def test_empty_providers(tmp_path):
    f = _write(tmp_path, "providers: []\n")
    with pytest.raises(ConfigError):
        load(f)


@pytest.mark.parametrize("field", ["name", "protocol", "api_key", "model"])
def test_missing_required_field(tmp_path, field):
    base = {"name": "a", "protocol": "openai", "api_key": "k", "model": "m"}
    base.pop(field)
    lines = ["providers:"]
    for i, (k, v) in enumerate(base.items()):
        prefix = "  - " if i == 0 else "    "
        lines.append(f"{prefix}{k}: {v}")
    f = _write(tmp_path, "\n".join(lines) + "\n")
    with pytest.raises(ConfigError, match=field):
        load(f)


def test_bad_protocol(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: foo\n    api_key: k\n    model: m\n",
    )
    with pytest.raises(ConfigError, match="protocol"):
        load(f)


def test_api_key_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_XIAONI_KEY", "sk-from-env")
    f = _write(
        tmp_path,
        """
providers:
  - name: xiaoni
    protocol: openai
    api_key: "${TEST_XIAONI_KEY}"
    model: gpt-5.5
""",
    )
    assert load(f).providers[0].api_key == "sk-from-env"


def test_missing_api_key_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_XIAONI_KEY", raising=False)
    f = _write(
        tmp_path,
        """
providers:
  - name: xiaoni
    protocol: openai
    api_key: "${MISSING_XIAONI_KEY}"
    model: gpt-5.5
""",
    )
    with pytest.raises(ConfigError, match="MISSING_XIAONI_KEY"):
        load(f)


def test_openai_compat_protocol_accepted(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n",
    )
    assert load(f).providers[0].protocol == "openai-compat"


def test_numeric_fields(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
        "    max_output_tokens: 2048\n    context_window: 1000000\n",
    )
    p = load(f).providers[0]
    assert p.max_output_tokens == 2048
    assert p.context_window == 1_000_000


def test_bad_max_output_tokens(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
        "    max_output_tokens: abc\n",
    )
    with pytest.raises(ConfigError, match="max_output_tokens"):
        load(f)


@pytest.mark.parametrize("value", ["-1", "0", "true", "1.5", "abc"])
def test_invalid_context_window(tmp_path, value):
    f = _write(tmp_path, "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
               f"    context_window: {value}\n")
    with pytest.raises(ConfigError, match="context_window"):
        load(f)


# ── 全局默认配置（~/.codepulse/config.yaml）的解析与兜底 ──────────────

_VALID = """
providers:
  - name: global
    protocol: openai
    api_key: k
    model: m
"""


def test_resolve_prefers_project_config_over_global(tmp_path):
    """项目自带配置时完全用它，全局默认不参与。"""
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    (project / ".codepulse" / "config.yaml").write_text(_VALID, encoding="utf-8")
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text(_VALID, encoding="utf-8")

    assert resolve_config_path(project, user_config=global_cfg) == project / ".codepulse" / "config.yaml"


def test_resolve_falls_back_to_global_config(tmp_path):
    """项目没有配置时继承用户级全局默认——这正是"新项目不用再配模型"。"""
    project = tmp_path / "proj"
    project.mkdir()
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text(_VALID, encoding="utf-8")

    assert resolve_config_path(project, user_config=global_cfg) == global_cfg


def test_resolve_returns_none_when_nothing_configured(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    assert resolve_config_path(project, user_config=tmp_path / "nope.yaml") is None


def test_load_effective_inherits_global_config(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text(_VALID, encoding="utf-8")

    cfg = load_effective(project, user_config=global_cfg)

    assert cfg.providers[0].name == "global"


def test_load_effective_error_names_both_candidate_paths(tmp_path):
    """两个候选都没有时，报错要同时点出项目级与用户级路径，别只怪项目。"""
    project = tmp_path / "proj"
    project.mkdir()
    missing_global = tmp_path / "nope.yaml"

    with pytest.raises(ConfigError) as excinfo:
        load_effective(project, user_config=missing_global)

    message = str(excinfo.value)
    assert str(project / ".codepulse" / "config.yaml") in message
    assert str(missing_global) in message


# ── 模型配置 v2：use 简写、能力声明、参数控制面 ──────────────────────

def test_use_shorthand_fills_protocol_base_url_and_key(tmp_path, monkeypatch):
    """`use: deepseek` 一行补齐协议 / 端点 / 环境变量名——这是"接入成本"的核心。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    f = _write(tmp_path, "providers:\n  - use: deepseek\n    model: deepseek-flash\n")

    p = load(f).providers[0]

    assert p.name == "deepseek"          # 名字默认取预设 key
    assert p.protocol == "openai-compat"
    assert p.base_url == "https://api.deepseek.com"
    assert p.api_key == "sk-from-env"
    assert p.provider == "deepseek"


def test_use_unknown_lists_available_providers(tmp_path):
    f = _write(tmp_path, "providers:\n  - use: notreal\n    model: m\n")

    with pytest.raises(ConfigError) as excinfo:
        load(f)

    message = str(excinfo.value)
    assert "notreal" in message
    assert "deepseek" in message  # 报错要顺手把可用项列出来


def test_use_missing_env_names_the_variable_and_hints(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    f = _write(tmp_path, "providers:\n  - use: deepseek\n    model: deepseek-flash\n")

    with pytest.raises(ConfigError) as excinfo:
        load(f)

    message = str(excinfo.value)
    assert "DEEPSEEK_API_KEY" in message
    assert "内置 provider" in message  # 提示密钥来自哪里，而不是干巴巴一句"未设置"


def test_explicit_fields_override_preset(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")
    f = _write(
        tmp_path,
        "providers:\n  - use: deepseek\n    model: deepseek-flash\n"
        "    name: 我的中转\n    base_url: https://relay.example.com/v1\n"
        "    context_window: 32000\n",
    )

    p = load(f).providers[0]

    assert p.name == "我的中转"
    assert p.base_url == "https://relay.example.com/v1"
    assert p.context_window == 32_000  # 显式覆盖了预设的 1000000


def test_model_preset_supplies_context_window(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    f = _write(tmp_path, "providers:\n  - use: deepseek\n    model: deepseek-v4-pro\n")

    assert load(f).providers[0].context_window == 1_000_000


def test_capabilities_resolved_from_protocol_and_model(tmp_path):
    f = _write(tmp_path, "providers:\n  - name: a\n    protocol: anthropic\n    api_key: k\n    model: claude-sonnet-4-5\n")

    caps = load(f).providers[0].capabilities

    assert {"vision", "tool_use", "thinking", "prompt_cache"} <= caps


def test_explicit_capabilities_replace_defaults(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: anthropic\n    api_key: k\n    model: m\n"
        "    capabilities: [tool_use]\n",
    )

    caps = load(f).providers[0].capabilities

    assert caps == frozenset({"tool_use"})  # 显式就是"以我为准"，不叠加


def test_capability_alias_normalized(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    capabilities: [image_input]\n",
    )

    assert load(f).providers[0].supports("vision")


def test_unknown_capability_rejected(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
        "    capabilities: [visoin]\n",
    )

    with pytest.raises(ConfigError, match="未知的能力名"):
        load(f)


def test_thinking_dropped_with_warning_when_protocol_lacks_it(tmp_path, capsys):
    """Chat Completions 没有思考块——降级 + 告警，而不是把无效参数发给 API。"""
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    thinking: true\n",
    )

    p = load(f).providers[0]

    assert p.thinking is None
    assert "thinking 已忽略" in capsys.readouterr().err


def test_thinking_kept_when_protocol_supports_it(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: anthropic\n    api_key: k\n    model: m\n"
        "    thinking: true\n",
    )

    assert load(f).providers[0].thinking is True


def test_sampling_and_client_fields(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    temperature: 0.3\n    top_p: 0.9\n    timeout: 30\n    max_retries: 2\n"
        "    headers:\n      X-Trace: abc\n    params:\n      enable_thinking: false\n",
    )

    p = load(f).providers[0]

    assert p.temperature == 0.3
    assert p.top_p == 0.9
    assert p.timeout == 30.0
    assert p.max_retries == 2
    assert p.headers == {"X-Trace": "abc"}
    assert p.params == {"enable_thinking": False}


def test_headers_expand_env_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_TOKEN", "tok-123")
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    headers:\n      Authorization: \"Bearer ${RELAY_TOKEN}\"\n",
    )

    assert load(f).providers[0].headers["Authorization"] == "Bearer tok-123"


def test_headers_missing_env_names_location(tmp_path, monkeypatch):
    monkeypatch.delenv("RELAY_TOKEN", raising=False)
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    headers:\n      Authorization: \"Bearer ${RELAY_TOKEN}\"\n",
    )

    with pytest.raises(ConfigError, match="RELAY_TOKEN"):
        load(f)


@pytest.mark.parametrize("field,value", [
    ("temperature", "3"),   # 超过 2
    ("temperature", "-1"),  # 小于 0
    ("top_p", "1.5"),
    ("timeout", "0"),
    ("max_retries", "-1"),
    ("max_retries", "1.5"),
])
def test_out_of_range_parameter_rejected(tmp_path, field, value):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
        f"    {field}: {value}\n",
    )

    with pytest.raises(ConfigError, match=field):
        load(f)


def test_params_must_be_mapping(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai\n    api_key: k\n    model: m\n"
        "    params: [1, 2]\n",
    )

    with pytest.raises(ConfigError, match="params"):
        load(f)


def test_legacy_config_without_new_fields_still_loads(tmp_path):
    """向后兼容：老配置逐字不改，新字段全部取默认值。"""
    f = _write(
        tmp_path,
        "providers:\n  - name: xiaoni\n    protocol: openai\n    base_url: https://e.com/v1\n"
        "    api_key: sk-x\n    model: gpt-5.5\n",
    )

    p = load(f).providers[0]

    assert p.provider == ""
    assert p.capabilities == frozenset({"tool_use", "vision", "thinking", "streaming"})
    assert p.temperature is None and p.top_p is None
    assert p.timeout is None and p.max_retries is None
    assert p.headers == {} and p.params == {}


# ── 换模型时重算派生字段 ─────────────────────────────────────────

def test_for_model_recomputes_inferred_capabilities(tmp_path, monkeypatch):
    """换到目录里另一个模型，能力要跟着重算——否则上层会以为还能收图。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    f = _write(tmp_path, "providers:\n  - use: deepseek\n    model: deepseek-v4-pro\n")
    p = load(f).providers[0]

    switched = p.for_model("deepseek-flash")

    assert switched.model == "deepseek-flash"
    assert "json_mode" in switched.capabilities  # deepseek-flash 的模型预设带 json_mode
    assert "vision" in switched.capabilities     # v4-pro 不收图，flash 收
    assert p.capabilities != switched.capabilities


def test_for_model_keeps_explicit_capabilities(tmp_path):
    """用户显式声明过能力就是"以我为准"，换模型也不该被覆盖。"""
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    capabilities: [tool_use]\n",
    )
    p = load(f).providers[0]

    assert p.for_model("another-model").capabilities == frozenset({"tool_use"})


def test_for_model_preserves_other_config(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n  - name: a\n    protocol: openai-compat\n    api_key: k\n    model: m\n"
        "    temperature: 0.3\n    timeout: 30\n",
    )
    p = load(f).providers[0]

    switched = p.for_model("other")

    assert switched.temperature == 0.3
    assert switched.timeout == 30.0
    assert switched.name == "a"


def test_all_providers_preserves_duplicate_names_with_distinct_models(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n"
        "  - use: dashscope\n    api_key: k\n    model: qwen3.6-flash\n"
        "  - use: dashscope\n    api_key: k\n    model: deepseek-v4.1-flash-1017\n",
    )
    cfg = load(f)
    assert [p.model for p in cfg.all_providers] == ["qwen3.6-flash", "deepseek-v4.1-flash-1017"]


def test_for_subagent_model_guards_claude_tiers_on_non_anthropic_providers(tmp_path):
    f = _write(
        tmp_path,
        "providers:\n"
        "  - use: dashscope\n    api_key: k\n    model: deepseek-v4.1-flash-1017\n"
        "  - use: anthropic\n    api_key: k\n    model: claude-sonnet-4-5\n",
    )
    dash, claude = load(f).providers
    assert dash.for_subagent_model("haiku") is None
    assert dash.for_subagent_model("sonnet") is None
    assert dash.for_subagent_model("opus") is None
    assert dash.for_subagent_model("qwen3.7-flash").model == "qwen3.7-flash"
    assert claude.for_subagent_model("haiku").model == "claude-haiku-4-5"
    assert claude.for_subagent_model("sonnet").model == "claude-sonnet-4-5"
    assert claude.for_subagent_model("opus").model == "claude-opus-4-1"
    assert claude.for_subagent_model("inherit") is None


def test_save_providers_preserves_distinct_env_placeholders_for_duplicate_names(tmp_path, monkeypatch):
    from codepulse.config import save_providers

    monkeypatch.setenv("KEY_ONE", "secret-1")
    monkeypatch.setenv("KEY_TWO", "secret-2")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "providers:\n"
        "  - name: dashscope\n    protocol: openai-compat\n    api_key: ${KEY_ONE}\n    model: deepseek-v4-pro-0813\n"
        "  - name: dashscope\n    protocol: openai-compat\n    api_key: ${KEY_TWO}\n    model: deepseek-v4.1-flash-1017\n",
        encoding="utf-8",
    )
    loaded = load(cfg_path)
    save_providers(tmp_path, loaded.providers, config_path=cfg_path)
    saved = cfg_path.read_text(encoding="utf-8")
    assert "${KEY_ONE}" in saved
    assert "${KEY_TWO}" in saved
    assert "secret-1" not in saved
    assert "secret-2" not in saved





def test_literal_provider_headers_and_mcp_credentials_are_registered_for_redaction(tmp_path, monkeypatch):
    from codepulse import secret_guard
    from codepulse.config import load_mcp_servers

    secret_guard.reset_registered()
    try:
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "providers:\n"
            "  - use: dashscope\n"
            "    api_key: k\n"
            "    model: deepseek-v4-pro-0813\n"
            "    headers:\n"
            "      X-Gateway-Token: Bearer custom-gateway-token-987654\n"
            "mcp_servers:\n"
            "  demo:\n"
            "    type: http\n"
            "    url: https://mcp.example.com/sse\n"
            "    headers:\n"
            "      Authorization: Bearer custom-mcp-token-abcdef12\n"
            "  local:\n"
            "    type: stdio\n"
            "    command: python\n"
            "    env:\n"
            "      CUSTOM_API_KEY: custom-mcp-env-secret-1234\n",
            encoding="utf-8",
        )
        load(cfg_path)
        load_mcp_servers(tmp_path, user_config=cfg_path)
        masked, hits = secret_guard.redact(
            "leaked: custom-gateway-token-987654 / custom-mcp-token-abcdef12 / custom-mcp-env-secret-1234"
        )
        assert hits >= 3
        assert "custom-gateway-token-987654" not in masked
        assert "custom-mcp-token-abcdef12" not in masked
        assert "custom-mcp-env-secret-1234" not in masked
    finally:
        secret_guard.reset_registered()


def test_openai_compat_without_base_url_and_short_key_emit_structured_warnings(tmp_path):
    cfg_path = _write(
        tmp_path,
        "providers:\n"
        "  - name: custom-relay\n"
        "    protocol: openai-compat\n"
        "    api_key: k\n"
        "    model: test-model\n",
    )
    loaded = load(cfg_path)
    assert any("未配置 base_url" in w and "api.openai.com" in w for w in loaded.warnings)
    assert any("长度仅 1 字符" in w for w in loaded.warnings)
    assert any("明文密钥" in w for w in loaded.warnings)


def test_legacy_name_matching_builtin_preset_auto_heals_endpoint_and_saves_use(tmp_path):
    from codepulse.config import provider_mapping

    cfg_path = _write(
        tmp_path,
        "providers:\n"
        "  - name: dashscope\n"
        "    protocol: openai-compat\n"
        "    api_key: sk-valid-looking-key-123456\n"
        "    model: qwen3.6-flash\n",
    )
    loaded = load(cfg_path)
    p = loaded.providers[0]
    assert p.provider == "dashscope"
    assert p.base_url and "dashscope" in p.base_url
    assert any("仅写了 name: dashscope" in w for w in loaded.warnings)
    dumped = provider_mapping(p)
    assert dumped.get("use") == "dashscope"


def test_all_providers_preserves_distinct_api_keys_for_same_name_model_and_url(tmp_path):
    cfg_path = _write(
        tmp_path,
        "providers:\n"
        "  - use: dashscope\n"
        "    api_key: sk-account-one-123456\n"
        "    model: qwen3.6-flash\n"
        "  - use: dashscope\n"
        "    api_key: sk-account-two-654321\n"
        "    model: qwen3.6-flash\n",
    )
    loaded = load(cfg_path)
    assert len(loaded.all_providers) == 2
    assert {p.api_key for p in loaded.all_providers} == {"sk-account-one-123456", "sk-account-two-654321"}


# ── Magpie 适配：~/.codepulse/magpie.yaml 覆盖层 ─────────────────────────

def test_magpie_overlay_appends_provider_to_effective_config(tmp_path, monkeypatch):
    """Magpie 插件写入 magpie.yaml 后，应用配置末尾多出一个 magpie provider。"""
    home = tmp_path / "cp_home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "magpie.yaml").write_text(
        "model: deepseek/deepseek-chat\n"
        "base_url: http://127.0.0.1:3425/v1\n"
        "api_key: magpie-codepulse\n",
        encoding="utf-8",
    )
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    (project / ".codepulse" / "config.yaml").write_text(_VALID, encoding="utf-8")

    cfg = load_effective(project)

    assert [p.name for p in cfg.providers] == ["global", "magpie"]
    magpie = cfg.providers[-1]
    assert magpie.protocol == "openai-compat"
    assert magpie.model == "deepseek/deepseek-chat"
    assert magpie.base_url == "http://127.0.0.1:3425/v1"
    assert magpie.api_key == "magpie-codepulse"
    assert magpie.display_name == "Magpie"


def test_magpie_overlay_defaults_when_connect_keys_absent(tmp_path, monkeypatch):
    """只通过 CLI 设过模型时 magpie.yaml 只有 model，回落到默认网关地址与专属密钥。"""
    home = tmp_path / "cp_home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "magpie.yaml").write_text("model: deepseek/deepseek-chat\n", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    (home / "config.yaml").write_text(_VALID, encoding="utf-8")

    cfg = load_effective(project)

    magpie = cfg.providers[-1]
    assert magpie.name == "magpie"
    assert magpie.base_url == "http://127.0.0.1:3425/v1"
    assert magpie.api_key == "magpie-codepulse"


def test_magpie_overlay_ignored_when_model_cleared(tmp_path, monkeypatch):
    """Magpie 断开后 magpie.yaml 为空对象/没有 model，不应再出现 magpie provider。"""
    home = tmp_path / "cp_home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "magpie.yaml").write_text("{}\n", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    global_cfg = tmp_path / "global.yaml"
    global_cfg.write_text(_VALID, encoding="utf-8")

    cfg = load_effective(project, user_config=global_cfg)

    assert [p.name for p in cfg.providers] == ["global"]


def test_magpie_overlay_does_not_touch_plain_config_files(tmp_path, monkeypatch):
    """非应用配置路径（普通 config.yaml 单测/工具调用）不注入 magpie provider。"""
    home = tmp_path / "cp_home"
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "magpie.yaml").write_text("model: deepseek/deepseek-chat\n", encoding="utf-8")
    f = _write(tmp_path, _VALID)

    cfg = load(f)

    assert [p.name for p in cfg.providers] == ["global"]


def test_reasoning_dialect_and_effort_map_round_trip_and_validation(tmp_path):
    f = _write(tmp_path, """
providers:
  - name: gw
    protocol: openai-compat
    api_key: k
    model: acme-think
    reasoning_dialect: budget
    reasoning_efforts: [low, high, max]
    reasoning_effort_map:
      max: xhigh
""")
    cfg = load(f)
    p = cfg.providers[0]
    assert p.reasoning_dialect == "budget"
    assert p.reasoning_efforts == ("low", "high", "max")
    assert p.reasoning_effort_map == {"max": "xhigh"}

    bad = _write(tmp_path, """
providers:
  - name: claude
    protocol: anthropic
    api_key: k
    model: claude-custom
    reasoning_dialect: budget
""")
    with pytest.raises(ConfigError, match="openai-compat"):
        load(bad)
