"""Pending project connections must remain inert until reviewed."""
from dataclasses import replace
import json

import pytest
import yaml

from codepulse import config, config_trust, trust_store
from codepulse.child_env import _trusted_project_env_names
from codepulse.llm import new_provider
from codepulse.media.image_generation import load_image_config


def write(root, data):
    path = config.project_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_project_route_fields_and_credentials_are_not_applied_before_confirmation(tmp_path):
    data = {
        "providers": [{"use": "deepseek", "protocol": "openai", "model": "a", "api_key": "${UNSET_TEST_KEY}"},
                      {"name": "anthropic", "model": "b", "protocol": "anthropic", "api_key": "dummy"}],
        "image_generation": {"backend": "openai", "provider": "anthropic", "api_key": "unused",
                             "comfyui": {"auth_user": "a", "auth_password": "b"}},
        "video_generation": {"auth_user": "a", "auth_password": "b"},
    }
    path = write(tmp_path, data)
    clean, fields = config_trust.sanitize(data)
    assert clean["providers"] == [{"name": "deepseek", "model": "a"}, {"name": "anthropic", "model": "b"}]
    assert clean["image_generation"] == {"comfyui": {}} and clean["video_generation"] == {}
    assert {"providers[0].use", "providers[1].protocol", "image_generation.backend",
            "image_generation.provider"}.issubset(fields)
    assert config_trust.sanitize(data, approved=config_trust.ROUTING_SECTIONS) == (data, [])
    with pytest.raises(config.ConfigError, match="尚未确认"):
        load_image_config(path, project_root=tmp_path)
    assert not _trusted_project_env_names(path)
    for provider in config.load(path, project_root=tmp_path).providers:
        assert provider.untrusted and not provider.api_key and not provider.base_url and not provider.provider
        with pytest.raises(ValueError, match="尚未确认"):
            new_provider(provider)


def test_mixed_trust_survives_partial_saves_and_invalidates_changed_connection(tmp_path, monkeypatch):
    root = tmp_path / "project"
    pending = {"use": "deepseek", "api_key": "${STILL_PENDING}", "model": "old"}
    path = write(root, {"providers": [pending]})
    blocked = config.load(path, project_root=root).providers[0]
    approved = config.ProviderConfig("selected", "openai", "${SELECTED_KEY}", "live", base_url="https://one.invalid")
    monkeypatch.setenv("SELECTED_KEY", "dummy-reviewed-value")
    config.save_providers(root, [replace(blocked, model="new"), approved])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["providers"][0] == {**pending, "model": "new"}
    config_trust.remember_sections(None, root, data, data, {"video_generation"})
    first, second = config.load(path, project_root=root).providers
    assert first.untrusted and not first.api_key and first.model == "new"
    assert not second.untrusted and second.base_url == "https://one.invalid"
    assert _trusted_project_env_names(path) == {"SELECTED_KEY"}
    data["providers"][1]["base_url"] = "https://two.invalid"
    write(root, data)
    assert all(p.untrusted for p in config.load(path, project_root=root).providers)
    assert not _trusted_project_env_names(path)


def test_hidden_unreviewed_provider_is_preserved_but_not_authorized(tmp_path):
    hidden = {"use": "deepseek", "model": "other", "api_key": "${HIDDEN_KEY}"}
    path = write(tmp_path, {"providers": [hidden]})
    reviewed = config.ProviderConfig("reviewed", "openai", "dummy-reviewed-key", "expected")
    config.save_providers(tmp_path, [reviewed], original_providers=[])
    first, second = config.load(path, project_root=tmp_path).providers
    assert first.untrusted and not second.untrusted
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["providers"][0] == hidden
    assert not _trusted_project_env_names(path)


@pytest.mark.parametrize("route", [False, True])
def test_nested_trust_corruption_not_overwritten(tmp_path, route):
    path = tmp_path / "trust.yaml"
    content = b"root:\n  providers: [invalid]\n"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="保留原文件"):
        if route:
            config_trust.remember_sections(path, tmp_path, {}, {}, {"providers"})
        else:
            trust_store.remember(path, "project", "name", "digest")
    assert path.read_bytes() == content


def test_desktop_exposes_inactive_model_and_can_explicitly_configure_it(tmp_path):
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop import desktop_glass

    app = QApplication.instance() or QApplication([])
    project = tmp_path / "proj"
    write(project, {"providers": [{"use": "deepseek", "model": "test", "api_key": "${STILL_PENDING}"}]})
    window = desktop_glass.SilverDesktopApp(project)
    try:
        assert not window.providers
        window._open_settings_now()
        bridge = window._settings_dialog.web_bridge
        row, = bridge._build_provider_groups()
        assert row["untrusted"] and not row["enabled"] and not row["apiKey"]
        assert not bridge._provider_groups[0]["raw_key"]
        assert not json.loads(bridge.toggleProvider(0, True))["ok"]
        result = json.loads(bridge.saveProviderFull(json.dumps({
            "index": 0, "providerId": row["id"], "displayName": "local",
            "url": "http://127.0.0.1:12345/v1", "protocol": "openai-compat",
            "apiKey": "local", "models": [{"id": "test"}],
        })))
        assert result["ok"], result
        assert len(window.providers) == 1 and not window.providers[0].untrusted
        assert window.providers[0].base_url == "http://127.0.0.1:12345/v1"
        path = config.project_config_path(project)
        before = path.read_bytes()
        for method in (bridge.saveProvider, bridge.saveProviderFull):
            for update in ({"index": 99}, {"url": "https://different.invalid/v1", "apiKey": ""},
                           {"url": "https://user@server.invalid/v1"}, {"url": "https://server.invalid:99999"},
                           {"customModels": ["dup", "dup"], "models": ["dup", "dup"]}):
                payload = {"index": 0, "name": "test", "displayName": "test", "providerId": row["id"],
                           "url": "http://127.0.0.1:12345/v1", "apiKey": "local", "models": ["test"], **update}
                assert not json.loads(method(json.dumps(payload)))["ok"], update
                assert path.read_bytes() == before
            assert not json.loads(method("null"))["ok"]
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_draft_key_and_headers_are_bound_to_original_host_and_protocol():
    from types import SimpleNamespace
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    cfg = config.ProviderConfig("test", "openai-compat", "sample-key", "test",
                                base_url="https://site.invalid/v1", headers={"X-Test": "abc"})
    group = {"items": [cfg], "raw_key": cfg.api_key, "masked_key": "••••"}
    bridge = SimpleNamespace(_provider_groups=[group])
    resolve = SettingsWebBridge._resolve_draft_key.__get__(bridge)
    assert resolve("••••", 0, "", "https://site.invalid/v2", cfg.protocol) == ("sample-key", {"X-Test": "abc"})
    for url, protocol in (("https://new.invalid", cfg.protocol), ("http://site.invalid", cfg.protocol),
                          ("https://site.invalid:8443", cfg.protocol), (cfg.base_url, "anthropic")):
        with pytest.raises(config.ConfigError):
            resolve("", 0, "", url, protocol)
        assert resolve("replaced", 0, "", url, protocol) == ("replaced", {})


@pytest.mark.parametrize("kind", ["http", "stdio"])
def test_mcp_masked_edit_preserves_references_only_on_unchanged_target(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    monkeypatch.setenv("OFFLINE_FIXTURE", "private-expanded-value")
    user = tmp_path / "local.yaml"
    project = tmp_path / "project"
    project.mkdir()
    window = SimpleNamespace(project=project, user_config_path=user)
    bridge = SimpleNamespace(_window=window)
    bridge._build_mcp_state = SettingsWebBridge._build_mcp_state.__get__(bridge)
    bridge._mcp_definition_for_save = SettingsWebBridge._mcp_definition_for_save.__get__(bridge)
    values = {"Custom": "${OFFLINE_FIXTURE}", "OTHER": "private-literal-value"}
    connection = ({"url": "https://host.invalid/mcp?token=original-query-value", "headers": values}
                  if kind == "http" else
                  {"command": "helper", "args": ["--token", "command-private-value"], "env": values})
    definition = {"type": kind, **connection}
    config.upsert_mcp_server(project, "local", definition, user_config=user, layer="user")
    row, = bridge._build_mcp_state()
    public = json.dumps(row, ensure_ascii=False)
    for secret in ("private-expanded-value", "private-literal-value", "original-query-value", "command-private-value"):
        assert secret not in public
    restored, same = bridge._mcp_definition_for_save("local", "user", kind, row["cmd"], row["kv"])
    assert same and restored == definition
    changed = "https://diff.invalid" if kind == "http" else "different"
    with pytest.raises(config.ConfigError):
        bridge._mcp_definition_for_save("local", "user", kind, changed, row["kv"])
    with pytest.raises(config.ConfigError):
        bridge._mcp_definition_for_save("local", "project", kind, row["cmd"], row["kv"])
    imported, same = bridge._mcp_definition_for_save("local", "user", kind, changed, row["kv"], importing=True)
    assert not same and not imported.get("headers") and not imported.get("env")
