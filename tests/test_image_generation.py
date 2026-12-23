"""Images API contract and real file lifecycle, without calling paid services."""
import asyncio
import base64
from dataclasses import asdict, replace
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest
import yaml

from codepulse.media import image_generation as images
from codepulse.agent import Agent
from codepulse.config import ConfigChangedError, ConfigError, project_config_path
from codepulse.conversation import Conversation
from codepulse.filehistory import FileHistory
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from codepulse.tool.generate_image import GenerateImage


@pytest.fixture
def pixels():
    data = BytesIO()
    Image.new("RGBA", (32, 24), (30, 100, 220, 128)).save(data, format="PNG")
    return data.getvalue()


@pytest.fixture
def config():
    return images.ImageGenerationConfig(base_url="https://images.example/v1",
                                        model="image-model", api_key="offline-test-key")


def mock_api(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(images.httpx, "AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))


def write_config(tmp_path, config):
    path = project_config_path(tmp_path)
    images.save_image_config(path, config)
    return path


def test_api_contract_environment_key_and_no_chat_credentials(monkeypatch, config, pixels):
    monkeypatch.setenv("OFFLINE_IMAGE_KEY", "resolved-image-key")
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]})
    mock_api(monkeypatch, handle)
    result = asyncio.run(images.generate_image(replace(config, api_key="${OFFLINE_IMAGE_KEY}", quality="high"),
                                               "coffee hero", size="1536x1024"))
    assert result == pixels and len(calls) == 1
    assert str(calls[0].url) == "https://images.example/v1/images/generations"
    assert calls[0].headers["authorization"] == "Bearer resolved-image-key"
    assert json.loads(calls[0].content) == {"model": "image-model", "prompt": "coffee hero", "n": 1,
                                           "size": "1536x1024", "quality": "high"}


@pytest.mark.parametrize("suffix,kind", [("png", "PNG"), ("jpg", "JPEG"), ("webp", "WEBP")])
def test_tool_publishes_verified_asset_and_text_metadata(tmp_path, monkeypatch, config, pixels, suffix, kind):
    write_config(tmp_path, config)
    mock_api(monkeypatch, lambda request: httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]}))
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute("generate_image", {"prompt": "A coffee hero", "path": f"public/images/hero.{suffix}"}))
    assert not result.is_error, result.content
    info = json.loads(result.content)
    with Image.open(info["path"]) as image:
        assert image.format == kind and image.size == (32, 24)
    assert (info["width"], info["height"]) == (32, 24)
    assert info["bytes"] == (tmp_path / f"public/images/hero.{suffix}").stat().st_size
    assert result.image is None  # Text-only chat models receive a usable path.
    assert not list(tmp_path.rglob(".codepulse-image-*"))
    assert not registry.is_read_only("generate_image")
    # 产物自带证据：完成度判定靠它，否则每轮生图都会被判「部分完成」。
    assert result.verification["status"] == "passed"
    assert result.verification["checks"][0]["evidence"]["path"] == info["path"]
    assert result.verification["checks"][0]["evidence"]["width"] == 32


@pytest.mark.parametrize("args,code", [
    ({"prompt": "", "path": "image.png"}, "invalid_arguments"),
    ({"prompt": "draw", "path": "image.svg"}, "invalid_arguments"),
    ({"prompt": "draw", "path": "../outside.png"}, "path_outside_project"),
    ({"prompt": "draw", "path": "image.png", "size": "wrong"}, "image_generation_config_error"),
])
def test_invalid_requests_do_not_contact_service(tmp_path, monkeypatch, config, args, code):
    write_config(tmp_path, config)
    def forbidden(request):
        pytest.fail("Invalid input must not create a paid request")
    mock_api(monkeypatch, forbidden)
    result = asyncio.run(GenerateImage(tmp_path).execute(args))
    assert result.is_error and result.code == code
    assert not list(tmp_path.glob("*.png"))


def test_missing_configuration_is_actionable_and_no_file(tmp_path):
    tool = GenerateImage(tmp_path, config_path=tmp_path / "missing.yaml")
    result = asyncio.run(tool.execute({"prompt": "draw", "path": "image.png"}))
    assert result.code == "image_generation_not_configured"
    assert "设置" in result.content and not (tmp_path / "image.png").exists()


@pytest.mark.parametrize("legacy_enabled", [None, False, True])
def test_configured_service_is_used_without_an_enable_flag(tmp_path, monkeypatch, config, pixels, legacy_enabled):
    path = write_config(tmp_path, config)
    data = images.read_mapping(path)
    assert 'enabled' not in data['image_generation']
    if legacy_enabled is not None:
        data['image_generation']['enabled'] = legacy_enabled
        path.write_text(yaml.safe_dump(data), encoding='utf-8')
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]})
    mock_api(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({'prompt': 'draw a hero', 'path': 'hero.png'}))
    assert not result.is_error, result.content
    assert len(calls) == 1 and (tmp_path / 'hero.png').is_file()


def test_existing_file_and_competing_writer_never_overwritten(tmp_path, monkeypatch, config, pixels):
    write_config(tmp_path, config)
    target = tmp_path / "existing.png"
    target.write_bytes(b"original")
    def forbidden(request):
        pytest.fail("Must check existing file before any paid request")
    with monkeypatch.context() as first_request:
        mock_api(first_request, forbidden)
        result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "existing.png"}))
    assert result.code == "file_exists" and target.read_bytes() == b"original"
    def concurrent_write(request):
        target.write_bytes(b"competing")
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]})
    # Only restore the HTTP factory. Keep the isolated home and its trust record.
    target.unlink()
    mock_api(monkeypatch, concurrent_write)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "existing.png"}))
    assert result.code == "file_exists" and target.read_bytes() == b"competing"
    assert not list(tmp_path.glob(".codepulse-image-*"))


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_http_errors_are_sanitized_and_not_retried(tmp_path, monkeypatch, config, status):
    write_config(tmp_path, config)
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status, text="sensitive-service-body offline-test-key")
    mock_api(monkeypatch, handle)
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "image.png"}))
    assert result.code == "image_generation_error" and str(status) in result.content
    assert "sensitive" not in result.content and "offline-test-key" not in result.content
    assert len(calls) == 1 and not (tmp_path / "image.png").exists()


@pytest.mark.parametrize("body", [{"data": []}, {"data": [{"b64_json": "!invalid!"}]},
                                  {"data": [{"b64_json": base64.b64encode(b"<html>error</html>").decode()}]}])
def test_invalid_service_data_never_creates_an_asset(tmp_path, monkeypatch, config, body):
    write_config(tmp_path, config)
    mock_api(monkeypatch, lambda request: httpx.Response(200, json=body))
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "draw", "path": "public/image.png"}))
    assert result.code == "image_generation_error"
    assert not (tmp_path / "public").exists()


def test_url_response_download_is_public_and_has_no_credentials(monkeypatch, config, pixels):
    from codepulse.tool import web
    seen = []
    async def target(url):
        seen.append(url)
        return "cdn.example", "93.184.216.34"
    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.example/image"}]})
        assert "authorization" not in request.headers
        if request.url.path == "/image":
            return httpx.Response(302, headers={"location": "/final.png"})
        return httpx.Response(200, content=pixels)
    # The production downloader uses a pinned transport; replace only its
    # transport so requests still pass through the real redirect/auth logic.
    monkeypatch.setattr(web, "_public_target", target)
    monkeypatch.setattr(web, "_PinnedTransport", lambda *_: httpx.MockTransport(handle))
    original = httpx.AsyncClient
    monkeypatch.setattr(images.httpx, "AsyncClient", lambda **kwargs:
                        original(**({"transport": httpx.MockTransport(handle)} | kwargs)))
    assert asyncio.run(images.generate_image(config, "draw")) == pixels
    assert seen == ["https://cdn.example/image", "https://cdn.example/final.png"]


def test_private_image_download_rejected_before_connection():
    with pytest.raises(ValueError) as exc:
        asyncio.run(images.download_image("http://127.0.0.1/internal"))
    # 原因要说清"解析到哪"，而不是把「网页读取」的措辞套到图片下载上。
    assert "127.0.0.1" in str(exc.value) and "网页读取" not in str(exc.value)


def test_timeout_and_cancellation_do_not_retry(monkeypatch, config):
    calls = []
    def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("offline-test-key", request=request)
    mock_api(monkeypatch, handle)
    with pytest.raises(images.ImageGenerationError, match="超时"):
        asyncio.run(images.generate_image(config, "draw"))
    assert len(calls) == 1
    monkeypatch.undo()
    async def cancel_check():
        entered = asyncio.Event()
        async def wait(request):
            entered.set()
            await asyncio.Event().wait()
        mock_api(monkeypatch, wait)
        task = asyncio.create_task(images.generate_image(config, "draw"))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancel_check())


def test_image_limits(monkeypatch, pixels):
    monkeypatch.setattr(images, "MAX_IMAGE_BYTES", 4)
    with pytest.raises(images.ImageGenerationError, match="上限"):
        images.encode_image(pixels, ".png")
    async def oversized():
        response = httpx.Response(200, content=b"abcdef")
        await images._bounded_image(response, maximum=4)
    with pytest.raises(images.ImageGenerationError, match="上限"):
        asyncio.run(oversized())


def test_config_inherits_independently_and_preserves_other_sections(tmp_path, config, monkeypatch):
    project = tmp_path / "project"
    path = project_config_path(project)
    path.parent.mkdir(parents=True)
    data = {"providers": [{"use": "deepseek", "api_key": "chat-key", "model": "chat"}],
            "mcp_servers": {"test": {"command": "echo"}}}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    global_path = tmp_path / "global.yaml"
    monkeypatch.setenv("OFFLINE_IMAGE_KEY", "resolved")
    images.save_image_config(global_path, replace(config, api_key="${OFFLINE_IMAGE_KEY}"))
    assert images.image_config_path(project, user_config=global_path) == global_path
    assert images.read_mapping(global_path)["image_generation"]["api_key"] == "${OFFLINE_IMAGE_KEY}"
    images.save_image_config(path, config)
    assert images.image_config_path(project, user_config=global_path) == path
    written = images.read_mapping(path)
    assert written["providers"] == data["providers"] and written["mcp_servers"] == data["mcp_servers"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigChangedError):
        images.save_image_config(path, config, expected=asdict(config))
    assert images.read_mapping(path) == data


@pytest.mark.parametrize("values", [{"base_url": "https://user:pass@images.example/v1"},
                                     {"base_url": "https://[bad/v1"}, {"base_url": "https://images.example:bad/v1"},
                                     {"base_url": "https://image service/v1"},
                                     {"size": "bad"}, {"model": ""}, {"timeout": 601}])
def test_invalid_configuration(config, values):
    with pytest.raises(ConfigError):
        replace(config, **values).validate(require_key=True)


def test_permission_modes_and_permanent_path_grant(tmp_path):
    engine = PermissionEngine(tmp_path, "default", user_dir=tmp_path / "home")
    args = {"prompt": "draw", "path": "public/image.png", "size": "auto"}
    assert engine.check("generate_image", args).effect == "ask"
    engine.set_mode("acceptEdits")
    assert engine.check("generate_image", args).allowed
    engine.set_mode("plan")
    assert engine.check("generate_image", args).effect == "deny"
    assert engine.check("generate_image", dict(args, path=".codepulse/plans/image.png")).effect == "deny"
    engine.set_mode("default")
    engine.allow_always("generate_image", args)
    assert engine.check("generate_image", args).allowed
    assert engine.check("generate_image", dict(args, path="other.png")).effect == "ask"


def test_agent_uses_real_generated_path_in_frontend_and_can_rewind(tmp_path, monkeypatch, config, pixels):
    write_config(tmp_path, config)
    mock_api(monkeypatch, lambda request: httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]}))
    class Provider:
        name = model = "text-only-chat"
        requests = []
        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete("image", "generate_image", {"prompt": "coffee shop hero", "path": "public/images/hero.png"})
                yield StreamEnd(stop_reason="tool_calls")
            elif len(self.requests) == 2:
                result = request.messages[-1].tool_results[0]
                # 成功结果直接是 generate_image 自己的负载（原先要解两层包装）
                saved = json.loads(result.content)
                assert Image.open(saved["path"]).size == (32, 24)
                assert result.image is None
                yield ToolCallComplete("page", "write", {"path": "index.html", "content": '<img src="/images/hero.png" alt="Coffee shop">'})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("Page and image saved")
                yield StreamEnd()
    conversation = Conversation()
    conversation.add_user("Create a coffee shop page with a generated hero")
    history = FileHistory(tmp_path, "image-test")
    history.make_snapshot(conversation.history, "Create page")
    agent = Agent(Provider(), new_default_registry(tmp_path), cwd=tmp_path, file_history=history,
                  permission_engine=PermissionEngine(tmp_path, "acceptEdits", user_dir=tmp_path / "home"))
    async def run():
        return [event async for event in agent.run(conversation)]
    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert (tmp_path / "public/images/hero.png").is_file() and (tmp_path / "index.html").is_file()
    changes, _ = history.rewind(0)
    assert len(changes) == 2
    assert not (tmp_path / "public/images/hero.png").exists() and not (tmp_path / "index.html").exists()
