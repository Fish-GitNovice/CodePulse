"""Plan progress and activity timeline indicators."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_spinner import paint_spinner
from codepulse.desktop.theme.desktop_typography import ui_px

from codepulse.desktop.shell.overview_primitives import _svg_pixmap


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
