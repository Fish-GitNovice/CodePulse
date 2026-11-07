"""Shared antialiased outer corners for the window and its startup renderer."""
from functools import lru_cache

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath

WINDOW_RADIUS = 8
ANIMATION_BORDER_COLOR = "#536780"


@lru_cache(maxsize=32)
def _outside_corners(width, height, radius, offset):
    """`bounds` 之外那一块，扣掉按 `offset` 内缩/外扩过的圆角形状。

    `offset` 为正 = 形状向内缩（连边框那一格一起擦掉），为负 = 向外扩。
    """
    bounds = QRectF(0, 0, width, height)
    outside = QPainterPath()
    outside.addRect(bounds)
    rounded = QPainterPath()
    shape = bounds.adjusted(offset, offset, -offset, -offset)
    r = max(0.0, radius - offset)
    rounded.addRoundedRect(shape, r, r)
    return outside.subtracted(rounded)


def clear_window_corners(painter, bounds, radius=WINDOW_RADIUS, *, bleed=.5, inset=0.0):
    """Erase only the exterior, after edge-to-edge children have painted.

    A widget region is a binary mask and leaves stair-stepped corners. Clearing
    with an antialiased path retains fractional alpha at the native edge.

    `bleed` decides where that erased edge sits against the window rect:

    * `0.5` — the arc is pushed half a pixel outwards. Right for surfaces whose
      own paint is the outermost ink (an unframed background surface):
      the extra half pixel keeps the corner from losing coverage at fractional
      DPI, and there is no frame stroke to line up with.
    * `0` — the arc sits on the rect itself, i.e. exactly on the outer edge of
      the 1px frame stroke that `paint_window_edge` fills along that same rect.
      Right for the window frame: a bled arc leaves the fill underneath (the
      close button's danger-red hover block, say) sticking out past the stroke
      as a second, brighter rim one pixel wide — the corner then reads as a
      double line instead of one round edge.

    `inset` pulls the erased shape inside the rect as well. The window frame
    asks for one physical pixel: the border ring is 1px thick, and a 1px ring
    on a 45° arc only covers about half of each pixel it crosses, so whatever
    sits underneath it tints the line (the red hover block turned the frame
    edge muddy pink). Erasing the ring's band first lets the ring blend with
    the desktop instead of with the fill.
    """
    if radius <= 0:
        return
    painter.save()
    painter.translate(bounds.topLeft())
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setOpacity(1.0)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    painter.fillPath(_outside_corners(bounds.width(), bounds.height(), radius, inset - bleed),
                     Qt.GlobalColor.transparent)
    painter.restore()


def window_edge_path(bounds, radius=WINDOW_RADIUS, thickness=1.0, ratio=1.0):
    """窗口描边要填的那一圈：外沿就是窗口轮廓本身，厚度整一格物理像素。

    `QPen` 画 1 像素的弧线在圆角处根本落不在形状边界上（实测 1.5 倍缩放下
    弧顶比理想轮廓偏内半个多像素），于是弧线外侧总剩一道"形状填色的亮边"。
    沿着轮廓**填**一圈环，外沿与窗口轮廓严格重合，就没有这道多余的一像素。
    """
    frame = QRectF(bounds)
    unit = 1.0 / (ratio or 1.0) * thickness
    outer = QPainterPath()
    outer.addRoundedRect(frame, radius, radius)
    inner = QPainterPath()
    inner.addRoundedRect(frame.adjusted(unit, unit, -unit, -unit),
                         max(0.0, radius - unit), max(0.0, radius - unit))
    return outer.subtracted(inner)


def painter_scale(painter) -> float:
    """逻辑像素 → 设备像素的倍率（画笔变换 × 设备 DPR）。

    离屏 `grab()` 得到的这两项常常只有一个是对的：控件绘制时变换矩阵是
    1.0、DPR 在设备上；手搓的 `painter.scale()` 又反过来。乘起来两种情况
    都对得上。仍然拿不准时由调用方传入控件自己的 `devicePixelRatioF()`。
    """
    try:
        return (float(painter.transform().m11()) *
                (float(painter.device().devicePixelRatioF()) or 1.0)) or 1.0
    except RuntimeError:            # 画笔已 end()
        return 1.0


def paint_window_edge(painter, bounds, radius=WINDOW_RADIUS, color=None,
                      *, thickness=1.0, ratio=None) -> None:
    """画窗口那一条边：外沿压在轮廓上，圆角处也只剩这一条线。"""
    if radius <= 0 or color is None:
        return
    scale = ratio or painter_scale(painter)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.fillPath(window_edge_path(bounds, radius, thickness, scale), color)
    painter.restore()


def paint_window_frame(painter, bounds, radius=WINDOW_RADIUS, color=None, *, ratio=None):
    """Trim the backing surface and fill the same physical-pixel frame ring."""
    scale = ratio or painter_scale(painter)
    painter.save()
    painter.setOpacity(1.0)
    clear_window_corners(painter, bounds, radius, bleed=0.0, inset=1.0 / scale)
    paint_window_edge(painter, bounds, radius, color, ratio=scale)
    painter.restore()
