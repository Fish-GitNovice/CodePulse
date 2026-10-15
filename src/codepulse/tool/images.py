"""Read a local image and pass its pixels to vision-capable models."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from ..llm import ImageBlock
from .base import BaseTool, Result, schema

MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _media_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class ReadImage(BaseTool):
    name = "read_image"
    read_only = True
    description = (
        "读取本地 PNG、JPEG、WebP 或 GIF 图片并交给视觉模型识别画面、文字、图表。"
        "相对路径基于当前工作目录；最多 5 MiB。需要所选模型支持图像输入。"
    )
    parameters = schema(["path"], path="要读取的图片文件路径")

    async def _execute(self, args: dict[str, Any]) -> Result:
        def read() -> Result:
            path = self.path(args["path"])
            with path.open("rb") as handle:
                data = handle.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                return Result("图片超过 5 MiB 上限", True, "size_limit")
            media_type = _media_type(data)
            if media_type is None:
                return Result("图片格式不受支持：请使用 PNG、JPEG、WebP 或 GIF", True, "unsupported_image")
            payload = ImageBlock(media_type, base64.b64encode(data).decode("ascii"))
            return Result(f"已读取图片 {path.name}（{media_type}，{len(data)} 字节）", image=payload)

        return await asyncio.to_thread(read)
