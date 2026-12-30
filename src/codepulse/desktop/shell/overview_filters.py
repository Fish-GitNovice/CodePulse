"""Tool usage breakdown, category filters and scroll effects."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QPushButton, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin, RevealScrollArea
from codepulse.desktop.theme.desktop_typography import draw_text_centred, text_brush, ui_px

from codepulse.desktop.shell.overview_primitives import _ov_font, _pill_ink_metrics
from codepulse.desktop.shell.overview_status import _ov_status_color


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
