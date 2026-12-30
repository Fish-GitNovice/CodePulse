"""Overview timing, status metadata, animation and summary."""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient,
)
from PySide6.QtWidgets import QFrame, QSizePolicy, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_spinner import paint_spinner
from codepulse.desktop.theme.desktop_typography import (
    apply_font_weight, draw_text_centred, remember_font, ui_px,
)
from codepulse.glass.surface import CenteredLabel

from codepulse.desktop.shell.overview_primitives import _ov_font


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
