"""ComfyUI SettingsWebBridge → persisted configuration → image backend, no GPU required."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest
import yaml

from codepulse.config import load, project_config_path
from codepulse.media.image_generation import load_image_config, read_mapping
from test_comfyui_image import workflow  # noqa: F401
from test_desktop_model_settings import qapp, window  # noqa: F401


def _open_bridge(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    return dialog, dialog.web_bridge


def _connected_workflow(workflow):
    wf = json.loads(json.dumps(workflow))
    wf["3"]["inputs"]["latent_image"] = ["5", 0]
    return wf


def test_comfy_settings_save_reopen_and_enable_agent_tool(qapp, window, tmp_path, workflow, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    wf = _connected_workflow(workflow)
    window._apply_settings(replace(window.preferences, enabled_tools=("read", "write")))
    path = project_config_path(window.project)
    before = read_mapping(path)
    wf_file = tmp_path / "img_wf.json"
    wf_file.write_text(json.dumps(wf), encoding="utf-8")
    monkeypatch.setattr(dsw.QFileDialog, "getOpenFileName", staticmethod(lambda *_a, **_kw: (str(wf_file), "")))

    dialog, bridge = _open_bridge(window)
    imp = json.loads(bridge.importComfyuiWorkflow("image", "http://192.168.1.50:8188/"))
    assert imp["ok"] is True, imp
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://192.168.1.50:8188/",
        "imageEnabled": True,
        "imageMode": "custom",
    })))
    assert res["ok"] is True, res

    actual = load_image_config(path)
    assert actual.backend == "comfyui" and actual.configured
    assert actual.comfyui["workflow"] == wf
    assert actual.comfyui["base_url"] == "http://192.168.1.50:8188"
    assert actual.comfyui["bindings"] == {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"}
    assert "generate_image" in window.preferences.enabled_tools
    assert load(path).image_providers == load(path).providers
    assert read_mapping(path)["mcp_servers"] == before["mcp_servers"]
    assert window.providers[0].model == "deepseek-chat"

    # Unrelated chat edit preserves persisted workflow
    first = bridge._build_provider_groups()[0]
    mod_res = json.loads(bridge.saveProviderFull(json.dumps({
        "index": 0,
        "providerKey": first.get("providerKey", ""),
        "providerId": first.get("id", ""),
        "displayName": first["name"],
        "url": first["url"],
        "protocol": first["protocol"],
        "apiKey": "",
        "models": [{"id": "deepseek-reasoner"}],
    })))
    assert mod_res["ok"] is True, mod_res
    assert load_image_config(path).comfyui == actual.comfyui
    dialog.reject()

    dialog2, bridge2 = _open_bridge(window)
    state = bridge2._build_comfyui_state()
    assert state["imageUrl"] == "http://192.168.1.50:8188"
    assert state["hasImageWorkflow"] is True
    dialog2.reject()


def test_browsing_and_invalid_drafts_do_not_write(qapp, window):
    path = project_config_path(window.project)
    before = path.read_bytes(), path.stat().st_mtime_ns
    dialog, bridge = _open_bridge(window)
    bad = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "ftp://not-http-url",
        "imageEnabled": True,
        "imageMode": "preset",
    })))
    assert bad["ok"] is False
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    dialog.reject()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_editing_address_keeps_workflow_and_defaults(qapp, window, tmp_path, workflow, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    wf = _connected_workflow(workflow)
    path = project_config_path(window.project)
    wf_file = tmp_path / "img_wf.json"
    wf_file.write_text(json.dumps(wf), encoding="utf-8")
    monkeypatch.setattr(dsw.QFileDialog, "getOpenFileName", staticmethod(lambda *_a, **_kw: (str(wf_file), "")))

    dialog, bridge = _open_bridge(window)
    assert json.loads(bridge.importComfyuiWorkflow("image", "http://192.168.1.50:8188"))["ok"] is True
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://localhost:8190",
        "imageEnabled": True,
        "imageMode": "custom",
    })))
    assert res["ok"] is True, res
    actual = load_image_config(path).comfyui
    assert actual["base_url"] == "http://localhost:8190"
    assert actual["workflow"] == wf
    assert actual["bindings"]["prompt"] == "6.text"
    dialog.reject()


@pytest.mark.parametrize("settings", [
    {"workflow": ["bad"], "bindings": [], "timeout": "invalid"},
    {"workflow": {"bad": {}}, "base_url": [], "timeout": None},
])
def test_malformed_saved_config_can_still_open_settings(qapp, window, settings):
    path = project_config_path(window.project)
    data = read_mapping(path)
    data["image_generation"] = {"backend": "comfyui", "comfyui": settings}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    before = path.read_bytes()
    dialog, bridge = _open_bridge(window)
    state = bridge._build_comfyui_state()
    assert isinstance(state, dict)
    assert path.read_bytes() == before
    dialog.reject()


def test_pasted_credentials_leave_address_clean_and_are_saved(qapp, window):
    path = project_config_path(window.project)
    dialog, bridge = _open_bridge(window)
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://alice:s3cret@192.168.1.50:8188/sub",
        "imageEnabled": True,
        "imageMode": "preset",
        "imagePreset": "fast",
    })))
    assert res["ok"] is True, res
    saved = load_image_config(path).comfyui
    assert saved["base_url"] == "http://192.168.1.50:8188/sub"
    assert saved["auth_user"] == "alice" and saved["auth_password"] == "s3cret"
    assert "s3cret" not in bridge._build_comfyui_state()["imageUrl"]
    dialog.reject()
