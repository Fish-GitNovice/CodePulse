"""生成 CodePulse 桌面客户端图标（.ico），供快捷方式与任务栏使用。

「双弧同心 · 智核（Counter-Arc Monogram）」极简奢雅设计：
  · 精雕天鹅绒黑曜石圆角方砖，配顶部柔光漫反射、中央微光与 1px 上亮下敛内倒角高光
  · 居中压印纯几何双弧同心徽标（外弧珠光白 / 内弧熏铂金 / 中心脉冲光点）
  · 每个尺寸（16~256px）独立矢量渲染并打包为多帧 ICO
"""
from __future__ import annotations

from pathlib import Path
import sys

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer


PROJECT = Path(__file__).resolve().parents[1]
MARK = PROJECT / "src" / "codepulse" / "assets" / "brand-mark.svg"
OUT = PROJECT / "src" / "codepulse" / "assets" / "codepulse.ico"

GRAD_TOP = QColor(0x1C, 0x1C, 0x21)
GRAD_MID = QColor(0x0E, 0x0E, 0x12)
GRAD_BOTTOM = QColor(0x06, 0x06, 0x08)


def _render_mark(size: float, *, shadow: bool = False) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(MARK.read_bytes()))
    px = max(1, round(size))
    layer = QPixmap(px, px)
    layer.fill(Qt.GlobalColor.transparent)

    lp = QPainter(layer)
    lp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    lp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(lp, QRectF(0, 0, px, px))
    if shadow:
        lp.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        lp.fillRect(layer.rect(), QColor(0, 0, 0, 125))
    lp.end()
    return layer


def render_base(size: int) -> QPixmap:
    """黑曜石精雕圆角方砖 + 左上统一柔光 + 切光棱方徽标。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    inset = size * 0.042
    radius = size * 0.235
    rect = QRectF(inset, inset, size - inset * 2, size - inset * 2)
    center = rect.center()

    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)

    # 1. 天鹅绒黑曜石底板渐变
    bg = QLinearGradient(rect.topLeft(), rect.bottomRight())
    bg.setColorAt(0.0, GRAD_TOP)
    bg.setColorAt(0.55, GRAD_MID)
    bg.setColorAt(1.0, GRAD_BOTTOM)
    p.fillPath(path, bg)

    # 2. 左上柔光漫反射 + 极克制背景托光（与立方体左上主光源统一）
    p.save()
    p.setClipPath(path)
    sheen = QRadialGradient(
        QPointF(rect.left() + rect.width() * 0.24, rect.top() + rect.height() * 0.14),
        rect.width() * 0.86,
    )
    sheen.setColorAt(0.0, QColor(255, 255, 255, 28))
    sheen.setColorAt(0.50, QColor(255, 255, 255, 7))
    sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillRect(rect, sheen)

    core_glow = QRadialGradient(center, rect.width() * 0.36)
    core_glow.setColorAt(0.0, QColor(255, 255, 255, 14))
    core_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillRect(rect, core_glow)
    p.restore()

    # 3. 1px 精密左上受光内倒角高光
    stroke_w = max(1.0, size * 0.013)
    inner_rect = rect.adjusted(stroke_w * 0.5, stroke_w * 0.5, -stroke_w * 0.5, -stroke_w * 0.5)
    inner_path = QPainterPath()
    inner_path.addRoundedRect(
        inner_rect, max(1.0, radius - stroke_w * 0.5), max(1.0, radius - stroke_w * 0.5),
    )
    rim = QLinearGradient(inner_rect.topLeft(), inner_rect.bottomRight())
    rim.setColorAt(0.0, QColor(255, 255, 255, 72))
    rim.setColorAt(0.38, QColor(255, 255, 255, 18))
    rim.setColorAt(1.0, QColor(255, 255, 255, 14))
    p.setPen(QPen(rim, stroke_w))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(inner_path)

    # 4. 居中精雕切光棱方徽标
    mark_size = size * 0.74
    mx = (size - mark_size) / 2.0
    my = (size - mark_size) / 2.0
    if size >= 48:
        shadow = _render_mark(mark_size, shadow=True)
        p.drawPixmap(QRectF(mx, my + size * 0.018, mark_size, mark_size), shadow, QRectF(shadow.rect()))
    mark = _render_mark(mark_size)
    p.drawPixmap(QRectF(mx, my, mark_size, mark_size), mark, QRectF(mark.rect()))

    p.end()
    return pm


def main() -> int:
    QGuiApplication.instance() or QGuiApplication(sys.argv[:1])

    sizes = [16, 24, 32, 48, 64, 128, 256]
    pms = [render_base(s) for s in sizes]

    try:
        from PIL import Image
        frames = []
        for pm_ in pms:
            im = pm_.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            w, h = im.width(), im.height()
            buf = im.constBits().tobytes()
            frames.append(Image.frombytes("RGBA", (w, h), buf, "raw", "RGBA"))

        frames[-1].save(
            OUT,
            format="ICO",
            append_images=frames[:-1],
            sizes=[(s, s) for s in sizes],
        )
        print(f"图标已生成（独立多尺寸矢量帧）：{OUT}  {OUT.stat().st_size} bytes")
    except ImportError:
        ok = pms[-1].save(str(OUT), "ICO")
        print(f"Pillow 未安装，Qt 写出 256px 单尺寸：{OUT}  ok={ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
