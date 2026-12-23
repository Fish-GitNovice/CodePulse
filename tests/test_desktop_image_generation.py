"""Unified model settings route images without a second connection form (SettingsWebBridge)."""
from __future__ import annotations

from dataclasses import replace
import json
import time

from PIL import Image
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QPushButton, QWidget

from codepulse.agent import ToolEvent, ToolPhase
from codepulse.config import load, project_config_path
from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
from codepulse.media.image_generation import load_image_config, read_mapping
from codepulse.tool import Result
from test_desktop_model_settings import qapp, window  # noqa: F401


def _open_bridge(window):
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    return dialog, dialog.web_bridge


def test_browsing_unified_models_does_not_write_or_show_separate_image_form(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, bridge = _open_bridge(window)
    assert dialog.findChild(QWidget, "imageServiceConnection") is None
    assert dialog.findChild(QWidget, "imageGenerationApiKey") is None
    state = bridge.build_initial_state()
    assert len(state["providers"]) == 1
    dialog.reject()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_added_model_reuses_connection_and_is_available_to_chat_and_images(qapp, window):
    path = project_config_path(window.project)
    before = read_mapping(path)
    dialog, bridge = _open_bridge(window)
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-chat"}, {"id": "offline-image-model"}],
    })))
    assert res["ok"] is True, res
    loaded = load(path)
    assert len(loaded.providers) == 2
    assert len(loaded.image_providers) == 2
    assert window.provider_menu.count() == 2
    assert window.providers[0].model == "deepseek-chat"
    assert window.providers[1].model == "offline-image-model"
    assert window.providers[0].api_key == window.providers[1].api_key == "sk-test"
    assert read_mapping(path)["mcp_servers"] == before["mcp_servers"]
    dialog.reject()


def test_connection_changes_update_chat_and_image_together(qapp, window):
    path = project_config_path(window.project)
    dialog, bridge = _open_bridge(window)
    first = bridge._build_provider_groups()[0]
    res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": "https://gateway.example/v1",
        "protocol": first["protocol"],
        "apiKey": "changed-shared-key",
        "models": [{"id": "deepseek-chat"}, {"id": "offline-image-model"}],
    })))
    assert res["ok"] is True, res
    actual = load(path)
    assert actual.providers[0].api_key == actual.image_providers[0].api_key == "changed-shared-key"
    assert load_image_config(path).api_key == "changed-shared-key"
    dialog.reject()


def test_invalid_draft_keeps_working_configuration(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes()
    dialog, bridge = _open_bridge(window)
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
    ok = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": "https://images.example/v1",
        "protocol": first["protocol"],
        "apiKey": "new-image-test-key",
        "models": [{"id": "deepseek-chat"}],
    })))
    assert ok["ok"] is True, ok
    assert load(path).providers[0].base_url == "https://images.example/v1"
    dialog.reject()


def test_removing_extra_model_keeps_remaining_model_usable_for_both(qapp, window):
    path = project_config_path(window.project)
    dialog, bridge = _open_bridge(window)
    first = bridge._build_provider_groups()[0]
    assert json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-chat"}, {"id": "offline-image-model"}],
    })))["ok"] is True

    assert json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-chat"}],
    })))["ok"] is True
    assert load_image_config(path).model == "deepseek-chat"
    assert len(window.providers) == 1
    dialog.reject()


def test_editor_has_no_role_controls_and_existing_model_is_ready_for_both(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes()
    dialog, bridge = _open_bridge(window)
    bridge._open_native_provider_editor(0)
    editor_dlg = bridge._provider_dialog
    panel = editor_dlg.findChild(ProviderEditorPanel)
    editor = panel.editor
    assert editor.panel.findChild(QComboBox, "modelPurpose") is None
    assert editor.panel.findChild(QComboBox, "providerModelPurpose") is None
    assert not editor.panel.findChild(QPushButton, "providerModelTest").isHidden()
    assert load_image_config(path).model == window.providers[0].model
    assert path.read_bytes() == before
    editor_dlg.reject()
    dialog.reject()


def test_success_opens_real_generated_image_in_right_workspace(qapp, window):
    window._apply_settings(replace(window.preferences, auto_expand_artifacts=True))
    path = window.project / "hero.png"
    Image.new("RGB", (32, 24), "blue").save(path)
    workspace = window.file_workspace
    assert workspace.isHidden()
    failed = ToolEvent("image", "generate_image", {"path": "hero.png"}, ToolPhase.END,
                       Result("failed", True, "image_generation_error"))
    workspace.present_tool_output(failed)
    assert workspace.isHidden()
    workspace.present_tool_output(replace(failed, arguments={"path": "worktree-relative-hero.png"},
                                         result=Result(json.dumps({"status": "ok", "path": str(path)}))))
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and workspace.pages.currentWidget() is not workspace.image_scroll:
        QApplication.processEvents()
        QTest.qWait(10)
    assert workspace.isVisible() and workspace.active_path == path.resolve()
    assert workspace.pages.currentWidget() is workspace.image_scroll
