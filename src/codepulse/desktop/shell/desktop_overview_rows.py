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

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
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
    classify_tool_call,
    format_tool_duration,
    tool_category_label,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin, RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import paint_spinner
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import (
    TEXT_STRATEGY,
    apply_font_weight,
    draw_text_centred,
    load_bundled_fonts,
    remember_font,
    set_ui_height,
    text_brush,
    ui_px,
)
from codepulse.desktop.theme.svg_icon import render_svg
from codepulse.font_catalog import UI_FONT_STACK, UI_FONT_STACK_CSS
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import CenteredLabel, centered_label

_LOG = logging.getLogger(__name__)

# 复用项目统一的中英文字体栈：英文/数字走 Inter，中文走 Noto Sans SC（回退至 Microsoft YaHei UI / Resource Han Rounded CN）。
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
    "search": (
        '<circle cx="7" cy="7" r="4.15"/>'
        '<path d="M10.1 10.1 13.2 13.2"/>'
    ),
    "edit": (
        '<path d="M10.55 2.85a1.55 1.55 0 0 1 2.2 2.2L5.65 12.15l-2.95.75.75-2.95Z"/>'
    ),
    "globe": (
        '<circle cx="8" cy="8" r="5.5"/>'
        '<path d="M2.6 8h10.8"/>'
        '<ellipse cx="8" cy="8" rx="2.35" ry="5.5"/>'
    ),
    "tool": (
        '<path d="M8 2.6 13.4 8 8 13.4 2.6 8Z"/>'
    ),
}


@lru_cache(maxsize=256)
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


def _ov_status_color(tone: str) -> QColor:
    """概览状态卡、语义统计与健康条共享的配色，对齐 Usage 仪表盘与主题色板。"""
    dark = theme.is_dark()
    if tone in ("ok", "done", "positive"):
        return QColor("#4eb883") if dark else QColor("#228059")
    if tone in ("running", "busy", "subagents", "background", "waiting", "accent", "blue"):
        return QColor("#5b8def") if dark else QColor("#3b69da")
    if tone in ("warning", "amber", "blocked", "partial", "notice", "denied"):
        return QColor("#e5a93c") if dark else QColor("#c7753d")
    if tone in ("error", "failed", "danger", "red"):
        return QColor("#f17171") if dark else QColor("#dc2626")
    return theme.token_color("muted")


def _blend_color(base: QColor, tint: QColor, ratio: float) -> QColor:
    t = max(0.0, min(1.0, float(ratio)))
    return QColor(
        round(base.red() * (1.0 - t) + tint.red() * t),
        round(base.green() * (1.0 - t) + tint.green() * t),
        round(base.blue() * (1.0 - t) + tint.blue() * t),
        round(base.alpha() * (1.0 - t) + tint.alpha() * t),
    )


def _ov_tnum_font(size: int = 11, *, weight: int = 500) -> QFont:
    font = _ov_font(size, weight=weight)
    apply_font_weight(font, weight)
    try:
        font.setFeature(font.Tag.fromString("tnum"), 1)
    except Exception:
        pass
    return remember_font(font, size)


class _TimePillLabel(CenteredLabel):
    """右上角等宽数字微胶囊（如 1:14 / 0:10 / 50%），防止计时跳动并提供清晰视觉锚点。"""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._tone = "neutral"  # 'neutral' | 'running' | 'warning' | 'danger'
        self._pad_x = 6
        self._pill_h = 18
        self.setFont(_ov_tnum_font(11, weight=500))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._sync_metrics()

    def set_tone(self, tone: str) -> None:
        norm = tone if tone in ("neutral", "running", "warning", "danger") else "neutral"
        if self._tone != norm:
            self._tone = norm
            self.update()

    def setText(self, text: str) -> None:
        changed = text != self.text()
        super().setText(text)
        if changed:
            self._sync_metrics()
            self.update()

    def _sync_metrics(self) -> None:
        h = ui_px(self._pill_h)
        pad_x = ui_px(self._pad_x)
        fm = QFontMetricsF(self.font())
        txt = self.text()
        adv = fm.horizontalAdvance(txt) if txt else 0.0
        w = max(ui_px(32), int(math.ceil(adv)) + pad_x * 2) if txt else 0
        self.setFixedHeight(h)
        if txt:
            self.setFixedWidth(w)

    def sizeHint(self):
        h = ui_px(self._pill_h)
        txt = self.text()
        if not txt:
            return QSize(0, h)
        fm = QFontMetricsF(self.font())
        return QSize(max(ui_px(32), int(math.ceil(fm.horizontalAdvance(txt))) + ui_px(self._pad_x) * 2), h)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.FontChange):
            self._sync_metrics()

    def paintEvent(self, event):
        txt = self.text()
        if not txt:
            return
        dark = theme.is_dark()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            radius = float(ui_px(6))
            if self._tone == "running":
                accent = _ov_status_color("running")
                bg = QColor(accent)
                bg.setAlpha(38 if dark else 24)
                fg = QColor("#8ab4f8") if dark else accent
            elif self._tone == "warning":
                accent = _ov_status_color("warning")
                bg = QColor(accent)
                bg.setAlpha(34 if dark else 22)
                fg = accent
            elif self._tone == "danger":
                accent = _ov_status_color("error")
                bg = QColor(accent)
                bg.setAlpha(34 if dark else 20)
                fg = accent
            else:
                bg = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 12)
                fg = theme.token_color("ink_soft") if dark else theme.token_color("muted")
            theme.paint_surface(p, self.rect(), radius, fill=bg, border=None)
            p.setFont(self.font())
            p.setPen(fg)
            draw_text_centred(p, QRectF(self.rect()), txt, Qt.AlignmentFlag.AlignCenter)


def _classify_meta_segment(segment: str) -> str | None:
    s = (segment or "").strip()
    if not s:
        return None
    if s.startswith(("执行中", "进行中", "正在处理")):
        return "running"
    if s.startswith("失败") or s == "本轮执行失败":
        return "error"
    if s.startswith(("拒绝", "提示")) or s == "尚有待处理问题":
        return "warning"
    if s.startswith("停止") or s == "已按请求停止":
        return "stopped"
    if s == "全部成功" or s.endswith("步已完成"):
        return "ok"
    return None


class _StatusMetaLabel(CenteredLabel):
    """语义彩色统计行：对外 `.text()` 保持纯文本，内部按 `·` 分段绘制圆点与匹配色标。"""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._font_normal = _ov_tnum_font(11, weight=400)
        self._font_emph = _ov_tnum_font(11, weight=500)
        self._segments: list[tuple[str, str | None]] = []
        self.setProperty("_typographyBaseSize", 11.0)
        self.setFont(self._font_normal)
        self._parse_segments(text)

    def _parse_segments(self, text: str) -> None:
        raw = (text or "").strip()
        if not raw:
            self._segments = []
            return
        parts = [part.strip() for part in raw.split("·") if part.strip()]
        self._segments = [(part, _classify_meta_segment(part)) for part in parts]

    def setText(self, text: str) -> None:
        self._parse_segments(text)
        super().setText(text)
        self.update()

    def sizeHint(self):
        fm = QFontMetricsF(self._font_normal)
        return QSize(super().sizeHint().width(), max(ui_px(16), int(math.ceil(fm.height()))))

    def minimumSizeHint(self):
        return QSize(super().minimumSizeHint().width(), self.sizeHint().height())

    def paintEvent(self, event):
        if not self._segments:
            return
        dark = theme.is_dark()
        rect = QRectF(self.rect())
        cy = rect.center().y()
        muted_col = theme.token_color("muted")
        sep_col = QColor(theme.token_color("faint"))
        sep_col.setAlpha(155 if dark else 145)
        dot_r = float(ui_px(2.1))
        dot_gap = float(ui_px(4))
        sep_pad = float(ui_px(5))
        seg_gap = float(ui_px(8))
        fm_n = QFontMetricsF(self._font_normal)
        fm_e = QFontMetricsF(self._font_emph)
        sep_str = "·"
        sep_w = fm_n.horizontalAdvance(sep_str)

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            x = rect.left()
            max_x = rect.right()

            for idx, (seg_txt, tone) in enumerate(self._segments):
                if x >= max_x - 2.0:
                    break
                has_dot = tone is not None
                if idx > 0:
                    if has_dot:
                        # 带语义圆点的分段直接使用留白分隔，避免 `· •` 双点视觉噪点
                        if x + seg_gap >= max_x - 2.0:
                            break
                        x += seg_gap
                    else:
                        if x + sep_pad * 2.0 + sep_w >= max_x - 2.0:
                            break
                        x += sep_pad
                        p.setFont(self._font_normal)
                        p.setPen(sep_col)
                        draw_text_centred(p, QRectF(x, rect.top(), sep_w + 1.0, rect.height()), sep_str)
                        x += sep_w + sep_pad

                use_emph = tone in ("running", "error", "warning", "ok")
                font = self._font_emph if use_emph else self._font_normal
                fm = fm_e if use_emph else fm_n
                lead = (dot_r * 2.0 + dot_gap) if has_dot else 0.0
                avail = max_x - x - lead
                if avail <= 4.0:
                    break

                if tone == "stopped":
                    fg = muted_col
                elif tone is not None:
                    fg = _ov_status_color(tone)
                else:
                    fg = muted_col

                if has_dot:
                    p.setPen(Qt.PenStyle.NoPen)
                    dot_col = QColor(fg)
                    dot_col.setAlpha(235 if dark else 225)
                    p.setBrush(dot_col)
                    p.drawEllipse(QPointF(x + dot_r, cy - 0.1), dot_r, dot_r)
                    x += lead

                adv = fm.horizontalAdvance(seg_txt)
                draw_txt = seg_txt if adv <= avail + 0.5 else fm.elidedText(seg_txt, Qt.TextElideMode.ElideRight, avail)
                draw_w = min(avail + 1.0, max(1.0, fm.horizontalAdvance(draw_txt) + 1.0))
                p.setFont(font)
                p.setPen(fg)
                draw_text_centred(p, QRectF(x, rect.top(), draw_w, rect.height()), draw_txt)
                x += draw_w


class _PulseStatusBadge(QWidget):
    """28x28 统一几何语义状态徽章：运行态使用项目同款锥形光弧加载环，其余态为锐利矢量符号圆环。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._kind = "idle"
        self._active = False
        self._has_steps = False
        self._has_issues = False
        self._issue_tone = "error"
        self._card_bg: QColor | None = None
        self._phase = 0.0
        self._progress = 0.0
        self.setFixedSize(ui_px(28), ui_px(28))

    def set_state(
        self,
        *,
        kind: str = "idle",
        active: bool = False,
        has_steps: bool = False,
        phase: float = 0.0,
        progress: float = 0.0,
        has_issues: bool = False,
        issue_tone: str = "error",
        card_bg: QColor | None = None,
    ) -> None:
        prog = max(0.0, min(1.0, float(progress or 0.0)))
        flag_issues = bool(has_issues)
        if (
            self._kind != kind
            or self._active != active
            or self._has_steps != has_steps
            or self._has_issues != flag_issues
            or self._issue_tone != issue_tone
            or self._card_bg != card_bg
            or abs(self._progress - prog) > 0.005
            or (active and abs(self._phase - phase) > 0.002)
        ):
            self._kind = kind
            self._active = active
            self._has_steps = has_steps
            self._has_issues = flag_issues
            self._issue_tone = issue_tone
            self._card_bg = QColor(card_bg) if card_bg is not None else None
            self._progress = prog
            self._phase = phase
            self.update()

    def _paint_issue_dot(self, p: QPainter, cx: float, cy: float, rad: float, dark: bool) -> None:
        dot_col = _ov_status_color(self._issue_tone)
        halo_col = QColor(self._card_bg) if self._card_bg is not None else (
            QColor("#181a21") if dark else QColor("#f7f8fa")
        )
        angle = math.radians(44.0)
        dx = cx + math.cos(angle) * (rad - 0.6)
        dy = cy + math.sin(angle) * (rad - 0.6)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo_col)
        p.drawEllipse(QPointF(dx, dy), 4.0, 4.0)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(dx, dy), 2.5, 2.5)

    def paintEvent(self, event):
        dark = theme.is_dark()
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        rad = min(cx, cy) - 1.6
        outer = QRectF(cx - rad, cy - rad, rad * 2.0, rad * 2.0)

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)

            # 1. 运行态：项目统一 conic orbital spinner + 严格同心轨道 + 柔和呼吸内核
            if self._active:
                fg = _ov_status_color("running")
                bg = QColor(fg)
                bg.setAlpha(28 if dark else 18)
                ring_w = 1.85
                track_rect = outer.adjusted(ring_w / 2.0, ring_w / 2.0, -ring_w / 2.0, -ring_w / 2.0)
                track = QColor(fg)
                track.setAlpha(46 if dark else 36)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bg)
                p.drawEllipse(outer)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(track, ring_w))
                p.drawEllipse(track_rect)

                spin_phase = (self._phase * 4.5) % 1.0
                paint_spinner(p, outer, fg, spin_phase, thickness=ring_w, head=True)

                pulse = 0.5 + 0.5 * math.sin(self._phase * math.tau * 3.0)
                core_r = 2.0 + pulse * 0.55
                core = QColor(fg)
                core.setAlpha(int(180 + pulse * 65))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(core)
                p.drawEllipse(QPointF(cx, cy), core_r, core_r)
                return

            # 2. 已失败：玫瑰红圆环 + 平衡叉号
            if self._kind == "failed":
                fg = _ov_status_color("error")
                bg = QColor(fg)
                bg.setAlpha(32 if dark else 22)
                ring = QColor(fg)
                ring.setAlpha(96 if dark else 78)
                p.setBrush(bg)
                p.setPen(QPen(ring, 1.15))
                p.drawEllipse(outer)
                p.setPen(QPen(fg, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx - 3.4, cy - 3.4), QPointF(cx + 3.4, cy + 3.4))
                p.drawLine(QPointF(cx + 3.4, cy - 3.4), QPointF(cx - 3.4, cy + 3.4))
                return

            # 3. 未完成（blocked）：暖琥珀色圆环 + 感叹号，与致命失败区分开
            if self._kind == "blocked":
                fg = _ov_status_color("warning")
                bg = QColor(fg)
                bg.setAlpha(30 if dark else 22)
                ring = QColor(fg)
                ring.setAlpha(92 if dark else 74)
                p.setBrush(bg)
                p.setPen(QPen(ring, 1.15))
                p.drawEllipse(outer)
                p.setPen(QPen(fg, 1.85, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx, cy - 4.1), QPointF(cx, cy + 0.9))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fg)
                p.drawEllipse(QPointF(cx, cy + 4.1), 1.15, 1.15)
                return

            # 4. 部分完成：暖琥珀色进度弧 + 横线
            if self._kind == "partial":
                fg = _ov_status_color("warning")
                bg = QColor(fg)
                bg.setAlpha(28 if dark else 20)
                track = QColor(fg)
                track.setAlpha(58 if dark else 48)
                p.setBrush(bg)
                p.setPen(QPen(track, 1.35))
                p.drawEllipse(outer)
                frac = self._progress if 0.08 < self._progress < 0.96 else 0.62
                p.setPen(QPen(fg, 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawArc(outer, 90 * 16, -int(round(frac * 360.0 * 16)))
                p.drawLine(QPointF(cx - 3.4, cy), QPointF(cx + 3.4, cy))
                return

            # 5. 等待授权/补充：蓝环 + 双竖暂停
            if self._kind == "waiting":
                fg = _ov_status_color("waiting")
                bg = QColor(fg)
                bg.setAlpha(30 if dark else 20)
                ring = QColor(fg)
                ring.setAlpha(88 if dark else 70)
                p.setBrush(bg)
                p.setPen(QPen(ring, 1.15))
                p.drawEllipse(outer)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fg)
                p.drawRoundedRect(QRectF(cx - 3.1, cy - 3.5, 2.1, 7.0), 1.0, 1.0)
                p.drawRoundedRect(QRectF(cx + 1.0, cy - 3.5, 2.1, 7.0), 1.0, 1.0)
                return

            # 6. 已停止：中性灰环 + 圆角方块
            if self._kind == "cancelled":
                fg = theme.token_color("muted")
                bg = QColor(255, 255, 255, 14) if dark else QColor(0, 0, 0, 10)
                ring = QColor(255, 255, 255, 44) if dark else QColor(0, 0, 0, 34)
                p.setBrush(bg)
                p.setPen(QPen(ring, 1.1))
                p.drawEllipse(outer)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fg)
                p.drawRoundedRect(QRectF(cx - 3.0, cy - 3.0, 6.0, 6.0), 1.3, 1.3)
                return

            # 7. 静止计划态：中性轨道 + 翠绿完成弧 + 中心圆点
            if self._kind == "plan":
                fg = theme.token_color("ink_soft")
                bg = QColor(255, 255, 255, 12) if dark else QColor(0, 0, 0, 8)
                track = QColor(255, 255, 255, 44) if dark else QColor(0, 0, 0, 34)
                p.setBrush(bg)
                p.setPen(QPen(track, 1.35))
                p.drawEllipse(outer)
                if self._progress > 0.01:
                    arc_col = _ov_status_color("ok")
                    p.setPen(QPen(arc_col, 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawArc(outer, 90 * 16, -int(round(self._progress * 360.0 * 16)))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fg)
                p.drawEllipse(QPointF(cx, cy), 2.1, 2.1)
                return

            # 8. 空闲就绪态：极简素净圆环与微点
            if self._kind == "idle" and not self._has_steps:
                bg = QColor(255, 255, 255, 10) if dark else QColor(0, 0, 0, 8)
                ring = QColor(255, 255, 255, 36) if dark else QColor(0, 0, 0, 28)
                p.setBrush(bg)
                p.setPen(QPen(ring, 1.1))
                p.drawEllipse(outer)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(theme.token_color("muted"))
                p.drawEllipse(QPointF(cx, cy), 2.0, 2.0)
                return

            # 9. 已完成：翠绿圆环 + 对勾；若含失败/异常项则在右下缘点缀微型指示点
            fg = _ov_status_color("ok")
            bg = QColor(fg)
            bg.setAlpha(30 if dark else 20)
            ring = QColor(fg)
            ring.setAlpha(88 if dark else 68)
            p.setBrush(bg)
            p.setPen(QPen(ring, 1.15))
            p.drawEllipse(outer)
            check = QPainterPath()
            check.moveTo(cx - 4.3, cy + 0.15)
            check.lineTo(cx - 1.25, cy + 3.25)
            check.lineTo(cx + 4.55, cy - 2.9)
            p.setPen(QPen(fg, 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(check)
            if self._has_issues:
                self._paint_issue_dot(p, cx, cy, rad, dark)


class _StatusSummaryCard(QFrame):
    """任务进度顶部摘要卡：遵循项目“以线为边缘”规范自绘 1 物理像素内描边与轻柔语义晕染。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("overviewStatusCard")
        self._status_kind = "idle"
        self._active = False
        self._has_issues = False
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.sync_theme()

    def set_status_tone(self, kind: str, *, active: bool = False, has_issues: bool = False) -> None:
        flag_active = bool(active)
        flag_issues = bool(has_issues)
        if self._status_kind != kind or self._active != flag_active or self._has_issues != flag_issues:
            self._status_kind = kind
            self._active = flag_active
            self._has_issues = flag_issues
            self.update()

    def surface_base_color(self) -> QColor:
        return QColor("#181a21") if theme.is_dark() else QColor("#f7f8fa")

    def sync_theme(self) -> None:
        self.update()

    def paintEvent(self, event):
        radius = float(ui_px(12))
        with QPainter(self) as p:
            if theme.paint_animation_surface(self, p, self.rect(), radius, hover=False):
                return
            dark = theme.is_dark()
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            base_fill = self.surface_base_color()
            base_border = QColor("#282b36") if dark else QColor("#e3e6ec")

            if self._active or self._status_kind in ("busy", "subagents", "background", "waiting"):
                tint_col = _ov_status_color("running")
                glow_alpha = 24 if dark else 15
                border_mix = 0.18 if dark else 0.16
            elif self._status_kind == "failed":
                tint_col = _ov_status_color("error")
                glow_alpha = 26 if dark else 15
                border_mix = 0.20 if dark else 0.18
            elif self._status_kind in ("blocked", "partial"):
                tint_col = _ov_status_color("warning")
                glow_alpha = 24 if dark else 16
                border_mix = 0.20 if dark else 0.18
            elif self._status_kind == "done":
                tint_col = _ov_status_color("ok")
                glow_alpha = (16 if self._has_issues else 22) if dark else (10 if self._has_issues else 14)
                border_mix = 0.12 if self._has_issues else 0.16
            else:
                tint_col = None
                glow_alpha = 0
                border_mix = 0.0

            outer = QRectF(self.rect())
            theme.paint_surface(p, outer, radius, fill=base_fill, border=None)

            if tint_col is not None or dark:
                p.save()
                clip = QPainterPath()
                snapped, _ratio = theme._snapped_surface_rect(p, outer)
                clip.addRoundedRect(snapped, min(radius, snapped.width() / 2.0, snapped.height() / 2.0), min(radius, snapped.width() / 2.0, snapped.height() / 2.0))
                p.setClipPath(clip)
                if tint_col is not None and glow_alpha > 0:
                    center = QPointF(snapped.left() + float(ui_px(25)), snapped.top() + float(ui_px(24)))
                    grad_r = max(float(ui_px(120)), snapped.width() * 0.56)
                    glow = QRadialGradient(center, grad_r)
                    c0 = QColor(tint_col)
                    c0.setAlpha(glow_alpha)
                    c1 = QColor(tint_col)
                    c1.setAlpha(0)
                    glow.setColorAt(0.0, c0)
                    glow.setColorAt(1.0, c1)
                    p.fillRect(snapped, glow)
                if dark:
                    # 极淡的顶缘内高光，勾勒冷黑曜石卡面的精密质感
                    spec = QLinearGradient(snapped.left(), snapped.top(), snapped.right(), snapped.top())
                    spec.setColorAt(0.0, QColor(255, 255, 255, 0))
                    spec.setColorAt(0.18, QColor(255, 255, 255, 16))
                    spec.setColorAt(0.82, QColor(255, 255, 255, 16))
                    spec.setColorAt(1.0, QColor(255, 255, 255, 0))
                    p.setPen(QPen(spec, 1.0))
                    p.drawLine(QPointF(snapped.left() + radius, snapped.top() + 0.5), QPointF(snapped.right() - radius, snapped.top() + 0.5))
                p.restore()

            border_col = _blend_color(base_border, tint_col, border_mix) if tint_col is not None else base_border
            theme.paint_surface(p, outer, radius, fill=None, border=border_col)


class _ToolBreakdownBar(QWidget):
    """无结构化步骤时的 5px 一体式胶囊健康条：内嵌轨道 + 分隔缝 + 运行态微光 + 点击筛选异常。"""

    filterRequested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._counts: dict[str, int] = {}
        self._active = False
        self._phase = 0.0
        self._hovered = False
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedHeight(ui_px(5))

    def sizeHint(self):
        return QSize(ui_px(160), ui_px(5))

    def _has_issues(self) -> bool:
        return (self._counts.get("error", 0) + self._counts.get("notice", 0)) > 0

    def set_counts(
        self,
        *,
        ok: int = 0,
        running: int = 0,
        notice: int = 0,
        denied: int = 0,
        error: int = 0,
        stopped: int = 0,
        active: bool = False,
        phase: float = 0.0,
    ) -> None:
        counts = {
            "ok": max(0, int(ok)),
            "running": max(0, int(running)),
            "notice": max(0, int(notice) + int(denied)),
            "error": max(0, int(error)),
            "stopped": max(0, int(stopped)),
        }
        flag_active = bool(active)
        changed = (counts != self._counts) or (flag_active != self._active)
        shimmer_changed = flag_active and counts.get("running", 0) > 0 and abs(self._phase - phase) > 0.015
        if changed or shimmer_changed:
            self._counts = counts
            self._active = flag_active
            self._phase = phase
            self.setCursor(
                Qt.CursorShape.PointingHandCursor if self._has_issues() else Qt.CursorShape.ArrowCursor
            )
            self.update()
        else:
            self._phase = phase

    def enterEvent(self, event):
        if not self._hovered:
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._has_issues() and self.rect().contains(event.position().toPoint()):
            self.filterRequested.emit("issues")
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        total = sum(self._counts.values())
        dark = theme.is_dark()
        w = float(self.width())
        h = float(self.height())
        r = h / 2.0
        full = QRectF(0.0, 0.0, w, h)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)

            track = QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 15)
            p.setBrush(track)
            p.drawRoundedRect(full, r, r)
            if total <= 0:
                return

            clip = QPainterPath()
            clip.addRoundedRect(full, r, r)
            p.setClipPath(clip)

            palette = (
                ("ok", _ov_status_color("ok")),
                ("running", _ov_status_color("running")),
                ("notice", _ov_status_color("warning")),
                ("error", _ov_status_color("error")),
                ("stopped", theme.token_color("muted")),
            )
            active_segs = [(k, col, self._counts.get(k, 0)) for k, col in palette if self._counts.get(k, 0) > 0]
            gap = 2.0 if len(active_segs) > 1 else 0.0
            avail_w = max(1.0, w - gap * (len(active_segs) - 1))
            min_seg = min(5.0, avail_w / max(1, len(active_segs)))

            raw_widths = [max(min_seg, avail_w * cnt / float(total)) for _k, _col, cnt in active_segs]
            raw_sum = sum(raw_widths)
            if raw_sum > avail_w and raw_sum > 0.0:
                scale = avail_w / raw_sum
                raw_widths = [sw * scale for sw in raw_widths]

            x = 0.0
            for idx, (key, base_col, _cnt) in enumerate(active_segs):
                seg_w = raw_widths[idx] if idx < len(active_segs) - 1 else max(0.0, w - x)
                seg_rect = QRectF(x, 0.0, seg_w, h)
                col = QColor(base_col)
                if self._hovered and key in ("error", "notice"):
                    col = col.lighter(112 if dark else 108)
                elif key == "ok":
                    col.setAlpha(218 if dark else 225)
                p.setBrush(col)
                p.drawRect(seg_rect)

                if key == "running" and self._active and seg_w > 12.0:
                    sx = seg_rect.left() + (self._phase * 1.4 - 0.2) * seg_rect.width()
                    sw = max(10.0, seg_rect.width() * 0.26)
                    shimmer = QLinearGradient(sx - sw, 0.0, sx + sw, 0.0)
                    shimmer.setColorAt(0.0, QColor(255, 255, 255, 0))
                    shimmer.setColorAt(0.5, QColor(255, 255, 255, 58 if dark else 74))
                    shimmer.setColorAt(1.0, QColor(255, 255, 255, 0))
                    p.setBrush(shimmer)
                    p.drawRect(seg_rect)
                x += seg_w + gap


_FILTER_CHIP_PAD_X = 5
_FILTER_CHIP_PAD_Y = 2
_FILTER_CHIP_HEIGHT = 26  # 含上下各 2px 安全余量，保证 1px 圆角描边与底角在任意分数 DPR 偏移下绝不裁切


def _snap_rect_device_px(painter: QPainter, raw: QRectF) -> tuple[QRectF, float, float, float]:
    """按 painter 真实 deviceTransform（含父控件分数像素偏移）把描边外框吸到物理像素中心。"""
    dt = painter.deviceTransform()
    dpr = max(1.0, float(dt.m11() or painter.device().devicePixelRatioF() or 1.0))
    ox, oy = float(dt.dx()), float(dt.dy())
    l_px = math.floor(ox + raw.left() * dpr + 0.5) + 0.5
    t_px = math.floor(oy + raw.top() * dpr + 0.5) + 0.5
    r_px = math.floor(ox + raw.right() * dpr + 0.5) - 0.5
    b_px = math.floor(oy + raw.bottom() * dpr + 0.5) - 0.5
    snapped = QRectF(
        (l_px - ox) / dpr,
        (t_px - oy) / dpr,
        max(0.0, (r_px - l_px) / dpr),
        max(0.0, (b_px - t_px) / dpr),
    )
    return snapped, dpr, ox, oy


class _ToolFilterChip(QPushButton):
    """自绘工具筛选胶囊：按墨迹外接框精确垂直居中，标签与计数分层呈现。"""

    def __init__(self, key: str, label: str, *, tone: str = "neutral", parent=None):
        super().__init__(label, parent)
        self.filter_key = key
        self._tone = tone
        self._active = False
        self._hovered = False
        self._label_part = ""
        self._count_part = ""
        self._font_normal = _ov_font(11, weight=400)
        self._font_normal.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._font_active = _ov_font(11, weight=500)
        self._font_active.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        self._split_text(label)
        self.setObjectName("overviewToolFilterChip")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(ui_px(_FILTER_CHIP_HEIGHT))
        self.setFlat(True)

    def _split_text(self, label: str) -> None:
        raw = (label or "").strip()
        if " " in raw:
            left, right = raw.rsplit(" ", 1)
            if right.isdigit():
                self._label_part, self._count_part = left, right
                return
        self._label_part, self._count_part = raw, ""

    def set_chip_state(self, label: str, *, active: bool, tone: str = "neutral") -> None:
        self._active = bool(active)
        self._tone = tone
        if self.text() != label:
            self.setText(label)
        self._split_text(label)
        self.updateGeometry()
        self.update()

    def _measure_parts(self, dpr: float) -> tuple[float, float, float, float, float]:
        px = self._font_active.pixelSize()
        dpr_k = round(max(1.0, float(dpr or 1.0)), 2)
        lx, _ly, lw = _pill_ink_metrics(px, 500, self._label_part, dpr_k)
        if self._count_part:
            cx, _cy, cw = _pill_ink_metrics(px, 500, self._count_part, dpr_k)
        else:
            cx, cw = 0.0, 0.0
        has_dot = self._tone in ("danger", "warning")
        dot_span = (4.0 + 3.5) if has_dot else 0.0
        return lx, lw, cx, cw, dot_span

    def _content_width(self, dpr: float) -> float:
        _lx, lw, _cx, cw, dot_span = self._measure_parts(dpr)
        inner_gap = 3.0 if self._count_part else 0.0
        return dot_span + lw + inner_gap + cw

    def visual_ink_right(self) -> float:
        """返回芯片内真实可见墨迹右缘（相对本控件左边），不含右侧透明留白。"""
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        return self.width() / 2.0 + self._content_width(dpr) / 2.0

    def visual_ink_left(self) -> float:
        """返回芯片内真实可见墨迹左缘（相对本控件左边），不含左侧透明留白。"""
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        return self.width() / 2.0 - self._content_width(dpr) / 2.0

    def pill_inset_x(self) -> float:
        return 0.5

    def sizeHint(self):
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        pad_x = float(ui_px(_FILTER_CHIP_PAD_X))
        w = int(math.ceil(pad_x * 2 + self._content_width(dpr)))
        return QSize(max(ui_px(28), w), ui_px(_FILTER_CHIP_HEIGHT))

    def sync_theme(self) -> None:
        self.update()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._hovered = True
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._hovered = False
        self.update()

    def hideEvent(self, event):
        self._hovered = False
        super().hideEvent(event)

    def paintEvent(self, event):
        dark = theme.is_dark()
        inset_y = float(ui_px(_FILTER_CHIP_PAD_Y))
        raw_pill = QRectF(self.rect()).adjusted(0.5, inset_y, -0.5, -inset_y)
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            rect, dpr, _ox, _oy = _snap_rect_device_px(p, raw_pill)
            radius = float(ui_px(6))

            if self._active:
                if self._tone == "danger":
                    bg = QColor(248, 113, 113, 38) if dark else QColor(229, 72, 77, 26)
                    bd = QColor(248, 113, 113, 78) if dark else QColor(229, 72, 77, 60)
                elif self._tone == "warning":
                    bg = QColor(214, 180, 117, 38) if dark else QColor(180, 83, 9, 24)
                    bd = QColor(214, 180, 117, 78) if dark else QColor(180, 83, 9, 56)
                else:
                    bg = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 15)
                    bd = QColor(255, 255, 255, 32) if dark else QColor(0, 0, 0, 24)
                pen = QPen(bd, 1.0)
                pen.setCosmetic(True)
                p.setPen(pen)
                p.setBrush(bg)
                p.drawRoundedRect(rect, radius, radius)
            elif self._hovered:
                bg = QColor(255, 255, 255, 13) if dark else QColor(0, 0, 0, 10)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bg)
                p.drawRoundedRect(rect, radius, radius)

            if self._tone == "danger":
                dot_col = theme.token_color("danger_ink")
                lbl_col = QColor(dot_col)
                lbl_col.setAlpha(255 if (self._active or self._hovered) else 235)
                cnt_col = QColor(dot_col)
                cnt_col.setAlpha(218 if (self._active or self._hovered) else 192)
            elif self._tone == "warning":
                dot_col = theme.token_color("warning")
                lbl_col = QColor(dot_col)
                lbl_col.setAlpha(255 if (self._active or self._hovered) else 235)
                cnt_col = QColor(dot_col)
                cnt_col.setAlpha(218 if (self._active or self._hovered) else 192)
            else:
                dot_col = None
                if self._active:
                    lbl_col = theme.token_color("ink")
                    cnt_col = theme.token_color("ink_soft")
                elif self._hovered:
                    lbl_col = theme.token_color("ink")
                    cnt_col = theme.token_color("muted")
                else:
                    lbl_col = theme.token_color("muted")
                    cnt_col = theme.token_color("faint")

            lx, lw, cx, cw, dot_span = self._measure_parts(dpr)
            inner_gap = 3.0 if self._count_part else 0.0
            content_w = dot_span + lw + inner_gap + cw
            cy = rect.center().y()
            cur_x = rect.center().x() - content_w / 2.0

            if dot_col is not None:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(dot_col)
                p.drawEllipse(QPointF(cur_x + 2.0, cy), 2.0, 2.0)
                cur_x += dot_span

            # 11px 下统一用 500 字重配合 text_brush 灰度抗锯齿，既消除 ClearType 彩边又避免小字号笔画断虚；
            # 主次层级通过文字与数字的颜色对比区分。
            p.setFont(self._font_active)
            p.setPen(QPen(text_brush(lbl_col), 0))
            lbl_adv = QFontMetricsF(self._font_active).horizontalAdvance(self._label_part)
            draw_text_centred(
                p,
                QRectF(cur_x + lw / 2.0 - lx, rect.top(), lbl_adv + 4.0, rect.height()),
                self._label_part,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            )
            cur_x += lw + inner_gap

            if self._count_part:
                p.setFont(self._font_active)
                p.setPen(QPen(text_brush(cnt_col), 0))
                cnt_adv = QFontMetricsF(self._font_active).horizontalAdvance(self._count_part)
                draw_text_centred(
                    p,
                    QRectF(cur_x + cw / 2.0 - cx, rect.top(), cnt_adv + 4.0, rect.height()),
                    self._count_part,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
                )


class _ToolFilterStrip(QWidget):
    """通栏齐边筛选条：分类均分对齐，异常项独立靠右并以视觉居中的发丝竖线分隔。"""

    def __init__(self, on_select, parent=None):
        super().__init__(parent)
        self._on_select = on_select
        self._chips: list[_ToolFilterChip] = []
        self._specs: list[tuple[str, str, str]] = []
        self._active_key = "all"
        self._divider_x: float | None = None
        self.setFixedHeight(ui_px(_FILTER_CHIP_HEIGHT))

    def set_facets(self, specs: list[tuple[str, str, str]], active_key: str) -> None:
        self._specs = list(specs)
        self._active_key = active_key
        while len(self._chips) > len(specs):
            chip = self._chips.pop()
            chip.hide()
            chip.deleteLater()
        for idx, (key, label, tone) in enumerate(specs):
            if idx < len(self._chips):
                chip = self._chips[idx]
                chip.filter_key = key
            else:
                chip = _ToolFilterChip(key, label, tone=tone, parent=self)
                chip.clicked.connect(lambda _=False, c=chip: self._on_select(c.filter_key))
                self._chips.append(chip)
            chip.set_chip_state(label, active=(key == active_key), tone=tone)
        self._fit_chips()

    def _fit_chips(self) -> None:
        self._divider_x = None
        if not self._chips:
            return
        left_pad = ui_px(6)
        right_pad = ui_px(11)
        total_w = self.width() if self.width() > 0 else ui_px(265)
        avail = max(ui_px(120), total_w - left_pad - right_pad)
        chip_h = ui_px(_FILTER_CHIP_HEIGHT)
        y = max(0, (self.height() - chip_h) // 2)

        issue_chip = next((c for c in self._chips if c.filter_key == "issues"), None)
        regular_chips = [c for c in self._chips if c is not issue_chip]

        # 预留足够分隔带：最后一个分类的**文字右缘**到异常胶囊**左描边**两侧间距完全对称
        div_band = ui_px(13) if issue_chip is not None else 0
        min_gap = ui_px(2)
        max_gap = ui_px(12)

        issue_w = issue_chip.sizeHint().width() if issue_chip is not None else 0
        reg_avail = max(0, avail - issue_w - div_band)

        visible_reg: list[_ToolFilterChip] = []
        used = 0
        for idx, chip in enumerate(regular_chips):
            cw = chip.sizeHint().width()
            must_show = idx == 0 or chip.filter_key == self._active_key
            needed = cw + (min_gap if visible_reg else 0)
            if must_show or (used + needed <= reg_avail):
                visible_reg.append(chip)
                used += needed
            else:
                chip.hide()

        while len(visible_reg) > 1 and used > reg_avail:
            drop_idx = next(
                (i for i in range(len(visible_reg) - 1, 0, -1) if visible_reg[i].filter_key != self._active_key),
                None,
            )
            if drop_idx is None:
                break
            dropped = visible_reg.pop(drop_idx)
            dropped.hide()
            used = sum(c.sizeHint().width() for c in visible_reg) + min_gap * max(0, len(visible_reg) - 1)

        reg_sum = sum(c.sizeHint().width() for c in visible_reg)
        n_reg = len(visible_reg)
        if n_reg >= 2:
            raw_gap = (reg_avail - reg_sum) / float(n_reg - 1)
            gap = max(float(min_gap), min(float(max_gap), raw_gap)) if issue_chip is not None else max(float(min_gap), raw_gap)
            if issue_chip is None and n_reg <= 3:
                gap = min(gap, float(ui_px(12)))
        else:
            gap = 0.0

        cur_x = float(left_pad)
        for chip in visible_reg:
            cw = chip.sizeHint().width()
            chip.setGeometry(int(round(cur_x)), y, cw, chip_h)
            chip.show()
            cur_x += cw + gap

        if issue_chip is not None:
            ix = left_pad + avail - issue_w
            issue_chip.setGeometry(ix, y, issue_w, chip_h)
            issue_chip.show()
            if visible_reg:
                last_chip = visible_reg[-1]
                # 按最后一个分类的实际字形右缘与异常胶囊左边框取精确中点，避免竖线偏靠胶囊
                last_ink_right = last_chip.x() + last_chip.visual_ink_right()
                issue_pill_left = ix + issue_chip.pill_inset_x()
                self._divider_x = (last_ink_right + issue_pill_left) / 2.0
        self.update()

    def paintEvent(self, event):
        if self._divider_x is None:
            return
        inset_y = float(ui_px(_FILTER_CHIP_PAD_Y))
        raw_pill = QRectF(0.0, inset_y, float(self.width()), max(1.0, float(self.height()) - inset_y * 2.0))
        with QPainter(self) as p:
            snapped, dpr, ox, oy = _snap_rect_device_px(p, raw_pill)
            cy = snapped.center().y()
            x_px = math.floor(ox + self._divider_x * dpr + 0.5) + 0.5
            x = (x_px - ox) / dpr
            y_top_px = round(oy + (cy - 5.0) * dpr)
            y_bot_px = round(oy + (cy + 5.0) * dpr)
            col = QColor(255, 255, 255, 36) if theme.is_dark() else QColor(0, 0, 0, 26)
            pen = QPen(col, 1.0)
            pen.setCosmetic(True)
            p.setPen(pen)
            p.drawLine(QPointF(x, (y_top_px - oy) / dpr), QPointF(x, (y_bot_px - oy) / dpr))

    def sync_theme(self) -> None:
        for chip in self._chips:
            chip.sync_theme()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_chips()


class _ScrollFadeOverlay(QWidget):
    """覆盖在滚动视口底缘的轻柔渐隐遮罩，穿透鼠标事件且不阻挡文字选择。"""

    def __init__(self, viewport: QWidget, scroll_area: RevealScrollArea):
        super().__init__(viewport)
        self._scroll = scroll_area
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def sync_geometry(self) -> None:
        vp = self.parentWidget()
        if vp is None:
            return
        sb = self._scroll.verticalScrollBar()
        has_below = sb.maximum() > 0 and sb.value() < sb.maximum()
        fade_h = min(ui_px(22), max(0, vp.height() // 3))
        if has_below and fade_h > 4 and vp.width() > 0:
            self.setGeometry(0, vp.height() - fade_h, vp.width(), fade_h)
            self.raise_()
            self.show()
        else:
            self.hide()

    def paintEvent(self, event):
        grad = QLinearGradient(0.0, 0.0, 0.0, float(self.height()))
        base = QColor(theme.token_color("sheet"))
        top = QColor(base)
        top.setAlpha(0)
        mid = QColor(base)
        mid.setAlpha(175)
        grad.setColorAt(0.0, top)
        grad.setColorAt(0.55, mid)
        grad.setColorAt(1.0, base)
        with QPainter(self) as p:
            p.fillRect(self.rect(), grad)


class _ToolFadeScrollArea(ContainWheelMixin, RevealScrollArea):
    """带底缘渐隐提示的受控滚动容器，避免最后一行文字被生硬截断。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fade = _ScrollFadeOverlay(self.viewport(), self)
        self.verticalScrollBar().valueChanged.connect(self._sync_fade)
        self.verticalScrollBar().rangeChanged.connect(self._sync_fade)

    def _sync_fade(self, *_args) -> None:
        self._fade.sync_geometry()

    def sync_theme(self) -> None:
        self._fade.update()
        self._fade.sync_geometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fade.sync_geometry()

    def showEvent(self, event):
        super().showEvent(event)
        self._fade.sync_geometry()


class _StepProgressBar(QWidget):
    """单色瑞士表盘式点阵胶囊进度条：细边框胶囊 + 已完成进度填充 + 18 颗等距微点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._statuses: tuple[str, ...] = ()
        self._active = False
        self._phase = 0.0
        self.setFixedHeight(ui_px(8))

    def sizeHint(self):
        return QSize(ui_px(160), ui_px(8))

    def set_progress(self, statuses: tuple[str, ...], *, active: bool = False, phase: float = 0.0) -> None:
        if self._statuses != statuses or self._active != active or (active and abs(self._phase - phase) > 0.02):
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

            bg_col = QColor(255, 255, 255, 14) if dark else QColor(0, 0, 0, 12)
            border_col = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 18)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg_col)
            p.drawRoundedRect(full, r, r)

            fill_w = full.width() * ratio
            if fill_w > 1.0:
                p.save()
                clip = QPainterPath()
                clip.addRoundedRect(full, r, r)
                p.setClipPath(clip)
                fill_col = QColor(theme.token_color("positive"))
                fill_col.setAlpha(110 if dark else 95)
                p.setBrush(fill_col)
                p.drawRect(QRectF(full.left(), full.top(), fill_w, full.height()))
                if self._active:
                    sx = full.left() + (self._phase * 1.4 - 0.2) * full.width()
                    sw = max(24.0, full.width() * 0.22)
                    shimmer = QLinearGradient(sx - sw, 0.0, sx + sw, 0.0)
                    sc = QColor(255, 255, 255, 0)
                    sh = QColor(255, 255, 255, 38 if dark else 95)
                    shimmer.setColorAt(0.0, sc)
                    shimmer.setColorAt(0.5, sh)
                    shimmer.setColorAt(1.0, sc)
                    p.setBrush(shimmer)
                    p.drawRect(full)
                p.restore()

            n_dots = 18
            pad_x = 6.0
            span_w = max(1.0, full.width() - pad_x * 2.0)
            cy = full.center().y()
            dot_done = QColor(235, 244, 240, 210) if dark else QColor(34, 128, 89, 190)
            dot_rem = QColor(255, 255, 255, 42) if dark else QColor(0, 0, 0, 34)
            for idx in range(n_dots):
                dx = full.left() + pad_x + (idx / float(n_dots - 1)) * span_w
                is_filled = (dx - full.left()) <= fill_w
                p.setBrush(dot_done if is_filled else dot_rem)
                p.drawEllipse(QPointF(dx, cy), 0.95, 0.95)

            if 0.02 < ratio < 0.99:
                tick_x = full.left() + fill_w
                tick_col = theme.token_color("positive")
                p.setBrush(tick_col)
                p.drawRoundedRect(QRectF(tick_x - 1.0, full.top() + 1.5, 2.0, max(3.0, full.height() - 3.0)), 1.0, 1.0)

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
                col = QColor(theme.token_color("positive"))
                col.setAlpha(210 if theme.is_dark() else 220)
                p.setPen(QPen(col, 1.25))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rect)
                check = QPainterPath()
                w, h = rect.width(), rect.height()
                check.moveTo(rect.left() + w * 0.28, rect.top() + h * 0.52)
                check.lineTo(rect.left() + w * 0.44, rect.top() + h * 0.68)
                check.lineTo(rect.left() + w * 0.73, rect.top() + h * 0.36)
                p.setPen(QPen(col, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPath(check)
            else:
                p.setPen(QPen(theme.token_color("faint"), 1.25))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rect)


_TOOL_CATEGORY_ICONS: dict[str, str] = {
    "read": "file",
    "edit": "edit",
    "search": "search",
    "run": "terminal",
    "agent": "subagent",
    "web": "globe",
    "other": "tool",
}


class _TimelineRailDot(QWidget):
    """工具调用时间线左侧竖线与语义分类图标节点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = "ok"
        self._category = "other"
        self._has_prev = False
        self._has_next = False
        self._phase = 0.0
        self.setFixedWidth(ui_px(18))

    def set_state(
        self,
        status: str,
        *,
        has_prev: bool,
        has_next: bool,
        category: str = "other",
        phase: float = 0.0,
    ) -> None:
        if (
            self._status != status
            or self._category != category
            or self._has_prev != has_prev
            or self._has_next != has_next
            or (status == "running" and abs(self._phase - phase) > 0.01)
        ):
            self._status = status
            self._category = category
            self._has_prev = has_prev
            self._has_next = has_next
            self._phase = phase
            self.update()

    def paintEvent(self, event):
        dark = theme.is_dark()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            line_col = QColor(255, 255, 255, 28) if dark else QColor(0, 0, 0, 22)
            p.setPen(QPen(line_col, 1.0))
            gap = 8.5
            if self._has_prev and cy - gap > 0.0:
                p.drawLine(QPointF(cx, 0.0), QPointF(cx, cy - gap))
            if self._has_next and cy + gap < float(self.height()):
                p.drawLine(QPointF(cx, cy + gap), QPointF(cx, float(self.height())))

            if self._status == "running":
                ring = QRectF(cx - 5.5, cy - 5.5, 11.0, 11.0)
                col = theme.token_color("link") if dark else theme.token_color("accent")
                paint_spinner(p, ring, col, self._phase, thickness=1.5, head=True)
                return

            if self._status == "error":
                hex_col = theme.token("danger_ink")
            elif self._status in ("denied", "notice"):
                hex_col = theme.token("warning")
            elif self._status == "stopped":
                hex_col = theme.token("muted")
            else:
                hex_col = theme.token("ink_soft")

            icon_sz = ui_px(12)
            dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
            icon_name = _TOOL_CATEGORY_ICONS.get(self._category, "tool")
            pm = _svg_pixmap(icon_name, hex_col, dpr, icon_sz, stroke=1.35)
            draw_x = cx - (pm.width() / dpr) / 2.0
            draw_y = cy - (pm.height() / dpr) / 2.0
            p.drawPixmap(QPointF(draw_x, draw_y), pm)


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
        stop_policy = self.stop_button.sizePolicy()
        stop_policy.setRetainSizeWhenHidden(True)
        self.stop_button.setSizePolicy(stop_policy)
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
            tip += f" · {item.last_activity}"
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
        cancel_policy = self.cancel_button.sizePolicy()
        cancel_policy.setRetainSizeWhenHidden(True)
        self.cancel_button.setSizePolicy(cancel_policy)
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
    """任务进度步骤行：单行清爽省略，进行中自带柔和圆角条与左侧细强调竖标。"""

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

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._status == "in_progress":
            with QPainter(self) as p:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                bar_col = theme.token_color("link") if theme.is_dark() else theme.token_color("accent")
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bar_col)
                h = max(10.0, float(self.height()) - 14.0)
                p.drawRoundedRect(QRectF(2.0, (self.height() - h) / 2.0, 2.0, h), 1.0, 1.0)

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
            self.update()
        self._sync_elide()


_TOOL_STATUS_META: dict[str, tuple[str, str]] = {
    "error": ("失败", "danger_ink"),
    "denied": ("拒绝", "warning"),
    "notice": ("注意", "warning"),
    "stopped": ("停止", "muted"),
}

_TOOL_STATUS_TOOLTIP: dict[str, str] = {
    "ok": "已完成",
    "running": "执行中",
    "error": "执行失败",
    "denied": "已拒绝",
    "notice": "已恢复/提示",
    "stopped": "已停止",
}


class _ToolCallRow(QWidget):
    """工具调用时间线单行：语义分类图标 + 纯净目标文本 + 重名目录提示 + 耗时/状态右标签。"""
    _font_metrics_cache: tuple[str, QFontMetrics] | None = None

    def __init__(self, item: ToolCallItem, parent=None):
        super().__init__(parent)
        self.tool_id = item.tool_id
        self._name_raw = item.name
        self._summary_raw = item.summary
        self._detail_raw = getattr(item, "detail", "") or ""
        self._dup_hint = ""
        self._category = classify_tool_call(item.name)
        self._dur_tone = "faint"
        self.setObjectName("overviewToolRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        set_ui_height(self, 26)
        theme.style_widget(
            self,
            "QWidget#overviewToolRow { background:transparent; border-radius:6px; }"
            "QWidget#overviewToolRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 7, 0)
        layout.setSpacing(6)

        self.rail = _TimelineRailDot(self)
        layout.addWidget(self.rail, 0)

        self.name_label = centered_label("", "overviewToolName")
        self.name_label.setObjectName("overviewToolName")
        self.name_label.set_selectable(True)
        self.name_label.setFont(_ov_font(12, weight=400))
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.name_label, 1)

        self.hint_label = centered_label("", "overviewToolHint")
        self.hint_label.setObjectName("overviewToolHint")
        self.hint_label.setFont(_ov_font(11, weight=400))
        self.hint_label.hide()
        layout.addWidget(self.hint_label, 0)

        self.dur_label = centered_label("", "overviewToolDur")
        self.dur_label.setObjectName("overviewToolDur")
        self.dur_label.setFont(_ov_font(11, weight=400))
        layout.addWidget(self.dur_label, 0)

    def update_item(
        self,
        item: ToolCallItem,
        *,
        has_prev: bool,
        has_next: bool,
        now: float,
        dup_hint: str = "",
        phase: float = 0.0,
    ) -> None:
        self.tool_id = item.tool_id
        self._name_raw = item.name
        self._summary_raw = item.summary
        self._detail_raw = getattr(item, "detail", "") or ""
        self._dup_hint = dup_hint
        self._category = classify_tool_call(item.name)
        self.rail.set_state(
            item.status,
            has_prev=has_prev,
            has_next=has_next,
            category=self._category,
            phase=phase,
        )

        dur = format_tool_duration(
            item.duration_ms,
            started_at=item.started_at,
            running=(item.status == "running"),
            now=now,
        )
        cat_label = tool_category_label(self._category)
        if dur:
            meta_text = dur
            meta_tone = "muted"
        elif item.status in _TOOL_STATUS_META:
            meta_text, meta_tone = _TOOL_STATUS_META[item.status]
        elif item.status == "running":
            meta_text, meta_tone = "执行中", "link" if theme.is_dark() else "accent"
        else:
            meta_text, meta_tone = cat_label, "faint"
        self.dur_label.setText(meta_text)
        if self._dur_tone != meta_tone:
            self._dur_tone = meta_tone
            self.dur_label.setProperty("tone", meta_tone)
            self.dur_label.style().unpolish(self.dur_label)
            self.dur_label.style().polish(self.dur_label)

        if dup_hint:
            self.hint_label.setText(f"{dup_hint} ·")
            self.hint_label.setMaximumWidth(ui_px(84))
            self.hint_label.show()
        else:
            self.hint_label.hide()

        primary_target = self._detail_raw or self._summary_raw or item.name
        head = f"{cat_label} · {primary_target}" if primary_target else f"{cat_label} ({item.name})"
        st_text = _TOOL_STATUS_TOOLTIP.get(item.status, item.status)
        meta_parts = [f"状态：{st_text}"]
        if dur:
            meta_parts.append(f"耗时：{dur}")
        if self._category == "other" and item.name:
            meta_parts.append(f"工具：{item.name}")
        elif self._detail_raw and self._summary_raw and self._summary_raw not in self._detail_raw:
            head = f"{cat_label} · {self._summary_raw}"
            meta_parts.insert(0, self._detail_raw)
        self.setToolTip(head + "\n" + " · ".join(meta_parts))
        self._sync_elide()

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
        text = self._summary_raw or tool_category_label(self._category) if self._category != "other" else (self._summary_raw or self._name_raw)
        self.name_label.set_copy_source(text)
        w = self.name_label.width() or ui_px(160)
        fm = self._metrics_for(self.name_label.font())
        self.name_label.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(48, w)))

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


