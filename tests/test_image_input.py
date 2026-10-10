"""The image reader must deliver pixels through every provider and survive resume."""

import asyncio
import base64

from codepulse.llm import Message, ToolResultBlock
from codepulse.llm.serialization import (
    build_anthropic_messages,
    build_chat_completion_messages,
    build_openai_input,
)
from codepulse.permission.engine import PermissionEngine
from codepulse.sessions import _message_from_dict, _message_to_dict
from codepulse.tool import new_default_registry


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlG"
    "AAAAAElFTkSuQmCC"
)


def test_read_image_reaches_all_providers_and_session(tmp_path):
    (tmp_path / "screen.png").write_bytes(PNG)
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute("read_image", {"path": "screen.png"}))
    assert not result.is_error
    assert result.image.media_type == "image/png"
    assert base64.b64decode(result.image.data) == PNG

    message = Message("user", "", tool_results=[ToolResultBlock("call-1", result.to_content(), image=result.image)])
    restored = _message_from_dict(_message_to_dict(message))
    assert restored.tool_results[0].image == result.image

    anthropic = build_anthropic_messages([restored])
    content = anthropic[0]["content"][0]["content"]
    assert content[1]["type"] == "image"
    assert content[1]["source"]["data"] == result.image.data

    openai = build_openai_input([restored])
    assert openai[0]["output"][1]["image_url"].startswith("data:image/png;base64,")

    compatible = build_chat_completion_messages([restored])
    assert compatible[0]["role"] == "tool"
    assert compatible[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_read_image_rejects_unsupported_and_oversized_files(tmp_path):
    registry = new_default_registry(tmp_path)
    (tmp_path / "wrong.png").write_bytes(b"this is not an image")
    bad = asyncio.run(registry.execute("read_image", {"path": "wrong.png"}))
    assert bad.is_error and bad.code == "unsupported_image" and bad.image is None

    (tmp_path / "large.png").write_bytes(PNG + b"x" * (5 * 1024 * 1024))
    large = asyncio.run(registry.execute("read_image", {"path": "large.png"}))
    assert large.is_error and large.code == "size_limit" and large.image is None


def test_read_image_respects_permission_path(tmp_path):
    engine = PermissionEngine(tmp_path)
    assert engine.check("read_image", {"path": "screen.png"}).effect == "allow"
    assert engine.check("read_image", {"path": "../outside.png"}).effect == "ask"
