"""Image model routing shares the model catalogue while isolating chat runtime."""
import asyncio
import base64
from dataclasses import replace
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest
import yaml

from codepulse import image_generation as images
from codepulse.config import ConfigError, ProviderConfig, load, project_config_path, save_providers
from codepulse.tool.generate_image import GenerateImage


def models():
    chat = ProviderConfig("gateway", "openai-compat", "offline-key", "chat-model",
                          base_url="https://gateway.example/v1", connection_id="gateway")
    return [chat, replace(chat, name="image-one", model="image-model", purpose="image"),
            replace(chat, name="image-two", model="another-image", purpose="image")]


def test_catalogue_roundtrip_keeps_image_models_out_of_chat_runtime(tmp_path):
    path = save_providers(tmp_path, models(), image_provider="image-two")
    config = load(path)
    assert [cfg.model for cfg in config.providers] == ["chat-model"]
    assert [cfg.model for cfg in config.image_providers] == ["image-model", "another-image"]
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


def test_explicit_removal_does_not_resurrect_legacy_service(tmp_path):
    path = project_config_path(tmp_path)
    images.save_image_config(path, images.ImageGenerationConfig(model="legacy", api_key="old-key"))
    save_providers(tmp_path, models()[:1], image_provider=None)
    assert not images.load_image_config(path).configured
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


def test_default_model_is_used_in_actual_tool_request(tmp_path, monkeypatch):
    save_providers(tmp_path, models(), image_provider="image-two")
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
    assert json.loads(requests[0].content)["model"] == "another-image"
    assert json.loads(result.content)["model"] == "another-image"
    assert Image.open(tmp_path / "image.png").size == (8, 6)


def test_cannot_save_image_only_catalogue_or_unknown_default(tmp_path):
    with pytest.raises(ConfigError, match="聊天模型"):
        save_providers(tmp_path, models()[1:], image_provider="image-one")
    with pytest.raises(ConfigError, match="不存在"):
        save_providers(tmp_path, models(), image_provider="deleted")
    assert not project_config_path(tmp_path).exists()
