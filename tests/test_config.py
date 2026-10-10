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
    assert first.thinking is False
    assert second.protocol == "anthropic"
    assert second.thinking is True


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError):
        load(tmp_path / "nope.yaml")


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

