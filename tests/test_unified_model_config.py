"""Every model is available to chat and image routing without a role switch."""
import asyncio
import base64
from dataclasses import replace
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest
import yaml

from codepulse.media import image_generation as images
from codepulse.config import ConfigError, ProviderConfig, load, project_config_path, save_providers
from codepulse.tool.generate_image import GenerateImage


def models():
    chat = ProviderConfig("gateway", "openai-compat", "offline-key", "chat-model",
                          base_url="https://gateway.example/v1", connection_id="gateway")
    return [chat, replace(chat, name="image-one", model="image-model", purpose="image"),
            replace(chat, name="image-two", model="another-image", purpose="image")]


def test_catalogue_roundtrip_makes_all_models_available_to_both_callers(tmp_path):
    path = save_providers(tmp_path, models(), image_provider="image-two")
    config = load(path)
    assert [cfg.model for cfg in config.providers] == ["chat-model", "image-model", "another-image"]
    assert config.image_providers == config.providers
    assert len(config.all_providers) == 3
    actual = images.load_image_config(path)
    assert (actual.model, actual.api_key, actual.base_url) == (
        "another-image", "offline-key", "https://gateway.example/v1")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["image_generation"] == {"provider": "image-two"}


@pytest.mark.parametrize("purpose", ["video", "", None, [], {}])
def test_bad_model_purpose_is_reported_as_configuration_error(tmp_path, purpose):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"providers": [{"name": "model", "protocol": "openai-compat",
                      "api_key": "offline-key", "model": "id", "purpose": purpose}]}), encoding="utf-8")
    with pytest.raises(ConfigError, match="purpose"):
        load(path)


def test_model_deletion_cannot_silently_use_another_provider(tmp_path):
    path = save_providers(tmp_path, models(), image_provider="image-two")
    data = images.read_mapping(path)
    data["providers"] = data["providers"][:-1]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match="已被删除"):
        images.load_image_config(path)


def test_clearing_image_default_uses_unified_model_without_resurrecting_legacy(tmp_path):
    path = project_config_path(tmp_path)
    images.save_image_config(path, images.ImageGenerationConfig(model="legacy", api_key="old-key"))
    save_providers(tmp_path, models()[:1], image_provider=None)
    assert images.load_image_config(path).model == "chat-model"
    assert images.load_image_config(path).api_key == "offline-key"
    assert images.read_mapping(path)["image_generation"] == {"size": "1024x1024", "quality": "", "timeout": 180, "provider": None}


def test_missing_chat_secret_does_not_block_independent_image_service(tmp_path):
    data = {"providers": [{"name": "chat", "protocol": "openai-compat", "model": "chat",
                            "api_key": "${CODEPULSE_UNUSED_CHAT_SECRET}"},
                           {"name": "image", "protocol": "openai-compat", "model": "image",
                            "api_key": "image-key", "purpose": "image"}]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert images.load_image_config(path).api_key == "image-key"


def test_environment_reference_survives_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_SHARED_IMAGE_KEY", "expanded-secret")
    entries = [replace(cfg, api_key="${CODEPULSE_SHARED_IMAGE_KEY}") for cfg in models()]
    path = save_providers(tmp_path, entries, image_provider="image-one")
    save_providers(tmp_path, load(path).all_providers, image_provider="image-two")
    assert "expanded-secret" not in path.read_text(encoding="utf-8")
    assert images.load_image_config(path).api_key == "expanded-secret"


def test_project_image_models_override_inherited_legacy_service(tmp_path):
    project = tmp_path / "project"
    global_path = tmp_path / "global.yaml"
    images.save_image_config(global_path, images.ImageGenerationConfig(model="global", api_key="global-key"))
    path = save_providers(project, models())
    assert images.image_config_path(project, user_config=global_path) == path
    assert images.load_image_config(path).model == "image-model"


@pytest.mark.parametrize("shared", [False, True])
def test_default_model_is_used_in_actual_tool_request(tmp_path, monkeypatch, shared):
    entries = models()[:1] if shared else models()
    selected = "gateway" if shared else "image-two"
    expected_model = "chat-model" if shared else "another-image"
    save_providers(tmp_path, entries, image_provider=selected,
                   trusted_sections=("providers", "image_generation"))
    pixels = BytesIO()
    Image.new("RGB", (8, 6), "blue").save(pixels, format="PNG")
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels.getvalue()).decode()}]})
    client = httpx.AsyncClient
    monkeypatch.setattr(images.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
    result = asyncio.run(GenerateImage(tmp_path).execute({"prompt": "blue square", "path": "image.png"}))
    assert not result.is_error, result.content
    assert str(requests[0].url) == "https://gateway.example/v1/images/generations"
    assert requests[0].headers["authorization"] == "Bearer offline-key"
    assert json.loads(requests[0].content)["model"] == expected_model
    assert json.loads(result.content)["model"] == expected_model
    assert Image.open(tmp_path / "image.png").size == (8, 6)


def test_legacy_image_only_catalogue_is_unified_but_unknown_default_is_rejected(tmp_path):
    path = save_providers(tmp_path, models()[1:], image_provider="image-one")
    assert len(load(path).providers) == 2
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="不存在"):
        save_providers(tmp_path, models(), image_provider="deleted")
    assert path.read_bytes() == before


def test_existing_chat_model_generates_images_by_default_without_opt_in(tmp_path):
    path = save_providers(tmp_path, models()[:1])
    data = images.read_mapping(path)
    assert "purpose" not in data["providers"][0]
    assert "image_generation" not in data
    config = load(path)
    assert config.providers == config.image_providers == config.all_providers
    assert images.load_image_config(path).model == config.providers[0].model


def test_legacy_flags_do_not_restrict_routing_or_change_old_image_default(tmp_path):
    path = tmp_path / "legacy.yaml"
    data = {"providers": [{"name": "chat", "protocol": "openai-compat", "api_key": "key", "model": "chat"},
                          {"name": "old-image", "protocol": "openai-compat", "api_key": "key",
                           "model": "image", "purpose": "image"}]}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = load(path)
    assert len(config.providers) == len(config.image_providers) == len(config.all_providers) == 2
    assert images.load_image_config(path).model == "image"
    save_providers(tmp_path, config.all_providers, config_path=path)
    assert images.load_image_config(path).model == "image"
    assert len(images.read_mapping(path)["providers"]) == 2


@pytest.mark.parametrize("image_status", [200, 400])
def test_same_model_chat_stream_and_image_request_can_overlap(tmp_path, monkeypatch, image_status):
    from codepulse.llm import Message, Request, TextDelta, new_provider, openai_compat_provider

    path = save_providers(tmp_path, models()[:1])
    cfg = load(path).providers[0]
    requests = []
    client = httpx.AsyncClient
    sdk_client = openai_compat_provider.AsyncOpenAI
    pixels = BytesIO()
    Image.new("RGB", (8, 6), "blue").save(pixels, format="PNG")

    async def run():
        chat_started, image_started = asyncio.Event(), asyncio.Event()

        async def handle(request):
            requests.append(request)
            if request.url.path.endswith("/chat/completions"):
                chat_started.set()
                await asyncio.wait_for(image_started.wait(), 2)
                chunk = {"id": "chat", "object": "chat.completion.chunk", "created": 1, "model": cfg.model,
                         "choices": [{"index": 0, "delta": {"content": "still streaming"}, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            image_started.set()
            await asyncio.wait_for(chat_started.wait(), 2)
            return httpx.Response(image_status, json={"data": [{"b64_json": base64.b64encode(pixels.getvalue()).decode()}]})

        class TransportClient(client):
            def __init__(self, **kwargs):
                super().__init__(transport=httpx.MockTransport(handle), **kwargs)

        monkeypatch.setattr(images.httpx, "AsyncClient", TransportClient)
        monkeypatch.setattr(openai_compat_provider, "AsyncOpenAI",
                            lambda **kwargs: sdk_client(**kwargs, http_client=TransportClient()))
        provider = new_provider(cfg)

        async def chat():
            try:
                return [event.text async for event in provider.stream(
                    Request(messages=[Message(role="user", content="continue")])) if isinstance(event, TextDelta)]
            finally:
                await provider._client.close()

        return await asyncio.gather(chat(), GenerateImage(tmp_path).execute({"prompt": "blue", "path": "shared.png"}))

    text, result = asyncio.run(run())
    assert text == ["still streaming"]
    assert result.is_error == (image_status != 200)
    assert (tmp_path / "shared.png").exists() == (image_status == 200)
    assert {request.url.path for request in requests} == {"/v1/chat/completions", "/v1/images/generations"}
    assert all(request.headers["authorization"] == "Bearer offline-key" for request in requests)
    assert all(json.loads(request.content)["model"] == cfg.model for request in requests)
