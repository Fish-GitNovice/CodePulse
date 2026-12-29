"""Shared antialiased outer corners and startup window geometry primitives."""
from __future__ import annotations

from functools import lru_cache
from math import ceil, floor

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPainterPath

from codepulse.desktop.theme.desktop_ui import snap_frame

WINDOW_RADIUS = 8
MAIN_PANEL_RADIUS = 12
MAIN_PANEL_MARGIN = 8
ANIMATION_BORDER_COLOR = "#536780"
WINDOW_BORDER_THICKNESS = 1.0
# 窗口外框描边厚度（逻辑像素）：按当前设备像素比四舍五入为整数物理像素
# （100%/125% -> 1px，150%/175%/200% -> 2px），保证高分屏下有稳定存在感且无半像素发虚。
WINDOW_FRAME_LOGICAL_THICKNESS = 1.0


def window_frame_thickness(ratio: float = 1.0,
                           logical_thickness: float = WINDOW_FRAME_LOGICAL_THICKNESS) -> float:
    """Return the snapped integer device-pixel thickness for the outer window border."""
    scale = ratio or 1.0
    return float(max(1, int(floor(logical_thickness * scale + 0.5))))


@lru_cache(maxsize=32)
def _outside_corners(width, height, radius, offset):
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
    """Erase only the exterior, after edge-to-edge children have painted."""
    if radius <= 0:
        return
    painter.save()
    painter.translate(bounds.topLeft())
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setOpacity(1.0)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    outside = _outside_corners(bounds.width(), bounds.height(), radius, inset - bleed)
    if hole is not None:
        keep = QPainterPath()
        keep.addRect(QRectF(hole).translated(-bounds.topLeft()))
        inside = QPainterPath()
        inside.addRoundedRect(QRectF(0, 0, bounds.width(), bounds.height()),
                              radius, radius)
        outside = outside.subtracted(keep.intersected(inside))
    painter.fillPath(outside, Qt.GlobalColor.transparent)
    painter.restore()


def window_edge_path(bounds, radius=WINDOW_RADIUS, thickness=WINDOW_BORDER_THICKNESS,
                     ratio=1.0, hole=None):
    """Return the exact physical-pixel border ring path along the window contour."""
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
    try:
        return (float(painter.transform().m11()) *
                (float(painter.device().devicePixelRatioF()) or 1.0)) or 1.0
    except RuntimeError:
        return 1.0


def _align_hole_to_frame(hole, bounds: QRectF, frame: QRectF):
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
                      *, thickness=None, ratio=None, hole=None) -> None:
    if radius <= 0 or color is None:
        return
    scale = ratio or painter_scale(painter)
    px = window_frame_thickness(scale) if thickness is None else thickness
    bounds_rect = QRectF(bounds)
    frame = snap_frame(bounds_rect, scale)
    aligned_hole = _align_hole_to_frame(hole, bounds_rect, frame)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.fillPath(window_edge_path(frame, radius, px, scale, aligned_hole), color)
    painter.restore()


def paint_window_frame(painter, bounds, radius=WINDOW_RADIUS, color=None, *, ratio=None,
                       thickness=None, hole=None):
    scale = ratio or painter_scale(painter)
    px = window_frame_thickness(scale) if thickness is None else thickness
    bounds_rect = QRectF(bounds)
    frame = snap_frame(bounds_rect, scale)
    aligned_hole = _align_hole_to_frame(hole, bounds_rect, frame)
    painter.save()
    painter.setOpacity(1.0)
    clear_window_corners(painter, frame, radius, bleed=0.0, inset=0.5 / scale, hole=aligned_hole)
    paint_window_edge(painter, frame, radius, color, ratio=scale, thickness=px, hole=aligned_hole)
    painter.restore()


def snap_inside_frame(bounds, ratio: float = 1.0) -> QRectF:
    ratio = ratio or 1.0
    left = ceil(bounds.left() * ratio) / ratio
    top = ceil(bounds.top() * ratio) / ratio
    right = floor(bounds.right() * ratio) / ratio
    bottom = floor(bounds.bottom() * ratio) / ratio
    return QRectF(left, top, max(0.0, right - left), max(0.0, bottom - top))


def inset_outside_corners(bounds, radius=MAIN_PANEL_RADIUS, *, ratio: float = 1.0) -> QPainterPath:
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


def paint_bevel_card(
    painter,
    bounds,
    radius,
    *,
    fill=None,
    border=None,
    top_highlight=None,
    shadow_bottom=None,
    shadow_ambient=None,
    clip_bounds=None,
    thickness: float = 1.0,
) -> None:
    """绘制带顶边高光月牙与微弱外投影的浮起圆角按钮/卡片。

    外轮廓先按设备像素网格对齐（`snap_device_rect`），再由内向外叠出三层材质：
    1. 若 `clip_bounds` 外缘有留白，先在留白范围内铺贴边环境影与底缘微投影；
    2. 铺主体面色与 `thickness` 逻辑像素宽的周身细描边；
    3. 以 `outer - outer.translated(0, thickness)` 裁出顶边高光月牙，高光沿顶部
       直线与上方左右圆角平滑收细到侧边，不会渗入左右直边或底边。
    """
    frame, scale = snap_device_rect(painter, bounds)
    r = min(float(radius), frame.width() / 2.0, frame.height() / 2.0)
    if r <= 0.0 or frame.isEmpty():
        return
    unit = max(1.0 / scale, float(thickness))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)

    outer = QPainterPath()
    outer.addRoundedRect(frame, r, r)

    if clip_bounds is not None and (shadow_bottom is not None or shadow_ambient is not None):
        clip_r = QRectF(clip_bounds)
        avail_bottom = max(0.0, clip_r.bottom() - frame.bottom())
        avail_side = max(0.0, min(frame.left() - clip_r.left(), clip_r.right() - frame.right()))
        avail_top = max(0.0, frame.top() - clip_r.top())
        min_edge = 0.5 / scale
        if shadow_ambient is not None and min(avail_side, avail_top, avail_bottom) >= min_edge:
            spread = min(1.0 / scale, avail_side, avail_top, avail_bottom)
            halo = QPainterPath()
            halo.addRoundedRect(
                frame.adjusted(-spread, -spread, spread, spread),
                r + spread, r + spread,
            )
            painter.fillPath(halo.subtracted(outer), shadow_ambient)
        if shadow_bottom is not None and avail_bottom >= min_edge:
            d1 = min(1.0 / scale, avail_bottom)
            s1 = min(0.5 / scale, avail_side)
            sh1 = QPainterPath()
            sh1.addRoundedRect(
                frame.adjusted(-s1, 0.0, s1, d1),
                r + s1 * 0.5, r + s1 * 0.5,
            )
            painter.fillPath(sh1.subtracted(outer), shadow_bottom)
            max_d2 = min(1.0, avail_bottom)
            if max_d2 > d1 + 0.1 / scale:
                sh2 = QPainterPath()
                sh2.addRoundedRect(frame.adjusted(0.0, 0.0, 0.0, max_d2), r, r)
                fade = QColor(shadow_bottom)
                fade.setAlpha(round(fade.alpha() * 0.55))
                painter.fillPath(sh2.subtracted(sh1), fade)

    if fill is not None:
        painter.fillPath(outer, fill)

    if border is not None:
        inner = QPainterPath()
        inner_r = max(0.0, r - unit)
        inner.addRoundedRect(frame.adjusted(unit, unit, -unit, -unit), inner_r, inner_r)
        painter.fillPath(outer.subtracted(inner), border)

    if top_highlight is not None:
        shifted = QPainterPath()
        shifted.addRoundedRect(frame.translated(0.0, unit), r, r)
        painter.fillPath(outer.subtracted(shifted), top_highlight)

    painter.restore()


def prepare_startup_geometry(window, settings=None, *, screen=None):
    """Start in a centered normal window, even after closing while maximized."""
    if settings is not None:
        saved = settings.value("geometry")
        if saved is not None:
            window.restoreGeometry(saved)
    window.setWindowState(Qt.WindowState.WindowNoState)
    screen = (screen or QGuiApplication.screenAt(QCursor.pos()) or window.screen()
              or QGuiApplication.primaryScreen())
    if screen is None:
        window.resize(min(window.width(), 1280), min(window.height(), 820))
        return
    area = screen.availableGeometry()
    window.setMinimumSize(min(window.minimumWidth(), round(area.width() * .84)),
                          min(window.minimumHeight(), round(area.height() * .84)))
    width = min(window.width(), 1280, round(area.width() * .84))
    height = min(window.height(), 820, round(area.height() * .84))
    window.resize(max(window.minimumWidth(), width), max(window.minimumHeight(), height))
    window.setGeometry(QRect(area.center() - window.rect().center(), window.size()))
