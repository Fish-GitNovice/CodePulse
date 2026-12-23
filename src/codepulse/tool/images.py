"""Read a local image and pass its pixels to vision-capable models."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import threading
from typing import Any

from ..llm import ImageBlock
from ..mutations import win_long_path
from .base import BaseTool, Result, schema

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
_TRUNCATED_DECODE_LOCK = threading.Lock()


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
        "相对路径基于当前工作目录；最多 5 MiB。仅当所选模型声明图像输入（vision）能力时可用。"
    )
    parameters = schema(["path"], path="要读取的图片文件路径")

    async def _execute(self, args: dict[str, Any]) -> Result:
        def read() -> Result:
            from PIL import Image, ImageFile
            path = self.path(args["path"])
            with win_long_path(path).open("rb") as handle:
                data = handle.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                return Result("图片超过 5 MiB 上限", True, "size_limit")
            media_type = _media_type(data)
            if media_type is None:
                return Result("图片格式不受支持：请使用 PNG、JPEG、WebP 或 GIF", True, "unsupported_image")
            # A valid magic header does not prove the pixels can be decoded.
            # Check dimensions before allocating, then decode the first frame.
            # PIL 严格模式对一部分结构完整、可正常显示的图也会报 broken data
            # stream（标准最小 PNG 即可复现），所以严格解码失败时用宽松模式复核：
            # 宽松也解不出像素才是真损坏；能解出就照常发送并注明画面可能不完整，
            # 由模型决定这张图还能不能用。DecompressionBomb 防护两条路径都生效。
            truncated = False
            try:
                # Pillow's permissive mode is process-global, including strict readers.
                with _TRUNCATED_DECODE_LOCK:
                    width, height, dark_ratio = self._decode(data)
            except Image.DecompressionBombError:
                return Result("图片尺寸过大（最多 4000 万像素）", True, "size_limit")
            except (OSError, ValueError):
                with _TRUNCATED_DECODE_LOCK:
                    previous = ImageFile.LOAD_TRUNCATED_IMAGES
                    ImageFile.LOAD_TRUNCATED_IMAGES = True
                    try:
                        try:
                            width, height, dark_ratio = self._decode(data)
                            truncated = True
                        except Image.DecompressionBombError:
                            return Result("图片尺寸过大（最多 4000 万像素）", True, "size_limit")
                        except (OSError, ValueError):
                            return Result("图片损坏或数据不完整，无法解码画面", True, "invalid_image")
                    finally:
                        ImageFile.LOAD_TRUNCATED_IMAGES = previous
            payload = ImageBlock(media_type, base64.b64encode(data).decode("ascii"), path.name)
            notes = []
            if truncated:
                notes.append("画面可能不完整（数据流存在缺损，已按宽松模式解码）")
            if dark_ratio >= 0.65:
                notes.append(
                    f"注意：该图约 {int(round(dark_ratio * 100))}% 为纯黑/极暗区域（疑似黑边缩略图或未渲染完）；"
                    "若作为原版视觉参考图，请主动用 web_search / web_fetch 寻找更清晰无黑边原图"
                )
            note = ("；" + "；".join(notes)) if notes else ""
            return Result(f"已读取图片 {path.name}（{media_type}，{width}x{height}，{len(data)} 字节）{note}", image=payload)

        return await asyncio.to_thread(read)

    @staticmethod
    def _decode(data: bytes) -> tuple[int, int, float]:
        """Decode to verify the pixels are readable; return (width, height, near_black_ratio)."""
        from PIL import Image
        with Image.open(BytesIO(data), formats=['PNG', 'JPEG', 'WEBP', 'GIF']) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise Image.DecompressionBombError("over custom pixel budget")
            width, height = image.width, image.height
            image.load()
            thumb = image.convert('RGB').resize((48, 48))
            raw = thumb.tobytes()
            total = len(raw) // 3
            near_black = sum(1 for i in range(0, len(raw), 3) if raw[i] < 18 and raw[i + 1] < 18 and raw[i + 2] < 18)
            dark_ratio = near_black / max(1, total)
            return width, height, dark_ratio
