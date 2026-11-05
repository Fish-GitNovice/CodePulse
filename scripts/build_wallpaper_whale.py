"""生成内置壁纸「蓝色大肥鱼」（TAKO 优化版）。

参考 ``Fish-under-sea/dsh-wallpaper-engine`` 的吉祥物与
``LeeRolling/dsh-chat-wallpaper`` 的过渡设置，这里做一张**程序化**的成品壁纸：
深蓝夜海 + 大肥鱼剪影 + 上浮气泡 + 颗粒。纯矢量绘制，所以任何分辨率都能重出，
换配色只要改这里。

Usage:
    .venv/Scripts/python.exe scripts/build_wallpaper_whale.py
    .venv/Scripts/python.exe scripts/build_wallpaper_whale.py --width 3840 --height 2400

产物：``src/codepulse/assets/wallpapers/blue-whale.png``（默认 2560×1600）。

设计约束（都是为了"不挡字"）：

* 整体亮度压在 18% 以下：正文是浅色字，壁纸太亮就没法读了；
* 鱼身只用比底色亮一档的蓝，不描边、不加高光——它得"沉"在背景里；
* 气泡透明度 < 0.10，颗粒 < 0.06；
* 左侧三分之一留空（阅读列在这里），主体压在右下。
"""
from __future__ import annotations

import argparse
import math
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor, QImage, QLinearGradient, QPainter, QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

WHALE_SVG = ROOT / "src" / "codepulse" / "assets" / "model-logos" / "deepseek.svg"
OUT = ROOT / "src" / "codepulse" / "assets" / "wallpapers" / "blue-whale.png"

# 夜海底色：上方偏靛、下方近墨，中间一束从右下打上来的冷光。
TOP = "#101a3d"
MID = "#0c1430"
BOTTOM = "#070b1c"
GLOW = "#2a4fd0"
WHALE_TOP = "#3f5fd8"
WHALE_BOTTOM = "#22357a"


def _whale_tinted(renderer: QSvgRenderer, pixels: int) -> QImage:
    """把鲸鱼字形渲成渐变蓝的位图（CompositionMode_SourceIn 着色）。"""
    image = QImage(pixels, pixels, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, pixels, pixels))
    gradient = QLinearGradient(0, 0, 0, pixels)
    gradient.setColorAt(0.0, QColor(WHALE_TOP))
    gradient.setColorAt(1.0, QColor(WHALE_BOTTOM))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(image.rect(), gradient)
    painter.end()
    return image


def build(width: int, height: int, seed: int = 20261104) -> QImage:
    rng = random.Random(seed)
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    # ---- 底色 ----------------------------------------------------------
    base = QLinearGradient(0, 0, 0, height)
    base.setColorAt(0.0, QColor(TOP))
    base.setColorAt(0.55, QColor(MID))
    base.setColorAt(1.0, QColor(BOTTOM))
    painter.fillRect(image.rect(), base)

    # ---- 右下角的冷光 ------------------------------------------------
    glow = QRadialGradient(QPointF(width * 0.68, height * 0.62), max(width, height) * 0.52)
    glow.setColorAt(0.0, QColor(42, 79, 208, 96))
    glow.setColorAt(0.55, QColor(42, 79, 208, 30))
    glow.setColorAt(1.0, QColor(42, 79, 208, 0))
    painter.fillRect(image.rect(), glow)

    # ---- 远景：两条更暗、更小的鱼，制造纵深 ---------------------------
    renderer = QSvgRenderer(str(WHALE_SVG))
    if renderer.isValid():
        far = _whale_tinted(renderer, 512)
        for scale, cx, cy, alpha in (
            (0.30, 0.88, 0.18, 0.16),
            (0.20, 0.20, 0.86, 0.12),
        ):
            side = width * scale
            painter.setOpacity(alpha)
            painter.drawImage(QRectF(cx * width - side / 2, cy * height - side / 2, side, side), far)
        painter.setOpacity(1.0)

        # ---- 主体：右下大肥鱼 -----------------------------------------
        side = width * 0.62
        near = _whale_tinted(renderer, 1024)
        painter.setOpacity(0.92)
        painter.drawImage(QRectF(width * 0.66 - side / 2, height * 0.60 - side / 2, side, side), near)
        painter.setOpacity(1.0)

    # ---- 气泡：从右下往上浮 -------------------------------------------
    painter.setPen(Qt.PenStyle.NoPen)
    for _ in range(58):
        x = rng.uniform(width * 0.34, width * 0.98)
        y = rng.uniform(height * 0.10, height * 0.98)
        r = rng.uniform(width * 0.0016, width * 0.0075)
        alpha = rng.uniform(0.03, 0.10)
        # 越靠上越淡：气泡升到顶部就散了
        alpha *= max(0.15, y / height)
        painter.setBrush(QColor(150, 190, 255, int(255 * alpha)))
        painter.drawEllipse(QPointF(x, y), r, r)

    # ---- 顶部与左侧压暗：阅读列在左，正文是浅色字 ----------------------
    shade = QLinearGradient(0, 0, width, 0)
    shade.setColorAt(0.0, QColor(4, 7, 18, 150))
    shade.setColorAt(0.42, QColor(4, 7, 18, 60))
    shade.setColorAt(1.0, QColor(4, 7, 18, 0))
    painter.fillRect(image.rect(), shade)
    top_shade = QLinearGradient(0, 0, 0, height * 0.28)
    top_shade.setColorAt(0.0, QColor(4, 7, 18, 170))
    top_shade.setColorAt(1.0, QColor(4, 7, 18, 0))
    painter.fillRect(QRectF(0, 0, width, height * 0.28), top_shade)

    # ---- 颗粒 ----------------------------------------------------------
    painter.setOpacity(0.055)
    for y in range(0, height, 3):
        for x in range(0, width, 3):
            v = rng.randint(0, 255)
            painter.setPen(QColor(v, v, v, 26))
            painter.drawPoint(x, y)
    painter.setOpacity(1.0)
    painter.end()
    return image


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--width", type=int, default=2560)
    parser.add_argument("--height", type=int, default=1600)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    QApplication.instance() or QApplication([])
    image = build(args.width, args.height)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(args.out))
    size = args.out.stat().st_size
    print(f"[ok] {args.out}  {args.width}x{args.height}  {size/1024:.0f} KB", flush=True)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
