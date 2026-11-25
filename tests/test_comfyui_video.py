"""Video workflow configuration and isolated remote jobs with a real tiny MP4."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path

import httpx
import pytest
import yaml

from codepulse import comfyui_image as comfy
from codepulse import comfyui_video as video
from codepulse.config import ConfigChangedError, ConfigError, project_config_path
from codepulse.image_generation import ImageGenerationError, read_mapping
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from codepulse.tool.generate_video import GenerateVideo
from test_comfyui_image import mock_server, workflow  # noqa: F401


@pytest.fixture
def video_settings():
    return {"base_url": "http://192.168.1.50:8188", "timeout": 2400,
            "workflow": {
                "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "positive"}},
                "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "negative"}},
                "5": {"class_type": "EmptyHunyuanLatentVideo", "inputs": {"width": 512, "height": 320, "length": 49}},
                "3": {"class_type": "KSampler", "inputs": {"seed": 42, "positive": ["6", 0], "negative": ["7", 0], "latent_image": ["5", 0]}},
                "8": {"class_type": "CreateVideo", "inputs": {"images": ["3", 0], "fps": 12.0}},
                "9": {"class_type": "SaveVideo", "inputs": {"video": ["8", 0], "format": "mp4"}},
            }, "bindings": {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"}, "output_node": "9"}


@pytest.fixture
def mp4():
    # Generated locally with Qt/H.264: 12 solid colour frames, 128x96, one second.
    return (Path(__file__).parent / "fixtures/comfyui-video.mp4").read_bytes()


def record(settings, *, kind="images", filename="movie.mp4"):
    return {"status": {"completed": True, "status_str": "success"},
            "prompt": [1, "job-123", settings["workflow"], {}, ["9"]],
            "outputs": {"9": {kind: [{"filename": filename, "subfolder": "video", "type": "output"}]}}}


def test_generated_video_is_downloaded_to_real_project_path(tmp_path, monkeypatch, video_settings, mp4):
    video.save_video_config(project_config_path(tmp_path), video_settings)
    calls = []
    polls = 0
    def handler(request):
        nonlocal polls
        calls.append(request)
        assert request.url.host == "192.168.1.50" and "authorization" not in request.headers
        if request.method == "POST":
            graph = json.loads(request.content)["prompt"]
            assert graph["6"]["inputs"]["text"] == "Moving blue sky"
            assert graph["7"]["inputs"]["text"] == "negative"
            assert graph["5"]["inputs"] == {"width": 768, "height": 512, "length": 49}
            assert graph["8"]["inputs"]["fps"] == 12.0
            assert graph["3"]["inputs"]["seed"] != 42
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            polls += 1
            return httpx.Response(200, json={} if polls == 1 else {"job-123": record(video_settings)})
        assert request.url.path == "/view"
        assert dict(request.url.params) == {"filename": "movie.mp4", "subfolder": "video", "type": "output"}
        return httpx.Response(200, content=mp4)
    mock_server(monkeypatch, handler)
    result = asyncio.run(GenerateVideo(tmp_path).execute({"prompt": "Moving blue sky", "path": "videos/sky.mp4", "size": "768x512"}))
    assert not result.is_error, result.content
    info = json.loads(result.content)
    assert Path(info["path"]).read_bytes() == mp4
    assert info["format"] == "mp4" and info["bytes"] == len(mp4)
    assert sum(r.method == "POST" for r in calls) == 1
    assert video_settings["workflow"]["6"]["inputs"]["text"] == "positive"


@pytest.mark.parametrize("kind,output", [("images", "SaveVideo"), ("images", "SaveWEBM"), ("gifs", "VHS_VideoCombine"), ("videos", "SaveVideo")])
def test_discovery_supports_native_and_vhs_outputs(video_settings, kind, output):
    video_settings["workflow"]["9"]["class_type"] = output
    if output == "VHS_VideoCombine":
        video_settings["workflow"]["9"]["inputs"]["format"] = "video/h264-mp4"
    r = record(video_settings, kind=kind, filename="movie.webm" if output == "SaveWEBM" else "movie.mp4")
    # A newer image job must not replace the latest successful video graph.
    settings = comfy.settings_from_history(video_settings["base_url"], {"video": r, "image": {
        "status": {"completed": True, "status_str": "success"}, "outputs": {"18": {"images": [{"filename": "image.png"}]}}}}, media="video")
    assert settings["workflow"]["9"]["class_type"] == output
    assert settings["bindings"]["prompt"] == "6.text"
    assert settings["timeout"] == 2400


def test_video_discovery_without_records_is_actionable():
    # 连得上、只是没历史：属于 WorkflowUnavailable（界面报琥珀 + 给导入入口），
    # 不能报成「连接失败」。
    with pytest.raises(comfy.WorkflowUnavailable, match="没有成功出过视频"):
        comfy.settings_from_history("http://localhost:8188", {}, media="video")


def test_image_discovery_skips_newer_native_video(workflow, video_settings):
    from test_comfyui_autoconfigure import history
    records = history(workflow)
    records["new-video"] = record(video_settings)
    image = comfy.settings_from_history("http://localhost:8188", records)
    assert image["workflow"]["9"]["class_type"] == "SaveImage"
    assert image["timeout"] == 600


@pytest.mark.parametrize("ref", [
    {"filename": "../movie.mp4"}, {"filename": "movie.mp4", "subfolder": "../escape"},
    {"filename": "movie.mp4", "subfolder": "C:/escape"}, {"filename": "movie.mp4", "type": "input"},
    {"filename": "https://evil.example/movie.mp4"}, {"filename": "movie.mp4\n"},
])
def test_untrusted_output_references_are_rejected(ref):
    with pytest.raises(ImageGenerationError):
        video.video_reference({"outputs": {"9": {"gifs": [ref]}}}, "9")


def test_references_ignore_remote_fullpath_and_thumbnail():
    r = {"outputs": {"9": {"gifs": [{"filename": "thumbnail.png"},
        {"filename": "movie.mp4", "fullpath": "C:/remote/movie.mp4", "type": "output"}]}}}
    assert video.video_reference(r, "9") == {"filename": "movie.mp4", "type": "output", "subfolder": ""}


@pytest.mark.parametrize("data,suffix", [(b"<html>Login</html>", ".mp4"), (b"\x89PNG\r\n", ".mp4"), (b"", ".webm"), (b"\x1a\x45\xdf\xa3" + b"x"*100, ".mkv")])
def test_non_video_responses_are_not_published(data, suffix):
    with pytest.raises(ImageGenerationError, match="容器无效"):
        video.verify_video(data, suffix)


def test_complete_mp4_required(mp4):
    video.verify_video(mp4, ".mp4")
    with pytest.raises(ImageGenerationError):
        video.verify_video(mp4[:-10], ".mp4")


@pytest.mark.parametrize("mode", ["error", "oversized", "invalid", "bad_id"])
def test_remote_failure_never_writes_file_or_retries(tmp_path, monkeypatch, video_settings, mp4, mode):
    video.save_video_config(project_config_path(tmp_path), video_settings)
    posts = []
    def handler(request):
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(200, json={"prompt_id": "../wrong" if mode == "bad_id" else "job-123"})
        if request.url.path.startswith("/history"):
            r = record(video_settings)
            if mode == "error":
                r["status"] = {"status_str": "error", "completed": False}
            return httpx.Response(200, json={"job-123": r})
        return httpx.Response(200, content=b"not a movie" if mode == "invalid" else mp4)
    mock_server(monkeypatch, handler)
    if mode == "oversized":
        monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 20)
    result = asyncio.run(GenerateVideo(tmp_path).execute({"prompt": "sky", "path": "movie.mp4"}))
    assert result.is_error and not (tmp_path / "movie.mp4").exists()
    assert len(posts) == 1


def test_existing_file_and_missing_workflow_do_not_submit(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("No network expected")
    monkeypatch.setattr(video, "generate_video", forbidden)
    tool = GenerateVideo(tmp_path, config_path=tmp_path / "config.yaml")
    result = asyncio.run(tool.execute({"prompt": "sky", "path": "movie.mp4"}))
    assert result.code == "video_generation_not_configured"
    (tmp_path / "movie.webm").write_bytes(b"existing")
    result = asyncio.run(tool.execute({"prompt": "sky", "path": "movie.mp4"}))
    assert result.code == "file_exists"


def test_actual_remote_container_controls_file_extension(tmp_path, monkeypatch, video_settings, mp4):
    video.save_video_config(project_config_path(tmp_path), video_settings)
    async def generate(*args, **kwargs):
        return mp4, ".mp4"
    monkeypatch.setattr(video, "generate_video", generate)
    result = asyncio.run(GenerateVideo(tmp_path).execute({"prompt": "sky", "path": "movie.webm"}))
    assert not result.is_error
    assert Path(json.loads(result.content)["path"]) == tmp_path / "movie.mp4"
    assert not (tmp_path / "movie.webm").exists()


def test_cancellation_does_not_interrupt_shared_server(video_settings, monkeypatch):
    calls = []
    async def run():
        entered = asyncio.Event()
        async def handler(request):
            calls.append(request.url.path)
            if request.method == "POST":
                return httpx.Response(200, json={"prompt_id": "job-123"})
            entered.set()
            await asyncio.Event().wait()
        mock_server(monkeypatch, handler)
        task = asyncio.create_task(video.generate_video(video_settings, "sky"))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert calls == ["/prompt", "/history/job-123"]


def test_video_config_preserves_image_chat_and_inherits_address(tmp_path, video_settings):
    p = project_config_path(tmp_path)
    p.parent.mkdir(parents=True)
    original = {"providers": [{"use": "deepseek", "model": "chat", "api_key": "keep"}],
                "image_generation": {"backend": "comfyui", "comfyui": {"base_url": video_settings["base_url"], "workflow": {"image": "keep"}}},
                "mcp_servers": {"keep": {"command": "echo"}}}
    p.write_text(yaml.safe_dump(original), encoding="utf-8")
    video.save_video_config(p, video_settings)
    data = read_mapping(p)
    assert all(data[k] == v for k,v in original.items())
    with pytest.raises(ConfigChangedError):
        video.save_video_config(p, video_settings, expected={})
    data["video_generation"].pop("base_url")
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert video.load_video_config(p)["base_url"] == video_settings["base_url"]


def test_legacy_timeout_above_current_cap_is_converged_on_load(tmp_path, video_settings):
    """上限从 3600 收到整轮硬截止后，旧配置里的 3600 不能把视频链路卡死。

    这类值不是用户填的，是旧版本的默认值；设置界面也没有改它的入口。
    加载时就地收敛到当前上限，下一次保存自然写回新值。
    """
    p = project_config_path(tmp_path)
    p.parent.mkdir(parents=True)
    legacy = dict(video_settings, timeout=3600)
    p.write_text(yaml.safe_dump({"video_generation": legacy}), encoding="utf-8")
    settings = video.load_video_config(p)
    assert settings["timeout"] == video.MAX_TIMEOUT
    video.validate_settings(settings, require_ready=True)
    # 收敛后的配置能直接存回去，存回去再读还是同一个数（不再反复收敛）。
    video.save_video_config(p, settings)
    assert video.load_video_config(p)["timeout"] == video.MAX_TIMEOUT


def test_video_config_source_is_independent_of_project_chat(tmp_path, video_settings):
    user = tmp_path / "user.yaml"
    video.save_video_config(user, video_settings)
    assert video.video_config_path(tmp_path, user_config=user) == user
    video.save_video_config(project_config_path(tmp_path), video_settings)
    assert video.video_config_path(tmp_path, user_config=user) == project_config_path(tmp_path)


def untrusted_project(tmp_path, video_settings):
    """项目配置带工作流+地址，但还没记信任：地址会被信任门忽略。"""
    path = project_config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"video_generation": video_settings}), encoding="utf-8")
    return path


def test_untrusted_project_address_falls_back_to_user_config(tmp_path, video_settings):
    path = untrusted_project(tmp_path, video_settings)
    user = tmp_path / "user.yaml"
    user.write_text(yaml.safe_dump({"video_generation": {
        "base_url": "https://box.example/prefix/", "auth_user": "u", "auth_password": "p",
    }}), encoding="utf-8")
    settings = video.load_video_config(path, project_root=tmp_path, trust_path=tmp_path / "trust.yaml",
                                       fallbacks=[user])
    # 工作流仍取自项目配置，连接取自用户配置：两边各出各的那一半。
    assert settings["workflow"] == video_settings["workflow"]
    assert settings["base_url"] == "https://box.example/prefix/"
    assert (settings["auth_user"], settings["auth_password"]) == ("u", "p")


def test_untrusted_address_without_fallback_names_the_trust_gate(tmp_path, video_settings):
    path = untrusted_project(tmp_path, video_settings)
    with pytest.raises(ConfigError) as excinfo:
        video.load_video_config(path, project_root=tmp_path, trust_path=tmp_path / "trust.yaml")
    message = str(excinfo.value)
    assert "信任" in message and "video_generation.base_url" in message
    # 旧提示把「地址被信任门拦住」说成「地址格式不对」，把人引去查 URL 写法。
    assert "需要为 http(s) 地址" not in message


def test_first_video_call_uses_the_fallback_address(tmp_path, monkeypatch, video_settings, mp4):
    """第一次调用就要能用：项目配置的地址没受信任，用户配置里有地址。"""
    untrusted_project(tmp_path, video_settings)
    user = tmp_path / "user.yaml"
    user.write_text(yaml.safe_dump({"video_generation": {"base_url": video_settings["base_url"]}}),
                    encoding="utf-8")
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.host == "192.168.1.50"
        if request.method == "POST":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={"job-123": record(video_settings)})
        return httpx.Response(200, content=mp4)
    mock_server(monkeypatch, handler)
    tool = GenerateVideo(tmp_path)
    tool.user_config = user
    result = asyncio.run(tool.execute({"prompt": "sky", "path": "movie.mp4"}))
    assert not result.is_error, result.content
    assert Path(json.loads(result.content)["path"]).read_bytes() == mp4


def test_video_registry_permissions_and_sandbox(tmp_path):
    registry = new_default_registry(tmp_path)
    assert registry.get("generate_video") and not registry.is_read_only("generate_video")
    args = {"prompt": "sky", "path": "videos/sky.mp4", "size": "auto"}
    engine = PermissionEngine(tmp_path, "default", user_dir=tmp_path / "home")
    assert engine.check("generate_video", args).effect == "ask"
    engine.set_mode("acceptEdits")
    assert engine.check("generate_video", args).allowed
    engine.set_mode("plan")
    assert engine.check("generate_video", args).effect == "deny"
    engine.set_mode("default")
    engine.allow_always("generate_video", args)
    assert engine.check("generate_video", args).allowed
    assert engine.check("generate_video", dict(args, path="other.mp4")).effect == "ask"
    result = asyncio.run(registry.execute("generate_video", dict(args, path="../outside.mp4")))
    assert result.is_error


@pytest.mark.parametrize("timeout", [9, 3601, True, "600"])
def test_invalid_video_timeout(video_settings, timeout):
    with pytest.raises(ConfigError):
        video.validate_settings(dict(video_settings, timeout=timeout), require_ready=True)


def test_vhs_image_format_is_rejected_before_submitting(video_settings):
    video_settings["workflow"]["9"]["class_type"] = "VHS_VideoCombine"
    video_settings["workflow"]["9"]["inputs"]["format"] = "image/gif"
    with pytest.raises(ConfigError, match="视频格式"):
        asyncio.run(video.generate_video(video_settings, "sky"))


def test_primitive_seed_mapping_preserves_connected_inputs(video_settings):
    graph = video_settings["workflow"]
    graph["119"] = {"class_type": "PrimitiveInt", "inputs": {"value": 123456789}}
    graph["15"] = {"class_type": "RandomNoise", "inputs": {"noise_seed": ["119", 0]}}
    graph["3"]["inputs"].pop("seed")
    graph["3"]["inputs"]["noise"] = ["15", 0]
    graph["120"] = {"class_type": "PrimitiveInt", "inputs": {"value": 512}}
    graph["5"]["inputs"]["unrelated"] = ["120", 0]
    assert [binding for binding, _ in comfy.binding_choices(graph, "seed")] == ["119.value"]
    video_settings["bindings"]["seed"] = "119.value"
    prepared = comfy.prepare_workflow(video_settings, "moving sky", "auto", output_classes=video.OUTPUT_CLASSES, max_timeout=video.MAX_TIMEOUT)
    assert prepared["119"]["inputs"]["value"] != 123456789
    assert prepared["15"]["inputs"]["noise_seed"] == ["119", 0]
    assert prepared["120"] == graph["120"]


def test_agent_generates_video_and_rewind_removes_it(tmp_path, monkeypatch, video_settings, mp4):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.filehistory import FileHistory
    from codepulse.llm import ToolCallComplete, StreamEnd, TextDelta
    video.save_video_config(project_config_path(tmp_path), video_settings)
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path.startswith("/history"):
            return httpx.Response(200, json={"job-123": record(video_settings)})
        return httpx.Response(200, content=mp4)
    mock_server(monkeypatch, handler)
    class Provider:
        name = model = "text-only-chat"
        requests = []
        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete("movie", "generate_video", {"prompt": "Moving sky", "path": "videos/sky.mp4"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                # 成功结果直接是 generate_video 自己的负载（原先要解两层包装）
                saved = json.loads(request.messages[-1].tool_results[0].content)
                assert Path(saved["path"]).read_bytes() == mp4
                yield TextDelta("Video saved")
                yield StreamEnd()
    conversation = Conversation()
    conversation.add_user("Generate a sky video")
    history = FileHistory(tmp_path, "video-test")
    history.make_snapshot(conversation.history, "Generate video")
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path, file_history=history,
                  permission_engine=PermissionEngine(tmp_path, "acceptEdits", user_dir=tmp_path / "home"))
    async def run():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert (tmp_path / "videos/sky.mp4").read_bytes() == mp4
    changes, _ = history.rewind(0)
    assert len(changes) == 1 and not (tmp_path / "videos/sky.mp4").exists()
