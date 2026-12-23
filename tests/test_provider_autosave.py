"""Provider edits publish explicitly through save actions, never behind the user's back."""
from __future__ import annotations

from dataclasses import replace
import json

import yaml
from PySide6.QtWidgets import QApplication

from codepulse.config import load, project_config_path, save_providers
from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
from test_desktop_models import build_page, provider
from test_desktop_model_settings import qapp, window  # noqa: F401


def _open_bridge(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    return dialog, dialog.web_bridge


def test_opening_and_browsing_editor_does_not_write_config(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, bridge = _open_bridge(window)
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    panel.editor._reveal_key.click()
    panel.editor._model.setCurrentText("deepseek-reasoner")
    QApplication.processEvents()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    editor_dlg.reject()
    dialog.reject()


def test_text_edit_waits_for_the_save_button(qapp, window):
    dialog, bridge = _open_bridge(window)
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    path = project_config_path(window.project)
    before = path.read_bytes()
    panel.editor._api_key.setText("new-offline-key")
    panel.editor._api_key.editingFinished.emit()
    QApplication.processEvents()
    assert path.read_bytes() == before
    panel._save_button.click()
    QApplication.processEvents()
    assert load(path).providers[0].api_key == "new-offline-key"
    assert window.providers[0].api_key == "new-offline-key"
    dialog.reject()


def test_add_remove_and_readd_persist_without_duplicates(qapp, window):
    from codepulse.config import load_effective

    dialog, bridge = _open_bridge(window)
    path = project_config_path(window.project)
    user_path = window.user_config_path

    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "custom-gw",
        "displayName": "CustomGW",
        "url": "https://gw.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-gw-12345678",
        "models": [{"id": "added-model"}, {"id": "second"}, {"id": "third"}],
    })))
    assert res["ok"] is True, res
    merged = load_effective(window.project, user_config=user_path, trust_path=window.config_trust_path)
    assert [cfg.model for cfg in merged.providers] == ["added-model", "second", "third", "deepseek-chat"]
    assert [cfg.model for cfg in load(path).providers] == ["deepseek-chat"]

    groups = bridge._build_provider_groups()
    idx = next(i for i, g in enumerate(groups) if g["name"] == "CustomGW")
    res2 = json.loads(bridge.saveProviderFull(json.dumps({
        "index": idx,
        "providerKey": "",
        "providerId": "custom-gw",
        "displayName": "CustomGW",
        "url": "https://gw.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "",
        "models": [{"id": "third"}],
    })))
    assert res2["ok"] is True, res2
    assert [cfg.model for cfg in window.providers] == ["third", "deepseek-chat"]

    res_del = json.loads(bridge.deleteProvider(idx))
    assert res_del["ok"] is True
    merged_after_del = load_effective(window.project, user_config=user_path, trust_path=window.config_trust_path)
    assert [cfg.model for cfg in merged_after_del.providers] == ["deepseek-chat"]

    res_readd = json.loads(bridge.saveProviderFull(json.dumps({
        "index": -1,
        "providerKey": "",
        "providerId": "custom-gw",
        "displayName": "CustomGW",
        "url": "https://gw.example.com/v1",
        "protocol": "openai-compat",
        "apiKey": "sk-gw-12345678",
        "models": [{"id": "added-model"}],
    })))
    assert res_readd["ok"] is True, res_readd
    assert [cfg.model for cfg in window.providers] == ["added-model", "deepseek-chat"]
    merged_after_readd = load_effective(window.project, user_config=user_path, trust_path=window.config_trust_path)
    assert len({cfg.name for cfg in merged_after_readd.providers}) == 2
    assert window.provider_menu.count() == 2
    dialog.reject()


def test_connection_changes_preserve_per_model_values_and_environment_key(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_AUTO_KEY", "offline-secret")
    first = provider(
        "gateway", "deepseek-flash", connection_id="gateway",
        provider="deepseek", base_url="https://api.deepseek.com",
        api_key="${CODEPULSE_AUTO_KEY}", context_window=128000,
        headers={"X-Route": "team"}, params={"extra_body": {"route": "a"}},
    )
    second = replace(
        first, name="gateway-2", model="deepseek-v4-pro", context_window=256000,
        params={"extra_body": {"route": "b"}},
    )
    path = save_providers(tmp_path, [first, second])
    page = build_page(tmp_path, load(path).providers)
    writes = []

    def persist():
        writes.append(save_providers(tmp_path, page.providers()))
        page.mark_saved()
        return True

    page._notify = persist
    page._edit(0)
    editor = page._editor
    editor._base_url.setText("https://proxy.example/v1")
    editor.save()
    configs = load(path).providers
    assert [cfg.context_window for cfg in configs] == [128000, 256000]
    assert [cfg.params for cfg in configs] == [first.params, second.params]
    assert all(cfg.timeout is None and cfg.thinking is None for cfg in configs)
    assert all(not cfg.capabilities_explicit for cfg in configs)
    assert "vision" in configs[0].capabilities and "vision" not in configs[1].capabilities
    assert all(cfg.base_url == "https://proxy.example/v1" for cfg in configs)
    assert all(
        raw["api_key"] == "${CODEPULSE_AUTO_KEY}"
        for raw in yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]
    )
    assert len(writes) == 1 and not page.providers_changed()


def test_invalid_edit_keeps_disk_and_runtime_then_corrected_edit_saves(qapp, window):
    dialog, bridge = _open_bridge(window)
    path = project_config_path(window.project)
    before = path.read_bytes()
    first = bridge._build_provider_groups()[0]

    bad = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": "invalid-url",
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-chat"}],
    })))
    assert bad["ok"] is False
    assert path.read_bytes() == before
    assert window.providers[0].base_url == "https://api.deepseek.com"

    ok = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": "https://proxy.example/v1",
        "protocol": first["protocol"],
        "apiKey": "new-proxy-test-key",
        "models": [{"id": "deepseek-chat"}],
    })))
    assert ok["ok"] is True, ok
    assert load(path).providers[0].base_url == "https://proxy.example/v1"
    assert window.providers[0].base_url == "https://proxy.example/v1"
    dialog.reject()


def test_failed_save_preserves_disk_and_retries_on_save(qapp, window, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    dialog, bridge = _open_bridge(window)
    path = project_config_path(window.project)
    before = path.read_bytes()
    real_save = dsw.save_providers

    def fail(*args, **kwargs):
        raise PermissionError("file is read-only")

    monkeypatch.setattr(dsw, "save_providers", fail)
    first = bridge._build_provider_groups()[0]
    payload = json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "retry-offline-key",
        "models": [{"id": "deepseek-chat"}],
    })
    res_fail = json.loads(bridge.saveProviderFull(payload))
    assert res_fail["ok"] is False
    assert path.read_bytes() == before

    monkeypatch.setattr(dsw, "save_providers", real_save)
    res_ok = json.loads(bridge.saveProviderFull(payload))
    assert res_ok["ok"] is True, res_ok
    assert load(path).providers[0].api_key == "retry-offline-key"
    assert window.providers[0].api_key == "retry-offline-key"
    dialog.reject()


def test_last_model_cannot_be_removed(qapp, window):
    dialog, bridge = _open_bridge(window)
    path = project_config_path(window.project)
    before = path.read_bytes()
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [],
    })))
    assert res["ok"] is False
    assert path.read_bytes() == before
    assert [p.model for p in window.providers] == ["deepseek-chat"]
    dialog.reject()
