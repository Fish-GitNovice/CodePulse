"""Shared antialiased outer corners and startup window geometry primitives."""
from __future__ import annotations

from functools import lru_cache
from math import ceil, floor

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QCursor, QGuiApplication, QPainter, QPainterPath

from codepulse.desktop.theme.desktop_ui import snap_frame

WINDOW_RADIUS = 8
MAIN_PANEL_RADIUS = 12
MAIN_PANEL_MARGIN = 8
ANIMATION_BORDER_COLOR = "#536780"
WINDOW_BORDER_THICKNESS = 1.0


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
                      *, thickness=WINDOW_BORDER_THICKNESS, ratio=None, hole=None) -> None:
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
