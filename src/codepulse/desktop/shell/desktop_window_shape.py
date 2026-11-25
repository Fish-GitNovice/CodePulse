"""Shared antialiased outer corners for the window and its startup renderer."""
from functools import lru_cache
from math import ceil, floor

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath

WINDOW_RADIUS = 8
MAIN_PANEL_RADIUS = 12
MAIN_PANEL_MARGIN = 8
ANIMATION_BORDER_COLOR = "#536780"
# 描边宽度（物理像素）。2026-11-21 对齐参考窗口（Windows 11 原生 1px 细边线）
# 回到 1.0；所有画窗口外框的地方（主窗描边层、启动动画、主题切换揭示层）都取
# 这一个值，否则圆扫过窗口时描边会忽粗忽细。
WINDOW_BORDER_THICKNESS = 1.0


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


def clear_window_corners(painter, bounds, radius=WINDOW_RADIUS, *, bleed=.5, inset=0.0,
                         hole=None):
    """Erase only the exterior, after edge-to-edge children have painted.

    A widget region is a binary mask and leaves stair-stepped corners. Clearing
    with an antialiased path retains fractional alpha at the native edge.

    `bleed` decides where that erased edge sits against the window rect:

    * `0.5` — the arc is pushed half a pixel outwards. Right for surfaces whose
      own paint is the outermost ink (an unframed background surface):
      the extra half pixel keeps the corner from losing coverage at fractional
      DPI, and there is no frame stroke to line up with.
    * `0` — the arc sits on the rect itself, i.e. exactly on the outer edge of
      the frame stroke that `paint_window_edge` fills along that same rect.
      Right for the window frame: a bled arc leaves the fill underneath (the
      close button's danger-red hover block, say) sticking out past the stroke
      as a second, brighter rim one pixel wide — the corner then reads as a
      double line instead of one round edge.

    `inset` pulls the erased shape inside the rect as well. 窗口外框只探半个物理
    像素（`0.5 / scale`，见 `paint_window_frame`）；再深就会在圆弧上留下一条
    擦掉又没人补的半透明带，再浅则描边环外侧会和填色混色。
    """
    if radius <= 0:
        return
    painter.save()
    painter.translate(bounds.topLeft())
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setOpacity(1.0)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    outside = _outside_corners(bounds.width(), bounds.height(), radius, inset - bleed)
    if hole is not None:
        # 悬停中的关闭钮自己就是那条边：它底下的填色不能被擦掉，描边也不该
        # 压在它上面，否则圆弧处会再出现一道红线。只保留**窗口轮廓以内**的
        # 那一块——弧线外侧仍要擦成透明，否则直角会留一个深色尖角。
        keep = QPainterPath()
        keep.addRect(QRectF(hole).translated(-bounds.topLeft()))
        inside = QPainterPath()
        # 与描边环外沿（`window_edge_path` 的 `outer`）严格重合，不能再外扩半逻辑像素，
        # 否则关闭钮悬停时右上角圆弧会比常态向外多露出一圈。
        inside.addRoundedRect(QRectF(0, 0, bounds.width(), bounds.height()),
                              radius, radius)
        outside = outside.subtracted(keep.intersected(inside))
    painter.fillPath(outside, Qt.GlobalColor.transparent)
    painter.restore()


def window_edge_path(bounds, radius=WINDOW_RADIUS, thickness=WINDOW_BORDER_THICKNESS,
                     ratio=1.0, hole=None):
    """窗口描边要填的那一圈：外沿就是窗口轮廓本身，厚度整 `thickness` 格物理像素。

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
    ring = outer.subtracted(inner)
    if hole is not None:
        keep = QPainterPath()
        keep.addRect(QRectF(hole))
        ring = ring.subtracted(keep)
    return ring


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


def snap_frame(bounds, ratio: float = 1.0) -> QRectF:
    """把窗口轮廓吸到设备像素边界上，四条边一律**向外**取整。

    窗口尺寸是逻辑像素，150% 屏上 `height=61` 就是 91.5 个物理像素：轮廓落在
    半格上，1 物理像素宽的描边环和 `clear_window_corners` 的擦除带就各自被劈成
    两行、各占一半覆盖率。两遍抗锯齿不互相抵消——擦除带没擦干净的半行白底
    渗进环里，底边于是读成"两格、α≈0.75、颜色被壁纸稀释"的灰带，圆角处环
    还会断成一截一截的白洞（2026-11-16 用户两张截图）。

    向外取整（而不是向内）有两个原因：向内会让窗口缩水最多一格、边缘留一条
    透明的缝；向外最多多半格，肉眼看不出，而环正好整格压在轮廓最外那一格上。
    """
    ratio = ratio or 1.0
    left = floor(bounds.left() * ratio) / ratio
    top = floor(bounds.top() * ratio) / ratio
    right = ceil(bounds.right() * ratio) / ratio
    bottom = ceil(bounds.bottom() * ratio) / ratio
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top))


def _align_hole_to_frame(hole, bounds: QRectF, frame: QRectF):
    """Extend outer edges of `hole` to `frame` so odd logical sizes leave no 0.5px border sliver."""
    if hole is None:
        return None
    rect = QRectF(hole)
    if rect.left() <= bounds.left() + 1.0:
        rect.setLeft(frame.left())
    if rect.top() <= bounds.top() + 1.0:
        rect.setTop(frame.top())
    if rect.right() >= bounds.right() - 1.0:
        rect.setRight(frame.right())
    if rect.bottom() >= bounds.bottom() - 1.0:
        rect.setBottom(frame.bottom())
    return rect


def paint_window_edge(painter, bounds, radius=WINDOW_RADIUS, color=None,
                      *, thickness=WINDOW_BORDER_THICKNESS, ratio=None, hole=None) -> None:
    """画窗口那一条边：外沿压在轮廓上，圆角处也只剩这一条线。

    轮廓先吸到设备像素边界（`snap_frame`），否则半格上的轮廓会把这条整格宽的
    环劈成两行灰度。
    """
    if radius <= 0 or color is None:
        return
    scale = ratio or painter_scale(painter)
    bounds_rect = QRectF(bounds)
    frame = snap_frame(bounds_rect, scale)
    aligned_hole = _align_hole_to_frame(hole, bounds_rect, frame)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.fillPath(window_edge_path(frame, radius, thickness, scale, aligned_hole), color)
    painter.restore()


def paint_window_frame(painter, bounds, radius=WINDOW_RADIUS, color=None, *, ratio=None,
                       thickness=WINDOW_BORDER_THICKNESS, hole=None):
    """Trim the backing surface and fill the same physical-pixel frame ring.

    擦除带和描边环必须落在**同一条**吸附后的网格上：只吸环不吸擦除带，擦除
    边界还压在半个像素上，白底照样从那一格里透上来。

    擦除带只准探进轮廓**半个物理像素**（`inset = 0.5 / scale`），正好盖住描边
    环的外半边：

    * 探得更多（以前是整一个物理像素）会把环的内半边也擦掉，而那一半没有任何
      东西补回来——擦除和描边两条抗锯齿边界落在同一处，像素透明度只能到
      `r + (1-e)(1-r)`（实测 α≈0.78，弧线上 2–3 个物理像素宽）。屏幕上的表现
      是圆角内侧一圈发虚的"脏边"；更糟的是它能透出背后的东西：主题切换的揭示
      层盖的是**旧帧位图**，这张位图在四个角上就带着那条半透明带，新主题的填色
      立刻从带里渗上来——"圆还没扫到，四个角先变了颜色"（2026-11-20 用户录屏）。
    * 一点不探（`inset = 0`）又会让描边环外侧那半个像素和底下的填色混色：关闭钮
      的红块会把窗口最外一格染成粉色，圆角读成"红 → 线 → 红"的双边（2026-11-05
      截图）。

    半个像素两头都占：环的内半边压在没被擦的填色上（墨是不透明的，背后的东西
    透不上来），外半边的填色被擦掉（最外那一格只剩描边本身）。
    """
    scale = ratio or painter_scale(painter)
    bounds_rect = QRectF(bounds)
    frame = snap_frame(bounds_rect, scale)
    aligned_hole = _align_hole_to_frame(hole, bounds_rect, frame)
    painter.save()
    painter.setOpacity(1.0)
    clear_window_corners(painter, frame, radius, bleed=0.0, inset=0.5 / scale, hole=aligned_hole)
    paint_window_edge(painter, frame, radius, color, ratio=scale, thickness=thickness, hole=aligned_hole)
    painter.restore()


def snap_inside_frame(bounds, ratio: float = 1.0) -> QRectF:
    """Snap a child frame strictly inside `bounds` on physical device pixels."""
    ratio = ratio or 1.0
    left = ceil(bounds.left() * ratio) / ratio
    top = ceil(bounds.top() * ratio) / ratio
    right = floor(bounds.right() * ratio) / ratio
    bottom = floor(bounds.bottom() * ratio) / ratio
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top))


def inset_outside_corners(bounds, radius=MAIN_PANEL_RADIUS, *, ratio: float = 1.0) -> QPainterPath:
    """Exterior area outside the inset rounded card (pulled in half a physical pixel)."""
    frame = snap_inside_frame(QRectF(bounds), ratio)
    half = 0.5 / (ratio or 1.0)
    inner = frame.adjusted(half, half, -half, -half)
    r = max(0.0, min(radius, frame.width() / 2, frame.height() / 2) - half)
    outer = QPainterPath()
    outer.addRect(snap_frame(QRectF(bounds), ratio))
    rounded = QPainterPath()
    rounded.addRoundedRect(inner, r, r)
    return outer.subtracted(rounded)


def paint_inset_frame(painter, bounds, radius=MAIN_PANEL_RADIUS, border_color=None,
                      *, outer_fill=None, thickness=WINDOW_BORDER_THICKNESS, ratio=None):
    """Fill exterior corner cutouts (optional) and stroke the 1px rounded card border."""
    scale = ratio or painter_scale(painter)
    bounds_rect = QRectF(bounds)
    frame = snap_inside_frame(bounds_rect, scale)
    r = min(float(radius), frame.width() / 2, frame.height() / 2)
    if r <= 0:
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    if outer_fill is not None:
        painter.fillPath(inset_outside_corners(bounds_rect, r, ratio=scale), outer_fill)
    if border_color is not None:
        painter.fillPath(window_edge_path(frame, r, thickness, scale), border_color)
    painter.restore()


def snap_device_rect(painter, bounds) -> tuple[QRectF, float]:
    """Snap `bounds` strictly inside itself on backing-store device pixels."""
    dt = painter.deviceTransform()
    scale = float(dt.m11()) or painter_scale(painter)
    dx, dy = float(dt.dx()), float(dt.dy())
    frame = QRectF(bounds)
    left = (ceil(dx + frame.left() * scale - 1e-6) - dx) / scale
    top = (ceil(dy + frame.top() * scale - 1e-6) - dy) / scale
    right = (floor(dx + frame.right() * scale + 1e-6) - dx) / scale
    bottom = (floor(dy + frame.bottom() * scale + 1e-6) - dy) / scale
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top)), scale


def paint_crisp_card(painter, bounds, radius, *, fill=None, border=None,
                     thickness=WINDOW_BORDER_THICKNESS) -> None:
    """Paint a filled rounded card with a crisp device-pixel-aligned edge ring."""
    frame, scale = snap_device_rect(painter, bounds)
    r = min(float(radius), frame.width() / 2, frame.height() / 2)
    if r <= 0 or frame.isEmpty():
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    if fill is not None:
        half = 0.5 / scale if border is not None else 0.0
        inner_r = max(0.0, r - half)
        painter.setBrush(fill)
        painter.drawRoundedRect(frame.adjusted(half, half, -half, -half), inner_r, inner_r)
    if border is not None:
        painter.fillPath(window_edge_path(frame, r, thickness, scale), border)
    painter.restore()
