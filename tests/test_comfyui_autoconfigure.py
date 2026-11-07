"""Address-only setup reuses a known graph and refuses ambiguous histories."""
import asyncio
from copy import deepcopy
from io import BytesIO
import json
import time
from threading import Event

import httpx
from PIL import Image
from PySide6.QtTest import QTest
import pytest

from codepulse import comfyui_image as comfy
from codepulse.desktop.settings import desktop_comfyui
from codepulse.image_generation import ImageGenerationError, load_image_config, read_mapping, save_image_config, ImageGenerationConfig
from codepulse.tool.generate_image import GenerateImage
from test_comfyui_image import config, workflow, mock_server, completed  # noqa: F401
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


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
    with pytest.raises(ImageGenerationError, match="正向提示词无法唯一确定"):
        comfy.settings_from_history("http://localhost:8188", records)


@pytest.mark.parametrize("problem,match", [
    ("empty", "未找到"), ("failed", "未找到"), ("no_graph", "没有保留"),
    ("shared_prompt", "正向提示词"), ("two_outputs", "图片输出"),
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
    with pytest.raises(ImageGenerationError, match=match):
        comfy.settings_from_history("http://localhost:8188", records)


def test_save_and_preview_of_same_image_can_be_automatically_selected(workflow):
    records = history(workflow)
    records["job-123"]["prompt"][2]["10"] = {"class_type": "PreviewImage", "inputs": {"images": ["3", 0]}}
    records["job-123"]["outputs"]["10"] = deepcopy(records["job-123"]["outputs"]["9"])
    assert comfy.settings_from_history("http://localhost:8188", records)["output_node"] == "9"


def wait_discovery(card):
    deadline = time.monotonic() + 3
    while card._discovery is not None and time.monotonic() < deadline:
        QTest.qWait(10)
    assert card._discovery is None


def test_settings_need_only_address_and_automatically_save(qapp, window, workflow, monkeypatch):
    dialog, page = open_models_page(window)
    card = page.comfyui_settings
    async def discover(address, **kwargs):
        return comfy.settings_from_history(address, history(workflow))
    monkeypatch.setattr(desktop_comfyui, "discover_settings", discover)
    card.backend.setCurrentIndex(card.backend.findData("comfyui"))
    assert card.save_button.isHidden()
    card.server.setText("http://192.168.1.50:8188")
    card.auto_configure()
    wait_discovery(card)
    assert "自动保存" in card.status.text()
    assert "generate_image" in window.preferences.enabled_tools
    saved = load_image_config(page.config_path())
    assert saved.backend == "comfyui" and saved.configured
    assert saved.comfyui["bindings"]["prompt"] == "6.text"
    assert card.save_button.isHidden() and not page.providers_changed()
    dialog.reject()
    _, reopened = open_models_page(window)
    assert reopened.comfyui_settings.workflow == saved.comfyui["workflow"]


def test_failed_reconnect_preserves_working_config_and_draft(qapp, window, workflow, monkeypatch):
    _, page = open_models_page(window)
    card = page.comfyui_settings
    settings = comfy.settings_from_history("http://localhost:8188", history(workflow))
    card.set_configuration({"backend": "comfyui", "comfyui": settings})
    assert card.save()
    before = page.config_path().read_bytes(), deepcopy(card.workflow)
    async def discover(address, **kwargs):
        raise ImageGenerationError("未找到最近成功出图的记录")
    monkeypatch.setattr(desktop_comfyui, "probe", discover)
    card.auto_configure()
    wait_discovery(card)
    assert "未找到" in card.status.text()
    # 文案里有「成功」二字，但这是失败：不能染成绿色成功条。
    assert card.status.property("feedbackState") == "fail"
    assert (page.config_path().read_bytes(), card.workflow) == before


@pytest.mark.parametrize("media", ["image", "video"])
def test_reconnect_preserves_profile_defaults_without_reading_history(qapp, window, monkeypatch, media):
    from codepulse.comfyui_presets import profile_settings
    from codepulse.comfyui_video import load_video_config
    from PySide6.QtCore import Qt
    _, page = open_models_page(window)
    card = page.video_settings if media == "video" else page.comfyui_settings
    settings = profile_settings(media)
    settings["parameters"] = {"size": "1280x768", "steps": 23}
    if media == "video":
        settings["parameters"].update(duration_seconds=8, audio="on")
    card.set_configuration({"backend": "comfyui", "comfyui": settings})
    calls = []
    async def check(address, **kwargs):
        calls.append(address)
        return "已连接 ComfyUI"
    async def no_discovery(*args, **kwargs):
        pytest.fail("A reconnect must retain the saved workflow instead of reading shared history")
    monkeypatch.setattr(desktop_comfyui, "probe", check)
    monkeypatch.setattr(desktop_comfyui, "discover_settings", no_discovery)
    QTest.keyClick(card.server, Qt.Key.Key_Return)
    card.auto_configure()  # Duplicate clicks must not start another request.
    wait_discovery(card)
    assert calls == [settings["base_url"]]
    saved = load_video_config(page._video_path) if media == "video" else load_image_config(page.config_path()).comfyui
    assert saved == settings
    assert "自动保存" in card.status.text()


def test_editing_address_during_discovery_discards_stale_result(qapp, window, workflow, monkeypatch):
    _, page = open_models_page(window)
    card = page.comfyui_settings
    release = Event()
    async def discover(address, **kwargs):
        await asyncio.to_thread(release.wait, 2)
        return comfy.settings_from_history(address, history(workflow))
    monkeypatch.setattr(desktop_comfyui, "discover_settings", discover)
    card.backend.setCurrentIndex(card.backend.findData("comfyui"))
    card.server.setText("http://localhost:8188")
    before = page.config_path().read_bytes()
    card.auto_configure()
    card.server.setText("http://localhost:8189")
    release.set()
    wait_discovery(card)
    assert "设置已变更" in card.status.text()
    assert page.config_path().read_bytes() == before and card.workflow == {}


def test_config_conflict_during_auto_setup_preserves_external_change(qapp, window, workflow, monkeypatch):
    _, page = open_models_page(window)
    card = page.comfyui_settings
    async def discover(address, **kwargs):
        import yaml
        data = read_mapping(page.config_path())
        data["external"] = True
        page.config_path().write_text(yaml.safe_dump(data), encoding="utf-8")
        return comfy.settings_from_history(address, history(workflow))
    monkeypatch.setattr(desktop_comfyui, "discover_settings", discover)
    card.backend.setCurrentIndex(card.backend.findData("comfyui"))
    card.server.setText("http://localhost:8188")
    card.auto_configure()
    wait_discovery(card)
    # 发现期间配置被别人改过：不写回，也不把旧结果说成“保存失败”。
    assert "设置已变更" in card.status.text()
    assert read_mapping(page.config_path())["external"] is True
    assert card.workflow == {} and not page.providers_changed()


def test_discovery_authenticates_and_keeps_credentials(monkeypatch, workflow):
    import base64
    expected = "Basic " + base64.b64encode(b"alice:s3cret").decode()
    seen = []
    def handle(request):
        seen.append(request.headers.get("authorization"))
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {}, "devices": []})
        return httpx.Response(200, json=history(workflow))
    mock_server(monkeypatch, handle)
    settings = asyncio.run(comfy.discover_settings("http://192.168.1.50:8188",
                                                   auth=("alice", "s3cret")))
    assert set(seen) == {expected}
    assert (settings["auth_user"], settings["auth_password"]) == ("alice", "s3cret")
    # 没填认证时不能往配置里塞空字段。
    plain = comfy.settings_from_history("http://192.168.1.50:8188", history(workflow))
    assert "auth_user" not in plain and "auth_password" not in plain


def test_discovery_authenticates_and_keeps_credentials(monkeypatch, workflow):
    import base64
    expected = "Basic " + base64.b64encode(b"alice:s3cret").decode()
    seen = []
    def handle(request):
        seen.append(request.headers.get("authorization"))
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {}, "devices": []})
        return httpx.Response(200, json=history(workflow))
    mock_server(monkeypatch, handle)
    settings = asyncio.run(comfy.discover_settings("http://192.168.1.50:8188",
                                                   auth=("alice", "s3cret")))
    assert set(seen) == {expected}
    assert (settings["auth_user"], settings["auth_password"]) == ("alice", "s3cret")
    # 没填认证时不能往配置里塞空字段。
    plain = comfy.settings_from_history("http://192.168.1.50:8188", history(workflow))
    assert "auth_user" not in plain and "auth_password" not in plain
