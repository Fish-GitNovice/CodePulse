"""The image reader must deliver pixels through every provider and survive resume."""

import asyncio
import base64
from io import BytesIO

from PIL import Image
import pytest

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
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)


def test_read_image_reaches_all_providers_and_session(tmp_path):
    (tmp_path / "screen.png").write_bytes(PNG)
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute("read_image", {"path": "screen.png"}))
    assert not result.is_error
    assert result.image.media_type == "image/png"
    assert result.image.name == 'screen.png'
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


@pytest.mark.parametrize('format,media_type', [('PNG', 'image/png'), ('JPEG', 'image/jpeg'),
                                             ('WEBP', 'image/webp'), ('GIF', 'image/gif')])
def test_read_image_decodes_supported_formats_and_retains_original_bytes(tmp_path, format, media_type):
    data = BytesIO()
    Image.new('RGB', (32, 24), 'cornflowerblue').save(data, format=format)
    path = tmp_path / ('picture.' + format.lower())
    path.write_bytes(data.getvalue())
    result = asyncio.run(new_default_registry(tmp_path).execute('read_image', {'path': str(path)}))
    assert not result.is_error and result.image.media_type == media_type
    assert base64.b64decode(result.image.data) == data.getvalue()


@pytest.mark.parametrize('raw', [PNG[:40], b'\x89PNG\r\n\x1a\n' + b'broken pixels'])
def test_read_image_rejects_streams_that_even_lenient_decoding_cannot_read(tmp_path, raw):
    # 只有连宽松模式（LOAD_TRUNCATED_IMAGES）都解不出像素的数据流才拒绝：
    # PIL 严格模式对一部分结构完整、可正常显示的图也会报 broken data stream。
    (tmp_path / 'corrupt.png').write_bytes(raw)
    result = asyncio.run(new_default_registry(tmp_path).execute('read_image', {'path': 'corrupt.png'}))
    assert result.is_error and result.code == 'invalid_image' and result.image is None


def test_read_image_sends_leniently_decodable_streams_with_a_warning(tmp_path):
    # 标准最小 PNG：严格解码报 broken data stream，但像素本身可读。
    # 这类图必须照常送达模型（带"画面可能不完整"注记），不能被硬拒。
    raw = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlGAAAAAElFTkSuQmCC')
    (tmp_path / 'tight.png').write_bytes(raw)
    result = asyncio.run(new_default_registry(tmp_path).execute('read_image', {'path': 'tight.png'}))
    assert not result.is_error and result.image is not None
    assert base64.b64decode(result.image.data) == raw
    assert '不完整' in result.content


def test_read_image_checks_dimensions_before_decoding(tmp_path, monkeypatch):
    import codepulse.tool.images as image_tool
    (tmp_path / 'large.png').write_bytes(PNG)
    monkeypatch.setattr(image_tool, 'MAX_IMAGE_PIXELS', 0)
    monkeypatch.setattr(Image.Image, 'load', lambda self: pytest.fail('over-limit pixels must not be decoded'))
    result = asyncio.run(new_default_registry(tmp_path).execute('read_image', {'path': 'large.png'}))
    assert result.is_error and result.code == 'size_limit' and result.image is None
