"""任务概览面板（Overview Panel）：浮层卡片 + 钉住侧停靠双形态视图。

视觉与交互定位：
* 取代原先仅服务后台 Shell 进程的单一小浮层，聚合展示：
  1. 快捷工作区（审查 `+N -M` / 文件 / 终端 / 扩展 MCP & 技能 & 插件）
  2. 子智能体运行态（真实上下文占用环形进度条 + 解析后模型徽标 + 详情/停止）
  3. 后台任务（复用于 `BackgroundTaskBoard` 的 Shell 进程，支持折叠展开与取消）
  4. 任务进度（`PlanDoc` / 团队任务板 + 星轨状态图标 + 点阵进度条 + 步骤列表）
  5. 工具调用时间线与实时用时（折叠/展开带竖向连接线与真实执行耗时）
* 双形态无缝切换：
  - **浮层模式**（默认）：窗内子控件圆角卡片，挂载于 `chat_panel`，不闪烁、不穿透，
    点击外部或按 `Esc` 收起，切页自动隐藏。
  - **钉住停靠模式**：停靠在 `chat_panel` 右侧（`QHBoxLayout([stage, dock])`），绝不
    修改 `WorkspaceSplitter` 的双栏结构；窄屏或打开 `FileWorkspace` 空间不足时自动
    让位，恢复宽屏后自动复原。
"""
from __future__ import annotations

from functools import lru_cache
import logging
import math

_LOG = logging.getLogger(__name__)
import re
import sys
import time
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from shiboken6 import isValid
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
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
    OverviewSnapshot,
    OverviewStore,
    PlanStepItem,
    SubagentItem,
    ToolCallItem,
    format_tool_duration,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, WhitePopup, paint_popup_shadow, popup_open
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPINNER_PERIOD, paint_spinner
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

PANEL_WIDTH = 272
STAGE_MIN_WIDTH = 340
CARD_RADIUS = 14
DOCK_FRAME_MARGINS = (2, 6, 10, 10)
DOCK_SCROLL_RESERVE = 14
DOCK_NAV_RAIL_RESERVE = 36

# 复用项目统一的中英文字体栈：英文/数字走 Google Sans Code，中文走 Resource Han Rounded CN / Noto Sans SC。
_OVERVIEW_FONT_FAMILIES = UI_FONT_STACK
_OVERVIEW_FONT_CSS = UI_FONT_STACK_CSS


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
                draw_x = round((self.width() / 2.0 - ink_cx) * dpr) / dpr
                draw_y = round((self.height() / 2.0 - ink_cy) * dpr) / dpr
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
        if not self._active and (self._has_steps or self._kind in ("done", "failed", "cancelled")):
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
                if self._kind == "failed":
                    pen = QPen(theme.token_color("danger_ink"), 1.75, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                    p.setPen(pen)
                    p.drawLine(QPointF(cx - 4.0, cy - 4.0), QPointF(cx + 4.0, cy + 4.0))
                    p.drawLine(QPointF(cx + 4.0, cy - 4.0), QPointF(cx - 4.0, cy + 4.0))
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
            bg_col = QColor(255, 255, 255, 10) if dark else QColor(0, 0, 0, 5)
            border_col = QColor(255, 255, 255, 32) if dark else QColor(0, 0, 0, 24)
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
                fill_col = QColor(255, 255, 255, 34) if dark else QColor(0, 0, 0, 26)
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
        self.setFixedSize(ui_px(16), ui_px(16))

    def set_status(self, status: str, phase: float = 0.0, *, running: bool = False) -> None:
        if self._status != status or self._running != running or (status == "in_progress" and running and abs(self._phase - phase) > 0.01):
            self._status = status
            self._running = running
            self._phase = phase
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)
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

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self.sync_theme()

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

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.stop_button.hide()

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

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.cancel_button.hide()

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
        self._hovered = True
        self._refresh_active_visual()
        self.sync_theme()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._hovered = False
        self._refresh_active_visual()
        self.sync_theme()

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
            layout.setContentsMargins(5, 6, 5, 6)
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
            card_w = ui_px(164)
            self.setFixedWidth(card_w + POPUP_MARGIN * 2)
            self.adjustSize()

    def show_anchored(self, anchor_btn: QWidget, host_window: QWidget) -> None:
        anchor = QRect(anchor_btn.mapToGlobal(QPoint(0, 0)), anchor_btn.size())
        aligned = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        screen_bounds = self.screen().availableGeometry()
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


class OverviewPanelContent(QWidget):
    """概览面板内部完整视图，可在浮层卡片与右侧停靠槽之间无缝复用。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self.window = store.window
        self._pinned = False
        # 用户自定义隐藏的显示项（持久化到 QSettings）
        self._hidden_sections: set[str] = self._load_hidden_sections()
        self._customize_popup: _CustomizeSectionsPopup | None = None
        # 各可折叠分区（子智能体 / 后台任务 / 产物 / 任务进度）支持独立展开与收起；
        # 任务进度在无结构化步骤时默认收起保持紧凑单行，有步骤时自动展开。
        self._active_section: str | None = None
        self._user_picked_section = False
        self._subagents_expanded = False
        self._bg_expanded = False
        self._bg_user_toggled = False
        self._artifacts_expanded = False
        self._plan_expanded = False
        self._plan_user_toggled = False
        self._tools_expanded = False
        self._tools_user_toggled = False
        self._subagent_rows: dict[str, _SubagentRow] = {}
        self._bg_rows: dict[str, _OverviewBgTaskRow] = {}
        self._artifact_rows: dict[str, _ArtifactItemRow] = {}
        self._plan_rows: list[_PlanStepRow] = []
        self._tool_rows: list[_ToolCallRow] = []
        self._tool_rows_generation = 0
        self._tool_rows_pending: tuple[ToolCallItem, ...] = ()
        self._anim_started = time.monotonic()

        self.setObjectName("overviewContent")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 6, 0, 1)
        root.setSpacing(2)

        # ── 标题行（左侧与下方所有图标/分组标题严格对齐 x = 14px 单基准轴） ──
        header = QHBoxLayout()
        header.setContentsMargins(14, 2, 8, 2)
        header.setSpacing(2)
        self._header_layout = header
        self.title_label = centered_label("概览", "overviewHeaderTitle")
        self.title_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.title_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        header.addWidget(self.title_label, 1)

        self._pin_hovered = False
        self.pin_button = flat_button("", self.controller.toggle_pinned, "overviewPinButton", size=28, radius=14)
        self.pin_button.setToolTip("固定到右侧")
        self.pin_button.setAccessibleName("钉住概览面板")
        self.pin_button.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.pin_button.installEventFilter(self)
        header.addWidget(self.pin_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.more_button = flat_button("", self._open_more_menu, "overviewMoreButton", size=28, radius=14)
        self.more_button.setToolTip("显示项")
        self.more_button.setAccessibleName("自定义概览显示项")
        PopupToggle.attach(
            self.more_button,
            lambda: popup_open(self._customize_popup),
            self._close_more_menu,
        )
        header.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # ── 主体滚动区 ──
        self.scroll = RevealScrollArea(self)
        self.scroll.setObjectName("overviewScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme.style_widget(self.scroll, "QScrollArea#overviewScroll { background:transparent; border:none; }")

        self.body = QWidget(self.scroll)
        self.body.setObjectName("overviewBody")
        theme.style_widget(self.body, "QWidget#overviewBody { background:transparent; }")
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        # 1. 快捷工作区（审查 / 文件 / 终端）
        self.quick_section = QWidget(self.body)
        quick_box = QVBoxLayout(self.quick_section)
        quick_box.setContentsMargins(6, 2, 6, 6)
        quick_box.setSpacing(2)
        self.review_row = _QuickActionRow("review", "审查", self._open_review, parent=self.quick_section)
        self.files_row = _QuickActionRow("file", "文件", self._open_files, parent=self.quick_section)
        self.terminal_row = _QuickActionRow("terminal", "终端", self._open_terminal, parent=self.quick_section)
        for row in (self.review_row, self.files_row, self.terminal_row):
            quick_box.addWidget(row)
        body_layout.addWidget(self.quick_section)

        # 2. 子智能体区（通栏发丝线 + 上下对称 4px 呼吸留白）
        self.subagent_section = QWidget(self.body)
        sub_outer = QVBoxLayout(self.subagent_section)
        sub_outer.setContentsMargins(0, 0, 0, 0)
        sub_outer.setSpacing(0)
        self._subagent_div = _divider(self.subagent_section)
        sub_outer.addWidget(self._subagent_div)
        sub_inner = QWidget(self.subagent_section)
        sub_layout = QVBoxLayout(sub_inner)
        sub_layout.setContentsMargins(6, 4, 6, 4)
        sub_layout.setSpacing(3)
        self.subagent_header = _SectionHeader("子智能体", collapsible=True, on_toggle=self._toggle_subagents, parent=sub_inner)
        sub_layout.addWidget(self.subagent_header)
        self.subagent_list_widget = QWidget(sub_inner)
        self.subagent_list = QVBoxLayout(self.subagent_list_widget)
        self.subagent_list.setContentsMargins(0, 0, 0, 2)
        self.subagent_list.setSpacing(2)
        self._subagent_empty = centered_label("当前会话暂无子智能体", "overviewSectionEmpty")
        set_ui_height(self._subagent_empty, 24)
        self._subagent_empty.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self._subagent_empty,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0 8px; background:transparent;",
        )
        self.subagent_list.addWidget(self._subagent_empty)
        sub_layout.addWidget(self.subagent_list_widget)
        self.subagent_list_widget.hide()
        sub_outer.addWidget(sub_inner)
        body_layout.addWidget(self.subagent_section)

        # 3. 后台任务区（Shell 进程）
        self.bg_section = QWidget(self.body)
        bg_outer = QVBoxLayout(self.bg_section)
        bg_outer.setContentsMargins(0, 0, 0, 0)
        bg_outer.setSpacing(0)
        self._bg_div = _divider(self.bg_section)
        bg_outer.addWidget(self._bg_div)
        bg_inner = QWidget(self.bg_section)
        bg_layout = QVBoxLayout(bg_inner)
        bg_layout.setContentsMargins(6, 4, 6, 4)
        bg_layout.setSpacing(3)
        self.bg_header = _SectionHeader("后台任务", collapsible=True, on_toggle=self._toggle_bg, parent=bg_inner)
        self.bg_header.set_expanded(False)
        bg_layout.addWidget(self.bg_header)
        self.bg_list_widget = QWidget(bg_inner)
        self.bg_list = QVBoxLayout(self.bg_list_widget)
        self.bg_list.setContentsMargins(0, 0, 0, 2)
        self.bg_list.setSpacing(2)
        self._bg_empty = centered_label("当前会话暂无后台任务", "overviewSectionEmpty")
        set_ui_height(self._bg_empty, 24)
        self._bg_empty.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self._bg_empty,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0 8px; background:transparent;",
        )
        self.bg_list.addWidget(self._bg_empty)
        bg_layout.addWidget(self.bg_list_widget)
        self.bg_list_widget.hide()
        bg_outer.addWidget(bg_inner)
        body_layout.addWidget(self.bg_section)

        # 3.5 产物区（会话文件产物）
        self.artifact_section = QWidget(self.body)
        art_outer = QVBoxLayout(self.artifact_section)
        art_outer.setContentsMargins(0, 0, 0, 0)
        art_outer.setSpacing(0)
        self._artifact_div = _divider(self.artifact_section)
        art_outer.addWidget(self._artifact_div)
        art_inner = QWidget(self.artifact_section)
        art_layout = QVBoxLayout(art_inner)
        art_layout.setContentsMargins(6, 4, 6, 4)
        art_layout.setSpacing(3)
        self.artifact_header = _SectionHeader("产物", collapsible=True, on_toggle=self._toggle_artifacts, parent=art_inner)
        self.artifact_header.set_expanded(False)
        art_layout.addWidget(self.artifact_header)
        self.artifact_list_widget = QWidget(art_inner)
        self.artifact_list = QVBoxLayout(self.artifact_list_widget)
        self.artifact_list.setContentsMargins(0, 0, 0, 2)
        self.artifact_list.setSpacing(2)
        self._artifact_empty = centered_label("当前会话暂无文件产物", "overviewSectionEmpty")
        set_ui_height(self._artifact_empty, 24)
        self._artifact_empty.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self._artifact_empty,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0 8px; background:transparent;",
        )
        self.artifact_list.addWidget(self._artifact_empty)
        art_layout.addWidget(self.artifact_list_widget)
        self.artifact_list_widget.hide()
        art_outer.addWidget(art_inner)
        body_layout.addWidget(self.artifact_section)

        # 4. 任务进度区（通栏发丝线，折叠时紧致贴底）
        self.plan_section = QWidget(self.body)
        plan_outer = QVBoxLayout(self.plan_section)
        plan_outer.setContentsMargins(0, 0, 0, 0)
        plan_outer.setSpacing(0)
        self._plan_div = _divider(self.plan_section)
        plan_outer.addWidget(self._plan_div)
        plan_inner = QWidget(self.plan_section)
        plan_layout = QVBoxLayout(plan_inner)
        plan_layout.setContentsMargins(6, 4, 1, 4)
        plan_layout.setSpacing(3)
        self.plan_header = _SectionHeader(
            "任务进度",
            collapsible=True,
            accent_badge=True,
            prominent=True,
            on_toggle=self._toggle_plan,
            parent=plan_inner,
        )
        self.plan_header.set_expanded(False)
        plan_layout.addWidget(self.plan_header)

        self.plan_body_widget = QWidget(plan_inner)
        plan_body = QVBoxLayout(self.plan_body_widget)
        plan_body.setContentsMargins(0, 2, 0, 2)
        plan_body.setSpacing(6)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(8, 2, 13, 2)
        status_row.setSpacing(10)
        self.status_orb = _PulseStatusBadge(self.plan_body_widget)
        status_row.addWidget(self.status_orb, 0, Qt.AlignmentFlag.AlignVCenter)
        self._status_headline_raw = "当前会话就绪"
        self.status_headline = centered_label("当前会话就绪", "overviewStatusHeadline")
        self.status_headline.setFont(_ov_font(13, weight=500))
        self.status_headline.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.status_headline,
            f"QLabel#overviewStatusHeadline {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            'QLabel#overviewStatusHeadline[emphasis="true"] { font-weight:500; }',
        )
        status_row.addWidget(self.status_headline, 1)
        self.progress_pct_label = centered_label("0%", "overviewProgressPct")
        self.progress_pct_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.progress_pct_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        status_row.addWidget(self.progress_pct_label, 0)
        plan_body.addLayout(status_row)

        bar_wrap = QHBoxLayout()
        bar_wrap.setContentsMargins(8, 2, 13, 2)
        bar_wrap.setSpacing(0)
        self.dot_bar = _StepProgressBar(self.plan_body_widget)
        bar_wrap.addWidget(self.dot_bar, 1)
        plan_body.addLayout(bar_wrap)

        self.plan_steps_widget = QWidget(self.plan_body_widget)
        self.plan_steps_layout = QVBoxLayout(self.plan_steps_widget)
        self.plan_steps_layout.setContentsMargins(0, 0, 5, 0)
        self.plan_steps_layout.setSpacing(2)
        plan_body.addWidget(self.plan_steps_widget)

        # 5. 工具调用时间线与汇总条：有步骤时胶囊开关在上、时间线在下；无步骤时时间线在上、底部汇总收底
        self.tools_section = QWidget(self.plan_body_widget)
        self._tools_layout = QVBoxLayout(self.tools_section)
        self._tools_layout.setContentsMargins(0, 2, 0, 0)
        self._tools_layout.setSpacing(6)
        self._tools_bar_on_top = False

        self.tools_scroll = RevealScrollArea(self.tools_section)
        self.tools_scroll.setObjectName("overviewToolsScroll")
        self.tools_scroll.setWidgetResizable(True)
        self.tools_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tools_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tools_scroll.setMaximumHeight(ui_px(136))
        tools_sb = self.tools_scroll.verticalScrollBar()
        if hasattr(tools_sb, "HANDLE_RIGHT_GAP"):
            tools_sb.HANDLE_RIGHT_GAP = 1
        theme.style_widget(self.tools_scroll, "QScrollArea#overviewToolsScroll { background:transparent; border:none; }")

        self.tools_list_widget = QWidget(self.tools_scroll)
        theme.style_widget(
            self.tools_list_widget,
            "QWidget { background:transparent; }"
            f"QLabel#overviewToolName {{ color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent; }}"
            f"QLabel#overviewToolDur {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}",
        )
        self.tools_list = QVBoxLayout(self.tools_list_widget)
        self.tools_list.setContentsMargins(0, 0, 7, 0)
        self.tools_list.setSpacing(0)
        self.tools_scroll.setWidget(self.tools_list_widget)
        self._tools_layout.addWidget(self.tools_scroll)
        self.tools_scroll.hide()

        self.tools_bar_widget = QWidget(self.tools_section)
        set_ui_height(self.tools_bar_widget, 24)
        tools_bar = QHBoxLayout(self.tools_bar_widget)
        tools_bar.setContentsMargins(8, 0, 13, 0)
        tools_bar.setSpacing(4)

        self.tools_pill_wrap = QWidget(self.tools_bar_widget)
        self.tools_pill_wrap.setObjectName("overviewToolsPill")
        self.tools_pill_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.tools_pill_wrap.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_pill_wrap.mousePressEvent = lambda ev: (
            self._toggle_tools() if ev.button() == Qt.MouseButton.LeftButton else None
        )
        theme.style_widget(
            self.tools_pill_wrap,
            "QWidget#overviewToolsPill { background:transparent; border:none; }",
        )
        pill_l = QHBoxLayout(self.tools_pill_wrap)
        pill_l.setContentsMargins(0, 0, 0, 0)
        pill_l.setSpacing(4)
        self._tools_pill_layout = pill_l

        self.tools_toggle = _CenteredTextButton("工具调用 0")
        self.tools_toggle.setObjectName("overviewToolsToggle")
        self.tools_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tools_toggle.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.tools_toggle,
            f"QPushButton#overviewToolsToggle {{ background:transparent; border:none; color:@muted;"
            f" font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; padding:0px; text-align:left; }}"
            'QPushButton#overviewToolsToggle[pill="true"] { color:@ink; }'
            "QPushButton#overviewToolsToggle:hover { color:@ink; }",
        )
        self.tools_toggle.clicked.connect(self._toggle_tools)
        pill_l.addWidget(self.tools_toggle, 0)

        self.tools_chevron = QLabel(self.tools_pill_wrap)
        self.tools_chevron.setFixedSize(ui_px(12), ui_px(12))
        self.tools_chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.tools_chevron.hide()
        pill_l.addWidget(self.tools_chevron, 0, Qt.AlignmentFlag.AlignVCenter)

        tools_bar.addWidget(self.tools_pill_wrap, 0)
        tools_bar.addStretch(1)

        self.elapsed_label = centered_label("用时 0:00", "overviewElapsed")
        self.elapsed_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.elapsed_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        tools_bar.addWidget(self.elapsed_label, 0)
        self._tools_layout.addWidget(self.tools_bar_widget)
        plan_body.addWidget(self.tools_section)

        plan_layout.addWidget(self.plan_body_widget)
        plan_outer.addWidget(plan_inner)
        body_layout.addWidget(self.plan_section)
        body_layout.addStretch(1)

        self.scroll.setWidget(self.body)
        root.addWidget(self.scroll, 1)

        # 轻量动效定时器（仅在有运行中工作且面板可见时开启，30fps 驱动旋转环与星轨球）
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_animation)

        self.sync_theme()
        self.render(self.store.snapshot)

    def set_pinned_visual(self, pinned: bool) -> None:
        self._pinned = pinned
        self._pin_hovered = self.pin_button.isVisible() and self.pin_button.underMouse()
        self.pin_button.setToolTip("取消固定" if pinned else "固定到右侧")
        self._update_pin_button()

    def _update_pin_button(self) -> None:
        dpr = self.devicePixelRatioF()
        btn_icon_sz = ui_px(16)
        pin_name = "pin_filled" if self._pinned else "pin"
        pin_color = theme.token("ink" if (self._pinned or self._pin_hovered) else "ink_soft")
        self.pin_button.setIcon(_svg_icon(pin_name, pin_color, dpr, btn_icon_sz, stroke=1.15))
        self.pin_button.setIconSize(QSize(btn_icon_sz, btn_icon_sz))
        self.pin_button.setProperty("pinned", self._pinned)
        self.pin_button.update()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        btn_icon_sz = ui_px(16)
        self._update_pin_button()
        self.more_button.setIcon(_svg_icon("more", theme.token("ink_soft"), dpr, btn_icon_sz, stroke=1.2))
        self.more_button.setIconSize(QSize(btn_icon_sz, btn_icon_sz))
        for div in (self._subagent_div, self._bg_div, self._artifact_div, self._plan_div):
            div.update()
        for row in (self.review_row, self.files_row, self.terminal_row):
            row.sync_theme()
        self.subagent_header.sync_theme()
        self.bg_header.sync_theme()
        self.artifact_header.sync_theme()
        self.plan_header.sync_theme()
        for row in self._subagent_rows.values():
            row.sync_theme()
        for row in self._bg_rows.values():
            row.sync_theme()
        for row in self._artifact_rows.values():
            row.sync_theme()
        chev = "chevron_down" if self._tools_expanded else "chevron_right"
        self.tools_chevron.setPixmap(_svg_pixmap(chev, theme.token("muted"), dpr, ui_px(12), stroke=1.35))
        self.status_orb.update()
        self.dot_bar.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "pin_button", None):
            etype = event.type()
            if etype in (QEvent.Type.Enter, QEvent.Type.HoverEnter):
                if not self._pin_hovered:
                    self._pin_hovered = True
                    self._update_pin_button()
            elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave, QEvent.Type.Hide):
                if self._pin_hovered:
                    self._pin_hovered = False
                    self._update_pin_button()
        return super().eventFilter(obj, event)

    def _tick_animation(self) -> None:
        if not self.isVisible():
            self._anim_timer.stop()
            return
        snap = self.store.snapshot
        has_in_progress = any(s.status == "in_progress" for s in snap.plan.steps)
        if not snap.has_active_work and not has_in_progress:
            self._anim_timer.stop()
            return
        elapsed = time.monotonic() - self._anim_started
        spin_phase = (elapsed / SPINNER_PERIOD) % 1.0
        orb_phase = (elapsed / 9.0) % 1.0
        sweep_phase = (elapsed / 1.8) % 1.0
        self.status_orb.set_state(kind=snap.status_kind, active=snap.has_active_work, has_steps=snap.plan.has_steps, phase=orb_phase)
        statuses = tuple(s.status for s in snap.plan.steps)
        self.dot_bar.set_progress(statuses, active=snap.has_active_work, phase=sweep_phase)
        for row, step in zip(self._plan_rows, snap.plan.steps):
            if step.status == "in_progress":
                row.indicator.set_status("in_progress", spin_phase, running=snap.has_active_work)

    def render(self, snap: OverviewSnapshot) -> None:
        # 1. 快捷区
        show_review = self.is_section_enabled("review")
        show_files = self.is_section_enabled("files")
        show_term = self.is_section_enabled("terminal")
        self.review_row.setVisible(show_review)
        self.files_row.setVisible(show_files)
        self.terminal_row.setVisible(show_term)
        self.quick_section.setVisible(show_review or show_files or show_term)
        self.review_row.set_diff_stats(snap.diff.added, snap.diff.removed, visible=snap.diff.available)
        if snap.diff.available and snap.diff.file_count > 0:
            self.review_row.setToolTip(f"{snap.diff.file_count} 文件 +{snap.diff.added} -{snap.diff.removed}")
        else:
            self.review_row.setToolTip("查看变更")

        # 2. 子智能体区（仅在有条目且已启用时显示）
        sub_count = len(snap.subagents)
        show_sub = sub_count > 0 and self.is_section_enabled("subagents")
        self.subagent_section.setVisible(show_sub)
        if show_sub:
            self.subagent_header.set_badge(str(sub_count))
            self._sync_subagent_rows(snap.subagents)
            self._subagent_empty.setVisible(False)

        # 3. 后台任务区（Shell / 预览服务，仅在有条目且已启用时显示）
        bg_count = len(snap.background_tasks)
        show_bg = bg_count > 0 and self.is_section_enabled("bg")
        self.bg_section.setVisible(show_bg)
        if show_bg:
            self.bg_header.set_badge(str(bg_count))
            # 当用户还没手动切换过后台任务、没有计划且无运行中轮次、仅有运行中后台任务时自动展开后台任务
            if (not self._bg_user_toggled and not self._user_picked_section
                    and snap.running_background > 0
                    and not snap.is_busy and not snap.plan.has_steps):
                self._set_section_expanded("bg", True)
            self._sync_bg_rows(snap.background_tasks)
            self._bg_empty.setVisible(False)

        # 3.5 产物区（仅在有条目且已启用时显示）
        art_count = len(snap.artifacts)
        show_art = art_count > 0 and self.is_section_enabled("artifacts")
        self.artifact_section.setVisible(show_art)
        if show_art:
            self.artifact_header.set_badge(str(art_count))
            self._sync_artifact_rows(snap.artifacts)
            self._artifact_empty.setVisible(False)

        # 4. 任务进度区（有结构化步骤且用户未手动切换过任务进度时自动展开；无步骤时保持单行状态胶囊）
        show_plan = self.is_section_enabled("plan")
        self.plan_section.setVisible(show_plan)
        if not self._plan_user_toggled:
            if snap.plan.has_steps and not self._plan_expanded:
                self._set_section_expanded("plan", True)
            elif not snap.plan.has_steps and self._plan_expanded:
                self._set_section_expanded("plan", False)

        # 仅在前面存在可见区块时才显示顶部分隔线，避免隐藏全部快捷项时顶栏下多出横线
        has_above = show_review or show_files or show_term
        for visible_flag, div in (
            (show_sub, self._subagent_div),
            (show_bg, self._bg_div),
            (show_art, self._artifact_div),
            (show_plan, self._plan_div),
        ):
            div.setVisible(visible_flag and has_above)
            if visible_flag:
                has_above = True

        # 构造右侧状态耗时胶囊（「进行中 0:27」浅蓝 / 「已完成 8:36」浅灰）
        done_prefix = {
            "failed": "已失败",
            "cancelled": "已停止",
        }.get(snap.last_turn_status, "已完成")
        done_badge = f"{done_prefix} {snap.turn_elapsed_text}" if snap.turn_elapsed_sec > 0 else done_prefix

        if snap.plan.has_steps:
            if not self._plan_expanded and snap.is_busy:
                self.plan_header.set_badge(f"进行中 {snap.turn_elapsed_text}", visible=True, accent=True)
            elif not self._plan_expanded and not snap.is_busy:
                self.plan_header.set_badge(done_badge, visible=True, accent=False)
            else:
                self.plan_header.set_badge(f"{snap.plan.done_count}/{snap.plan.total_count}", visible=True, accent=snap.is_busy)
            self.progress_pct_label.setText(f"{snap.plan.progress_pct}%")
            self.progress_pct_label.setVisible(True)
            self.plan_steps_widget.setVisible(True)
            self._sync_plan_rows(snap.plan.steps, running=snap.has_active_work)
        else:
            if self._plan_expanded and len(snap.tool_calls) > 0:
                self.plan_header.set_badge(str(len(snap.tool_calls)), visible=True, accent=snap.is_busy)
            elif snap.is_busy:
                self.plan_header.set_badge(f"进行中 {snap.turn_elapsed_text}", visible=True, accent=True)
            elif snap.has_completed_turn or snap.turn_elapsed_sec > 0:
                self.plan_header.set_badge(done_badge, visible=True, accent=False)
            else:
                self.plan_header.set_badge("0/0", visible=False)
            show_elapsed_right = (snap.has_completed_turn or snap.is_busy) and snap.turn_elapsed_sec > 0
            self.progress_pct_label.setText(snap.turn_elapsed_text if show_elapsed_right else "")
            self.progress_pct_label.setVisible(show_elapsed_right)
            self.plan_steps_widget.hide()
        self.plan_body_widget.setVisible(self._plan_expanded)

        self._status_headline_raw = snap.status_headline
        self.status_headline.setToolTip(snap.status_headline)
        headline_emph = bool(snap.plan.has_steps or snap.has_completed_turn or snap.has_active_work)
        if self.status_headline.property("emphasis") != headline_emph:
            self.status_headline.setProperty("emphasis", headline_emph)
            self.status_headline.setFont(_ov_font(13, weight=500 if headline_emph else 400))
            self.status_headline.style().unpolish(self.status_headline)
            self.status_headline.style().polish(self.status_headline)
        hw = self.status_headline.width() or ui_px(160)
        self.status_headline.setText(
            QFontMetrics(self.status_headline.font()).elidedText(snap.status_headline, Qt.TextElideMode.ElideRight, max(72, hw))
        )
        elapsed = time.monotonic() - self._anim_started
        self.status_orb.set_state(kind=snap.status_kind, active=snap.has_active_work, has_steps=snap.plan.has_steps, phase=(elapsed / 9.0) % 1.0)
        self.dot_bar.set_progress(tuple(s.status for s in snap.plan.steps), active=snap.has_active_work, phase=(elapsed / 1.8) % 1.0)
        self.dot_bar.setVisible(snap.plan.has_steps)

        # 5. 工具调用时间线与汇总条：有步骤时保留「工具调用 N」折叠胶囊；无步骤时直接展示绿色时间线（对齐图三简洁样式）
        want_top_bar = snap.plan.has_steps
        if want_top_bar != self._tools_bar_on_top:
            self._tools_bar_on_top = want_top_bar
            self._tools_layout.removeWidget(self.tools_bar_widget)
            self._tools_layout.removeWidget(self.tools_scroll)
            if want_top_bar:
                self._tools_layout.addWidget(self.tools_bar_widget)
                self._tools_layout.addWidget(self.tools_scroll)
            else:
                self._tools_layout.addWidget(self.tools_scroll)
                self._tools_layout.addWidget(self.tools_bar_widget)
        if self.tools_pill_wrap.property("pill") != want_top_bar:
            self.tools_pill_wrap.setProperty("pill", want_top_bar)
            self.tools_toggle.setProperty("pill", want_top_bar)
            self._tools_pill_layout.setContentsMargins(0, 0, 0, 0)
            for w in (self.tools_pill_wrap, self.tools_toggle):
                w.style().unpolish(w)
                w.style().polish(w)
        self.tools_chevron.setVisible(want_top_bar)

        tool_count = len(snap.tool_calls)
        auto_expand_tools = (not self._tools_user_toggled) and (not snap.plan.has_steps) and tool_count > 0
        show_tools = (self._tools_expanded or auto_expand_tools) and tool_count > 0
        if show_tools or tool_count <= 16:
            self._sync_tool_rows(snap.tool_calls)
        else:
            self._tool_rows_generation += 1
            self._tool_rows_pending = snap.tool_calls
        show_tools_bar = snap.plan.has_steps and (tool_count > 0 or snap.has_active_work or snap.turn_elapsed_sec > 0)
        self.tools_bar_widget.setVisible(show_tools_bar)
        self.tools_section.setVisible(show_tools or show_tools_bar)
        self.tools_toggle.setText(f"工具调用 {tool_count}")
        self.elapsed_label.setText(f"用时 {snap.turn_elapsed_text}")
        self.tools_scroll.setVisible(show_tools)
        if want_top_bar:
            dpr = self.devicePixelRatioF()
            chev = "chevron_down" if show_tools else "chevron_right"
            self.tools_chevron.setPixmap(_svg_pixmap(chev, theme.token("ink_soft"), dpr, ui_px(12), stroke=1.35))
        if show_tools:
            max_h = ui_px(180 if not snap.plan.has_steps else 136)
            natural_tools_h = min(max_h, tool_count * ui_px(26) + ui_px(2))
            self.tools_scroll.setFixedHeight(natural_tools_h)

        # 驱动轻动效
        has_in_progress = any(s.status == "in_progress" for s in snap.plan.steps)
        if self.isVisible() and (snap.has_active_work or has_in_progress):
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        elif self._anim_timer.isActive():
            self._anim_timer.stop()

    def _sync_subagent_rows(self, items: tuple[SubagentItem, ...]) -> None:
        alive = {item.id for item in items}
        for tid in list(self._subagent_rows):
            if tid not in alive:
                row = self._subagent_rows.pop(tid)
                self.subagent_list.removeWidget(row)
                row.deleteLater()
        for idx, item in enumerate(items):
            row = self._subagent_rows.get(item.id)
            if row is None:
                row = _SubagentRow(item, self._open_subagent_detail, self._confirm_stop_subagent, self.subagent_list_widget)
                self._subagent_rows[item.id] = row
                self.subagent_list.insertWidget(idx, row)
            else:
                row.update_item(item)
                if self.subagent_list.indexOf(row) != idx:
                    self.subagent_list.removeWidget(row)
                    self.subagent_list.insertWidget(idx, row)

    def _sync_bg_rows(self, tasks: tuple[Any, ...]) -> None:
        board = getattr(self.window, "background_board", None)
        if board is None:
            return
        alive = {t.terminal_id for t in tasks}
        for tid in list(self._bg_rows):
            if tid not in alive:
                row = self._bg_rows.pop(tid)
                self.bg_list.removeWidget(row)
                row.deleteLater()
        for idx, view in enumerate(tasks):
            row = self._bg_rows.get(view.terminal_id)
            if row is None:
                row = _OverviewBgTaskRow(view, board, self.bg_list_widget)
                self._bg_rows[view.terminal_id] = row
                self.bg_list.insertWidget(idx, row)
            else:
                row.update_view(view)

    def _sync_artifact_rows(self, items: tuple[ArtifactItem, ...]) -> None:
        alive = {item.path for item in items}
        for path_str in list(self._artifact_rows):
            if path_str not in alive:
                row = self._artifact_rows.pop(path_str)
                self.artifact_list.removeWidget(row)
                row.deleteLater()
        for idx, item in enumerate(items):
            row = self._artifact_rows.get(item.path)
            if row is None:
                row = _ArtifactItemRow(item, self._open_artifact, self.artifact_list_widget)
                self._artifact_rows[item.path] = row
                self.artifact_list.insertWidget(idx, row)
            else:
                row.update_item(item)

    def _sync_plan_rows(self, steps: tuple[PlanStepItem, ...], *, running: bool = False) -> None:
        while len(self._plan_rows) > len(steps):
            row = self._plan_rows.pop()
            self.plan_steps_layout.removeWidget(row)
            row.deleteLater()
        phase = ((time.monotonic() - self._anim_started) / SPINNER_PERIOD) % 1.0
        for idx, step in enumerate(steps):
            if idx < len(self._plan_rows):
                self._plan_rows[idx].update_step(step, phase, running=running)
            else:
                row = _PlanStepRow(step, self.plan_steps_widget)
                row.update_step(step, phase, running=running)
                self._plan_rows.append(row)
                self.plan_steps_layout.addWidget(row)

    _INITIAL_TOOL_ROW_BATCH = 16
    _TOOL_ROW_SLICE = 12

    def _sync_tool_rows(self, calls: tuple[ToolCallItem, ...]) -> None:
        self._tool_rows_generation += 1
        generation = self._tool_rows_generation
        self._tool_rows_pending = ()
        total = len(calls)
        immediate = total if total <= self._INITIAL_TOOL_ROW_BATCH else self._INITIAL_TOOL_ROW_BATCH
        now = time.monotonic()
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
            while len(self._tool_rows) > total:
                row = self._tool_rows.pop()
                self.tools_list.removeWidget(row)
                row.deleteLater()
            for idx in range(immediate):
                item = calls[idx]
                if idx < len(self._tool_rows):
                    row = self._tool_rows[idx]
                else:
                    row = _ToolCallRow(item, self.tools_list_widget)
                    self._tool_rows.append(row)
                    self.tools_list.addWidget(row)
                row.update_item(item, has_prev=(idx > 0), has_next=(idx < total - 1), now=now)
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if immediate < total:
            self._tool_rows_pending = calls
            QTimer.singleShot(0, self, lambda g=generation, start=immediate: self._append_tool_row_slice(g, start))

    def _append_tool_row_slice(self, generation: int, start: int) -> None:
        if generation != self._tool_rows_generation or not isValid(self.tools_list_widget):
            return
        calls = self._tool_rows_pending
        total = len(calls)
        if start >= total:
            self._tool_rows_pending = ()
            return
        stop = min(total, start + self._TOOL_ROW_SLICE)
        now = time.monotonic()
        updates = self.tools_list_widget.updatesEnabled()
        if updates:
            self.tools_list_widget.setUpdatesEnabled(False)
        try:
            for idx in range(start, stop):
                item = calls[idx]
                if idx < len(self._tool_rows):
                    row = self._tool_rows[idx]
                else:
                    row = _ToolCallRow(item, self.tools_list_widget)
                    self._tool_rows.append(row)
                    self.tools_list.addWidget(row)
                row.update_item(item, has_prev=(idx > 0), has_next=(idx < total - 1), now=now)
        finally:
            if updates:
                self.tools_list_widget.setUpdatesEnabled(True)
        if stop < total:
            QTimer.singleShot(0, self, lambda g=generation, nxt=stop: self._append_tool_row_slice(g, nxt))
        else:
            self._tool_rows_pending = ()

    # ── 分区独立折叠与快捷跳转 ──────────────────────────────────────

    def _section_widgets(self, section: str) -> tuple[str, _SectionHeader, QWidget]:
        if section == "subagents":
            return "_subagents_expanded", self.subagent_header, self.subagent_list_widget
        if section == "bg":
            return "_bg_expanded", self.bg_header, self.bg_list_widget
        if section == "artifacts":
            return "_artifacts_expanded", self.artifact_header, self.artifact_list_widget
        if section == "plan":
            return "_plan_expanded", self.plan_header, self.plan_body_widget
        raise ValueError(f"Unknown overview section: {section}")

    def _is_section_expanded(self, section: str) -> bool:
        attr, _header, _body = self._section_widgets(section)
        return bool(getattr(self, attr))

    def _set_section_expanded(self, section: str, expanded: bool) -> None:
        attr, header, body = self._section_widgets(section)
        flag = bool(expanded)
        setattr(self, attr, flag)
        header.set_expanded(flag)
        body.setVisible(flag)
        if flag:
            self._active_section = section
        elif self._active_section == section:
            self._active_section = next(
                (key for key in ("plan", "artifacts", "bg", "subagents") if self._is_section_expanded(key)),
                None,
            )

    def _apply_accordion(self, active: str | None) -> None:
        self._active_section = active
        for key in ("subagents", "bg", "artifacts", "plan"):
            attr, header, body = self._section_widgets(key)
            flag = (active == key)
            setattr(self, attr, flag)
            header.set_expanded(flag)
            body.setVisible(flag)

    def sync_inner_layouts(self) -> None:
        if self.tools_scroll.isVisible():
            _activate_layouts_bottom_up(self.tools_list_widget)
        _activate_layouts_bottom_up(self.body)

    def sync_layout_now(self) -> None:
        self.sync_inner_layouts()
        if self.layout() is not None:
            self.layout().activate()
        _sync_scroll_child(self.scroll, self.body)
        if self.tools_scroll.isVisible():
            _sync_scroll_child(self.tools_scroll, self.tools_list_widget)

    def _run_toggle_redraw(self, action) -> None:
        host = (
            self.controller.floating_card
            if self.controller.is_floating_visible()
            else (self.controller.dock_frame if self.controller.is_docked_visible() else None)
        )
        if host is not None:
            host.setUpdatesEnabled(False)
        try:
            action()
            # 先把嵌套分组的 sizeHint 压实，再由 controller 缩放外框，最后同步滚动内页与视口几何。
            self.sync_inner_layouts()
            self.controller.relayout()
            self.sync_layout_now()
        finally:
            if host is not None:
                host.setUpdatesEnabled(True)
                host.update()

    def _toggle_section(self, section: str) -> None:
        self._user_picked_section = True

        def _do() -> None:
            self._set_section_expanded(section, not self._is_section_expanded(section))
            self.render(self.store.snapshot)

        self._run_toggle_redraw(_do)

    def _toggle_subagents(self) -> None:
        self._toggle_section("subagents")

    def _toggle_bg(self) -> None:
        self._bg_user_toggled = True
        self._toggle_section("bg")

    def _toggle_artifacts(self) -> None:
        self._toggle_section("artifacts")

    def _toggle_plan(self) -> None:
        self._plan_user_toggled = True
        self._toggle_section("plan")

    def _open_artifact(self, path_str: str) -> None:
        from pathlib import Path
        fw = getattr(self.window, "file_workspace", None)
        path = Path(path_str)
        if fw is not None and path.is_file():
            fw.open_file(path)
        elif hasattr(self.window, "_set_status"):
            self.window._set_status(f"产物文件不存在或已移动：{path.name}", timeout_ms=2600)
        if not self._pinned:
            self.controller.hide_floating()

    def _toggle_tools(self) -> None:
        self._tools_user_toggled = True

        def _do() -> None:
            self._tools_expanded = not self._tools_expanded
            tool_count = len(self.store.snapshot.tool_calls)
            show_tools = self._tools_expanded and tool_count > 0
            if show_tools:
                self._sync_tool_rows(self.store.snapshot.tool_calls)
            self.tools_scroll.setVisible(show_tools)
            if show_tools:
                self.tools_scroll.setFixedHeight(min(ui_px(136), tool_count * ui_px(26) + ui_px(2)))
            self.sync_theme()

        self._run_toggle_redraw(_do)

    def _open_review(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None:
            scope = self.store.snapshot.diff.scope
            fw.show_changes()
            if scope in ("session", "git") and hasattr(fw, "set_change_scope"):
                try:
                    fw.set_change_scope(scope)
                except Exception:
                    _LOG.debug("切换工作区变更视图失败", exc_info=True)
        if not self._pinned:
            self.controller.hide_floating()

    def _open_files(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None:
            fw.reveal_workspace()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_terminal(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None:
            fw.open_terminal()
        if not self._pinned:
            self.controller.hide_floating()

    def _open_plugins(self) -> None:
        if not self._pinned:
            self.controller.hide_floating()
        opener = getattr(self.window, "_open_plugins", None)
        if callable(opener):
            opener()

    def _open_subagent_detail(self, task_id: str) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None and hasattr(fw, "open_subagent_detail"):
            fw.open_subagent_detail(task_id)
        if not self._pinned:
            self.controller.hide_floating()

    def _confirm_stop_subagent(self, task_id: str, title: str) -> None:
        dialog = CancelTaskDialog(self.window, f"子智能体：{title}")
        dialog.setWindowTitle("停止子智能体？")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.store.stop_subagent(task_id)

    def _load_hidden_sections(self) -> set[str]:
        settings = getattr(self.window, "_settings", None)
        if settings is None:
            return set()
        try:
            raw = settings.value("overview/hidden_sections", "", type=str) or ""
            return {part.strip() for part in str(raw).split(",") if part.strip()}
        except Exception:
            return set()

    def _save_hidden_sections(self) -> None:
        settings = getattr(self.window, "_settings", None)
        if settings is None:
            return
        try:
            settings.setValue("overview/hidden_sections", ",".join(sorted(self._hidden_sections)))
        except Exception:
            _LOG.debug("保存概览折叠区域配置失败", exc_info=True)

    def is_section_enabled(self, key: str) -> bool:
        return key not in self._hidden_sections

    def set_section_enabled(self, key: str, enabled: bool) -> None:
        if enabled:
            self._hidden_sections.discard(key)
        else:
            self._hidden_sections.add(key)
            if key in ("subagents", "bg", "artifacts", "plan"):
                self._set_section_expanded(key, False)
        self._save_hidden_sections()
        self._run_toggle_redraw(lambda: self.render(self.store.snapshot))

    def _close_more_menu(self) -> None:
        if popup_open(self._customize_popup):
            self._customize_popup.close()
        self._customize_popup = None

    def _open_more_menu(self) -> None:
        if popup_open(self._customize_popup):
            self._close_more_menu()
            return
        popup = _CustomizeSectionsPopup(self)
        self._customize_popup = popup
        popup.destroyed.connect(lambda *_: setattr(self, "_customize_popup", None))
        popup.show_anchored(self.more_button, self.window)


# ── 双形态宿主容器与入口胶囊 ──────────────────────────────────────────


def _paint_crisp_card(widget: QWidget, painter: QPainter, surface: QRectF, radius: float) -> None:
    """绘制纯净圆角卡面 + 严格 1 物理像素同心矢量圆角外框（全缩放档位四角顺滑无毛边）。"""
    if theme.paint_animation_surface(widget, painter, surface, radius, backdrop=True):
        return
    border_col = QColor(255, 255, 255, 32) if theme.is_dark() else QColor(0, 0, 0, 28)
    theme.paint_surface(painter, surface, radius, fill=theme.token_color("sheet"), border=border_col)


class OverviewFloatingCard(QWidget):
    """未钉住时的窗内浮层卡片（轻柔环境投影 + 1 物理像素锐利圆角卡面）。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewFloatingCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
        self._layout.setSpacing(0)
        self.hide()

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(
                POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN
            )
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=POPUP_MARGIN, peak=34.0 if theme.is_dark() else 18.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


_DOCK_SHADOW_PAD = 8


class _DockCardHost(QWidget):
    """右侧停靠槽内的圆角卡面（带极轻柔光晕与 1 物理像素锐利外框），高度随可见内容条数动态伸缩。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(_DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD)
        self._layout.setSpacing(0)

    def set_content(self, content: QWidget) -> None:
        if self._layout.indexOf(content) == -1:
            with hold_typography():
                self._layout.addWidget(content)

    def paintEvent(self, event):
        surface = QRectF(self.rect()).adjusted(
            _DOCK_SHADOW_PAD, _DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD, -_DOCK_SHADOW_PAD
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            paint_popup_shadow(painter, surface, CARD_RADIUS, ring=_DOCK_SHADOW_PAD, peak=28.0 if theme.is_dark() else 14.0)
            _paint_crisp_card(self, painter, surface, CARD_RADIUS)


class OverviewDockFrame(QWidget):
    """右侧停靠容器：占据独立右列让聊天与输入卡向左让位，内部圆角卡面贴顶按项数自适应高度。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("overviewDockFrame")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._right_reserve = ui_px(DOCK_FRAME_MARGINS[2])
        self._layout = QVBoxLayout(self)
        self._sync_margins()
        self._layout.setSpacing(0)
        self.card = _DockCardHost(self)
        self._layout.addWidget(self.card, 0)
        self._layout.addStretch(1)
        self.hide()

    def _sync_margins(self) -> None:
        left, top, _right, bottom = DOCK_FRAME_MARGINS
        # 扣除内部投影环留白，保证卡面外缘落位与原边距完全一致且投影/描边零裁切
        self._margins = (
            max(0, ui_px(left) - _DOCK_SHADOW_PAD),
            max(0, ui_px(top) - _DOCK_SHADOW_PAD),
            max(0, self._right_reserve - _DOCK_SHADOW_PAD),
            max(0, ui_px(bottom) - _DOCK_SHADOW_PAD),
        )
        self._layout.setContentsMargins(*self._margins)
        self.setFixedWidth(self.dock_total_width())

    def set_right_reserve(self, right_px: int) -> bool:
        """为停靠槽右侧的窗口边缘滚动条与消息纲要条留出安全间距。"""
        target = max(ui_px(DOCK_FRAME_MARGINS[2]), int(right_px))
        if target == self._right_reserve:
            return False
        self._right_reserve = target
        self._sync_margins()
        return True

    def dock_total_width(self) -> int:
        return ui_px(PANEL_WIDTH) + _DOCK_SHADOW_PAD * 2 + self._margins[0] + self._margins[2]

    def max_card_height(self) -> int:
        avail = self.height() or (self.parentWidget().height() if self.parentWidget() is not None else 600)
        return max(ui_px(120), avail - self._margins[1] - self._margins[3] - _DOCK_SHADOW_PAD * 2)

    def set_card_height(self, height: int) -> None:
        h = max(ui_px(76), min(int(height), self.max_card_height())) + _DOCK_SHADOW_PAD * 2
        if self.card.height() != h or self.card.minimumHeight() != h or self.card.maximumHeight() != h:
            old_rect = self.card.geometry()
            self.card.setFixedHeight(h)
            if self._layout is not None:
                self._layout.activate()
            if self.card.layout() is not None:
                self.card.layout().activate()
            new_rect = self.card.geometry()
            self.card.update()
            if old_rect.isValid() and new_rect.height() < old_rect.height():
                self.update(old_rect.united(new_rect))

    def set_content(self, content: QWidget) -> None:
        self.card.set_content(content)

    def refresh_surface(self) -> None:
        self.card.update()
        self.update()


class _OverviewPill(QPushButton):
    """抗锯齿渐变发丝描边 + 内高光微胶囊按钮，保持精细窄小轮廓。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self.setObjectName("overviewPill")
        self._hovered = False
        self._pressed = False
        self._compact = False
        self._state = "idle"  # "running" | "done" | "idle"
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # 显式锁定微胶囊自身字号与字重，与概览行「审查 / 文件 / 终端」保持一致（13px / weight 400），
        # 并防止主窗口/舞台样式表在 Polish 时将其字体覆写为 15px。
        theme.style_widget(
            self,
            f"QPushButton#overviewPill {{ background:transparent; border:none; padding:0;"
            f" font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; }}",
        )

    def set_compact(self, compact: bool) -> None:
        if self._compact != compact:
            self._compact = compact
            self.setProperty("compact", compact)
            self.update()

    def set_state(self, state: str) -> None:
        if self._state != state:
            self._state = state
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return
        dark = theme.is_dark()
        radius = float(ui_px(7)) if self._compact else (h - 1.0) * 0.5
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # 1) 克制融于画布的微半透胶囊底色，不生硬抢眼
        if dark:
            if self._pressed:
                fill_col = QColor(44, 44, 48, 210)
            elif self._hovered:
                fill_col = QColor(36, 36, 40, 195)
            else:
                fill_col = QColor(28, 28, 32, 150)
            rim_col = QColor(255, 255, 255, 36 if self._hovered else 19)
        else:
            if self._pressed:
                fill_col = QColor(238, 238, 240, 235)
            elif self._hovered:
                fill_col = QColor(245, 245, 247, 230)
            else:
                fill_col = QColor(255, 255, 255, 195)
            rim_col = QColor(0, 0, 0, 28 if self._hovered else 15)

        p.setPen(QPen(rim_col, 1.0))
        p.setBrush(fill_col)
        p.drawRoundedRect(rect, radius, radius)

        # 2) 极简状态标识 + 视觉居中文本（静息态用 muted 低调呈现，悬停提亮）
        text = self.text()
        ink = theme.token_color("ink" if self._hovered else "muted")
        if not self._hovered and dark:
            ink = QColor(ink)
            ink.setAlpha(220)
        font = QFont(self.font())
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        p.setFont(font)
        p.setPen(ink)

        if self._compact:
            draw_text_centred(p, QRectF(0.0, 0.0, w, h), text, Qt.AlignmentFlag.AlignCenter)
            p.end()
            return

        pad_l = float(ui_px(8))
        icon_d = float(ui_px(8))
        gap = float(ui_px(5))
        pad_r = float(ui_px(9))
        cx = pad_l + icon_d * 0.5
        cy = h * 0.5

        dot_tokens = {
            "running": "running",
            "waiting": "warning",
            "failed": "danger_ink",
            "done": "positive",
            "plan": "accent_strong" if dark else "accent",
            "idle": "muted",
        }
        dot_col = QColor(theme.token_color(dot_tokens.get(self._state, "muted")))
        p.setPen(Qt.PenStyle.NoPen)
        if self._state == "running":
            halo = QColor(dot_col)
            halo.setAlpha(42)
            p.setBrush(halo)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.54, icon_d * 0.54)
            p.setBrush(dot_col)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.28, icon_d * 0.28)
        else:
            if not self._hovered:
                dot_col.setAlpha(215 if self._state != "idle" else 160)
            p.setBrush(dot_col)
            p.drawEllipse(QPointF(cx, cy), icon_d * 0.26, icon_d * 0.26)

        text_x = pad_l + icon_d + gap
        text_rect = QRectF(text_x, 0.0, max(1.0, w - text_x - pad_r), h)
        p.setPen(ink)
        draw_text_centred(p, text_rect, text, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        p.end()


class OverviewCapsule(QWidget):
    """聊天区右上角的动态运行态胶囊，替代原先单一后台任务胶囊。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent: QWidget):
        super().__init__(parent)
        self.store = store
        self.controller = controller
        self.compact = False
        self._full_text = ""
        self.setObjectName("overviewCapsule")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.pill = _OverviewPill(self)
        self.pill.setObjectName("overviewPill")
        self.pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pill.setAccessibleName("任务概览")
        set_ui_height(self.pill, 24)
        self.pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pill.setFont(self._pill_font())
        self.pill.clicked.connect(self.controller.toggle_floating)
        outer.addWidget(self.pill)
        self.hide()
        self.sync_theme()

    @staticmethod
    def _pill_font() -> QFont:
        font = _ov_font(13, weight=400)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        return font

    @staticmethod
    def _resolve_state(snap: OverviewSnapshot) -> str:
        if snap.status_kind == "waiting":
            return "waiting"
        if snap.has_active_work:
            return "running"
        if snap.status_kind == "failed":
            return "failed"
        if len(snap.background_tasks) > 0:
            statuses = {str(getattr(t, "status", "")) for t in snap.background_tasks}
            if "failed" in statuses:
                return "failed"
            if statuses & {"completed", "historical"}:
                return "done"
            return "idle"
        if snap.plan.has_steps:
            return "done" if snap.plan.done_count >= snap.plan.total_count else "plan"
        if len(snap.subagents) > 0:
            statuses = {str(getattr(s, "status", "")) for s in snap.subagents}
            if "failed" in statuses:
                return "failed"
            if "completed" in statuses:
                return "done"
            return "idle"
        return "done" if snap.status_kind == "done" else "idle"

    def sync_theme(self) -> None:
        state = self._resolve_state(self.store.snapshot)
        self.pill.set_state(state)
        self.pill.set_compact(self.compact)
        self.pill.update()

    def _compose_text(self, snap: OverviewSnapshot) -> tuple[str, str]:
        if snap.running_subagents > 0 and snap.running_background > 0:
            full = f"{snap.running_subagents} 子智能体 · {snap.running_background} 后台"
            short = f"概览 {snap.running_subagents + snap.running_background}"
            return full, short
        if snap.running_subagents > 0:
            return f"{snap.running_subagents} 个子智能体运行中", f"子智能体 {snap.running_subagents}"
        if snap.running_background > 0:
            return f"{snap.running_background} 个后台任务运行中", f"后台 {snap.running_background}"
        if snap.is_busy:
            return f"运行中 {snap.turn_elapsed_text}", snap.turn_elapsed_text
        if snap.plan.has_steps:
            return f"进度 {snap.plan.done_count}/{snap.plan.total_count}", f"{snap.plan.done_count}/{snap.plan.total_count}"
        if len(snap.background_tasks) > 0:
            return f"{len(snap.background_tasks)} 个后台任务已完成", f"后台 {len(snap.background_tasks)}"
        if len(snap.subagents) > 0:
            return f"{len(snap.subagents)} 个子智能体", f"子智能体 {len(snap.subagents)}"
        return "", ""

    def sync(self) -> None:
        snap = self.store.snapshot
        showing_chat = bool(getattr(self.store.window, "showing_chat", False))
        # 欢迎页（未进入会话）不展示概览胶囊，除非显式存在当前作用域的后台 Shell 任务或活跃轮次
        has_work = (
            snap.has_any_capsule_activity
            if showing_chat
            else bool(snap.is_busy or snap.running_subagents > 0 or len(snap.background_tasks) > 0)
        )
        # 概览面板已展开（无论是浮层还是停靠）时自动隐藏胶囊，彻底避免“双窗叠盖露边”
        should_show = has_work and not self.controller.is_open()
        if not should_show:
            if self.isVisible():
                self.hide()
            return
        full_text, short_text = self._compose_text(snap)
        if not full_text:
            self.hide()
            return
        self._full_text = full_text
        self._short_text = short_text
        if not self.isVisible():
            self.show()
        self.place()
        self.sync_theme()

    def place(self) -> None:
        parent = self.parentWidget()
        if parent is None or not self.isVisible():
            return
        window = self.store.window
        transcript = getattr(window, "transcript", None)
        viewport = transcript.viewport() if transcript is not None else None
        viewport_right = viewport.mapTo(parent, QPoint(viewport.width(), 0)).x() if viewport is not None else 0
        gutter = max(0, parent.width() - viewport_right)
        fw = getattr(window, "file_workspace", None)

        extra_w = ui_px(31)
        fm = QFontMetricsF(self.pill.font())
        expanded_w = math.ceil(fm.horizontalAdvance(self._full_text)) + extra_w
        short_text = getattr(self, "_short_text", "概览")
        short_w = math.ceil(fm.horizontalAdvance(short_text)) + extra_w
        available = max(0, gutter - ui_px(12))
        compact = bool((fw is not None and fw.isVisible()) or short_w > available)

        if compact != self.compact:
            self.compact = compact
            self.pill.set_compact(compact)
            set_ui_height(self.pill, 22 if compact else 24)
            self.pill.setFont(self._pill_font())
            self.sync_theme()

        if self.compact:
            snap = self.store.snapshot
            badge_n = snap.running_subagents + snap.running_background or len(snap.subagents) + len(snap.background_tasks)
            text = str(badge_n) if badge_n > 0 else "概"
            width = ui_px(max(24, 12 + 7 * len(text)))
        elif expanded_w <= available:
            text = self._full_text
            width = expanded_w
        else:
            text = short_text
            width = short_w

        width = min(width, max(ui_px(24), parent.width() - ui_px(20)))
        self.pill.setText(text)
        self.pill.setToolTip(self._full_text)
        self.pill.setFixedWidth(width)
        self.setFixedSize(width, self.pill.height())

        right_edge = parent.width() - ui_px(8)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                right_edge = min(right_edge, bar.mapTo(parent, QPoint(0, 0)).x() - ui_px(8))
        self.move(max(0, right_edge - width), ui_px(8))
        self.raise_()


class OverviewTopbarButton(QPushButton):
    """顶栏常驻「概览」按钮，空闲态亦可一键打开。"""

    def __init__(self, store: OverviewStore, controller: "OverviewController", parent=None):
        super().__init__("", parent)
        self.store = store
        self.controller = controller
        self.setObjectName("overviewTopbarButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("任务概览")
        self.setAccessibleName("打开任务概览")
        self.setFixedSize(28, 28)
        theme.style_widget(
            self,
            "QPushButton#overviewTopbarButton { background:transparent; border:0; border-radius:14px; padding:0; }"
            "QPushButton#overviewTopbarButton:hover { background:@hover; }"
            "QPushButton#overviewTopbarButton:pressed, QPushButton#overviewTopbarButton[open=\"true\"] { background:@selected; }",
        )
        self.clicked.connect(self.controller.toggle)
        self.sync_theme()

    def sync_theme(self) -> None:
        dpr = round(float(self.devicePixelRatioF() or 1.0), 3)
        opened = self.controller.is_open()
        color = theme.token("ink")
        key = (color, dpr, opened)
        if getattr(self, "_last_theme_key", None) != key:
            self._last_theme_key = key
            self.setIcon(_svg_icon("overview", color, dpr, 18, stroke=1.6))
            self.setIconSize(QSize(18, 18))
            self.setProperty("open", opened)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()


class OverviewController(QObject):
    """协调浮层卡片、右侧停靠槽、动态胶囊与顶栏按钮的唯一控制器。"""

    def __init__(self, window: Any, store: OverviewStore, chat_panel: QWidget, stage: QWidget):
        super().__init__(window)
        self.window = window
        self.store = store
        self.chat_panel = chat_panel
        self.stage = stage
        # 默认采用右侧圆角分栏布局：点击顶栏概览打开时自动将对话与输入框向左居中让位，不遮挡消息；
        # 点击图钉按钮可随时切换为紧凑浮层卡片。
        self._prefer_pinned = True
        self._docked_active = False
        self._dock_suspended = False
        self._floating_open = False
        self._in_dock_sync = False
        self._last_float_geo: tuple[int, int, int, int] | None = None
        self._filter_installed = False
        self._content_dirty = True

        self.content = OverviewPanelContent(store, self, chat_panel)
        self.dock_frame = OverviewDockFrame(chat_panel)
        self.floating_card = OverviewFloatingCard(chat_panel)
        # 默认偏好钉住停靠时直接挂在 dock_frame 下，避免首次点击概览按钮时再跨容器重挂引发 QSS 全树重抛光。
        if self._prefer_pinned:
            self.dock_frame.set_content(self.content)
        else:
            self.floating_card.set_content(self.content)

        self.capsule = OverviewCapsule(store, self, stage)
        self.topbar_button = OverviewTopbarButton(store, self)
        self.topbar_button.hide()

        self.store._is_panel_open = self.is_open
        self.store.add_listener(self._on_store_changed)
        self._on_store_changed()

    def sync_chat_mode(self, active: bool) -> None:
        """进入会话才展示顶栏概览入口；回到欢迎页时隐藏入口并收起面板。"""
        if not active:
            self._dock_suspended = False
            self.hide_floating()
            self._deactivate_dock()
        self.topbar_button.setVisible(bool(active))
        self._sync_chrome()

    # ── 状态查询 ──────────────────────────────────────────────────

    def is_docked_visible(self) -> bool:
        return self._docked_active and self.dock_frame.isVisible()

    def is_floating_visible(self) -> bool:
        return self._floating_open and self.floating_card.isVisible()

    def is_open(self) -> bool:
        return self.is_docked_visible() or self.is_floating_visible()

    def is_pinned(self) -> bool:
        return self._prefer_pinned

    # ── 开关与双形态切换 ──────────────────────────────────────────

    def toggle(self) -> None:
        if self.is_open():
            self.close_panel()
        elif self._prefer_pinned:
            if self._can_dock():
                self._activate_dock()
            else:
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
        else:
            self.show_floating()

    def toggle_floating(self) -> None:
        if self.is_floating_visible():
            self.hide_floating()
        elif self.is_docked_visible():
            self.close_panel()
        else:
            self.show_floating()

    def toggle_pinned(self) -> None:
        if self._prefer_pinned:
            self._prefer_pinned = False
            self._dock_suspended = False
            self._deactivate_dock()
            self.show_floating()
        else:
            self._prefer_pinned = True
            self._dock_suspended = False
            if self._can_dock():
                self.hide_floating()
                self._activate_dock()
            else:
                # 空间暂不足时保留偏好：先以「已钉住暂挂」浮层保留显示，加宽后自动停靠
                self._dock_suspended = True
                self._show_floating_card(pinned_visual=True)
                setter = getattr(self.window, "_set_status", None)
                if callable(setter):
                    setter("当前窗口较窄，概览暂以浮层展示，加宽后将自动停靠", timeout_ms=2600)
        self._sync_chrome()

    def _show_floating_card(self, *, pinned_visual: bool, refresh_data: bool = True) -> None:
        if self._docked_active or self.dock_frame.isVisible():
            self._deactivate_dock(reflow=False)
        self.floating_card.set_content(self.content)
        self.content.set_pinned_visual(pinned_visual)
        self._floating_open = True
        if refresh_data:
            self.store.refresh()
            self.store.request_diff_refresh()
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        elif self._content_dirty:
            self.content.render(self.store.snapshot)
            self._content_dirty = False
        self.place_floating(force=True)
        self.floating_card.show()
        self.floating_card.raise_()
        self._install_dismiss_filter()
        self._sync_chrome()

    def show_floating(self) -> None:
        self._prefer_pinned = False
        self._dock_suspended = False
        self._deactivate_dock()
        self._show_floating_card(pinned_visual=False)

    def _close_floating_widget(self) -> bool:
        self.content._close_more_menu()
        if not self._floating_open and not self.floating_card.isVisible():
            return False
        self._floating_open = False
        self.floating_card.hide()
        self._remove_dismiss_filter()
        return True

    def hide_floating(self) -> None:
        self._dock_suspended = False
        if self._close_floating_widget():
            self._sync_chrome()

    def close_panel(self) -> None:
        self._dock_suspended = False
        self._deactivate_dock()
        self.hide_floating()
        self._sync_chrome()

    def _can_dock(self) -> bool:
        avail = self.chat_panel.width()
        return avail >= self.dock_frame.dock_total_width() + ui_px(STAGE_MIN_WIDTH)

    def _activate_chat_layout(self) -> None:
        lay = self.chat_panel.layout()
        if lay is not None:
            lay.activate()

    def _reflow_stage_now(self) -> None:
        if self._in_dock_sync:
            return
        self._in_dock_sync = True
        try:
            self._activate_chat_layout()
            layout_stage = getattr(self.window, "_layout_stage", None)
            if callable(layout_stage):
                layout_stage()
        finally:
            self._in_dock_sync = False

    def _desired_right_reserve(self) -> int:
        nav = getattr(self.window, "message_navigator", None)
        if nav is not None and getattr(nav, "has_entries", False):
            return DOCK_NAV_RAIL_RESERVE
        return DOCK_SCROLL_RESERVE

    def sync_right_reserve(self) -> bool:
        changed = self.dock_frame.set_right_reserve(self._desired_right_reserve())
        if changed and self._docked_active and self.dock_frame.isVisible():
            self._reflow_stage_now()
        return changed

    def _activate_dock(self, *, reflow: bool = True) -> None:
        self.dock_frame.set_right_reserve(self._desired_right_reserve())
        self.dock_frame.setFixedWidth(self.dock_frame.dock_total_width())
        self.dock_frame.set_content(self.content)
        self.content.set_pinned_visual(True)
        self._docked_active = True
        self._dock_suspended = False
        self.dock_frame.show()
        self.store.refresh()
        self.store.request_diff_refresh()
        self.content.render(self.store.snapshot)
        self._content_dirty = False
        if reflow:
            self._reflow_stage_now()
        else:
            self._activate_chat_layout()
        self.place_docked()
        self._sync_chrome()

    def _deactivate_dock(self, *, reflow: bool = True) -> None:
        was_visible = self._docked_active or self.dock_frame.isVisible()
        self._docked_active = False
        if self.dock_frame.isVisible():
            self.content._close_more_menu()
            self.dock_frame.hide()
        if was_visible:
            if reflow:
                self._reflow_stage_now()
            else:
                self._activate_chat_layout()

    # ── 布局、窄屏让位与主题同步 ──────────────────────────────────

    def sync_dock_visibility(self, *, reflow_stage: bool = False) -> bool:
        """根据当前 chat_panel 宽度决定停靠栏是否让位或恢复；返回是否发生切换。"""
        if self._in_dock_sync or not self._prefer_pinned:
            return False
        can_dock = self._can_dock()
        if can_dock and self._dock_suspended and not self._docked_active:
            # 只有未打开其他浮层、或当前正处于因窄屏暂挂的浮层时才恢复停靠
            if not self._floating_open or self._prefer_pinned:
                self._close_floating_widget()
                self._activate_dock(reflow=reflow_stage)
                return True
        if not can_dock and self._docked_active:
            self._dock_suspended = True
            self._deactivate_dock(reflow=reflow_stage)
            # 停靠让位时保持悬浮展示，避免一拖窄右侧栏就整块消失
            self._show_floating_card(pinned_visual=True, refresh_data=False)
            return True
        return False

    def relayout(self) -> None:
        # 1. 处理停靠态窄屏自动让位 / 宽屏自动恢复（若已在 _layout_stage 顶部同步过则此处无动作）
        self.sync_dock_visibility(reflow_stage=True)
        # 2. 更新胶囊、停靠卡高度与浮层几何
        self.capsule.place()
        if self._docked_active and self.dock_frame.isVisible():
            self.place_docked()
        if self._floating_open and self.floating_card.isVisible():
            self.place_floating()

    @staticmethod
    def _leaf_height(w: QWidget) -> int:
        h = max(0, w.sizeHint().height(), w.minimumHeight())
        if w.maximumHeight() < 16777215:
            h = min(h, w.maximumHeight())
        return h

    @staticmethod
    def _measure_layout_height(layout) -> int:
        """递归精确累加当前真正可见子项的自然高度，跳过隐藏子项及其冗余间距。"""
        if layout is None:
            return 0
        is_horiz = isinstance(layout, QHBoxLayout)
        total = 0
        visible_n = 0
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item is None or item.spacerItem() is not None:
                continue
            w = item.widget()
            child_h = 0
            if w is not None:
                if w.isHidden():
                    continue
                if isinstance(w, RevealScrollArea):
                    child_h = OverviewController._leaf_height(w)
                elif w.layout() is not None and not isinstance(w, (_QuickActionRow, _SectionHeader, _SubagentRow, _OverviewBgTaskRow, _ArtifactItemRow, _PlanStepRow, _ToolCallRow)):
                    child_h = OverviewController._measure_layout_height(w.layout())
                else:
                    child_h = OverviewController._leaf_height(w)
                visible_n += 1
            elif item.layout() is not None:
                child_h = OverviewController._measure_layout_height(item.layout())
                if child_h > 0:
                    visible_n += 1
            if child_h > 0:
                total = max(total, child_h) if is_horiz else (total + child_h)
        if visible_n == 0:
            return 0
        m = layout.contentsMargins()
        sp = 0 if is_horiz else max(0, layout.spacing())
        return total + m.top() + m.bottom() + max(0, visible_n - 1) * sp

    def _compute_card_height(self, max_h: int) -> int:
        root = self.content.layout()
        rm = root.contentsMargins()
        hm = self.content._header_layout.contentsMargins()
        header_h = max(
            ui_px(26),
            self.content.title_label.sizeHint().height(),
            self.content.pin_button.height(),
            self.content.more_button.height(),
        ) + hm.top() + hm.bottom()
        visible_body_h = self._measure_layout_height(self.content.body.layout())
        return min(
            max_h,
            max(ui_px(76), rm.top() + header_h + max(0, root.spacing()) + visible_body_h + rm.bottom()),
        )

    def place_docked(self) -> None:
        if not self._docked_active or not self.dock_frame.isVisible():
            return
        self.content.sync_inner_layouts()
        self.dock_frame.set_card_height(self._compute_card_height(self.dock_frame.max_card_height()))
        self.content.sync_layout_now()

    def place_floating(self, *, force: bool = False) -> None:
        parent = self.chat_panel
        if parent is None:
            return
        self.content.sync_inner_layouts()
        card_w = min(ui_px(PANEL_WIDTH), max(ui_px(252), parent.width() - ui_px(24)))
        max_h = max(ui_px(220), parent.height() - ui_px(18))

        # 精确求和当前真正可见内容高度（标题行 + 可见分区 + 精确边距），底部严丝合缝贴齐最后一行
        card_h = self._compute_card_height(max_h)

        total_w = card_w + POPUP_MARGIN * 2
        total_h = card_h + POPUP_MARGIN * 2

        card_top = ui_px(8)
        card_bottom = card_top + card_h
        right_edge = parent.width() - ui_px(10)
        transcript = getattr(self.window, "transcript", None)
        if transcript is not None and transcript.isVisible():
            bar = transcript.verticalScrollBar() if hasattr(transcript, "verticalScrollBar") else None
            if bar is not None and bar.isVisible():
                bar_right = bar.mapTo(parent, QPoint(bar.width(), 0)).x()
                handle_w = getattr(bar, "HANDLE_WIDTH", 5) + getattr(bar, "HANDLE_RIGHT_GAP", 2)
                bar_visual_left = bar_right - handle_w
                if bar_visual_left > card_w:
                    right_edge = min(right_edge, bar_visual_left - ui_px(6))

        # 窄栏/右侧工作区展开时，消息与气泡右缘贴近边沟，浮层卡片直接对齐对话阅读列最右侧边缘，
        # 避免正文从卡片右侧探出；宽窗下仍保留右上角贴边落位。
        compose = getattr(self.window, "compose_group", None)
        if (
            compose is not None
            and compose.isVisible()
            and compose.width() > 0
            and getattr(self.window, "showing_chat", False)
        ):
            compose_right = compose.mapTo(parent, QPoint(compose.width(), 0)).x()
            if card_w < compose_right and 0 < (parent.width() - compose_right) <= ui_px(56):
                right_edge = min(right_edge, compose_right)

        # 仅当消息纲要条在纵向上与浮层卡片重叠时才为其让出可见短横线宽度
        nav = getattr(self.window, "message_navigator", None)
        if nav is not None and nav.isVisible():
            nav_top = nav.mapTo(parent, QPoint(0, 0)).y()
            nav_bottom = nav_top + nav.height()
            if nav_top < card_bottom + ui_px(4) and nav_bottom > card_top:
                nav_right = nav.mapTo(parent, QPoint(nav.width(), 0)).x()
                nav_visual_left = nav_right - ui_px(18)
                if nav_visual_left > card_w:
                    right_edge = min(right_edge, nav_visual_left - ui_px(4))

        x = max(-POPUP_MARGIN + ui_px(6), right_edge - card_w - POPUP_MARGIN)
        y = max(-POPUP_MARGIN + ui_px(6), card_top - POPUP_MARGIN)
        geo = (int(x), int(y), int(total_w), int(total_h))
        if not force and geo == self._last_float_geo:
            self.content.sync_layout_now()
            return
        self._last_float_geo = geo
        old_rect = self.floating_card.geometry()
        new_rect = QRect(*geo)
        self.floating_card.setGeometry(new_rect)
        if self.floating_card.layout() is not None:
            self.floating_card.layout().activate()
        self.content.sync_layout_now()
        self.floating_card.raise_()
        self.floating_card.update()
        if old_rect.isValid() and (new_rect.height() < old_rect.height() or new_rect.width() < old_rect.width()):
            parent.update(old_rect.united(new_rect))

    def refresh_theme(self) -> None:
        self.content.sync_theme()
        self.capsule.sync_theme()
        self.topbar_button.sync_theme()
        self.floating_card.update()
        self.dock_frame.refresh_surface()

    def _on_store_changed(self) -> None:
        snap = self.store.snapshot
        docked = self._docked_active and self.dock_frame.isVisible()
        floating = self._floating_open and self.floating_card.isVisible()
        tick_only = bool(getattr(self.store, "_last_change_tick_only", False))
        session_switch = bool(getattr(self.store, "_last_change_session_switch", False))
        if docked or floating or (not tick_only and not session_switch):
            self.content.render(snap)
            self._content_dirty = False
        else:
            self._content_dirty = True
        self.capsule.sync()
        self.topbar_button.sync_theme()
        if docked:
            self.place_docked()
        if floating:
            self.place_floating()

    def _sync_chrome(self) -> None:
        self.capsule.sync()
        self.topbar_button.sync_theme()

    # ── 点击外部 / Esc 收起浮层 ───────────────────────────────────

    def _install_dismiss_filter(self) -> None:
        if self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._filter_installed = True

    def _remove_dismiss_filter(self) -> None:
        if not self._filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._filter_installed = False

    def eventFilter(self, obj, event):
        if not self._floating_open or not self.floating_card.isVisible():
            return False
        etype = event.type()
        if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.hide_floating()
            return True
        if etype == QEvent.Type.MouseButtonPress:
            # 钉住态只是因空间不足临时悬浮时，点击聊天区/工作台或拖动分隔条不应把概览收掉
            if self._prefer_pinned and self._dock_suspended:
                return False
            # 点击卡片内、触发按钮、弹出菜单/对话框或任何面板拖拽分隔条时绝不收起
            if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
                return False
            fw = getattr(self.window, "file_workspace", None)
            guards = (
                self.floating_card,
                self.capsule,
                self.topbar_button,
                getattr(fw, "divider", None),
                getattr(self.window, "navigation_resize", None),
                getattr(self.window, "window_resize", None),
            )
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            for guard in guards:
                if guard is not None and guard.isVisible():
                    local = guard.mapFromGlobal(gpos)
                    if guard.rect().contains(local):
                        return False
            self.hide_floating()
        return False

    def shutdown(self) -> None:
        self.content._close_more_menu()
        self._remove_dismiss_filter()
        self.store.remove_listener(self._on_store_changed)
        self.content._anim_timer.stop()


__all__ = [
    "OverviewCapsule",
    "OverviewController",
    "OverviewDockFrame",
    "OverviewFloatingCard",
    "OverviewPanelContent",
    "OverviewTopbarButton",
    "PANEL_WIDTH",
    "STAGE_MIN_WIDTH",
]
