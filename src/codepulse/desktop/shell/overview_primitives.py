"""Overview fonts, vector icons, badges and compact indicators."""
from __future__ import annotations

from functools import lru_cache
import logging
import math
import re
import sys

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QIcon, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import (
    load_bundled_fonts, remember_font, TEXT_STRATEGY, ui_px,
)
from codepulse.desktop.theme.svg_icon import render_svg
from codepulse.font_catalog import UI_FONT_STACK, UI_FONT_STACK_CSS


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
    # Match the physical-pixel baseline used by paintEvent at fractional DPI.
    ox = round(8.0 * dpr) / dpr
    oy = round((fm.ascent() + 6.0) * dpr) / dpr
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
