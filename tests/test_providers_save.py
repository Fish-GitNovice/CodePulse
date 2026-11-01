"""`save_providers` / `provider_mapping` / `effective_config_path` 单测。

这三者是「模型」设置页落盘那条链路的全部契约：
- `effective_config_path` 决定**写回哪个文件**（"你改的就是你看到的那个"）；
- `provider_mapping` 决定**写成什么样**（等价于手写配置，不灌默认值噪音）；
- `save_providers` 负责**原子替换且只替换 providers 段**，其余顶层键原样保留。

纯 Python，不依赖 Qt。
"""

from __future__ import annotations

import pytest
import yaml

from codepulse.config import (
    ConfigError,
    ProviderConfig,
    effective_config_path,
    load,
    project_config_path,
    provider_mapping,
    save_providers,
    user_config_path,
)


def write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


# ── effective_config_path ────────────────────────────────────

def test_effective_path_prefers_project_config(tmp_path):
    """项目自带配置存在时，写回项目文件——加载用的就是它。"""
    project = tmp_path / "proj"
    write_yaml(project_config_path(project), {"providers": []})
    global_cfg = tmp_path / "global.yaml"
    write_yaml(global_cfg, {"providers": []})
    assert effective_config_path(project, user_config=global_cfg) == project_config_path(project)


def test_effective_path_falls_back_to_global(tmp_path):
    """只有全局默认时，改的就是全局那份，不该凭空造一个项目文件出来。"""
    project = tmp_path / "proj"
    global_cfg = tmp_path / "global.yaml"
    write_yaml(global_cfg, {"providers": []})
    assert effective_config_path(project, user_config=global_cfg) == global_cfg


def test_effective_path_defaults_to_new_project_file(tmp_path):
    """两份都没有：新建项目级 `.codepulse/config.yaml`，绝不往 $HOME 里写。"""
    project = tmp_path / "proj"
    resolved = effective_config_path(project, user_config=tmp_path / "missing.yaml")
    assert resolved == project_config_path(project)


# ── provider_mapping：写出来的样子 ────────────────────────────

def test_mapping_keeps_use_shorthand_to_three_lines():
    """目录收录的服务商应写回 `use:` 三行，而不是把协议/端点重复一遍。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="${DEEPSEEK_API_KEY}",
                         model="deepseek-flash", provider="deepseek")
    mapping = provider_mapping(cfg)
    assert mapping == {"use": "deepseek", "api_key": "${DEEPSEEK_API_KEY}", "model": "deepseek-flash"}


def test_mapping_omits_preset_derived_window():
    """上下文窗口若只是从目录预设推出来的，就不该写进文件把它锁死。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         context_window=1_000_000)
    assert "context_window" not in provider_mapping(cfg)


def test_mapping_omits_derived_output_budget():
    """没配过（None）就交给模型档位推导，不落盘。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         max_output_tokens=None)
    assert "max_output_tokens" not in provider_mapping(cfg)


def test_mapping_keeps_explicit_4096():
    """显式的 4096 是用户的选择，必须写回去，否则重启后又会换成推导值。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         max_output_tokens=4096)
    assert provider_mapping(cfg)["max_output_tokens"] == 4096


def test_mapping_keeps_non_default_output_budget():
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         max_output_tokens=8_192)
    assert provider_mapping(cfg)["max_output_tokens"] == 8_192


def test_mapping_keeps_user_pinned_window():
    """用户手填的窗口与预设不同时必须落盘，否则重载就被改回去了。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek", context_window=32_000)
    assert provider_mapping(cfg)["context_window"] == 32_000


def test_mapping_omits_default_noise():
    """thinking=None / max_output=4096 是默认值，不写。"""
    cfg = ProviderConfig(name="custom", protocol="openai-compat", api_key="k",
                         model="m", base_url="https://x/v1")
    mapping = provider_mapping(cfg)
    assert "thinking" not in mapping
    assert "max_output_tokens" not in mapping
    assert mapping["name"] == "custom"
    assert mapping["protocol"] == "openai-compat"


def test_mapping_writes_capabilities_only_when_explicit():
    """自动推断的能力不该写盘（否则模型升级后推断结果就永远不生效了）。"""
    inferred = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                              model="deepseek-flash", provider="deepseek",
                              capabilities=frozenset({"tool_use", "streaming"}))
    assert "capabilities" not in provider_mapping(inferred)

    pinned = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                            model="deepseek-flash", provider="deepseek",
                            capabilities=frozenset({"tool_use", "vision"}),
                            capabilities_explicit=True)
    assert provider_mapping(pinned)["capabilities"] == ["tool_use", "vision"]


def test_mapping_keeps_sampling_and_client_knobs():
    cfg = ProviderConfig(name="c", protocol="openai-compat", api_key="k", model="m",
                         base_url="https://x/v1", temperature=0.2, top_p=0.9,
                         timeout=30.0, max_retries=2, headers={"X-A": "b"},
                         params={"reasoning_effort": "low"})
    mapping = provider_mapping(cfg)
    assert mapping["temperature"] == 0.2
    assert mapping["top_p"] == 0.9
    assert mapping["timeout"] == 30.0
    assert mapping["max_retries"] == 2
    assert mapping["headers"] == {"X-A": "b"}
    assert mapping["params"] == {"reasoning_effort": "low"}


def test_mapping_keeps_custom_base_url_for_preset():
    """把内置服务商指到中转站：端点与预设不同，必须显式落盘。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         base_url="https://proxy.example.com/v1")
    assert provider_mapping(cfg)["base_url"] == "https://proxy.example.com/v1"


# ── save_providers ───────────────────────────────────────────

def test_save_then_load_round_trips(tmp_path, monkeypatch):
    """写盘 → 重新加载，得到的 provider 与原来等价。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    project = tmp_path / "proj"
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat",
                         api_key="${DEEPSEEK_API_KEY}", model="deepseek-flash", provider="deepseek")
    path = save_providers(project, [cfg])
    assert path == project_config_path(project)

    reloaded = load(path).providers[0]
    assert reloaded.name == "deepseek"
    assert reloaded.model == "deepseek-flash"
    assert reloaded.protocol == "openai-compat"
    assert reloaded.context_window == 1_000_000  # 目录预设补回
    assert "tool_use" in reloaded.capabilities


def test_save_preserves_other_top_level_keys(tmp_path):
    """只替换 providers 段：MCP、功能开关等其余顶层键必须原样保留。"""
    project = tmp_path / "proj"
    path = project_config_path(project)
    write_yaml(path, {
        "providers": [{"use": "openai", "api_key": "${OPENAI_API_KEY}", "model": "gpt-4o"}],
        "mcp_servers": {"echo": {"command": "echo-server"}},
        "features": {"tools": True},
    })
    save_providers(project, [ProviderConfig(name="deepseek", protocol="openai-compat",
                                            api_key="k", model="deepseek-flash", provider="deepseek")])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["mcp_servers"] == {"echo": {"command": "echo-server"}}
    assert data["features"] == {"tools": True}
    assert data["providers"][0]["use"] == "deepseek"


def test_save_creates_parent_directory(tmp_path):
    """`.codepulse/` 还不存在时也要能建出来。"""
    project = tmp_path / "fresh"
    path = save_providers(project, [ProviderConfig(name="c", protocol="openai-compat",
                                                   api_key="k", model="m", base_url="https://x/v1")])
    assert path.exists()
    assert path.parent.name == ".codepulse"


def test_save_rejects_unparsable_existing_file(tmp_path):
    """现有文件解析不了时报错，而不是把坏文件换成另一份坏文件。"""
    project = tmp_path / "proj"
    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("providers: [oops\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="无法解析"):
        save_providers(project, [ProviderConfig(name="c", protocol="openai-compat",
                                                api_key="k", model="m", base_url="https://x/v1")])


def test_save_rejects_non_mapping_top_level(tmp_path):
    project = tmp_path / "proj"
    path = project_config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="顶层必须是键值映射"):
        save_providers(project, [ProviderConfig(name="c", protocol="openai-compat",
                                                api_key="k", model="m", base_url="https://x/v1")])


def test_save_writes_global_file_when_that_is_what_loads(tmp_path):
    """只有全局默认时，保存落回全局文件——否则下次启动读到的还是旧配置。"""
    project = tmp_path / "proj"
    global_cfg = tmp_path / "global.yaml"
    write_yaml(global_cfg, {"providers": [{"use": "openai", "api_key": "${OPENAI_API_KEY}", "model": "gpt-4o"}]})
    path = save_providers(project, [ProviderConfig(name="deepseek", protocol="openai-compat",
                                                   api_key="k", model="deepseek-flash", provider="deepseek")],
                          user_config=global_cfg)
    assert path == global_cfg
    assert not project_config_path(project).exists()
    assert yaml.safe_load(global_cfg.read_text(encoding="utf-8"))["providers"][0]["use"] == "deepseek"


def test_user_config_path_default_is_home(monkeypatch, tmp_path):
    # 全局测试夹具用 CODEPULSE_HOME 隔离用户目录；本用例专门验证默认回退到
    # Path.home()，所以要先清掉这个覆盖值。
    monkeypatch.delenv("CODEPULSE_HOME", raising=False)
    monkeypatch.setattr("pathlib.Path.home", staticmethod(lambda: tmp_path))
    assert user_config_path() == tmp_path / ".codepulse" / "config.yaml"


# ── 模型显示名（model_label）────────────────────────────────

def test_mapping_omits_an_unset_model_label():
    """没改过显示名的模型不落盘：推断出来的名字不是用户的选择。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek")
    assert "model_label" not in provider_mapping(cfg)


def test_model_label_survives_a_round_trip(tmp_path):
    """用户改过的显示名要能原样读回来，否则下次打开又被推断值盖掉。"""
    cfg = ProviderConfig(name="deepseek", protocol="openai-compat", api_key="k",
                         model="deepseek-flash", provider="deepseek",
                         model_label="主力快模型")
    path = save_providers(tmp_path, [cfg])
    reloaded = load(path).providers[0]
    assert reloaded.model_label == "主力快模型"
