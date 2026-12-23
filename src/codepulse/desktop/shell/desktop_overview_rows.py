"""概览面板（Overview Panel）的可复用行组件、图标与状态微件库。"""
from __future__ import annotations

from functools import lru_cache
import logging
import math
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codepulse.desktop.shell.desktop_overview_panel import OverviewPanelContent

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.shell.desktop_background_tasks import (
    CancelTaskDialog,
    _TaskStatusDot,
    short_title,
    status_text,
)
from codepulse.desktop.shell.desktop_overview_state import (
    ArtifactItem,
    PlanStepItem,
    SubagentItem,
    ToolCallItem,
    format_tool_duration,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import paint_spinner
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import (
    TEXT_STRATEGY,
    draw_text_centred,
    load_bundled_fonts,
    remember_font,
    set_ui_height,
    ui_px,
)
from codepulse.desktop.theme.svg_icon import render_svg
from codepulse.font_catalog import UI_FONT_STACK, UI_FONT_STACK_CSS
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import centered_label

_LOG = logging.getLogger(__name__)

# 复用项目统一的中英文字体栈：英文/数字走 Google Sans Code，中文走 Resource Han Rounded CN / Noto Sans SC。
_OVERVIEW_FONT_FAMILIES = UI_FONT_STACK
_OVERVIEW_FONT_CSS = UI_FONT_STACK_CSS

# 任务步骤圆点相对几何中心的下移量（逻辑像素）。圆形是画出来的、边缘由抗锯齿定，
# 旁边的中文是排出来的、基线会被栅格化吸到整像素上；两边各自居中时高 DPI 下就是
# 「图标偏高、文字偏低」。差的那一点点在这里补，别去动全局的 draw_text_centred。
_PLAN_ICON_OPTICAL_DY = 0.75


def _ov_font(size: int = 13, *, weight: int = 400) -> QFont:
    load_bundled_fonts()
    font = QFont(_OVERVIEW_FONT_FAMILIES[0])
    font.setFamilies(list(_OVERVIEW_FONT_FAMILIES))
    font.setPixelSize(max(10, ui_px(size)))
    if weight >= 700:
        font.setWeight(QFont.Weight.Bold)
    elif weight >= 500:
        font.setWeight(QFont.Weight.Medium)
    else:
        font.setWeight(QFont.Weight.Normal)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    font.setStyleStrategy(TEXT_STRATEGY)
    font.setKerning(True)
    return remember_font(font, size)


_PIN_BODY_PATH = (
    "M5.3 2.3 H10.7 "
    "Q11.4 2.3 11.4 3.0 Q11.4 3.5 10.7 3.8 L9.9 4.2 "
    "L9.9 7.5 L11.5 9.1 "
    "Q12.1 9.6 11.8 10.2 Q11.6 10.6 11.0 10.6 "
    "H5.0 Q4.4 10.6 4.2 10.2 Q3.9 9.6 4.5 9.1 "
    "L6.1 7.5 L6.1 4.2 L5.3 3.8 "
    "Q4.6 3.5 4.6 3.0 Q4.6 2.3 5.3 2.3 Z"
)

_OVERVIEW_SVGS: dict[str, str] = {
    "overview": (
        '<rect x="3" y="4" width="18" height="16" rx="3"/>'
        '<path d="M14.5 4v16"/>'
        '<path d="M6.8 9.8h4.4M6.8 14.2h4.4"/>'
    ),
    # 未固定：斜向 45° 镂空图钉；固定：竖直向下实心图钉
    "pin": (
        f'<g transform="translate(-0.9 0.9) rotate(45 8 8.2)">'
        f'<path d="{_PIN_BODY_PATH}"/>'
        f'<path d="M8 10.6 V14.1"/>'
        f"</g>"
    ),
    "pin_filled": (
        f'<path d="{_PIN_BODY_PATH}" fill="currentColor"/>'
        f'<path d="M8 10.6 V14.1"/>'
    ),
    "more": (
        '<circle cx="8" cy="3.5" r="1.05" fill="currentColor" stroke="none"/>'
        '<circle cx="8" cy="8" r="1.05" fill="currentColor" stroke="none"/>'
        '<circle cx="8" cy="12.5" r="1.05" fill="currentColor" stroke="none"/>'
    ),
    "review": (
        '<path d="M9.5 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V5.5Z"/>'
        '<path d="M9.5 2v3.5H13"/>'
        '<path d="M8 7.25v3M6.5 8.75h3M6.5 11.75h3"/>'
    ),
    "file": (
        '<path d="M9.5 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V5.5Z"/>'
        '<path d="M9.5 2v3.5H13"/>'
    ),
    "terminal": (
        '<rect x="2" y="3" width="12" height="10" rx="2"/>'
        '<path d="M4.75 6.25 7 8 4.75 9.75M8.5 10h2.75"/>'
    ),
    "extensions": (
        '<rect x="2" y="2" width="5" height="5" rx="1.2"/>'
        '<rect x="9" y="2" width="5" height="5" rx="1.2"/>'
        '<rect x="2" y="9" width="5" height="5" rx="1.2"/>'
        '<path d="M11.5 9.5v4M9.5 11.5h4"/>'
    ),
    "subagent": (
        '<rect x="2.75" y="2.75" width="4.25" height="4.25" rx="1.2" fill="currentColor" stroke="none"/>'
        '<rect x="9" y="2.75" width="4.25" height="4.25" rx="1.2" fill="currentColor" stroke="none" opacity="0.65"/>'
        '<rect x="2.75" y="9" width="4.25" height="4.25" rx="1.2" fill="currentColor" stroke="none" opacity="0.65"/>'
        '<rect x="9" y="9" width="4.25" height="4.25" rx="1.2" fill="currentColor" stroke="none"/>'
    ),
    "check": '<path d="M3.5 8 6.5 11 12.5 5"/>',
    "check_circle": (
        '<circle cx="8" cy="8" r="6"/>'
        '<path d="M5.5 8.25 7.25 10 10.75 6.25"/>'
    ),
    "alert_circle": (
        '<circle cx="8" cy="8" r="6"/>'
        '<path d="M8 5.25v3.25M8 10.75h.01"/>'
    ),
    "chevron_right": '<path d="M6.25 4.25 10 8 6.25 11.75"/>',
    "chevron_down": '<path d="M4.25 6.25 8 10 11.75 6.25"/>',
    "close": '<path d="M4.25 4.25 11.75 11.75M11.75 4.25 4.25 11.75"/>',
    "history": (
        '<path d="M2.5 8a5.5 5.5 0 1 0 1.6-3.9"/>'
        '<path d="M2.5 3.25V6.75H6M8 5v3.25l2.25 1.35"/>'
    ),
}


def _svg_pixmap(name: str, color: str, dpr: float, size: int = 16, *, stroke: float = 1.2) -> QPixmap:
    """用像素对齐网格直接栅格化原生 DPR 位图，保证线条细锐不发虚。"""
    body = _OVERVIEW_SVGS.get(name, _OVERVIEW_SVGS["overview"])
    vb = "0 0 24 24" if name == "overview" else "0 0 16 16"
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}" color="{color}"'
        f' fill="none" stroke="{color}" stroke-width="{stroke}" stroke-linecap="round"'
        f' stroke-linejoin="round">{body}</svg>'
    )
    return render_svg(svg, dpr=max(1.0, float(dpr or 1.0)), width=size, height=size)


@lru_cache(maxsize=64)
def _svg_icon(name: str, color: str, dpr: float, size: int = 16, *, stroke: float = 1.2) -> QIcon:
    icon = QIcon()
    seen: set[float] = set()
    for scale in (max(1.0, float(dpr or 1.0)), 1.0, 1.25, 1.5, 2.0):
        key = round(scale, 3)
        if key in seen:
            continue
        seen.add(key)
        icon.addPixmap(_svg_pixmap(name, color, scale, size, stroke=stroke))
    return icon


# ── 自绘视觉微件 ──────────────────────────────────────────────────────


_INK_ALPHA_RE = re.compile(b"[\x61-\xff]+")


@lru_cache(maxsize=256)
def _pill_ink_metrics(pixel_size: int, weight: int, text: str, dpr_key: float) -> tuple[float, float, float]:
    """Measure rasterized glyph ink center (relative to baseline origin) and ink width."""
    if not text:
        return 0.0, 0.0, 0.0
    load_bundled_fonts()
    font = QFont(_OVERVIEW_FONT_FAMILIES[0])
    font.setFamilies(list(_OVERVIEW_FONT_FAMILIES))
    font.setPixelSize(pixel_size)
    if weight >= 700:
        font.setWeight(QFont.Weight.Bold)
    elif weight >= 500:
        font.setWeight(QFont.Weight.Medium)
    else:
        font.setWeight(QFont.Weight.Normal)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    font.setStyleStrategy(TEXT_STRATEGY)
    font.setKerning(True)

    dpr = max(1.0, float(dpr_key or 1.0))
    fm = QFontMetricsF(font)
    adv = max(24.0, fm.horizontalAdvance(text))
    box_h = max(24.0, fm.height() * 2.0)
    ox, oy = 8.0, fm.ascent() + 6.0
    img = QImage(math.ceil((adv + 16.0) * dpr), math.ceil(box_h * dpr), QImage.Format.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    with QPainter(img) as p:
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255, 255))
        p.drawText(QPointF(ox, oy), text)
    w_px, h_px = img.width(), img.height()
    stride = img.bytesPerLine()
    raw = memoryview(img.constBits())
    alpha_offset = 3 if sys.byteorder == "little" else 0
    min_x = w_px
    max_x = -1
    min_y = h_px
    max_y = -1
    row_bytes = w_px * 4
    for y in range(h_px):
        start = y * stride
        alpha_row = bytes(raw[start + alpha_offset : start + row_bytes : 4])
        first = _INK_ALPHA_RE.search(alpha_row)
        if first is None:
            continue
        if y < min_y:
            min_y = y
        max_y = y
        if first.start() < min_x:
            min_x = first.start()
        last_end = first.end()
        for m in _INK_ALPHA_RE.finditer(alpha_row, last_end):
            last_end = m.end()
        if last_end - 1 > max_x:
            max_x = last_end - 1
    if max_x < 0:
        tb = fm.tightBoundingRect(text)
        return tb.center().x(), tb.center().y(), tb.width()
    ink_cx = (min_x + max_x + 1) / 2.0 / dpr - ox
    ink_cy = (min_y + max_y + 1) / 2.0 / dpr - oy
    ink_w = (max_x - min_x + 1) / dpr
    return ink_cx, ink_cy, ink_w


class _PillBadge(QWidget):
    """QPainter 抗锯齿自绘真圆角胶囊徽标：按实际字形墨迹外接框居中，确保上下左右对称。"""

    def __init__(
        self,
        text: str = "",
        *,
        variant: str = "neutral",
        height: int = 17,
        weight: int = 500,
        parent=None,
    ):
        super().__init__(parent)
        self._text = text
        self._variant = variant  # 'neutral' | 'accent' | 'model'
        self._active = False
        self._design_h = height
        self._weight = weight
        self._font = _ov_font(11, weight=weight)
        self._font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._sync_size()

    def set_active(self, active: bool) -> None:
        flag = bool(active)
        if self._active != flag:
            self._active = flag
            self.update()

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        if self._text != text:
            self._text = text
            self._sync_size()
            self.update()

    def _ink_metrics(self, dpr: float) -> tuple[float, float, float]:
        return _pill_ink_metrics(self._font.pixelSize(), self._weight, self._text, round(max(1.0, float(dpr or 1.0)), 2))

    def _sync_size(self) -> None:
        h = ui_px(self._design_h)
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        _, _, ink_w = self._ink_metrics(dpr)
        if self._variant == "model":
            pad_x = ui_px(7)
            min_w = ui_px(30)
        else:
            pad_x = ui_px(4 if len(self._text) <= 1 else 7)
            min_w = h  # 单数字（如 0 / 2 / 6）呈均衡正圆小胶囊
        w = max(min_w, int(round(ink_w)) + pad_x * 2)
        self.setFixedSize(w, h)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self._sync_size()

    def paintEvent(self, event):
        dark = theme.is_dark()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            rect = theme.inside_stroke_rect(p, self.rect(), 0.0)

            if self._variant == "accent":
                bg = QColor(96, 165, 250, 44) if dark else QColor(47, 117, 195, 38)
                fg = QColor("#8ab4f8") if dark else QColor("#2f75c3")
                radius = rect.height() / 2.0
            elif self._variant == "model":
                bg = QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 12)
                fg = QColor("#b8bec8") if dark else QColor("#5f6672")
                radius = ui_px(5)
            else:
                bg = QColor(255, 255, 255, 20 if self._active else 16) if dark else QColor(0, 0, 0, 14 if self._active else 12)
                if self._active:
                    fg = QColor("#e5e7eb") if dark else QColor("#1f2329")
                else:
                    fg = QColor("#b0b6c2") if dark else QColor("#5f6672")
                radius = rect.height() / 2.0

            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, radius, radius)

            p.setFont(self._font)
            p.setPen(fg)
            if self._text:
                dpr = max(
                    1.0,
                    float(p.device().devicePixelRatioF() or 1.0),
                    float(p.combinedTransform().m11() or 1.0),
                )
                ink_cx, ink_cy, _ = self._ink_metrics(dpr)
                center_x_px = round(self.width() * dpr) / 2.0
                center_y_px = round(self.height() * dpr) / 2.0
                draw_x = round(center_x_px - ink_cx * dpr) / dpr
                draw_y = round(center_y_px - ink_cy * dpr) / dpr
                p.drawText(QPointF(draw_x, draw_y), self._text)


class _MiniContextRing(QWidget):
    """子智能体行右侧的微型上下文占比圆环（16x16 高分抗锯齿）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pct: float | None = None
        self._running = False
        self.setFixedSize(ui_px(16), ui_px(16))

    def set_progress(self, pct: float | None, *, running: bool = False) -> None:
        if self._pct != pct or self._running != running:
            self._pct = pct
            self._running = running
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(2.2, 2.2, -2.2, -2.2)
            track = QColor(theme.token_color("line_strong"))
            track.setAlpha(150 if theme.is_dark() else 125)
            p.setPen(QPen(track, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(rect)

            pct = 0.0 if self._pct is None else max(0.0, min(100.0, self._pct))
            if pct > 0.0:
                if pct >= 85.0:
                    arc_color = theme.token_color("danger_ink")
                elif pct >= 65.0:
                    arc_color = theme.token_color("warning")
                else:
                    arc_color = theme.token_color("accent")
                pen = QPen(arc_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                span = -int(round(max(6.0, pct * 3.6) * 16))
                p.drawArc(rect, 90 * 16, span)


def _build_constellation_mesh(count: int = 24) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[int, int], ...]]:
    """预计算斐波那契球面微粒节点与邻接短边，绘制极简高雅的 3D 灰阶微粒球。"""
    pts: list[tuple[float, float, float]] = []
    golden = math.pi * (3.0 - math.sqrt(5.0))
    for i in range(count):
        y = 1.0 - (i / float(count - 1)) * 2.0
        r = math.sqrt(max(0.0, 1.0 - y * y))
        theta = golden * i
        pts.append((math.cos(theta) * r, y, math.sin(theta) * r))
    edges: list[tuple[int, int]] = []
    for i in range(count):
        x1, y1, z1 = pts[i]
        for j in range(i + 1, count):
            x2, y2, z2 = pts[j]
            if (x1 - x2) ** 2 + (y1 - y2) ** 2 + (z1 - z2) ** 2 <= 0.62:
                edges.append((i, j))
    return tuple(pts), tuple(edges)


_SPHERE_PTS, _SPHERE_EDGES = _build_constellation_mesh(24)


class _PulseStatusBadge(QWidget):
    """34x34 状态微件：运行中为 3D 灰阶微粒球，有计划非运行态为精致虚点圆环+中心对勾。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._kind = "idle"
        self._active = False
        self._has_steps = False
        self._phase = 0.0
        self.setFixedSize(ui_px(34), ui_px(34))

    def set_state(self, *, kind: str = "idle", active: bool = False, has_steps: bool = False, phase: float = 0.0) -> None:
        if (self._kind != kind or self._active != active or self._has_steps != has_steps
                or (active and abs(self._phase - phase) > 0.002)):
            self._kind = kind
            self._active = active
            self._has_steps = has_steps
            self._phase = phase
            self.update()

    def paintEvent(self, event):
        dark = theme.is_dark()
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        rad = min(cx, cy) - 2.4

        # 有结构化步骤或当前轮次已结束（已完成 / 已失败 / 已停止）：画「虚点圆环 + 中心状态图标」，
        # 不再在已完成态显示空闲微粒球与"当前会话就绪"。
        if not self._active and (self._has_steps or self._kind in ("done", "failed", "cancelled", "blocked", "partial")):
            with QPainter(self) as p:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                n_dots = 28
                ring_r = rad - 0.8
                dot_col = QColor(255, 255, 255, 85) if dark else QColor(0, 0, 0, 72)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(dot_col)
                for i in range(n_dots):
                    ang = (i / float(n_dots)) * math.tau
                    p.drawEllipse(QPointF(cx + math.cos(ang) * ring_r, cy + math.sin(ang) * ring_r), 0.85, 0.85)
                if self._kind in ("failed", "blocked"):
                    pen = QPen(theme.token_color("danger_ink"), 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                    p.setPen(pen)
                    p.drawLine(QPointF(cx - 4.0, cy - 4.0), QPointF(cx + 4.0, cy + 4.0))
                    p.drawLine(QPointF(cx + 4.0, cy - 4.0), QPointF(cx - 4.0, cy + 4.0))
                elif self._kind == "partial":
                    pen = QPen(theme.token_color("warn_ink" if hasattr(theme, "warn_ink") else "ink_soft"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                    p.setPen(pen)
                    p.drawLine(QPointF(cx - 4.2, cy), QPointF(cx + 4.2, cy))
                elif self._kind == "cancelled":
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(theme.token_color("muted"))
                    p.drawRoundedRect(QRectF(cx - 3.6, cy - 3.6, 7.2, 7.2), 1.4, 1.4)
                else:
                    check = QPainterPath()
                    check.moveTo(cx - 5.2, cy + 0.3)
                    check.lineTo(cx - 1.5, cy + 4.0)
                    check.lineTo(cx + 5.6, cy - 3.6)
                    pen = QPen(theme.token_color("ink"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                    p.setPen(pen)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawPath(check)
            return

        ay = self._phase * math.tau if self._active else 0.45
        ax = 0.36
        cos_y, sin_y = math.cos(ay), math.sin(ay)
        cos_x, sin_x = math.cos(ax), math.sin(ax)

        projected: list[tuple[float, float, float]] = []
        for x, y, z in _SPHERE_PTS:
            # 绕 Y 轴缓慢自转，再绕 X 轴轻倾形成优雅球面透视
            rx = x * cos_y + z * sin_y
            rz = -x * sin_y + z * cos_y
            ry = y * cos_x - rz * sin_x
            fz = y * sin_x + rz * cos_x
            depth = (fz + 1.0) * 0.5  # 0.0(背面) ~ 1.0(正面)
            persp = 0.86 + 0.14 * depth
            projected.append((cx + rx * rad * persp, cy + ry * rad * persp, depth))

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 1. 先画极细景深连线
            for i, j in _SPHERE_EDGES:
                x1, y1, d1 = projected[i]
                x2, y2, d2 = projected[j]
                dm = (d1 + d2) * 0.5
                alpha = int(14 + dm * (54 if not dark else 48))
                edge_col = QColor(195, 205, 220, alpha) if dark else QColor(125, 134, 148, alpha)
                p.setPen(QPen(edge_col, 0.7))
                p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

            # 2. 按深度从后往前画微粒节点（正面深炭/珍珠白，背面轻淡银灰）
            p.setPen(Qt.PenStyle.NoPen)
            for px, py, depth in sorted(projected, key=lambda pt: pt[2]):
                dot_r = 0.72 + depth * 0.72
                if dark:
                    v = int(140 + depth * 95)
                    alpha = int(75 + depth * 155)
                    col = QColor(v, v + 4, min(255, v + 10), alpha)
                else:
                    v = int(188 - depth * 142)
                    alpha = int(85 + depth * 145)
                    col = QColor(v, v + 3, v + 8, alpha)
                p.setBrush(col)
                p.drawEllipse(QPointF(px, py), dot_r, dot_r)


class _StepProgressBar(QWidget):
    """单色瑞士表盘式点阵胶囊进度条：10px 细边框胶囊 + 浅灰已完成填充 + 2px 深炭指针 + 18 颗等距微点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._statuses: tuple[str, ...] = ()
        self._active = False
        self._phase = 0.0
        self.setFixedHeight(ui_px(11))

    def set_progress(self, statuses: tuple[str, ...], *, active: bool = False, phase: float = 0.0) -> None:
        if self._statuses != statuses or self._active != active:
            self._statuses = statuses
            self._active = active
            self._phase = phase
            self.update()
        else:
            self._phase = phase

    def paintEvent(self, event):
        dark = theme.is_dark()
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        hair = 1.0 / dpr
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            full = QRectF(self.rect()).adjusted(hair * 0.5, hair * 0.5, -hair * 0.5, -hair * 0.5)
            r = full.height() / 2.0

            n = len(self._statuses)
            done = sum(1 for st in self._statuses if st == "completed")
            ratio = (done / float(n)) if n > 0 else 0.0
            ratio = max(0.0, min(1.0, ratio))

            # 1. 胶囊底层极淡底与 1 物理像素描边
            bg_col = theme.token_color("sidebar") if dark else QColor(0, 0, 0, 5)
            border_col = theme.token_color("border") if dark else QColor(0, 0, 0, 24)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg_col)
            p.drawRoundedRect(full, r, r)

            # 2. 已完成进度浅灰填充区 + 末端 2px 锐利竖指针
            fill_w = full.width() * ratio
            if fill_w > 1.0:
                p.save()
                clip = QPainterPath()
                clip.addRoundedRect(full, r, r)
                p.setClipPath(clip)
                fill_col = theme.token_color("sidebar_action_hover") if dark else QColor(0, 0, 0, 26)
                p.setBrush(fill_col)
                p.drawRect(QRectF(full.left(), full.top(), fill_w, full.height()))
                p.restore()

            # 3. 18 颗等距微点（已完成区深灰 / 未完成区浅银）
            n_dots = 18
            pad_x = 7.0
            span_w = max(1.0, full.width() - pad_x * 2.0)
            cy = full.center().y()
            dot_done = QColor(210, 216, 226, 200) if dark else QColor(90, 96, 108, 195)
            dot_rem = QColor(255, 255, 255, 48) if dark else QColor(0, 0, 0, 40)
            for idx in range(n_dots):
                dx = full.left() + pad_x + (idx / float(n_dots - 1)) * span_w
                is_filled = (dx - full.left()) <= fill_w
                p.setBrush(dot_done if is_filled else dot_rem)
                p.drawEllipse(QPointF(dx, cy), 1.15, 1.15)

            # 4. 末端锐利深色竖标指针（0 < ratio < 1 时显示，对齐图二）
            if 0.02 < ratio < 0.99:
                tick_x = full.left() + fill_w
                tick_col = QColor("#e5e7eb") if dark else QColor("#374151")
                p.setBrush(tick_col)
                p.drawRoundedRect(QRectF(tick_x - 1.0, full.top() + 2.0, 2.0, max(3.0, full.height() - 4.0)), 1.0, 1.0)

            # 5. 外框 1 物理像素描边收口
            pen = QPen(border_col, 1.0)
            pen.setCosmetic(True)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(full, r, r)


class _StepIndicator(QWidget):
    """任务步骤状态图标：completed 极细灰圆对勾、in_progress 旋转环或双竖暂停标、pending 空心灰圆。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = "pending"
        self._running = False
        self._phase = 0.0
        self._optical_dy = 0.0
        self.setFixedSize(ui_px(16), ui_px(16))

    def set_optical_offset(self, dy: float) -> None:
        """整枚图形相对几何中心的下移量（逻辑像素）。

        圆形是画出来的，墨迹边缘由抗锯齿决定；旁边那行中文是排出来的，基线会被
        栅格化吸到整像素上。两边各自居中时，高 DPI 下看着就是「图标偏高、文字偏低」
        ——差的那 1px 在这里补，别去动全局的 ``draw_text_centred``。
        """
        if self._optical_dy != dy:
            self._optical_dy = float(dy)
            self.update()

    def set_status(self, status: str, phase: float = 0.0, *, running: bool = False) -> None:
        if self._status != status or self._running != running or (status == "in_progress" and running and abs(self._phase - phase) > 0.01):
            self._status = status
            self._running = running
            self._phase = phase
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).translated(0.0, self._optical_dy).adjusted(2.0, 2.0, -2.0, -2.0)
            if self._status == "in_progress":
                if self._running:
                    paint_spinner(p, rect, theme.token_color("ink_soft"), self._phase, thickness=1.5, head=True)
                else:
                    # 静止/暂停进行中步骤：图二同款极简双竖条 ⏸
                    pen = QPen(theme.token_color("muted"), 1.25)
                    p.setPen(pen)
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    cx, cy = rect.center().x(), rect.center().y()
                    p.drawRoundedRect(QRectF(cx - 3.6, cy - 3.8, 2.5, 7.6), 0.6, 0.6)
                    p.drawRoundedRect(QRectF(cx + 1.1, cy - 3.8, 2.5, 7.6), 0.6, 0.6)
            elif self._status == "completed":
                # 图二同款：极细空心灰圆 + 对勾（低调克制，不抢当前高亮步骤风头）
                col = theme.token_color("muted")
                p.setPen(QPen(col, 1.25))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rect)
                check = QPainterPath()
                w, h = rect.width(), rect.height()
                check.moveTo(rect.left() + w * 0.28, rect.top() + h * 0.52)
                check.lineTo(rect.left() + w * 0.44, rect.top() + h * 0.68)
                check.lineTo(rect.left() + w * 0.73, rect.top() + h * 0.36)
                p.setPen(QPen(col, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPath(check)
            else:
                p.setPen(QPen(theme.token_color("faint"), 1.25))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rect)


class _TimelineRailDot(QWidget):
    """工具调用时间线左侧竖线与状态圆点（对标图二底部时间线）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = "ok"
        self._has_prev = False
        self._has_next = False
        self.setFixedWidth(ui_px(16))

    def set_state(self, status: str, *, has_prev: bool, has_next: bool) -> None:
        if self._status != status or self._has_prev != has_prev or self._has_next != has_next:
            self._status = status
            self._has_prev = has_prev
            self._has_next = has_next
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            line_col = QColor(255, 255, 255, 34) if theme.is_dark() else QColor(0, 0, 0, 28)
            p.setPen(QPen(line_col, 1.0))
            if self._has_prev:
                p.drawLine(QPointF(cx, 0.0), QPointF(cx, cy - 5.0))
            if self._has_next:
                p.drawLine(QPointF(cx, cy + 5.0), QPointF(cx, float(self.height())))

            col = {
                "ok": QColor("#5bb848") if theme.is_dark() else QColor("#4ea83b"),
                "running": theme.token_color("accent"),
                "error": theme.token_color("danger_ink"),
                "denied": theme.token_color("warning"),
            }.get(self._status, theme.token_color("faint"))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawEllipse(QPointF(cx, cy), 3.2, 3.2)


# ── 行组件 ──────────────────────────────────────────────────────────


class _QuickActionRow(QWidget):
    """顶部快捷工作区行（审查 / 文件 / 终端 / 扩展）。"""

    def __init__(self, icon_name: str, title: str, on_click, *, show_chevron: bool = False, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._on_click = on_click
        self._show_chevron = show_chevron
        self._hovered = False
        self.setObjectName("overviewQuickRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 30)
        theme.style_widget(
            self,
            "QWidget#overviewQuickRow { background:transparent; border-radius:7px; }"
            "QWidget#overviewQuickRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(16), ui_px(16))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = centered_label(title, "overviewQuickTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        theme.style_widget(
            self.title_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.title_label, 0)

        self.added_label = centered_label("", "overviewDiffAdded")
        self.added_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.added_label,
            f"color:@positive; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.added_label.hide()
        layout.addWidget(self.added_label, 0)

        self.removed_label = centered_label("", "overviewDiffRemoved")
        self.removed_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.removed_label,
            f"color:@danger_ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.removed_label.hide()
        layout.addWidget(self.removed_label, 0)

        layout.addStretch(1)

        self.meta_label = centered_label("", "overviewQuickMeta")
        self.meta_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.meta_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.meta_label.hide()
        layout.addWidget(self.meta_label, 0)

        self.chevron = QLabel(self)
        self.chevron.setFixedSize(ui_px(13), ui_px(13))
        self.chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron.setVisible(show_chevron)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(
            self.icon_label, self.title_label, self.added_label,
            self.removed_label, self.meta_label, self.chevron,
        )
        self.sync_theme()

    def set_diff_stats(self, added: int, removed: int, *, visible: bool) -> None:
        if visible and (added > 0 or removed > 0):
            self.added_label.setText(f"+{added}")
            self.removed_label.setText(f"-{removed}")
            self.added_label.setVisible(added > 0)
            self.removed_label.setVisible(removed > 0)
        else:
            self.added_label.hide()
            self.removed_label.hide()

    def set_meta(self, text: str) -> None:
        self.meta_label.setText(text)
        self.meta_label.setVisible(bool(text))

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        sz = ui_px(16)
        icon_col = theme.token("ink" if self._hovered else "ink_soft")
        self.icon_label.setPixmap(_svg_pixmap(self._icon_name, icon_col, dpr, sz, stroke=1.2))
        if self._show_chevron:
            chev_col = theme.token("ink_soft" if self._hovered else "muted")
            self.chevron.setPixmap(_svg_pixmap("chevron_right", chev_col, dpr, ui_px(12), stroke=1.35))

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._hovered:
            self._hovered = True
            self.sync_theme()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.sync_theme()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self.sync_theme()

    def hideEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.sync_theme()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.sync_theme()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.sync_theme()
        return super().event(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
            event.accept()
            return
        super().mousePressEvent(event)


class _SubagentRow(QWidget):
    """子智能体单行：图标 + 标题 + 上下文占比环 + 百分比 + 模型徽标 + 悬停停止。"""

    def __init__(self, item: SubagentItem, on_open, on_stop, parent=None):
        super().__init__(parent)
        self.task_id = item.id
        self._on_open = on_open
        self._on_stop = on_stop
        self._title_raw = item.title
        self._cancellable = item.cancellable
        self.setObjectName("overviewSubagentRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewSubagentRow { background:transparent; border-radius:7px; }"
            "QWidget#overviewSubagentRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(7)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(14), ui_px(14))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = centered_label("", "overviewSubagentTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.title_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.title_label, 1)

        self.ring = _MiniContextRing(self)
        layout.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pct_label = centered_label("", "overviewSubagentPct")
        self.pct_label.setFont(_ov_font(11, weight=400))
        theme.style_widget(
            self.pct_label,
            f"color:@accent; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.pct_label, 0)

        self.model_badge = _PillBadge("", variant="model", height=18, weight=400, parent=self)
        layout.addWidget(self.model_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.stop_button = flat_button("", self._confirm_stop, "overviewSubagentStop", size=22, radius=11)
        self.stop_button.setToolTip("停止")
        self.stop_button.hide()
        layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.icon_label, self.title_label, self.ring, self.pct_label, self.model_badge)

        self.update_item(item)
        self.sync_theme()

    def update_item(self, item: SubagentItem) -> None:
        self._title_raw = item.title
        self._cancellable = item.cancellable
        self.ring.set_progress(item.context_pct, running=item.running)
        if item.context_pct is not None:
            pct_text = f"{item.context_pct:.1f}%" if item.context_pct < 10.0 or item.context_pct % 1 else f"{int(round(item.context_pct))}%"
            self.pct_label.setText(pct_text)
            self.pct_label.setVisible(True)
            self.ring.setVisible(True)
        else:
            self.pct_label.hide()
            self.ring.hide()

        if item.model_label:
            self.model_badge.setText(item.model_label)
            self.model_badge.setToolTip(item.model_full or item.model_label)
            self.model_badge.setVisible(True)
        else:
            self.model_badge.hide()

        status_cn = {
            "running": "运行中",
            "queued": "排队中",
            "completed": "已完成",
            "failed": "失败",
            "cancelled": "已取消",
            "interrupted": "已中断",
        }.get(item.status, item.status)
        tip = f"{item.title}\n状态：{status_cn}"
        if item.last_activity:
            tip += f" | 最近工具：{item.last_activity}"
        if item.model_full:
            tip += f"\n模型：{item.model_full}"
        self.setToolTip(tip)
        self.stop_button.setVisible(self._cancellable and self.underMouse())
        self._sync_elide()
        self._sync_icon(item.status)

    def _sync_icon(self, status: str = "running") -> None:
        dpr = self.devicePixelRatioF()
        if status == "completed":
            self.icon_label.setPixmap(_svg_pixmap("check_circle", theme.token("muted"), dpr, 14, stroke=1.35))
        elif status == "failed":
            self.icon_label.setPixmap(_svg_pixmap("alert_circle", theme.token("danger_ink"), dpr, 14, stroke=1.35))
        else:
            token = "accent" if status == "running" else "muted"
            self.icon_label.setPixmap(_svg_pixmap("subagent", theme.token(token), dpr, 14, stroke=1.35))

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        self.stop_button.setIcon(_svg_icon("close", theme.token("muted"), dpr, 12))
        self.stop_button.setIconSize(QSize(12, 12))
        self.ring.update()
        self.model_badge.update()

    def _sync_elide(self) -> None:
        w = self.title_label.width() or ui_px(130)
        fm = QFontMetrics(self.title_label.font())
        self.title_label.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(48, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.stop_button.setVisible(self._cancellable)

    def mouseMoveEvent(self, event):
        if self._cancellable and not self.stop_button.isVisible() and self.rect().contains(event.position().toPoint()):
            self.stop_button.setVisible(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.stop_button.hide()

    def hideEvent(self, event):
        self.stop_button.hide()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if self._cancellable and not self.stop_button.isVisible():
                self.stop_button.setVisible(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self.stop_button.hide()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open(self.task_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def _confirm_stop(self) -> None:
        if not self._cancellable:
            return
        self._on_stop(self.task_id, self._title_raw)


class _OverviewBgTaskRow(QWidget):
    """概览内嵌的后台 Shell 进程行（复用 BackgroundTaskBoard 与 CancelTaskDialog）。"""

    def __init__(self, view, board, parent=None):
        super().__init__(parent)
        self.terminal_id = view.terminal_id
        self.board = board
        self._running = bool(view.running)
        self._title_raw = short_title(view)
        self.setObjectName("overviewBgRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewBgRow { background:transparent; border-radius:7px; }"
            "QWidget#overviewBgRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.dot = _TaskStatusDot(self)
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name = centered_label("", "overviewBgName")
        self.name.setFont(_ov_font(13, weight=400))
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.name,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.name, 1)

        self.status = centered_label("", "overviewBgStatus")
        self.status.setFont(_ov_font(11, weight=400))
        theme.style_widget(
            self.status,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.status, 0)

        self.cancel_button = flat_button("", self._confirm_cancel, "overviewBgCancel", size=22, radius=11)
        self.cancel_button.setToolTip("取消")
        self.cancel_button.hide()
        layout.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.dot, self.name, self.status)

        self.update_view(view)
        self.sync_theme()

    def update_view(self, view) -> None:
        self._running = bool(view.running)
        self._title_raw = short_title(view)
        self.dot.set_status(view.status)
        self.status.setText(status_text(view).replace(" · ", " "))
        self.cancel_button.setVisible(self._running and self.board.cancel_supported and self.underMouse())
        self._sync_elide()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        self.cancel_button.setIcon(_svg_icon("close", theme.token("muted"), dpr, 12))
        self.cancel_button.setIconSize(QSize(12, 12))
        self.dot.update()

    def _sync_elide(self) -> None:
        w = self.name.width() or ui_px(150)
        fm = QFontMetrics(self.name.font())
        self.name.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(48, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.cancel_button.setVisible(self._running and self.board.cancel_supported)

    def mouseMoveEvent(self, event):
        want = self._running and self.board.cancel_supported
        if want and not self.cancel_button.isVisible() and self.rect().contains(event.position().toPoint()):
            self.cancel_button.setVisible(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.cancel_button.hide()

    def hideEvent(self, event):
        self.cancel_button.hide()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if self._running and self.board.cancel_supported and not self.cancel_button.isVisible():
                self.cancel_button.setVisible(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self.cancel_button.hide()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.board.open_detail(self.terminal_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def _confirm_cancel(self) -> None:
        view = self.board.view_of(self.terminal_id)
        if view is None or not view.running:
            return
        dialog = CancelTaskDialog(self.board.window, short_title(view))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.board.cancel(self.terminal_id)


class _ArtifactItemRow(QWidget):
    """概览内嵌的会话产物行：文件图标 + 文件名，点击在右侧工作台预览。"""

    def __init__(self, item: ArtifactItem, on_open, parent=None):
        super().__init__(parent)
        self.artifact_path = item.path
        self._on_open = on_open
        self._name_raw = item.name
        self.setObjectName("overviewArtifactRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewArtifactRow { background:transparent; border-radius:7px; }"
            "QWidget#overviewArtifactRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(14), ui_px(14))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name_label = centered_label("", "overviewArtifactName")
        self.name_label.setFont(_ov_font(13, weight=400))
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.name_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.name_label, 1)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.icon_label, self.name_label)

        self.update_item(item)
        self.sync_theme()

    def update_item(self, item: ArtifactItem) -> None:
        self.artifact_path = item.path
        self._name_raw = item.name
        self.setToolTip(item.rel_path or item.path)
        self._sync_elide()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        self.icon_label.setPixmap(_svg_pixmap("file", theme.token("muted"), dpr, 14))

    def _sync_elide(self) -> None:
        w = self.name_label.width() or ui_px(180)
        fm = QFontMetrics(self.name_label.font())
        self.name_label.setText(fm.elidedText(self._name_raw, Qt.TextElideMode.ElideRight, max(60, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open(self.artifact_path)
            event.accept()
            return
        super().mousePressEvent(event)


class _PlanStepRow(QFrame):
    """任务进度步骤行：单行清爽省略，进行中自带柔和浅灰圆角条高亮。"""

    def __init__(self, step: PlanStepItem, parent=None):
        super().__init__(parent)
        self.setObjectName("overviewPlanStep")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._status = ""
        self._title_raw = step.title
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QFrame#overviewPlanStep { background:transparent; border-radius:8px; }"
            'QFrame#overviewPlanStep[active="true"] { background:@hover; }',
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.indicator = _StepIndicator(self)
        self.indicator.set_optical_offset(_PLAN_ICON_OPTICAL_DY)
        layout.addWidget(self.indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self.text_label = centered_label("", "overviewPlanText")
        self.text_label.setFont(_ov_font(12, weight=400))
        self.text_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.text_label,
            f"QLabel#overviewPlanText {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}"
            'QLabel#overviewPlanText[active="true"] { color:@ink; font-weight:500; }',
        )
        layout.addWidget(self.text_label, 1)
        self.update_step(step)

    def _sync_elide(self) -> None:
        w = self.text_label.width() or ui_px(195)
        fm = QFontMetrics(self.text_label.font())
        self.text_label.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(60, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def update_step(self, step: PlanStepItem, phase: float = 0.0, *, running: bool = False) -> None:
        self._title_raw = step.title
        self.setToolTip(step.title)
        self.indicator.set_status(step.status, phase, running=running)
        if self._status != step.status:
            self._status = step.status
            is_act = step.status == "in_progress"
            self.setProperty("active", is_act)
            self.text_label.setProperty("active", is_act)
            self.text_label.setFont(_ov_font(12, weight=500 if is_act else 400))
            for w in (self, self.text_label):
                w.style().unpolish(w)
                w.style().polish(w)
        self._sync_elide()


class _ToolCallRow(QWidget):
    """底部可折叠工具调用时间线单行。"""
    _font_metrics_cache: tuple[str, QFontMetrics] | None = None

    def __init__(self, item: ToolCallItem, parent=None):
        super().__init__(parent)
        self.tool_id = item.tool_id
        self._name_raw = item.name
        self._summary_raw = item.summary
        set_ui_height(self, 26)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 8, 0)
        layout.setSpacing(8)

        self.rail = _TimelineRailDot(self)
        layout.addWidget(self.rail, 0)

        self.name_label = centered_label("", "overviewToolName")
        self.name_label.setObjectName("overviewToolName")
        self.name_label.set_selectable(True)
        self.name_label.setFont(_ov_font(13, weight=400))
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.name_label, 1)

        self.dur_label = centered_label("", "overviewToolDur")
        self.dur_label.setObjectName("overviewToolDur")
        self.dur_label.setFont(_ov_font(12, weight=400))
        layout.addWidget(self.dur_label, 0)

    def update_item(self, item: ToolCallItem, *, has_prev: bool, has_next: bool, now: float) -> None:
        self._name_raw = item.name
        self._summary_raw = item.summary
        self.rail.set_state(item.status, has_prev=has_prev, has_next=has_next)
        dur = format_tool_duration(
            item.duration_ms,
            started_at=item.started_at,
            running=(item.status == "running"),
            now=now,
        )
        self.dur_label.setText(dur)
        tip = item.name if not item.summary else f"{item.name}: {item.summary}"
        self.setToolTip(tip)
        self._sync_elide()

    _SUMMARY_ONLY_TOOLS = frozenset({
        "read",
        "write",
        "edit",
        "read_image",
        "read_document_image",
        "validate_file",
        "Agent",
        "agent",
    })

    @classmethod
    def _metrics_for(cls, font: QFont) -> QFontMetrics:
        key = font.key()
        cached = cls._font_metrics_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        fm = QFontMetrics(font)
        cls._font_metrics_cache = (key, fm)
        return fm

    def _sync_elide(self) -> None:
        if self._summary_raw and self._name_raw in self._SUMMARY_ONLY_TOOLS:
            text = self._summary_raw
        elif self._summary_raw:
            text = f"{self._name_raw}  {self._summary_raw}"
        else:
            text = self._name_raw
        self.name_label.set_copy_source(text)
        w = self.name_label.width() or ui_px(180)
        fm = self._metrics_for(self.name_label.font())
        self.name_label.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(60, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()


# ── 核心面板内容（浮层与停靠共用同一套内容控件） ────────────────────────


class _SectionHeader(QWidget):
    """手风琴分组标题行：背景始终纯净透明无灰块；主分组（如任务进度）保持主文字色与常显箭头。"""

    def __init__(
        self,
        title: str,
        *,
        collapsible: bool = False,
        accent_badge: bool = False,
        prominent: bool = False,
        on_toggle=None,
        parent=None,
    ):
        super().__init__(parent)
        self._collapsible = collapsible
        self._accent_badge = accent_badge
        self._prominent = prominent
        self._on_toggle = on_toggle
        self._expanded = False
        self._hovered = False
        self.setObjectName("overviewSectionHeader")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        if collapsible:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self, "QWidget#overviewSectionHeader { background:transparent; }")
        set_ui_height(self, 28)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6 if prominent else 7)

        self.title_label = centered_label(title, "overviewSectionTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        self.title_label.setProperty("prominent", bool(prominent))
        theme.style_widget(
            self.title_label,
            f"QLabel#overviewSectionTitle {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            'QLabel#overviewSectionTitle[prominent="true"] { color:@ink; }'
            'QLabel#overviewSectionTitle[expanded="true"] { color:@ink; }',
        )
        layout.addWidget(self.title_label, 0)

        self.badge = _PillBadge(
            "0",
            variant="accent" if accent_badge else "neutral",
            height=18,
            weight=500,
            parent=self,
        )
        layout.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.chevron = QLabel(self)
        self.chevron.setFixedSize(ui_px(12), ui_px(12))
        self.chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron.hide()
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.title_label, self.badge, self.chevron)
        self.sync_theme()

    def set_badge(self, text: str, *, visible: bool = True, accent: bool | None = None) -> None:
        if accent is not None:
            want = "accent" if accent else "neutral"
            if self.badge._variant != want:
                self.badge._variant = want
                self.badge.update()
        self.badge.setText(text)
        self.badge.setVisible(visible)

    def _refresh_active_visual(self) -> None:
        active = self._expanded or self._hovered
        if self.title_label.property("expanded") != active:
            self.title_label.setProperty("expanded", active)
            self.title_label.style().unpolish(self.title_label)
            self.title_label.style().polish(self.title_label)
        self.badge.set_active(active)

    def set_expanded(self, expanded: bool) -> None:
        flag = bool(expanded)
        if self._expanded != flag:
            self._expanded = flag
            self._refresh_active_visual()
            self.sync_theme()

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._hovered:
            self._hovered = True
            self._refresh_active_visual()
            self.sync_theme()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self._refresh_active_visual()
            self.sync_theme()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self._refresh_active_visual()
            self.sync_theme()

    def hideEvent(self, event):
        if self._hovered:
            self._hovered = False
            self._refresh_active_visual()
            self.sync_theme()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self._refresh_active_visual()
                self.sync_theme()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self._refresh_active_visual()
                self.sync_theme()
        return super().event(event)

    def sync_theme(self) -> None:
        active = self._expanded or self._hovered
        self.badge.set_active(active)
        self.badge.update()
        if not self._collapsible:
            self.chevron.hide()
            return
        self.chevron.show()
        dpr = self.devicePixelRatioF()
        name = "chevron_down" if self._expanded else "chevron_right"
        color = theme.token("ink" if active else ("ink_soft" if self._prominent else "muted"))
        stroke = 1.65 if self._prominent else 1.5
        self.chevron.setPixmap(_svg_pixmap(name, color, dpr, 12, stroke=stroke))

    def mousePressEvent(self, event):
        if self._collapsible and event.button() == Qt.MouseButton.LeftButton and callable(self._on_toggle):
            self._on_toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class _HairlineDivider(QWidget):
    """严格 1 物理像素通栏发丝分隔线：在 1.0 / 1.25 / 1.5 / 2.0 任意缩放下稳定占满 1 个物理像素、绝不消失发虚。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("overviewDivider")
        self.setFixedHeight(1)

    def paintEvent(self, event):
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        hair = 1.0 / dpr
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            col = QColor(255, 255, 255, 28) if theme.is_dark() else QColor(0, 0, 0, 26)
            p.fillRect(QRectF(1.0, 0.0, max(1.0, self.width() - 2.0), hair), col)


def _divider(parent=None) -> QWidget:
    return _HairlineDivider(parent)


class _CustomizeOptionRow(QWidget):
    """「自定义显示项」单行：左侧文字（开启亮色 / 关闭灰字）+ 右侧清晰对勾。"""

    def __init__(self, text: str, checked: bool, on_toggle, parent=None):
        super().__init__(parent)
        self._checked = bool(checked)
        self._on_toggle = on_toggle
        self.setObjectName("overviewCustomizeRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 26)
        theme.style_widget(
            self,
            "QWidget#overviewCustomizeRow { background:transparent; border-radius:6px; }"
            "QWidget#overviewCustomizeRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.label = centered_label(text, "overviewCustomizeText")
        self.label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.label,
            f"QLabel#overviewCustomizeText {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}"
            'QLabel#overviewCustomizeText[checked="true"] { color:@ink; }',
        )
        layout.addWidget(self.label, 1)

        self.check_icon = QLabel(self)
        self.check_icon.setFixedSize(ui_px(14), ui_px(14))
        self.check_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.check_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.label, self.check_icon)
        self.set_checked(self._checked)

    def set_checked(self, checked: bool) -> None:
        self._checked = bool(checked)
        self.label.setProperty("checked", self._checked)
        self.label.style().unpolish(self.label)
        self.label.style().polish(self.label)
        self.sync_theme()

    def sync_theme(self) -> None:
        if self._checked:
            dpr = self.devicePixelRatioF()
            self.check_icon.setPixmap(_svg_pixmap("check", theme.token("ink_soft"), dpr, 13, stroke=1.8))
            self.check_icon.setVisible(True)
        else:
            self.check_icon.clear()
            self.check_icon.setVisible(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._checked = not self._checked
            self.set_checked(self._checked)
            self._on_toggle(self._checked)
            event.accept()
            return
        super().mousePressEvent(event)


class _CustomizeSectionsPopup(WhitePopup):
    """「⋯」打开的自定义显示项卡片：紧凑宽度、右对齐按钮且强制夹紧在主窗边界内，绝不溢出窗外。"""

    corner_radius = 12

    def __init__(self, owner: "OverviewPanelContent"):
        super().__init__(owner)
        self.owner = owner
        self.trigger = owner.more_button
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        with hold_typography(self):
            outer = QVBoxLayout(self)
            outer.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
            outer.setSpacing(0)

            card = QFrame(self)
            theme.style_widget(card, "background:transparent; border:none;")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(4, 4, 4, 4)
            layout.setSpacing(1)

            heading = centered_label("自定义显示项", "overviewCustomizeHeading")
            heading.setFont(_ov_font(11, weight=500))
            theme.style_widget(
                heading,
                f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:500;"
                " padding:2px 8px 4px 8px; background:transparent;",
            )
            layout.addWidget(heading)

            for key, title in (
                ("review", "审查"),
                ("files", "文件"),
                ("terminal", "终端"),
                ("subagents", "子智能体"),
                ("bg", "后台任务"),
                ("artifacts", "产物"),
                ("plan", "任务进度"),
            ):
                row = _CustomizeOptionRow(
                    title,
                    owner.is_section_enabled(key),
                    lambda checked, k=key: owner.set_section_enabled(k, checked),
                    card,
                )
                layout.addWidget(row)

            outer.addWidget(card)
            card_w = ui_px(140)
            self.setFixedWidth(card_w + POPUP_MARGIN * 2)
            self.adjustSize()

    def show_anchored(self, anchor_btn: QWidget, host_window: QWidget) -> None:
        anchor = QRect(anchor_btn.mapToGlobal(QPoint(0, 0)), anchor_btn.size())
        aligned = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        screen = self.screen()
        screen_bounds = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 860)
        # 优先约束在主窗口矩形内（含投影环余量），确保绝不溢出窗口右缘到桌面壁纸上
        if host_window is not None and host_window.isVisible():
            win_rect = QRect(host_window.mapToGlobal(QPoint(0, 0)), host_window.size())
            bounds = win_rect.adjusted(-POPUP_MARGIN + ui_px(6), 0, POPUP_MARGIN - ui_px(6), POPUP_MARGIN).intersected(screen_bounds)
            if bounds.width() < self.width() or bounds.height() < self.height():
                bounds = screen_bounds
        else:
            bounds = screen_bounds
        pos = anchored_position(self.size(), aligned, "below", gap=6 - POPUP_MARGIN, bounds=bounds, align="end")
        self.move(pos)
        self.show()
        self.raise_()


def _activate_layouts_bottom_up(root: QWidget) -> None:
    """自底向上同步激活可见嵌套布局，避免折叠/展开首帧读取到旧 sizeHint 或旧几何。"""
    layouts: list[QLayout] = []

    def _collect(widget: QWidget) -> None:
        if widget.isHidden():
            return
        if widget is not root and isinstance(widget, RevealScrollArea):
            return
        for child in widget.children():
            if child.isWidgetType() and not child.isHidden():
                _collect(child)
        lay = widget.layout()
        if lay is not None:
            layouts.append(lay)

    _collect(root)
    for lay in layouts:
        lay.activate()


def _sync_scroll_child(area: RevealScrollArea, content_widget: QWidget) -> None:
    """将 widgetResizable 滚动容器内页立即对齐视口宽度与最新自然高度，消除延迟 LayoutRequest 裁切。"""
    _activate_layouts_bottom_up(content_widget)
    vp = area.viewport()
    if vp is not None and vp.width() > 0:
        target_w = vp.width()
        target_h = max(vp.height(), max(0, content_widget.sizeHint().height()))
        if content_widget.width() != target_w or content_widget.height() != target_h:
            content_widget.resize(target_w, target_h)
        _activate_layouts_bottom_up(content_widget)


class _CenteredTextButton(QPushButton):
    """纯文字轻量切换钮：用 draw_text_centred 居中绘制，与同排箭头及右侧耗时中心齐平。"""

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(max(ui_px(40), fm.horizontalAdvance(self.text()) + 2), ui_px(24))

    def paintEvent(self, event):
        text = self.text()
        if not text:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            p.setFont(self.font())
            p.setPen(self.palette().color(self.foregroundRole()))
            draw_text_centred(
                p,
                QRectF(self.rect()),
                text,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )


