"""Kit presets through real tool/config/UI paths, without a GPU server."""
import asyncio
from copy import deepcopy
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest

from codepulse.media import comfyui_presets as kit
from codepulse.media import comfyui_image as comfy
from codepulse.media import comfyui_video as video
from codepulse.config import ConfigError, project_config_path
from codepulse.media.image_generation import ImageGenerationConfig, load_image_config, save_image_config
from codepulse.permission.engine import PermissionEngine
from codepulse.tool.generate_image import GenerateImage
from codepulse.tool.generate_video import GenerateVideo
from test_comfyui_image import mock_server
from test_video_duration import timed_mp4
from test_desktop_model_settings import qapp, window, open_models_page  # noqa: F401


@pytest.mark.parametrize("name", kit.IMAGE_PRESETS)
def test_image_profiles_have_explicit_positive_and_random_seed(name):
    settings = kit.profile_settings("image", preset=name)
    comfy.validate_settings(settings, require_ready=True)
    graph = comfy.prepare_workflow(settings, "new positive", "auto")
    _, width, height, steps = kit.IMAGE_PRESETS[name]
    assert graph["6"]["inputs"] == {"width": width, "height": height, "batch_size": 1}
    assert graph["16"]["inputs"]["steps"] == steps
    assert graph["16"]["inputs"]["sampler_name"] == "dpmpp_2m"
    assert graph["4"]["inputs"]["text"] == "new positive"
    assert graph["5"]["inputs"]["text"] == ""
    assert graph["16"]["inputs"]["seed"] != settings["workflow"]["16"]["inputs"]["seed"]


@pytest.mark.parametrize("name", kit.VIDEO_PRESETS)
def test_video_presets_control_audio_and_generation_budget(name):
    settings = kit.profile_settings("video", preset=name)
    video.validate_settings(settings, require_ready=True)
    graph = settings["workflow"]
    _, seconds, megapixels, steps, sound = kit.VIDEO_PRESETS[name]
    assert graph["104"]["inputs"]["length"] >= seconds * 24
    assert graph["104"]["inputs"]["length"] % 17 == 5
    assert graph["115"]["inputs"]["megapixels"] == megapixels
    assert graph["9"]["inputs"]["steps"] == steps
    assert ("23" in graph) == sound
    assert ("24" in graph) == sound
    assert ("audio" in graph["91"]["inputs"]) == sound


def test_switching_presets_does_not_modify_saved_graph():
    settings = kit.profile_settings("video", preset="best")
    previous = deepcopy(settings)
    other = kit.apply_preset(settings, "video", preset="cinema", audio="off")
    assert settings == previous
    assert other["workflow"]["9"]["inputs"]["steps"] == 20
    assert "audio" not in other["workflow"]["91"]["inputs"]


@pytest.mark.parametrize("media", ["image", "video"])
def test_custom_workflows_do_not_accept_profile_overrides(media):
    settings = kit.profile_settings(media)
    settings.pop("profile")
    assert kit.apply_preset(settings, media) is settings
    with pytest.raises(ConfigError, match="启用"):
        kit.apply_preset(settings, media, preset="best")


@pytest.mark.parametrize("media", ["image", "video"])
def test_profile_mismatch_is_detected_before_submit(media):
    settings = kit.profile_settings(media)
    settings["workflow"].pop("104" if media == "video" else "16")
    with pytest.raises(ConfigError, match="不匹配"):
        kit.apply_preset(settings, media)


@pytest.mark.parametrize("queue,available,unload", [
    ({"queue_running": [], "queue_pending": []}, 1, True),
    ({"queue_running": ["busy"], "queue_pending": []}, 1, False),
    ({"queue_running": [], "queue_pending": ["waiting"]}, 1, False),
    ({}, 1, False),
    ({"queue_running": [], "queue_pending": []}, 64 * 2**30, False),
])
def test_memory_reclaim_requires_idle_confirmed_queue(monkeypatch, queue, available, unload):
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": available}})
        if request.url.path == "/queue":
            return httpx.Response(200, json=queue)
        assert request.url.path == "/free" and request.method == "POST"
        assert json.loads(request.content) == {"unload_models": True, "free_memory": True}
        return httpx.Response(200)  # /free has NO JSON body.
    async def no_wait(_):
        pass
    monkeypatch.setattr(kit.asyncio, "sleep", no_wait)
    async def run():
        async with httpx.AsyncClient(base_url="http://comfy", transport=httpx.MockTransport(handler)) as client:
            await kit.prepare_memory(client, kit.profile_settings("video"), media="视频")
    asyncio.run(run())
    assert ("/free" in calls) == unload


def test_broken_queue_never_unloads(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"system": {"ram_free": 1}}) if len(calls) == 1 else httpx.Response(503)
    async def run():
        async with httpx.AsyncClient(base_url="http://comfy", transport=httpx.MockTransport(handler)) as client:
            await kit.prepare_memory(client, kit.profile_settings("video"), media="视频")
    with pytest.raises(Exception, match="503"):
        asyncio.run(run())
    assert calls == ["/system_stats", "/queue"]


@pytest.mark.parametrize("tool,args", [
    ("generate_image", {"preset": "draft"}),
    ("generate_video", {"preset": "cinema", "audio": "on", "duration_seconds": 5}),
])
def test_profile_tool_arguments_pass_permission_validation(tmp_path, tool, args):
    engine = PermissionEngine(tmp_path, mode="acceptEdits", user_dir=tmp_path / "user")
    decision = engine.check(tool, {"prompt": "sunset", "path": "new.mp4" if tool.endswith("video") else "new.png", **args})
    assert decision.allowed, decision


def test_image_tool_selects_preset_saves_asset_and_keeps_config(tmp_path, monkeypatch):
    config = ImageGenerationConfig(backend="comfyui", comfyui=kit.profile_settings("image"))
    path = project_config_path(tmp_path)
    save_image_config(path, config)
    original = path.read_bytes()
    stream = BytesIO()
    Image.new("RGB", (32, 24), "blue").save(stream, format="PNG")
    submitted = []
    def handler(request):
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": 64 * 2**30}})
        if request.url.path == "/prompt":
            submitted.append(json.loads(request.content)["prompt"])
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={"job-123": {"status": {"completed": True, "status_str": "success"},
                "outputs": {"18": {"images": [{"filename": "result.png"}]}}}})
        assert request.url.path == "/view"
        return httpx.Response(200, content=stream.getvalue())
    mock_server(monkeypatch, handler)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "sunset", "path": "out.png", "preset": "draft"}))
    assert not result.is_error, result.content
    assert (tmp_path / "out.png").exists()
    assert len(submitted) == 1 and submitted[0]["16"]["inputs"]["steps"] == 10
    assert path.read_bytes() == original


@pytest.mark.parametrize("preset,audio,seconds", [("best", None, 5), ("draft", "off", 2), ("cinema", "on", 3)])
def test_video_tool_trims_default_and_explicit_duration(tmp_path, monkeypatch, preset, audio, seconds):
    path = project_config_path(tmp_path)
    video.save_video_config(path, kit.profile_settings("video"))
    original = path.read_bytes()
    submitted = []
    def handler(request):
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": 64 * 2**30}})
        if request.url.path == "/prompt":
            graph = json.loads(request.content)["prompt"]
            submitted.append(graph)
            assert graph["104"]["inputs"]["length"] == seconds * 24
            assert graph["104"]["inputs"]["width"] == 736
            assert graph["104"]["inputs"]["height"] == 416
            assert graph["91"]["inputs"]["images"][0] == "codepulse_duration_ImageFromBatch"
            assert ("audio" in graph["91"]["inputs"]) == (audio == "on")
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={"job-123": {"status": {"completed": True, "status_str": "success"},
                "outputs": {"92": {"images": [{"filename": "result.mp4"}]}}}})
        assert request.url.path == "/view"
        return httpx.Response(200, content=timed_mp4(seconds))
    mock_server(monkeypatch, handler)
    args = {"prompt": "sunset", "path": "out.mp4", "preset": preset, "size": "736x416"}
    if audio is not None:
        args["audio"] = audio
    if seconds == 3:
        args["duration_seconds"] = seconds
    result = asyncio.run(GenerateVideo(tmp_path).execute(args))
    assert not result.is_error, result.content
    assert json.loads(result.content)["duration_seconds"] == seconds
    assert len(submitted) == 1 and path.read_bytes() == original


@pytest.mark.parametrize("media", ["image", "video"])
def test_address_only_ui_preserves_saved_profile_and_custom_defaults(qapp, window, media):
    import json

    settings = kit.profile_settings(media, preset="fast")
    settings["parameters"] = {"size": "1280x768", "steps": 23}
    if media == "video":
        settings["parameters"].update(duration_seconds=8, audio="on")
        video.save_video_config(project_config_path(window.project), settings)
    else:
        save_image_config(project_config_path(window.project), ImageGenerationConfig(backend="comfyui", comfyui=settings))

    window._open_settings_now()
    dialog = window._settings_dialog
    bridge = dialog.web_bridge
    state = bridge._build_comfyui_state()
    if media == "video":
        assert state["videoEnabled"] is True
        res = json.loads(bridge.saveComfyui(json.dumps({
            "section": "video",
            "videoUrl": "http://127.0.0.1:8188",
            "videoEnabled": True,
            "videoMode": state["videoMode"],
            "videoPreset": state["videoPreset"],
        })))
        assert res["ok"] is True
        saved = video.load_video_config(project_config_path(window.project))
    else:
        assert state["imageEnabled"] is True
        res = json.loads(bridge.saveComfyui(json.dumps({
            "section": "image",
            "imageUrl": "http://127.0.0.1:8188",
            "imageEnabled": True,
            "imageMode": state["imageMode"],
            "imagePreset": state["imagePreset"],
        })))
        assert res["ok"] is True
        saved = load_image_config(project_config_path(window.project)).comfyui
    assert saved["parameters"] == settings["parameters"]
    assert saved["workflow"] == settings["workflow"]
    dialog.reject()


@pytest.mark.parametrize("media", ["image", "video"])
@pytest.mark.parametrize("overrides", [False, True])
def test_tools_prioritize_request_then_saved_defaults_then_preset(tmp_path, monkeypatch, media, overrides):
    settings = kit.profile_settings(media)
    parameters = {"size": "1280x768", "steps": 23}
    if media == "video":
        parameters.update(duration_seconds=8, audio="on")
        video.save_video_config(project_config_path(tmp_path), {**settings, "parameters": parameters})
    else:
        save_image_config(project_config_path(tmp_path), ImageGenerationConfig(backend="comfyui", comfyui={**settings, "parameters": parameters}))
    before = project_config_path(tmp_path).read_bytes()
    graphs = []
    seconds = 3 if overrides else 8
    stream = BytesIO()
    Image.new("RGB", (32, 24), "blue").save(stream, format="PNG")
    def handler(request):
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": 64 * 2**30}})
        if request.url.path == "/prompt":
            graphs.append(json.loads(request.content)["prompt"])
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={"job-123": {"status": {"completed": True, "status_str": "success"},
                "outputs": {settings["output_node"]: {"images": [{"filename": "result.mp4" if media == "video" else "result.png"}]}}}})
        return httpx.Response(200, content=timed_mp4(seconds) if media == "video" else stream.getvalue())
    mock_server(monkeypatch, handler)
    args = {"prompt": "sky", "path": "result.mp4" if media == "video" else "result.png"}
    if overrides:
        args.update(size="1024x576", steps=17)
        if media == "video":
            args.update(duration_seconds=3, audio="off")
    tool = GenerateVideo(tmp_path) if media == "video" else GenerateImage(tmp_path)
    result = asyncio.run(tool.execute(args))
    assert not result.is_error, result.content
    assert len(graphs) == 1
    graph = graphs[0]
    width, height = (1024, 576) if overrides else (1280, 768)
    if media == "video":
        assert graph["104"]["inputs"]["width"] == width
        assert graph["104"]["inputs"]["height"] == height
        assert graph["104"]["inputs"]["length"] == seconds * 24
        assert graph["9"]["inputs"]["steps"] == (17 if overrides else 23)
        assert ("audio" in graph["91"]["inputs"]) == (not overrides)
    else:
        assert graph["6"]["inputs"]["width"] == width
        assert graph["6"]["inputs"]["height"] == height
        assert graph["16"]["inputs"]["steps"] == (17 if overrides else 23)
    assert project_config_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("tool", ["generate_image", "generate_video"])
@pytest.mark.parametrize("steps", [1, 17, 200, 0, -1, 201, True, 2.5, "20"])
def test_custom_steps_permission_validation(tmp_path, tool, steps):
    engine = PermissionEngine(tmp_path, mode="acceptEdits", user_dir=tmp_path / "user")
    decision = engine.check(tool, {"prompt": "sky", "path": "result.mp4" if tool.endswith("video") else "result.png", "steps": steps})
    assert decision.allowed == (type(steps) is int and 1 <= steps <= 200)


@pytest.mark.parametrize("media,parameters", [
    ("image", {"steps": True}), ("image", {"steps": 0}), ("image", {"size": "1000x1000"}),
    ("image", {"duration_seconds": 5}), ("video", {"duration_seconds": 0}),
    ("video", {"audio": "yes"}), ("video", {"size": "1024x720"}),
    ("video", {"unexpected": 10}), ("video", []),
])
def test_invalid_saved_parameters_are_rejected_before_request(media, parameters):
    settings = kit.profile_settings(media)
    settings["parameters"] = parameters
    with pytest.raises(ConfigError):
        kit.apply_preset(settings, media)


def test_prompt_duration_and_explicit_auto_can_override_saved_defaults():
    settings = kit.profile_settings("video")
    settings["parameters"] = {"duration_seconds": 8, "size": "1280x768", "audio": "on"}
    duration = video.requested_duration("A 3 second video")
    resolved = kit.generation_parameters(settings, "video", size="auto", duration_seconds=duration, audio="auto")
    assert resolved == {"duration_seconds": 3, "size": "auto", "audio": "auto"}
    graph = kit.apply_preset(settings, "video", audio="auto")["workflow"]
    assert "audio" not in graph["91"]["inputs"]
