"""Remote ComfyUI jobs and local assets, using an offline server transport."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest

from codepulse.media import comfyui_image as comfy
from codepulse.media import image_generation as images
from codepulse.config import ConfigError, ProviderConfig, load, save_providers
from codepulse.tool.generate_image import GenerateImage


@pytest.fixture
def workflow():
    return {
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "original positive"},
              "_meta": {"title": "正向提示词"}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "original negative"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512}},
        "3": {"class_type": "KSampler", "inputs": {"seed": 42, "positive": ["6", 0], "negative": ["7", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["3", 0], "filename_prefix": "MOSS"}},
    }


@pytest.fixture
def config(workflow):
    return images.ImageGenerationConfig(backend="comfyui", comfyui={
        "base_url": "http://192.168.1.50:8188", "workflow": workflow,
        "bindings": {"prompt": "6.text", "width": "5.width", "height": "5.height", "seed": "3.seed"},
        "output_node": "9", "timeout": 10,
    })


@pytest.fixture
def pixels():
    stream = BytesIO()
    Image.new("RGB", (32, 24), "blue").save(stream, format="PNG")
    return stream.getvalue()


def mock_server(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(comfy.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(comfy, "POLL_INTERVAL", 0)


def completed(reference=None):
    reference = reference if reference is not None else {
        "filename": "MOSS_001.png", "subfolder": "moss", "type": "output"}
    return {"job-123": {"status": {"status_str": "success", "completed": True},
                        "outputs": {"9": {"images": [reference]}}}}


def test_remote_job_downloads_real_asset_to_current_computer(tmp_path, monkeypatch, config, pixels):
    images.save_image_config(tmp_path / ".codepulse/config.yaml", config)
    calls = []
    polls = 0

    def handle(request):
        nonlocal polls
        calls.append(request)
        assert request.url.host == "192.168.1.50"
        assert "authorization" not in request.headers
        if request.url.path == "/prompt":
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body["client_id"]
            graph = body["prompt"]
            assert graph["6"]["inputs"]["text"] == "A blue monkey"
            assert graph["7"]["inputs"]["text"] == "original negative"
            assert graph["5"]["inputs"] == {"width": 768, "height": 512}
            assert graph["3"]["inputs"]["positive"] == ["6", 0]
            assert graph["3"]["inputs"]["seed"] != 42
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            polls += 1
            return httpx.Response(200, json={} if polls == 1 else completed())
        assert request.url.path == "/view"
        assert dict(request.url.params) == {"filename": "MOSS_001.png", "subfolder": "moss", "type": "output"}
        return httpx.Response(200, content=pixels)

    mock_server(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({
        "prompt": "A blue monkey", "path": "images/monkey.webp", "size": "768x512"}))
    assert not result.is_error, result.content
    info = json.loads(result.content)
    assert info["backend"] == "comfyui"
    assert info["path"] == str(tmp_path / "images/monkey.webp")
    with Image.open(info["path"]) as image:
        assert image.format == "WEBP" and image.size == (32, 24)
    assert [r.method for r in calls] == ["POST", "GET", "GET", "GET"]
    assert config.comfyui["workflow"]["6"]["inputs"]["text"] == "original positive"
    assert not list(tmp_path.rglob(".codepulse-image-*"))


def test_auto_preserves_workflow_dimensions_and_does_not_replace_negative(config):
    before = deepcopy(config.comfyui)
    graph = comfy.prepare_workflow(config.comfyui, "new", "auto")
    assert graph["5"] == before["workflow"]["5"]
    assert graph["7"] == before["workflow"]["7"]
    assert config.comfyui == before
    assert [item[0] for item in comfy.binding_choices(graph, "prompt")] == ["6.text", "7.text"]


def test_explicit_size_needs_mappings_before_any_submission(monkeypatch, config):
    settings = deepcopy(config.comfyui)
    settings["bindings"] = {"prompt": "6.text"}
    mock_server(monkeypatch, lambda request: pytest.fail("Invalid configuration contacted the server"))
    with pytest.raises(ConfigError, match="宽高"):
        asyncio.run(images.generate_image(replace(config, comfyui=settings), "draw", size="768x512"))
    assert comfy.prepare_workflow(settings, "draw", "auto")["3"]["inputs"]["seed"] == 42


@pytest.mark.parametrize("update", [
    {"workflow": {"nodes": [], "links": []}},
    {"bindings": {"prompt": "3.positive"}},
    {"bindings": {"prompt": "6.text", "width": "5.width"}},
    {"bindings": {"prompt": "6.text", "width": "5.width", "height": "5.width"}},
    {"bindings": {"prompt": "missing.text"}},
    {"output_node": "3"},
    {"timeout": True},
    {"base_url": "http://user:password@192.168.1.50:8188"},
])
def test_invalid_settings_fail_before_network(monkeypatch, config, update):
    settings = dict(config.comfyui, **update)
    mock_server(monkeypatch, lambda request: pytest.fail("Invalid settings contacted the server"))
    with pytest.raises(ConfigError):
        asyncio.run(images.generate_image(replace(config, comfyui=settings), "draw"))


def test_connection_test_is_read_only(monkeypatch):
    calls = []
    def handle(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"system": {"os": "win32"}, "devices": []})
    mock_server(monkeypatch, handle)
    assert "已连接" in asyncio.run(comfy.probe("http://192.168.1.50:8188"))
    assert calls == [("GET", "/system_stats")]


def test_connection_test_rejects_wrong_service(monkeypatch):
    mock_server(monkeypatch, lambda request: httpx.Response(200, json={"hello": "world"}))
    with pytest.raises(images.ImageGenerationError, match="系统信息"):
        asyncio.run(comfy.probe("http://localhost:8188"))


@pytest.mark.parametrize("stage", ["submit", "execute", "timeout", "download", "pixels"])
def test_failure_does_not_retry_or_publish(tmp_path, monkeypatch, config, stage):
    images.save_image_config(tmp_path / ".codepulse/config.yaml", config)
    submissions = []
    def handle(request):
        if request.url.path == "/prompt":
            submissions.append(request)
            return httpx.Response(400, text="private-model-path secret") if stage == "submit" else httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            if stage == "timeout":
                raise httpx.ReadTimeout("private-server-error")
            if stage == "execute":
                return httpx.Response(200, json={"job-123": {"status": {"status_str": "error", "completed": False},
                    "messages": ["private-model-path secret"]}})
            return httpx.Response(200, json=completed())
        assert request.url.path == "/view"
        return httpx.Response(503, text="private-model-path secret") if stage == "download" else httpx.Response(200, content=b"not image pixels")
    mock_server(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "monkey.png"}))
    assert result.is_error and result.code == "image_generation_error"
    assert "private" not in result.content and "secret" not in result.content
    assert len(submissions) == 1
    assert not (tmp_path / "monkey.png").exists()
    if stage == "timeout":
        assert "job-123" in result.content and "可能仍在执行" in result.content


@pytest.mark.parametrize("reference", [
    {"filename": "../elsewhere.png"},
    {"filename": "ok.png", "subfolder": "../outside"},
    {"filename": "ok.png", "subfolder": "C:\\images"},
    {"filename": "ok.png", "type": []},
])
def test_server_reference_cannot_supply_remote_host_or_local_target(monkeypatch, config, reference):
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        return httpx.Response(200, json=completed(reference))
    mock_server(monkeypatch, handle)
    with pytest.raises(images.ImageGenerationError, match="引用"):
        asyncio.run(images.generate_image(config, "draw"))
    assert calls == ["/prompt", "/history/job-123"]


def test_cancel_stops_waiting_without_interrupting_shared_server(tmp_path, monkeypatch, config):
    images.save_image_config(tmp_path / ".codepulse/config.yaml", config)
    calls = []
    async def run():
        polling = asyncio.Event()
        async def handle(request):
            calls.append(request.url.path)
            if request.url.path == "/prompt":
                return httpx.Response(200, json={"prompt_id": "job-123"})
            polling.set()
            await asyncio.Event().wait()
        mock_server(monkeypatch, handle)
        task = asyncio.create_task(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "monkey.png"}))
        await asyncio.wait_for(polling.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert calls == ["/prompt", "/history/job-123"]
    assert not (tmp_path / "monkey.png").exists()


def test_chat_model_edits_preserve_comfy_and_api_switch_preserves_workflow(tmp_path, config):
    chat = ProviderConfig("chat", "openai-compat", "chat-key", "chat-model")
    image = replace(chat, name="image", model="api-image", purpose="image")
    path = save_providers(tmp_path, [chat, image], image_provider="image")
    data = images.read_mapping(path)
    data["image_generation"].update(backend="comfyui", comfyui=config.comfyui)
    import yaml
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    save_providers(tmp_path, [replace(chat, model="new-chat"), image], image_provider="image")
    assert images.load_image_config(path).comfyui == config.comfyui
    assert images.load_image_config(path).backend == "comfyui"
    assert load(path).providers[0].model == "new-chat"
    save_providers(tmp_path, [chat, image], image_provider="image", image_defaults={"backend": "openai"})
    active = images.load_image_config(path)
    assert active.backend == "openai" and active.model == "api-image"
    assert active.comfyui == config.comfyui


def test_import_normal_canvas_and_oversized_workflow_are_rejected(tmp_path, monkeypatch):
    path = tmp_path / "workflow.json"
    path.write_text('{"nodes": [], "links": []}', encoding="utf-8")
    with pytest.raises(ConfigError, match="API 工作流"):
        comfy.read_workflow(path)
    monkeypatch.setattr(comfy, "MAX_WORKFLOW_BYTES", 8)
    with pytest.raises(ConfigError, match="超过"):
        comfy.read_workflow(path)


# ── ComfyUI 开了访问密码（HTTP Basic）时的连通性 ──────────────────

def _basic(user, password):
    import base64
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.parametrize("address,clean,expected", [
    ("https://alice:s3cret@comfyui-pc.tail40c156.ts.net/5XRqVDch", 
     "https://comfyui-pc.tail40c156.ts.net/5XRqVDch", ("alice", "s3cret")),
    ("http://user%40corp:p%2Fss@10.0.0.7:8188", "http://10.0.0.7:8188", ("user@corp", "p/ss")),
    ("http://10.0.0.7:8188", "http://10.0.0.7:8188", None),
    ("not-a-url", "not-a-url", None),
])
def test_address_credentials_are_split_out(address, clean, expected):
    assert comfy.split_credentials(address) == (clean, expected)


def test_generation_sends_basic_auth_on_every_request(tmp_path, monkeypatch, config, pixels):
    settings = dict(config.comfyui, auth_user="alice", auth_password="s3cret")
    images.save_image_config(tmp_path / ".codepulse/config.yaml", replace(config, comfyui=settings))
    seen = []

    def handle(request):
        seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json=completed())
        assert request.url.path == "/view"
        return httpx.Response(200, content=pixels)

    mock_server(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "monkey.png"}))
    assert not result.is_error, result.content
    assert seen and {value for _, value in seen} == {_basic("alice", "s3cret")}


def test_auth_password_may_reference_an_environment_variable(monkeypatch):
    monkeypatch.setenv("CP_COMFY_PW", "from-env")
    assert comfy.connection_auth({"auth_user": "bob", "auth_password": "${CP_COMFY_PW}"}) == ("bob", "from-env")
    monkeypatch.delenv("CP_COMFY_PW")
    with pytest.raises(ConfigError, match="环境变量"):
        comfy.connection_auth({"auth_user": "bob", "auth_password": "${CP_COMFY_PW}"})
    assert comfy.connection_auth({}) is None


def test_missing_credentials_get_an_actionable_hint(monkeypatch):
    mock_server(monkeypatch, lambda request: httpx.Response(
        401, text="Authentication required.",
        headers={"WWW-Authenticate": 'Basic realm="ComfyUI"'}))
    with pytest.raises(images.ImageGenerationError, match="访问认证"):
        asyncio.run(comfy.probe("http://localhost:8188"))


def test_probe_sends_configured_credentials(monkeypatch):
    seen = []
    def handle(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"system": {}, "devices": []})
    mock_server(monkeypatch, handle)
    asyncio.run(comfy.probe("http://localhost:8188", auth=("alice", "s3cret")))
    assert seen == [_basic("alice", "s3cret")]


# ── ComfyUI 开了访问密码（HTTP Basic）时的连通性 ──────────────────

def _basic(user, password):
    import base64
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.parametrize("address,clean,expected", [
    ("https://alice:s3cret@comfyui-pc.tail40c156.ts.net/5XRqVDch", 
     "https://comfyui-pc.tail40c156.ts.net/5XRqVDch", ("alice", "s3cret")),
    ("http://user%40corp:p%2Fss@10.0.0.7:8188", "http://10.0.0.7:8188", ("user@corp", "p/ss")),
    ("http://10.0.0.7:8188", "http://10.0.0.7:8188", None),
    ("not-a-url", "not-a-url", None),
])
def test_address_credentials_are_split_out(address, clean, expected):
    assert comfy.split_credentials(address) == (clean, expected)


def test_generation_sends_basic_auth_on_every_request(tmp_path, monkeypatch, config, pixels):
    settings = dict(config.comfyui, auth_user="alice", auth_password="s3cret")
    images.save_image_config(tmp_path / ".codepulse/config.yaml", replace(config, comfyui=settings))
    seen = []

    def handle(request):
        seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json=completed())
        assert request.url.path == "/view"
        return httpx.Response(200, content=pixels)

    mock_server(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "monkey.png"}))
    assert not result.is_error, result.content
    assert seen and {value for _, value in seen} == {_basic("alice", "s3cret")}


def test_auth_password_may_reference_an_environment_variable(monkeypatch):
    monkeypatch.setenv("CP_COMFY_PW", "from-env")
    assert comfy.connection_auth({"auth_user": "bob", "auth_password": "${CP_COMFY_PW}"}) == ("bob", "from-env")
    monkeypatch.delenv("CP_COMFY_PW")
    with pytest.raises(ConfigError, match="环境变量"):
        comfy.connection_auth({"auth_user": "bob", "auth_password": "${CP_COMFY_PW}"})
    assert comfy.connection_auth({}) is None


def test_missing_credentials_get_an_actionable_hint(monkeypatch):
    mock_server(monkeypatch, lambda request: httpx.Response(
        401, text="Authentication required.",
        headers={"WWW-Authenticate": 'Basic realm="ComfyUI"'}))
    with pytest.raises(images.ImageGenerationError, match="访问认证"):
        asyncio.run(comfy.probe("http://localhost:8188"))


def test_probe_sends_configured_credentials(monkeypatch):
    seen = []
    def handle(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"system": {}, "devices": []})
    mock_server(monkeypatch, handle)
    asyncio.run(comfy.probe("http://localhost:8188", auth=("alice", "s3cret")))
    assert seen == [_basic("alice", "s3cret")]


def test_slow_tunnel_download_gets_a_generous_read_timeout(monkeypatch, config, pixels):
    """隧道实测 10–20 KB/s：读超时若是 30 秒，任务跑完也会下载失败。"""
    captured = {}
    handler_calls = []

    def handle(request):
        handler_calls.append(request.url.path)
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json=completed())
        return httpx.Response(200, content=pixels)

    real = httpx.AsyncClient
    def factory(**kwargs):
        captured.update(kwargs)
        return real(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(comfy.httpx, "AsyncClient", factory)
    monkeypatch.setattr(comfy, "POLL_INTERVAL", 0)
    settings = dict(config.comfyui, timeout=600)  # 默认等待上限，慢链路才有下载余量
    graph = comfy.prepare_workflow(settings, "draw", "auto")
    asyncio.run(comfy.submit_workflow(settings, graph, comfy._image_reference,
                                      images.MAX_IMAGE_BYTES))
    timeout = captured["timeout"]
    assert isinstance(timeout, httpx.Timeout) and timeout.read >= 300
    assert handler_calls[-1] == "/view"


def test_polling_survives_transient_resets_without_resubmitting(monkeypatch, config, pixels):
    """隧道会周期性掐断连接：拿到任务号之后抖一下不能整单作废。"""
    polls = []
    def handle(request):
        if request.method == "POST":
            polls.append(request.url.path)
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            polls.append(request.url.path)
            if len([path for path in polls if path.startswith("/history")]) <= 2:
                raise httpx.ConnectError("tunnel reset", request=request)
            return httpx.Response(200, json=completed())
        return httpx.Response(200, content=pixels)
    mock_server(monkeypatch, handle)
    monkeypatch.setattr(comfy, "POLL_BACKOFF_MAX", 0)
    settings = dict(config.comfyui, timeout=30)
    graph = comfy.prepare_workflow(settings, "draw", "auto")
    data, reference = asyncio.run(comfy.submit_workflow(settings, graph, comfy._image_reference,
                                                        images.MAX_IMAGE_BYTES))
    assert data == pixels and reference["filename"] == "MOSS_001.png"
    assert polls.count("/prompt") == 1


def test_gateway_error_during_polling_is_retried_as_transient(monkeypatch, config, pixels):
    polls = []
    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            polls.append(request.url.path)
            if len(polls) == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(200, json=completed())
        return httpx.Response(200, content=pixels)
    mock_server(monkeypatch, handle)
    monkeypatch.setattr(comfy, "POLL_BACKOFF_MAX", 0)
    settings = dict(config.comfyui, timeout=30)
    graph = comfy.prepare_workflow(settings, "draw", "auto")
    asyncio.run(comfy.submit_workflow(settings, graph, comfy._image_reference, images.MAX_IMAGE_BYTES))
    assert len(polls) == 2


def test_polling_gives_up_after_the_transient_budget(monkeypatch, config):
    posts = []
    def handle(request):
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(200, json={"prompt_id": "job-123"})
        raise httpx.ConnectError("down", request=request)
    mock_server(monkeypatch, handle)
    monkeypatch.setattr(comfy, "POLL_BACKOFF_MAX", 0)
    monkeypatch.setattr(comfy, "POLL_TRANSIENT_BUDGET", 0.05)
    settings = dict(config.comfyui, timeout=30)
    graph = comfy.prepare_workflow(settings, "draw", "auto")
    with pytest.raises(images.ImageGenerationError, match="连接连续中断"):
        asyncio.run(comfy.submit_workflow(settings, graph, comfy._image_reference, images.MAX_IMAGE_BYTES))
    # 放弃等待也绝不重新提交：远端 GPU 可能已经在跑。
    assert len(posts) == 1


def test_download_retries_after_a_reset(monkeypatch, config, pixels):
    views = []
    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json=completed())
        views.append(request.url.path)
        if len(views) == 1:
            raise httpx.ConnectError("reset mid-download", request=request)
        return httpx.Response(200, content=pixels)
    mock_server(monkeypatch, handle)
    monkeypatch.setattr(comfy, "DOWNLOAD_ATTEMPTS", 2)
    settings = dict(config.comfyui, timeout=30)
    graph = comfy.prepare_workflow(settings, "draw", "auto")
    data, _ = asyncio.run(comfy.submit_workflow(settings, graph, comfy._image_reference,
                                                images.MAX_IMAGE_BYTES))
    assert data == pixels and views == ["/view", "/view"]


def _project_comfyui(tmp_path, comfyui):
    import yaml
    path = tmp_path / "repo" / ".codepulse" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"image_generation": {"backend": "comfyui", "comfyui": comfyui}}),
                    encoding="utf-8")
    return tmp_path / "repo", path


def test_untrusted_image_address_borrows_the_user_connection(tmp_path, workflow):
    """项目配置被信任门剥掉地址时，用用户自己配置里那条把连接补齐。"""
    import yaml
    ready = {"workflow": workflow, "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 10}
    project, path = _project_comfyui(tmp_path, ready)
    user = tmp_path / "user.yaml"
    user.write_text(yaml.safe_dump({"image_generation": {"backend": "comfyui", "comfyui": {
        "base_url": "http://192.168.1.50:8188"}}}), encoding="utf-8")
    config = images.load_image_config(path, project_root=project, trust_path=tmp_path / "trust.yaml",
                                      fallbacks=[user])
    assert config.comfyui["base_url"] == "http://192.168.1.50:8188"
    assert config.configured


def test_untrusted_image_address_without_fallback_names_the_trust_gate(tmp_path, workflow):
    ready = {"base_url": "http://172.20.24.94:8188", "workflow": workflow,
             "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 10}
    project, path = _project_comfyui(tmp_path, ready)
    with pytest.raises(ConfigError, match="信任"):
        images.load_image_config(path, project_root=project, trust_path=tmp_path / "trust.yaml")


def _project_comfyui(tmp_path, comfyui):
    import yaml
    path = tmp_path / "repo" / ".codepulse" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"image_generation": {"backend": "comfyui", "comfyui": comfyui}}),
                    encoding="utf-8")
    return tmp_path / "repo", path


def test_untrusted_image_address_borrows_the_user_connection(tmp_path, workflow):
    """项目配置被信任门剥掉地址时，用用户自己配置里那条把连接补齐。"""
    import yaml
    ready = {"workflow": workflow, "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 10}
    project, path = _project_comfyui(tmp_path, ready)
    user = tmp_path / "user.yaml"
    user.write_text(yaml.safe_dump({"image_generation": {"backend": "comfyui", "comfyui": {
        "base_url": "http://192.168.1.50:8188"}}}), encoding="utf-8")
    config = images.load_image_config(path, project_root=project, trust_path=tmp_path / "trust.yaml",
                                      fallbacks=[user])
    assert config.comfyui["base_url"] == "http://192.168.1.50:8188"
    assert config.configured


def test_untrusted_image_address_without_fallback_names_the_trust_gate(tmp_path, workflow):
    ready = {"base_url": "http://172.20.24.94:8188", "workflow": workflow,
             "bindings": {"prompt": "6.text"}, "output_node": "9", "timeout": 10}
    project, path = _project_comfyui(tmp_path, ready)
    with pytest.raises(ConfigError, match="信任"):
        images.load_image_config(path, project_root=project, trust_path=tmp_path / "trust.yaml")
