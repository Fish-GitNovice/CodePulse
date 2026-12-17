"""Address-only ComfyUI setup, workflow discovery, and SettingsWebBridge workflow import."""
from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest

from codepulse.config import project_config_path
from codepulse.media import comfyui_image as comfy
from codepulse.media import comfyui_presets
from codepulse.media.comfyui_video import load_video_config, save_video_config
from codepulse.media.image_generation import ImageGenerationConfig, load_image_config, save_image_config
from codepulse.tool.generate_image import GenerateImage
from test_comfyui_image import completed, config, mock_server, workflow  # noqa: F401
from test_desktop_model_settings import qapp, window  # noqa: F401


def history(workflow):
    graph = deepcopy(workflow)
    graph["3"]["inputs"]["latent_image"] = ["5", 0]
    graph["unrelated"] = {"class_type": "CLIPTextEncode", "inputs": {"text": "do not reuse me"}}
    record = completed()["job-123"]
    record["prompt"] = [1, "job-123", graph, {"do_not_copy": "private metadata"}, ["9"]]
    return {"job-123": record}


def test_address_only_discovery_then_actual_tool_submission(tmp_path, monkeypatch, workflow):
    records = history(workflow)
    before = deepcopy(records)
    calls = []
    pixels = BytesIO()
    Image.new("RGB", (8, 6), "blue").save(pixels, format="PNG")

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {}, "devices": []})
        if request.url.path == "/history":
            assert request.url.params["max_items"] == "20"
            return httpx.Response(200, json=records)
        if request.url.path == "/prompt":
            payload = json.loads(request.content)
            assert set(payload) == {"prompt", "client_id"}
            graph = payload["prompt"]
            assert "unrelated" not in graph
            assert graph["6"]["inputs"]["text"] == "new monkey"
            assert graph["7"]["inputs"]["text"] == "original negative"
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json=completed())
        assert request.url.path == "/view"
        return httpx.Response(200, content=pixels.getvalue())

    mock_server(monkeypatch, handle)
    settings = asyncio.run(comfy.discover_settings("http://192.168.1.50:8188/"))
    assert calls == [("GET", "/system_stats"), ("GET", "/history")]
    assert settings["bindings"] == {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"}
    assert settings["output_node"] == "9" and settings["timeout"] == 600
    assert records == before
    save_image_config(tmp_path / ".codepulse/config.yaml", ImageGenerationConfig(backend="comfyui", comfyui=settings))
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "new monkey", "path": "monkey.png"}))
    assert not result.is_error, result.content
    with Image.open(tmp_path / "monkey.png") as image:
        assert image.size == (8, 6)


def test_discovery_uses_latest_success_and_does_not_guess_older_model(workflow):
    records = history(workflow)
    records["newer"] = deepcopy(records["job-123"])
    graph = records["newer"]["prompt"][2]
    graph["extra"] = {"class_type": "CLIPTextEncode", "inputs": {"text": "another positive"}}
    graph["6"]["inputs"]["other"] = ["extra", 0]
    with pytest.raises(comfy.WorkflowUnavailable, match="正向提示词找到"):
        comfy.settings_from_history("http://localhost:8188", records)


@pytest.mark.parametrize("problem,match", [
    ("empty", "没有成功出过"), ("failed", "没有成功出过"), ("no_graph", "没有保留"),
    ("shared_prompt", "正向提示词"), ("two_outputs", "输出节点"),
    ("reference_image", "参考图片"),
])
def test_unsupported_history_is_actionable(workflow, problem, match):
    records = history(workflow)
    record = records["job-123"]
    graph = record["prompt"][2]
    if problem == "empty":
        records = {}
    elif problem == "failed":
        record["status"]["status_str"] = "error"
    elif problem == "no_graph":
        record.pop("prompt")
    elif problem == "shared_prompt":
        graph["3"]["inputs"]["negative"] = ["6", 0]
    elif problem == "two_outputs":
        graph["10"] = {"class_type": "SaveImage", "inputs": {"images": ["5", 0]}}
        record["outputs"]["10"] = deepcopy(record["outputs"]["9"])
    elif problem == "reference_image":
        graph["5"] = {"class_type": "LoadImage", "inputs": {"image": "reference.png"}}
    with pytest.raises(comfy.WorkflowUnavailable, match=match):
        comfy.settings_from_history("http://localhost:8188", records)


def test_save_and_preview_of_same_image_can_be_automatically_selected(workflow):
    records = history(workflow)
    records["job-123"]["prompt"][2]["10"] = {"class_type": "PreviewImage", "inputs": {"images": ["3", 0]}}
    records["job-123"]["outputs"]["10"] = deepcopy(records["job-123"]["outputs"]["9"])
    assert comfy.settings_from_history("http://localhost:8188", records)["output_node"] == "9"


def test_discovery_authenticates_and_keeps_credentials(monkeypatch, workflow):
    expected = "Basic " + base64.b64encode(b"alice:s3cret").decode()
    seen = []

    def handle(request):
        seen.append(request.headers.get("authorization"))
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {}, "devices": []})
        return httpx.Response(200, json=history(workflow))

    mock_server(monkeypatch, handle)
    settings = asyncio.run(comfy.discover_settings("http://192.168.1.50:8188", auth=("alice", "s3cret")))
    assert set(seen) == {expected}
    assert (settings["auth_user"], settings["auth_password"]) == ("alice", "s3cret")
    plain = comfy.settings_from_history("http://192.168.1.50:8188", history(workflow))
    assert "auth_user" not in plain and "auth_password" not in plain


def test_web_bridge_preset_save_and_manual_workflow_import(qapp, window, workflow, tmp_path, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    path = project_config_path(window.project)

    # Preset save writes real workflow and enables generate_image
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": "image",
        "imageUrl": "http://192.168.1.50:8188",
        "imageEnabled": True,
        "imageMode": "preset",
        "imagePreset": "fast",
    })))
    assert res["ok"] is True, res
    assert "generate_image" in window.preferences.enabled_tools
    saved_preset = load_image_config(path)
    assert saved_preset.backend == "comfyui" and saved_preset.configured

    # Manual workflow import preserves embedded credentials and overwrites workflow cleanly
    wf_path = tmp_path / "api.json"
    wf_path.write_text(json.dumps(workflow), encoding="utf-8")
    monkeypatch.setattr(dsw.QFileDialog, "getOpenFileName", staticmethod(lambda *_a, **_kw: (str(wf_path), "")))

    imp = json.loads(bridge.importComfyuiWorkflow("image", "http://alice:s3cret@192.168.1.50:8188"))
    assert imp["ok"] is True, imp
    saved = load_image_config(path)
    assert saved.backend == "comfyui" and saved.configured
    assert saved.comfyui["bindings"]["prompt"] == "6.text"
    assert saved.comfyui["output_node"] == "9"
    assert (saved.comfyui["auth_user"], saved.comfyui["auth_password"]) == ("alice", "s3cret")
    dialog.reject()


@pytest.mark.parametrize("media", ["image", "video"])
def test_web_bridge_preserves_profile_defaults_when_updating_url(qapp, window, media):
    path = project_config_path(window.project)
    settings = comfyui_presets.profile_settings(media, preset="fast")
    settings["parameters"] = {"size": "1280x768", "steps": 23}
    if media == "video":
        settings["parameters"].update(duration_seconds=8, audio="on")
        save_video_config(path, settings)
    else:
        save_image_config(path, ImageGenerationConfig(backend="comfyui", comfyui=settings))

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    key_url = "videoUrl" if media == "video" else "imageUrl"
    key_mode = "videoMode" if media == "video" else "imageMode"
    key_preset = "videoPreset" if media == "video" else "imagePreset"
    res = json.loads(bridge.saveComfyui(json.dumps({
        "section": media,
        key_url: "http://192.168.1.99:8188",
        "imageEnabled": True,
        "videoEnabled": True,
        key_mode: "preset",
        key_preset: "fast",
    })))
    assert res["ok"] is True, res
    saved = load_video_config(path) if media == "video" else load_image_config(path).comfyui
    assert saved["base_url"] == "http://192.168.1.99:8188"
    assert saved["parameters"] == settings["parameters"]
    dialog.reject()


def test_web_bridge_test_comfyui_reports_unreachable_and_invalid_urls(qapp, window, monkeypatch):
    import codepulse.desktop.settings.desktop_settings_web as dsw

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge

    bad = json.loads(bridge.testComfyui("ftp://invalid-scheme"))
    assert bad["ok"] is False

    monkeypatch.setattr(dsw, "urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("connection refused")))
    unreachable = json.loads(bridge.testComfyui("http://192.168.1.50:8188"))
    assert unreachable["ok"] is False and "无法连接" in unreachable["error"]
    dialog.reject()
