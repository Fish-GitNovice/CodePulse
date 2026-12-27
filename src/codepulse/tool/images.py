"""Read a local image and pass its pixels to vision-capable models."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import os
import threading
from typing import Any

from ..llm import ImageBlock
from .base import BaseTool, Result, schema

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
_SMALL_IMAGE_BYTES = 256 * 1024
_SMALL_IMAGE_SIDE = 1600
_DEFAULT_MAX_IMAGE_SIDE = 1920
_REENCODE_MIN_BYTES = 512 * 1024
_JPEG_QUALITY = 88
_JPEG_MIN_SAVINGS_RATIO = 0.70
_TRUNCATED_DECODE_LOCK = threading.Lock()


def _configured_max_side() -> int:
    raw = os.getenv("CODEPULSE_IMAGE_MAX_SIDE")
    if raw is None or not raw.strip():
        return _DEFAULT_MAX_IMAGE_SIDE
    try:
        value = int(raw.strip())
    except ValueError:
        return _DEFAULT_MAX_IMAGE_SIDE
    return max(0, value)


def _has_transparency(image: Any) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in (image.info or {})


def _prepare_wire_image(
    data: bytes, media_type: str, width: int, height: int, *, truncated: bool = False,
) -> tuple[bytes, str, int, int, str]:
    """Conservatively downscale/re-encode oversized images in memory only.

    Small images, animated images, and disk originals are never modified.
    Set CODEPULSE_IMAGE_MAX_SIDE=0 to bypass completely.
    """
    max_side = _configured_max_side()
    if max_side <= 0 or truncated:
        return data, media_type, width, height, ""
    if len(data) <= _SMALL_IMAGE_BYTES and max(width, height) <= _SMALL_IMAGE_SIDE:
        return data, media_type, width, height, ""
    if max(width, height) <= max_side and len(data) <= _REENCODE_MIN_BYTES:
        return data, media_type, width, height, ""
    from PIL import Image, ImageOps

    with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF"]) as opened:
        if getattr(opened, "is_animated", False) or getattr(opened, "n_frames", 1) > 1:
            return data, media_type, width, height, ""
        image = ImageOps.exif_transpose(opened)
        owned_images = [image] if image is not opened else []
        try:
            resized = False
            if max(image.width, image.height) > max_side:
                thumb = image.copy()
                owned_images.append(thumb)
                thumb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                image = thumb
                resized = True
            transparent = _has_transparency(image)
            best_data, best_type = data, media_type
            out_w, out_h = (image.width, image.height) if resized else (width, height)
            if resized:
                png_buf = BytesIO()
                image.save(png_buf, format="PNG", optimize=True)
                png_bytes = png_buf.getvalue()
                if len(png_bytes) <= len(data):
                    best_data, best_type = png_bytes, "image/png"
                elif transparent:
                    return data, media_type, width, height, ""
            if not transparent and (len(best_data) > _REENCODE_MIN_BYTES or (resized and best_data is data)):
                baseline = len(best_data) if resized else len(data)
                jpg_buf = BytesIO()
                rgb = image.convert("RGB")
                owned_images.append(rgb)
                rgb.save(jpg_buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
                jpg_bytes = jpg_buf.getvalue()
                if len(jpg_bytes) < baseline * _JPEG_MIN_SAVINGS_RATIO:
                    best_data, best_type = jpg_bytes, "image/jpeg"
            if best_data is data:
                return data, media_type, width, height, ""
            note = f"已为传输优化：{width}x{height}（{len(data)} 字节）→ {out_w}x{out_h}（{len(best_data)} 字节，{best_type}），原图未改动"
            return best_data, best_type, out_w, out_h, note
        finally:
            for derived in owned_images:
                try:
                    derived.close()
                except Exception:
                    pass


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
            from ..safe_paths import open_verified_read
            path = self.path(args["path"])
            with open_verified_read(path, self.sandbox, tool="read_image", check_secret=True) as handle:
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
            wire_data, wire_type, wire_w, wire_h, resize_note = _prepare_wire_image(
                data, media_type, width, height, truncated=truncated,
            )
            payload = ImageBlock(wire_type, base64.b64encode(wire_data).decode("ascii"), path.name)
            notes = []
            if resize_note:
                notes.append(resize_note)
            if truncated:
                notes.append("画面可能不完整（数据流存在缺损，已按宽松模式解码）")
            if dark_ratio >= 0.98:
                notes.append(f"该图约 {int(round(dark_ratio * 100))}% 为纯黑/极暗像素（如非深色主题/夜景，请核对是否渲染完整）")
            note = ("；" + "；".join(notes)) if notes else ""
            return Result(f"已读取图片 {path.name}（{wire_type}，{wire_w}x{wire_h}，{len(wire_data)} 字节）{note}", image=payload)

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
