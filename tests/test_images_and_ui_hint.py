"""Regression tests for conservative image compression and UI reminder scoping."""
from __future__ import annotations

import asyncio
from io import BytesIO
import random

from PIL import Image

from codepulse.tool.images import ReadImage
from codepulse.ui_quality import workflow_reminder


def _save_bytes(image: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = BytesIO()
    image.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _noisy_rgb(width: int, height: int) -> Image.Image:
    rng = random.Random(42)
    pixels = bytes(rng.getrandbits(8) for _ in range(width * height * 3))
    return Image.frombytes("RGB", (width, height), pixels)


def _screenshot_like_rgb(width: int, height: int) -> Image.Image:
    # Smooth UI frame + textured central region (~1-2 MiB PNG, realistic 2K+ capture).
    img = Image.new("RGB", (width, height), (24, 30, 44))
    patch_w, patch_h = width // 2, height // 2
    img.paste(_noisy_rgb(patch_w, patch_h), (width // 4, height // 4))
    return img


def test_read_image_keeps_small_png_and_original_disk_file_intact(tmp_path):
    small = _save_bytes(Image.new("RGB", (400, 300), (20, 90, 180)), "PNG")
    path = tmp_path / "chart.png"
    path.write_bytes(small)
    result = asyncio.run(ReadImage(tmp_path).execute({"path": str(path)}))
    assert not result.is_error and result.image is not None
    import base64
    assert base64.b64decode(result.image.data) == small
    assert result.image.media_type == "image/png"
    assert "已为传输优化" not in result.content


def test_read_image_downscales_and_compresses_huge_opaque_png_only_in_memory(tmp_path, monkeypatch):
    import base64

    monkeypatch.delenv("CODEPULSE_IMAGE_MAX_SIDE", raising=False)
    large = _save_bytes(_noisy_rgb(1200, 900), "PNG")
    assert len(large) > 512 * 1024
    path = tmp_path / "huge.png"
    path.write_bytes(large)

    huge_dim = _save_bytes(_screenshot_like_rgb(2200, 1650), "PNG")
    assert len(huge_dim) < 5 * 1024 * 1024
    dim_path = tmp_path / "huge_dim.png"
    dim_path.write_bytes(huge_dim)

    tool = ReadImage(tmp_path)
    res_big = asyncio.run(tool.execute({"path": str(path)}))
    res_dim = asyncio.run(tool.execute({"path": str(dim_path)}))
    assert not res_big.is_error and res_big.image is not None
    assert not res_dim.is_error and res_dim.image is not None
    assert len(base64.b64decode(res_big.image.data)) < len(large) * 0.70
    assert res_big.image.media_type == "image/jpeg"
    assert "已为传输优化" in res_big.content
    assert path.read_bytes() == large  # Original file on disk never modified.

    decoded = Image.open(BytesIO(base64.b64decode(res_dim.image.data)))
    assert max(decoded.size) <= 1920
    assert dim_path.read_bytes() == huge_dim

    monkeypatch.setenv("CODEPULSE_IMAGE_MAX_SIDE", "0")
    res_off = asyncio.run(tool.execute({"path": str(path)}))
    assert base64.b64decode(res_off.image.data) == large


def test_read_image_preserves_alpha_as_png_and_skips_animated_gif(tmp_path):
    import base64

    rgba = _screenshot_like_rgb(2000, 1200).convert("RGBA")
    rgba.putpixel((0, 0), (255, 0, 0, 128))
    alpha_bytes = _save_bytes(rgba, "PNG")
    assert len(alpha_bytes) < 5 * 1024 * 1024
    alpha_path = tmp_path / "alpha.png"
    alpha_path.write_bytes(alpha_bytes)
    res_alpha = asyncio.run(ReadImage(tmp_path).execute({"path": str(alpha_path)}))
    assert not res_alpha.is_error and res_alpha.image is not None
    assert res_alpha.image.media_type == "image/png"
    assert max(Image.open(BytesIO(base64.b64decode(res_alpha.image.data))).size) <= 1920

    f1 = Image.new("RGB", (64, 64), (255, 0, 0))
    f2 = Image.new("RGB", (64, 64), (0, 0, 255))
    gif_buf = BytesIO()
    f1.save(gif_buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    gif_bytes = gif_buf.getvalue()
    gif_path = tmp_path / "anim.gif"
    gif_path.write_bytes(gif_bytes)
    res_gif = asyncio.run(ReadImage(tmp_path).execute({"path": str(gif_path)}))
    assert base64.b64decode(res_gif.image.data) == gif_bytes


def test_workflow_reminder_app_python_note_and_figure_plan_dedup():
    fig = workflow_reminder(figure=True, game=False)
    assert "验收命令：python -m codepulse.ui_test" in fig
    assert "应用 Python" in fig
    assert "计划格式：" not in fig
    assert "【2D 角色/插画造型要点】" in fig

    game = workflow_reminder(figure=False, game=True)
    assert "验收命令：python -m codepulse.ui_test" in game
    assert "应用 Python" in game
    assert "计划格式：" in game
