"""Desktop context meter and settings.

The glass widget kit lives in :mod:`codepulse.desktop_glass`, so this module
imports it lazily — desktop_glass builds these components, and a module-level
import would be circular.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QTextCursor,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .compact.const import AUTO_SAFETY_MARGIN, SUMMARY_OUTPUT_RESERVE
from .config import effective_config_path
from .desktop_tools import BUILTIN_TOOLS, tool_label
from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font
from .desktop_popup import style_combo_popup
from .desktop_wallpaper import WallpaperCanvas, compose_background
from .llm.validator import resolve_context_window
from .preferences import (
    APPEARANCE_FIELDS,
    CHAT_FONT_CHOICES,
    PREFERENCE_FIELDS,
    Preferences,
    load_preferences,
    preferences_from_mapping,
    save_preferences,
)

PERMISSION_TITLES = (
    ("default", "请求批准"),
    ("acceptEdits", "帮我批准"),
    ("bypassPermissions", "完全访问权限"),
)


def _ui():
    from . import desktop_glass

    return desktop_glass


def tokens_text(value: int) -> str:
    """Compact token counts: whole thousands lose the decimal, like 258k."""
    value = int(value)
    for unit, size in (("M", 1_000_000), ("k", 1_000)):
        if value >= size:
            scaled = value / size
            return f"{scaled:.1f}{unit}" if abs(scaled - round(scaled)) > 0.05 else f"{round(scaled)}{unit}"
    return str(value)


def row_label(text: str, *, muted: bool = False, wrap: bool = False, size: int = 13,
              bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    # 模板一律存**浅色档**字面量，交给 `style_widget` 决定要不要翻深色档。
    # 以前是就地写 `typography.INK`（当前档位的值）且不登记，于是既躲开了主题
    # 刷新，也让设置窗这类"恒白面板"上的字留着深色档的浅墨（白底白字）。
    theme.style_widget(
        label,
        f"background: transparent; border: none;"
        f" color: {typography.LIGHT_MUTED if muted else typography.LIGHT_INK};"
        f" font-size: {size}px;" + (" font-weight: 600;" if bold else ""),
    )
    return label


def mini_button(text: str, callback, *, width: int | None = None):
    from PySide6.QtWidgets import QPushButton

    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(26)
    if width:
        button.setFixedWidth(width)
    theme.style_widget(
        button,
        "QPushButton { border: 1px solid rgba(152,184,217,180); border-radius: 8px; padding: 0 9px;"
        " font-size: 12px; color: #28425f; background: rgba(250,253,255,210); }"
        "QPushButton:hover { background: rgba(255,255,255,245); border-color: #8db7e1; }"
        "QPushButton:disabled { color: #9aa3ae; background: rgba(255,255,255,100); }"
    )
    button.clicked.connect(callback)
    return button


# ── 尺寸步进器（外观页滑动条的配套）──────────────────────────────
#
# 深墨箭头压在中性灰底上，与设置页其它精细调节控件保持一致。
_STEP_FILL = "#edf0f4"
_STEP_FILL_HOVER = "#e0e5ec"
_STEP_FILL_PRESSED = "#d2dbe6"
_STEP_FILL_DISABLED = "#f5f6f8"
_STEP_INK = "#45566d"
_STEP_INK_DISABLED = "#b6c1cd"

STEP_HOLD_DELAY_MS = 400        # 长按多久开始连发
STEP_HOLD_INTERVAL_MS = 75      # 连发间隔
STEP_HOLD_FAST_AFTER_MS = 1500  # 连发多久后提速
STEP_HOLD_FAST_MS = 40          # 提速后的间隔
STEP_HOLD_FAST_TICKS = max(1, round(STEP_HOLD_FAST_AFTER_MS / STEP_HOLD_INTERVAL_MS))


class StepButton(QPushButton):
    """滑动条旁边的一枚上下箭头按钮。

    取值链路和滑动条完全同源——自己不存值，只把「一步」交给 `stepped` 信号，
    由外观页统一钳制后写回滑动条。这样"单击微调 / 长按连发 / 恢复默认 / 拖滑动条"
    四条路径最后都落在同一个落点上，不会各算各的。

    交互：
    * **单击** —— `pressed` 立即走一步（不接 `clicked`，否则按下 + 抬起会走两步）；
    * **长按** —— 400ms 后开始连发，每 75ms 一步；持续 1.5s 后提到 40ms，
      大范围（0~100）也能几秒走完，而步长始终是 1、不会因为加速而变粗；
    * **边界** —— 到 min/max 时由外观页 `setEnabled(False)`，本类发现自己已被禁用
      就停掉连发定时器，所以"按住到底"既不空转也不会越界。
    """

    stepped = Signal(int)

    def __init__(self, step: int, parent=None):
        super().__init__(parent)
        self.step = 1 if step > 0 else -1
        self._top = self.step > 0
        self._ticks = 0
        self._repeat = QTimer(self)
        self._repeat.setSingleShot(False)
        self._repeat.timeout.connect(self._repeat_step)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # 步进器是滑动条的"微调旋钮"，不参与 Tab 焦点链——键盘用户走滑动条本身。
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(22, 20)
        self.setToolTip("增大" if self._top else "减小")
        self.pressed.connect(self._begin)
        self.released.connect(self._stop)

    # ── 长按连发 ────────────────────────────────────────────
    def _begin(self):
        self._ticks = 0
        self._advance()
        if self.isEnabled():
            self._repeat.start(STEP_HOLD_DELAY_MS)

    def _repeat_step(self):
        self._ticks += 1
        self._advance()
        if not self.isEnabled():
            self._stop()
            return
        if self._ticks == 1:
            # 起步那一次用的是"长按判定延时"（400ms）；首次连发之后换成连发节奏。
            self._repeat.setInterval(STEP_HOLD_INTERVAL_MS)
        elif self._ticks == STEP_HOLD_FAST_TICKS:
            self._repeat.setInterval(STEP_HOLD_FAST_MS)

    def _advance(self):
        """发一步；落点若把自己顶到边界会同步禁用本按钮，这里据此收手。"""
        self.stepped.emit(self.step)

    def _stop(self):
        self._repeat.stop()
        self._ticks = 0

    def hideEvent(self, event):
        # 设置窗关掉时按钮可能正处于按住状态，别把定时器漏在后台。
        self._stop()
        super().hideEvent(event)

    def holding(self) -> bool:
        """是否正处于"按住"（含连发）状态——预览据此决定要不要走"轻量档"。"""
        return self.isDown()

    # ── 绘制：紧凑的中性灰步进器 ──────────────────────────────
    def paintEvent(self, event):
        from .desktop_settings_style import palette
        colors = palette()
        area = QRectF(self.rect())
        radius = 5
        path = QPainterPath()
        # 上下两枚共用一颗胶囊：上枚圆上两角、下枚圆下两角，中间拼出直边。
        if self._top:
            path.moveTo(area.left(), area.bottom())
            path.lineTo(area.left(), area.top() + radius)
            path.quadTo(area.left(), area.top(), area.left() + radius, area.top())
            path.lineTo(area.right() - radius, area.top())
            path.quadTo(area.right(), area.top(), area.right(), area.top() + radius)
            path.lineTo(area.right(), area.bottom())
        else:
            path.moveTo(area.left(), area.top())
            path.lineTo(area.right(), area.top())
            path.lineTo(area.right(), area.bottom() - radius)
            path.quadTo(area.right(), area.bottom(), area.right() - radius, area.bottom())
            path.lineTo(area.left() + radius, area.bottom())
            path.quadTo(area.left(), area.bottom(), area.left(), area.bottom() - radius)
        path.closeSubpath()
        enabled = self.isEnabled()
        if not enabled:
            fill = colors["soft"]
        elif self.isDown():
            fill = colors["selected"]
        elif self.underMouse():
            fill = colors["hover"]
        else:
            fill = colors["field"]
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fill))
            painter.drawPath(path)
            # 两枚之间一道发丝分隔线。
            if self._top:
                painter.setPen(QPen(QColor(colors["border"]), 1))
                painter.drawLine(QPointF(area.left() + 1, area.bottom() - .5),
                                 QPointF(area.right() - 1, area.bottom() - .5))
            pen = QPen(QColor(colors["text"] if enabled else colors["disabled"]), 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            center = area.center()
            half, rise = 3, 2
            if self._top:
                points = (QPointF(center.x() - half, center.y() + rise),
                          QPointF(center.x(), center.y() - rise),
                          QPointF(center.x() + half, center.y() + rise))
            else:
                points = (QPointF(center.x() - half, center.y() - rise),
                          QPointF(center.x(), center.y() + rise),
                          QPointF(center.x() + half, center.y() - rise))
            painter.drawPolyline(QPolygonF(list(points)))


def stepper(step: int, *, name: str, accessible: str, tooltip: str) -> StepButton:
    """外观页专用的一枚步进按钮（把 objectName / 无障碍名 / tooltip 一次配齐）。"""
    button = StepButton(step)
    button.setObjectName(name)
    button.setAccessibleName(accessible)
    button.setToolTip(tooltip)
    return button


def compaction_threshold(window_tokens: int) -> int:
    """Where auto compaction kicks in, same formula the agent uses."""
    window_tokens = max(1, int(window_tokens))
    return max(window_tokens // 2, window_tokens - SUMMARY_OUTPUT_RESERVE - AUTO_SAFETY_MARGIN)


class ContextPopup(QWidget):
    """One-line context tooltip, painted in the window's native backing store."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setVisible(False)
        self._tip_x = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 4, 7, 8)
        self.usage = _card_label(12, "#ffffff")
        self.usage.setFont(text_font(12))
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.usage)

    def set_values(self, used: int, window_tokens: int, threshold: int, hit: int, show_usage: bool = True) -> None:
        """一行上下文用量气泡。

        `show_usage` 是设置里的「显示用量」开关（`Preferences.show_usage`）。此前这个
        参数收下就扔了——勾掉开关气泡一个字都不变，等于设置项失效。开启时补上具体
        token 数与缓存命中率，关闭时只留百分比。
        `threshold` 是自动压缩的触发点，越过它就在同一行末尾标出来。
        """
        percent = used / window_tokens * 100 if window_tokens > 0 else 0
        if not show_usage:
            self.usage.setText(f"{percent:.1f}% 上下文已使用")
            self.adjustSize()
            return
        used_text = f"{used/1000:.1f}K" if used >= 1000 else str(used)
        total_text = f"{window_tokens/1000:.1f}K" if window_tokens >= 1000 else str(window_tokens)
        parts = [f"{percent:.1f}% · {used_text} / {total_text} 上下文已使用"]
        if hit:
            parts.append(f"缓存命中 {hit}%")
        if threshold and used >= threshold:
            parts.append("已达压缩阈值")
        self.usage.setText(" · ".join(parts))
        self.adjustSize()

    def show_at(self, anchor: QPoint) -> None:
        """Anchor the triangle to the ring's top center; clamp to the window."""
        self.adjustSize()
        window = self.parentWidget()
        x = anchor.x() - self.width()//2
        y = anchor.y() - self.height() - 4
        if window is not None:
            x = max(8, min(x, window.width() - self.width() - 8))
            y = max(8, y)
        self.move(x, y)
        self._tip_x = max(11, min(self.width()-11, anchor.x()-x))
        self.update()
        self.raise_()
        self.show()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            body_bottom = self.height()-4
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(0, 0, self.width(), body_bottom), 7, 7)
            triangle = QPainterPath()
            triangle.moveTo(self._tip_x-4, body_bottom-1)
            triangle.lineTo(self._tip_x, self.height())
            triangle.lineTo(self._tip_x+4, body_bottom-1)
            triangle.closeSubpath()
            painter.fillPath(shape.united(triangle), theme.color("#3f3f3f"))


def _card_label(size: int, colour: str) -> QLabel:
    """Only family and size are set here; weight stays inherited (regular)."""
    label = QLabel("")
    theme.style_widget(
        label,
        "background: transparent; border: none;"
        f" color: {colour}; font-size: {size}px; font-weight: 400;"
    )
    label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    return label


class ContextRing(QWidget):
    """Small context ring next to the model selector; hover shows the card."""

    DIAMETER = 22
    STROKE = 2.8

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.app_window = window
        self.used = 0
        self.window_tokens = 200_000
        self.threshold = compaction_threshold(200_000)
        self.hit = 0
        self._text_ref = None
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.popup = ContextPopup(self.app_window)
        self.refresh()

    def align_with(self, widget) -> None:
        """让圆心跟某个控件的文字「中心对中心」（输入栏里是模型名）。"""
        self._text_ref = widget
        self.update()

    def _compact_offset(self) -> float:
        """折叠态圆环要下沉多少，才能和旁边的模型名「中心对中心」。

        文字按 ``AlignVCenter`` 绘制时 Qt 居中的是 ascent+descent 组成的行盒，
        而文字真正的视觉中心是它**字形外接矩形**的上下边中点（含 g/p 的下伸部）。
        圆心只跟行盒走就会比文字高一线，所以按字形外接矩形把圆心挪到同一条
        中线上。字重算没有缓存——换了模型名，圆环自动跟着重新对齐。
        """
        ref = self._text_ref
        font = ref.font() if ref is not None else text_font(14)
        metrics = QFontMetricsF(font, self)
        text = ref.text() if ref is not None else ""
        if not text:
            return (metrics.ascent() - metrics.capHeight()) / 2
        line_box_centre = ref.height() / 2
        baseline = line_box_centre + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(text)
        return baseline + (glyphs.top() + glyphs.bottom()) / 2 - line_box_centre

    def _numbers(self, used=None):
        if used is None:
            used = self.app_window.conversation.estimate_tokens()
        total = int(getattr(self.app_window, "context_window", 200_000))
        cache = getattr(self.app_window, "cache_read_tokens", 0)
        incoming = getattr(self.app_window, "total_input_tokens", 0)
        hit = round(cache / (incoming + cache) * 100) if (incoming + cache) else 0
        return used, total, compaction_threshold(total), hit

    def refresh(self, *, used=None):
        self.used, self.window_tokens, self.threshold, self.hit = self._numbers(used)
        conversation = self.app_window.conversation
        history = getattr(conversation, "history", None)
        self.conversation_signature = (
            id(history), len(history), id(history[-1]) if history else None,
            getattr(conversation, "_anchor_input_tokens", None), getattr(conversation, "_anchor_chars", 0)
        ) if history is not None else None
        self.setToolTip("")  # Only the custom tooltip should appear on hover.
        self.setAccessibleName("上下文用量")
        self.setAccessibleDescription(
            f"上下文 {self.used / self.window_tokens * 100:.1f}%" if self.window_tokens else "上下文 0.0%"
        )
        self.setAccessibleDescription(self.accessibleDescription() +
            f"（{tokens_text(self.used)} / {tokens_text(self.window_tokens)}）"
        )
        self.update()

    def ratio(self) -> float:
        return min(1.0, self.used / self.window_tokens) if self.window_tokens else 0.0

    def _colour(self) -> QColor:
        pressure = self.used / self.threshold if self.threshold else 0
        if pressure >= 1:
            return theme.color("#b4233b")
        if pressure >= .8:
            return theme.color("#c78a3b")
        return theme.color("#6c85cc")

    def _ring_geometry(self) -> tuple[QRectF, float]:
        """圆环的绘制矩形与线宽；折叠态随模型名的字身一起下沉。"""
        compact = bool(self.property("composerCompact"))
        stroke = 1.5 if compact else self.STROKE
        inset = 4.5 if compact else stroke / 2 + .5
        rect = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        if compact:
            # 跟模型名共用同一条视觉中线，而不是行盒中心。
            rect.translate(0, self._compact_offset())
        return rect, stroke

    def paintEvent(self, event):
        """composer 里的圆环画在白卡上，描边与状态色要按浅色档取。

        `composerCompact` 就是"在 composer 白卡上"的标志（见 desktop_glass 的
        `_style_composer_surface`）。
        """
        if self.property("composerCompact"):
            with theme.light_surface():
                self._paint_ring(event)
            return
        self._paint_ring(event)

    def _paint_ring(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            compact = bool(self.property("composerCompact"))
            rect, stroke = self._ring_geometry()
            pen = QPen(theme.color(155, 161, 169, 200) if compact else theme.color(214, 219, 226, 220), stroke)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(rect, 90 * 16, -360 * 16)
            ratio = self.ratio()
            if ratio > 0:
                pen.setColor(self._colour())
                painter.setPen(pen)
                painter.drawArc(rect, 90 * 16, -int(360 * 16 * ratio))

    # ── 悬停卡片 ──────────────────────────────────────────────
    def show_popup(self):
        self.refresh()
        self.popup.set_values(self.used, self.window_tokens, self.threshold, self.hit,
                              getattr(self.app_window, "show_usage", True))
        self.popup.show_at(self.mapTo(self.app_window, QPoint(self.width()//2, 0)))

    def hide_popup(self):
        self.popup.hide()

    def enterEvent(self, event):
        # 悬停圆环弹**一行气泡**（"0.6% · 713 / 128.0K 上下文已使用"），不弹大卡——
        # 大卡（侧栏服务卡：账号·模型 / 输入输出 / 链接）已被用户要求去掉。
        self.show_popup()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hide_popup()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.hide_popup()
        super().hideEvent(event)

    def moveEvent(self, event):
        self.hide_popup()
        super().moveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            QToolTip.hideText()
            return True
        return super().event(event)


# ── 设置对话框 ────────────────────────────────────────────────

class WallpaperEditor:
    """A themed crop editor; changes stay local until the user applies them."""

    def __init__(self, parent, window, picture, zoom=1., focus_x=.5, focus_y=.5):
        ui = _ui()
        self.dialog = ui.GlassDialog(parent, acrylic=False)
        self.dialog.setWindowTitle("CodePulse · 调整壁纸")
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(row_label("调整壁纸", size=20))
        header.addStretch()
        header.addWidget(ui.button("×", self.dialog.reject, width=32))
        layout.addLayout(header)
        layout.addWidget(row_label("拖动图片调整位置，滚轮或滑块缩放", muted=True, size=13))
        self.canvas = WallpaperCanvas(picture, window.size(), zoom, focus_x, focus_y)
        self.canvas.setObjectName("wallpaperCanvas")
        layout.addWidget(self.canvas, 1)
        controls = QHBoxLayout()
        controls.addWidget(row_label("缩放", size=13))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("wallpaperZoom")
        self.slider.setRange(100, 400)
        self.slider.setValue(round(self.canvas.zoom*100))
        theme.style_widget(
            self.slider,
            "QSlider::groove:horizontal { height:4px; background:#e0e4ea; border-radius:2px; }"
            "QSlider::sub-page:horizontal { background:#617790; border-radius:2px; }"
            "QSlider::handle:horizontal { width:12px; margin:-5px 0; background:#ffffff;"
            " border:1px solid #70849d; border-radius:6px; }"
        )
        controls.addWidget(self.slider, 1)
        self.zoom_label = row_label(f"{self.slider.value()}%", muted=True, size=13)
        self.zoom_label.setFixedWidth(48)
        controls.addWidget(self.zoom_label)
        layout.addLayout(controls)
        layout.addWidget(row_label("100% 为铺满窗口的最小尺寸，拖动不会露出空白", muted=True, size=12))
        actions = QHBoxLayout()
        actions.addWidget(ui.button("一键铺满", lambda: self.canvas.set_transform(1., .5, .5)))
        actions.addWidget(ui.button("居中", lambda: self.canvas.set_transform(self.canvas.zoom, .5, .5)))
        actions.addStretch()
        actions.addWidget(ui.button("取消", self.dialog.reject, "settingsGhost"))
        actions.addWidget(ui.button("应用", self.dialog.accept, "settingsPrimary"))
        layout.addLayout(actions)
        self.slider.valueChanged.connect(lambda value: self.canvas.set_zoom(value/100))
        self.canvas.changed.connect(self._changed)
        # The wallpaper editor follows the same palette as the settings page.
        from .desktop_settings_style import finish_surface
        finish_surface(self.dialog, sheet=True)
        screen = window.screen().availableGeometry()
        self.dialog.resize(min(860, screen.width()-80), min(640, screen.height()-100))

    def _changed(self, zoom, focus_x, focus_y):
        self.slider.blockSignals(True)
        self.slider.setValue(round(zoom*100))
        self.slider.blockSignals(False)
        self.zoom_label.setText(f"{zoom*100:.0f}%")

    def exec(self):
        return self.dialog.exec()

    def result_transform(self):
        return self.canvas.zoom, self.canvas.focus_x, self.canvas.focus_y


class SettingsPage(QDialog):
    """An embedded page retaining the existing accept/reject settings contract."""

    # 面板铺满右侧内容区；只有超过这个宽度（超宽屏）才回到居中。
    # 取 1680：常见窗口（含 1920 逻辑宽 + 20% 侧栏 ≈ 1536 内容区）都能贴边铺满，
    # 又不会在超宽屏上把表单拉成一条横贯全屏的长条。
    SHELL_MAX_WIDTH = 1680

    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Widget)
        self.setWindowFlags(Qt.WindowType.Widget)
        self._acrylic = False
        self.setObjectName("settingsPage")
        from .desktop_settings_style import finish_surface
        finish_surface(self, sheet=True)

    def paintEvent(self, event):
        from .desktop_settings_style import palette
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor(palette()["page"]))

    def resizeEvent(self, event):
        compact = self.width() < 1120
        layout = self.layout()
        if layout is not None:
            # 不留空档：面板贴着侧栏 / 窗口边缘铺满整个内容区；只有超宽屏
            # 才会在两侧留出对称的空档，把面板收在 SHELL_MAX_WIDTH 以内。
            gutter = max(0, (self.width() - self.SHELL_MAX_WIDTH) // 2)
            layout.setContentsMargins(gutter, 0, gutter, 0)
        navigation = self.findChild(QWidget, "settingsNavigation")
        if navigation is not None:
            navigation.setFixedWidth(168 if compact else 200)
        for inspector in self.findChildren(QFrame, "settingsPreviewPanel"):
            inspector.setVisible(not compact)
        super().resizeEvent(event)

class SettingsDialog:
    """Build the category navigation and the existing settings controls."""

    def __init__(self, window):
        self.app_window = window
        self._collect = None
        self._models_page = None
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._appearance_controls = {}
        self._appearance_labels = {}
        self._appearance_steppers = {}
        self._appearance_bounds = {}
        self._appearance_samples = ()
        self._synced_appearance = None
        self._preview_flush = None
        self._theme_choices = []
        self._theme_preview_update = lambda: None
        self._preview_ink = None
        self._background_preview_update = lambda: None

    # ── 预览的"轻重两档" ────────────────────────────────────
    def _appearance_is_live(self) -> bool:
        """用户此刻是否正"按着"某个调节控件（拖滑动条 / 按住步进按钮）。

        用控件自身的按住状态判断，而不是记 press/release 的先后：Qt 按连接顺序
        回调接收者，靠事件顺序推状态会在"先注册的内部处理器改了值"时错拍。
        """
        for slider in self._appearance_controls.values():
            if isinstance(slider, QSlider) and slider.isSliderDown():
                return True
        for pair in self._appearance_steppers.values():
            if any(button.holding() for button in pair):
                return True
        return False

    def _sync_steppers(self, field, value):
        """按当前值刷新这一行两侧步进按钮的可用态（到边界就关掉那一侧）。"""
        pair = self._appearance_steppers.get(field)
        bounds = self._appearance_bounds.get(field)
        if not pair or not bounds:
            return
        low, high = bounds
        pair[0].setEnabled(value < high)
        pair[1].setEnabled(value > low)

    def _flush_preview_now(self):
        """松手时再推一次：此刻 `_appearance_is_live()` 已是 False，走完整落账。"""
        if self._preview_flush is not None:
            self._preview_flush()

    def _stop_preview(self):
        """设置页收尾：摘掉回调，免得页面已经关掉还被引用着。"""
        self._preview_flush = None

    def build(self):
        ui = _ui()
        window = self.app_window
        current = window.preferences
        dialog = SettingsPage(window.main_panel)
        dialog.setWindowTitle("CodePulse · 设置")
        outer = QHBoxLayout(dialog)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        shell = QFrame()
        shell.setObjectName("settingsShell")
        shell.setMaximumWidth(SettingsPage.SHELL_MAX_WIDTH)
        columns = QHBoxLayout(shell)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(0)
        outer.addWidget(shell, 1)
        navigation = QWidget()
        navigation.setObjectName("settingsNavigation")
        navigation.setFixedWidth(200)
        nav_layout = QVBoxLayout(navigation)
        nav_layout.setContentsMargins(16, 26, 16, 20)
        nav_layout.setSpacing(20)
        nav_layout.addWidget(ui.label("偏好设置", "settingsNavTitle"))
        nav_layout.addSpacing(4)
        nav_layout.addWidget(ui.label("你的工作方式", "settingsNavCaption"))
        categories = QListWidget()
        categories.setObjectName("settingsCategories")
        categories.setIconSize(QSize(18, 18))
        categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        categories.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for title in ("常规", "模型", "外观", "工具"):
            item = QListWidgetItem(title)
            item.setSizeHint(QSize(140, 43))
            categories.addItem(item)
        nav_layout.addWidget(categories, 1)
        nav_note = QFrame()
        nav_note.setObjectName("settingsTip")
        note_layout = QVBoxLayout(nav_note)
        note_layout.setContentsMargins(12, 14, 12, 14)
        note_layout.setSpacing(8)
        note_layout.addWidget(row_label("更专注的工作台", size=12, bold=True))
        note_layout.addWidget(row_label("按你的习惯管理工具、模型与阅读体验。", muted=True, size=11, wrap=True))
        nav_layout.addWidget(nav_note)
        columns.addWidget(navigation)
        detail = QWidget()
        layout = QVBoxLayout(detail)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("settingsWorkspaceHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(26, 16, 22, 16)
        breadcrumb = ui.label("工作空间 / 偏好设置 / 常规", "settingsHeaderContext")
        header_layout.addWidget(breadcrumb, 1)
        search = QLineEdit()
        search.setObjectName("settingsSearch")
        search.setPlaceholderText("搜索设置…")
        search.setAccessibleName("搜索设置")
        search.setClearButtonEnabled(True)
        search.setFixedWidth(180)
        header_layout.addWidget(search)
        close_button = QPushButton("×")
        close_button.setObjectName("settingsClose")
        close_button.setFixedSize(32, 32)
        close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        close_button.clicked.connect(dialog.reject)
        close_button.setAccessibleName("关闭设置")
        close_button.setToolTip("返回对话")
        header_layout.addWidget(close_button)
        layout.addWidget(header)
        pages = QStackedWidget()
        pages.setObjectName("settingsContents")
        layout.addWidget(pages, 1)
        columns.addWidget(detail, 1)

        preview_column = None
        preview_columns = {}

        def page(title, description, *, split=False):
            nonlocal preview_column
            workspace = QWidget()
            workspace_layout = QVBoxLayout(workspace)
            workspace_layout.setContentsMargins(26, 22, 26, 22)
            workspace_layout.setSpacing(20)
            heading = QVBoxLayout()
            heading.setSpacing(7)
            eyebrow = {"常规": "GENERAL · 工作空间", "模型": "MODELS · 智能引擎",
                       "外观": "APPEARANCE · 视觉语言", "工具": "TOOLS · 工作能力"}
            heading.addWidget(ui.label(eyebrow[title], "settingsEyebrow"))
            heading.addWidget(ui.label({"常规": "常规设置", "模型": "模型管理", "外观": "外观与阅读",
                                        "工具": "工具管理"}[title], "settingsPageTitle"))
            heading.addWidget(row_label(description, muted=True, size=12, wrap=True))
            workspace_layout.addLayout(heading)
            body = QHBoxLayout()
            body.setSpacing(18)
            workspace_layout.addLayout(body, 1)
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.viewport().setAutoFillBackground(False)
            content = QWidget()
            content_layout = QVBoxLayout(content)
            content_layout.setContentsMargins(0, 0, 2, 0)
            content_layout.setSpacing(16)
            scroll.setWidget(content)
            body.addWidget(scroll, 1)
            if split:
                inspector = QFrame()
                inspector.setObjectName("settingsPreviewPanel")
                inspector.setFixedWidth(250)
                preview_column = QVBoxLayout(inspector)
                preview_column.setContentsMargins(0, 0, 0, 0)
                preview_column.setSpacing(16)
                preview_columns[title] = preview_column
                body.addWidget(inspector)
            pages.addWidget(workspace)
            return content_layout

        def card(parent, title):
            frame = QFrame()
            frame.setObjectName("settingsFormGroup")
            rows = QVBoxLayout(frame)
            rows.setContentsMargins(18, 16, 18, 12)
            rows.setSpacing(4)
            section = row_label(title, size=13, bold=True)
            section.setObjectName("settingsSectionTitle")
            rows.addWidget(section)
            parent.addWidget(frame)
            return rows

        def preview_card(column, title):
            frame = QFrame()
            frame.setObjectName("settingsPreviewCard")
            rows = QVBoxLayout(frame)
            rows.setContentsMargins(18, 18, 18, 18)
            rows.setSpacing(16)
            rows.addWidget(ui.label(title, "settingsPreviewTitle"))
            column.addWidget(frame)
            return rows

        def setting_row(parent, title, control, description=""):
            if parent.count():
                line = QFrame()
                line.setFixedHeight(1)
                theme.style_widget(line, "background:#dadfd8; border:none;")
                parent.addWidget(line)
            row = QHBoxLayout()
            row.setContentsMargins(0, 11, 0, 11)
            row.setSpacing(16)
            text = QVBoxLayout()
            text.setSpacing(4)
            text.addWidget(row_label(title, size=13))
            if description:
                note = row_label(description, muted=True, size=12)
                note.setWordWrap(True)
                text.addWidget(note)
            row.addLayout(text, 1)
            row.addWidget(control)
            parent.addLayout(row)

        general = page("常规", "让工具权限和对话呈现符合你的工作习惯。", split=True)
        models = page("模型", "选择默认模型并管理你的服务配置。", split=True)
        appearance = page("外观", "为你的工作环境选择合适的主题与阅读方式。", split=True)
        tools = page("工具", "选择助手可以使用的内置工具。")
        from PySide6.QtWidgets import QGridLayout
        from .desktop_settings_widgets import SettingsSwitch, ThemeChoice
        appearance_theme = appearance
        appearance_reading = appearance
        theme_rows = card(appearance_theme, "界面主题")
        theme_box = QComboBox()
        theme_box.setObjectName("settingsTheme")
        theme_box.setAccessibleName("界面主题")
        theme.style_widget(theme_box, _combo_style(light=True))
        style_combo_popup(theme_box)
        theme_box.setMinimumWidth(230)
        for title, value in theme.THEME_CHOICES:
            theme_box.addItem(title, value)
        for row in range(theme_box.count()):
            if theme_box.itemData(row) == current.theme:
                theme_box.setCurrentIndex(row)
                break
        # The combo retains the saved-value/synchronisation contract; the visible
        # control is a group of one-click theme previews.
        theme_box.setParent(dialog)
        theme_box.hide()
        choices = QWidget()
        choices_layout = QHBoxLayout(choices)
        choices_layout.setContentsMargins(0, 0, 0, 0)
        choices_layout.setSpacing(10)
        for title, value in (("深色", theme.DARK), ("浅色", theme.LIGHT), ("跟随系统", theme.SYSTEM)):
            choice = ThemeChoice(title, value)
            choice.setChecked(value == theme_box.currentData())
            choice.clicked.connect(lambda _checked=False, value=value: theme_box.setCurrentIndex(theme_box.findData(value)))
            choices_layout.addWidget(choice, 1)
            self._theme_choices.append(choice)
        theme_rows.addWidget(choices)
        def sync_theme_choices():
            for choice in self._theme_choices:
                choice.setChecked(choice.value == theme_box.currentData())
        theme_box.currentIndexChanged.connect(sync_theme_choices)
        self._appearance_controls["theme"] = theme_box

        def preview_theme(_index=None):
            # 实时预览：设置窗本身也在控件树里，会跟着一起换色。
            self._appearance.theme = theme_box.currentData() or current.theme
            window._preview_appearance(self._appearance, self.appearance_changed_fields())
            self._theme_preview_update()

        theme_box.currentIndexChanged.connect(preview_theme)
        general_rows = card(general, "权限与对话")
        permission_box = QComboBox()
        permission_box.setObjectName("settingsPermission")
        theme.style_widget(permission_box, _combo_style(light=True))
        style_combo_popup(permission_box)
        permission_box.setMinimumWidth(230)
        for mode, title in PERMISSION_TITLES:
            permission_box.addItem(title, mode)
        for row in range(permission_box.count()):
            if permission_box.itemData(row) == current.permission_mode:
                permission_box.setCurrentIndex(row)
                break
        setting_row(general_rows, "工具权限", permission_box)
        spinner = QSpinBox()
        spinner.setObjectName("settingsMaxIterations")
        spinner.setRange(1, 100)
        spinner.setValue(int(current.max_iterations))
        theme.style_widget(spinner, _spin_style(light=True))
        spinner.setMinimumWidth(120)
        setting_row(general_rows, "最大工具轮数", spinner, "单次回复中允许连续调用工具的最大轮数")

        # 「模型」页：接入 / 编辑 / 测试 / 切换。全部逻辑在 desktop_models 里，
        # 这里只把它挂进设置窗的页面骨架（card / setting_row 是本地闭包，得传进去）。
        from . import desktop_models

        models_page = desktop_models.ModelsPage(
            layout=models,
            card=card,
            setting_row=setting_row,
            providers=list(window.providers),
            config_path=effective_config_path(window.project, user_config=window.user_config_path),
            project=window.project,
        )
        provider_box = models_page.build()
        self._models_page = models_page

        background_card = card(appearance_theme, "工作区背景")
        background_layout = QHBoxLayout()
        background_layout.setContentsMargins(0, 14, 0, 14)
        background_layout.setSpacing(16)
        background_card.addLayout(background_layout)
        thumbnail = QVBoxLayout()
        thumbnail.setSpacing(8)
        background_layout.addLayout(thumbnail)
        left = QVBoxLayout()
        left.setSpacing(8)
        background_layout.addLayout(left, 1)
        preview = QLabel()
        preview.setFixedSize(96, 72)
        preview.setObjectName("wallpaperPreview")
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 描边不能用"白玻璃"那一支（`rgba(255,255,255,190)` 在白卡上完全看不见）。
        theme.style_widget(
            preview,
            "QLabel { background:#eef3f9; border:1px solid #d3dae2;"
            " border-radius:6px; color:#626970; font-size:12px; }"
        )
        thumbnail.addWidget(preview)
        background_note = row_label("", muted=True, size=12)
        background_note.setFixedWidth(96)
        thumbnail.addWidget(background_note)
        thumbnail.addStretch()
        background_actions = QHBoxLayout()
        background_actions.setSpacing(8)
        left.addLayout(background_actions)
        left.addWidget(row_label("图片适配", muted=True, size=12))
        fit_box = QComboBox()
        fit_box.setMaximumWidth(280)
        fit_box.setObjectName("wallpaperFit")
        theme.style_widget(fit_box, _combo_style(light=True))
        style_combo_popup(fit_box)
        fit_box.addItem("完整适配（推荐）", "fit")
        fit_box.addItem("铺满裁剪", "fill")
        fit_box.addItem("手动调整", "custom")
        fit_box.setCurrentIndex(max(0, fit_box.findData(self._background_fit)))
        left.addWidget(fit_box)
        position_box = QComboBox()
        position_box.setMaximumWidth(280)
        position_box.setObjectName("wallpaperPosition")
        theme.style_widget(position_box, _combo_style(light=True))
        style_combo_popup(position_box)
        for title, position in (("居中", "center"), ("靠上", "top"), ("靠下", "bottom")):
            position_box.addItem(title, position)
        position_box.setCurrentIndex(max(0, position_box.findData(self._background_position)))
        left.addWidget(position_box)
        fit_note = row_label("", muted=True, size=12)
        fit_note.setWordWrap(True)
        left.addWidget(fit_note)
        preview_picture = None

        def refresh_background_layout():
            self._background_fit = fit_box.currentData()
            self._background_position = position_box.currentData()
            position_box.setEnabled(self._background_fit == "fill" and bool(self._background_selection))
            position_box.setVisible(self._background_fit == "fill")
            fit_box.setEnabled(bool(self._background_selection))
            notes = {"fit": "保留完整画面，余边用同图柔化延展",
                     "fill": "等比铺满，超出部分裁剪；可调整上下位置",
                     "custom": f"缩放 {self._background_zoom*100:.0f}% · 点击调整大小与位置"}
            fit_note.setText(notes[self._background_fit])
            adjust_button.setEnabled(bool(self._background_selection))
            if preview_picture is not None:
                # Match the app's aspect ratio rather than an unrelated thumbnail
                # crop, so the preview represents the actual visible photo.
                size = window.size().scaled(preview.size(), Qt.AspectRatioMode.KeepAspectRatio)
                preview.setPixmap(window._compose_background(
                    preview_picture, size, self._background_fit, self._background_position,
                    self._background_zoom, self._background_focus_x, self._background_focus_y))
            self._background_preview_update()

        def show_background(path):
            nonlocal preview_picture
            preview_picture = None
            refresh_background_layout()
            if not path:
                preview.clear()
                preview.setText("未设置背景图片")
                background_note.setText("当前使用透明背景")
                return
            try:
                picture = window._read_background(path)
            except (OSError, ValueError):
                preview.clear()
                preview.setText("背景图片不可用")
                background_note.setText("请重新选择图片")
                return
            preview.setText("")
            preview_picture = picture
            refresh_background_layout()
            name = window.background_image_name if path == window.background_image_path else Path(path).name
            background_note.setText(background_note.fontMetrics().elidedText(
                name, Qt.TextElideMode.ElideMiddle, 92))
            background_note.setToolTip(name)

        def choose_background():
            selected, _ = QFileDialog.getOpenFileName(
                dialog, "选择界面背景图片", str(Path.home() / "Pictures"),
                "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
            if not selected:
                return
            try:
                picture = window._read_background(selected)
            except (OSError, ValueError) as exc:
                background_note.setText(f"无法使用：{exc}")
                return
            edit = WallpaperEditor(dialog, window, picture)
            if edit.exec() == QDialog.DialogCode.Accepted:
                self._background_selection = selected
                self._background_zoom, self._background_focus_x, self._background_focus_y = edit.result_transform()
                fit_box.setCurrentIndex(fit_box.findData("custom"))
                show_background(selected)

        def adjust_background():
            if preview_picture is None:
                return
            if self._background_fit == "custom":
                transform = self._background_zoom, self._background_focus_x, self._background_focus_y
            else:
                fy = {"top": 0., "center": .5, "bottom": 1.}.get(self._background_position, .5)
                transform = 1., .5, fy if self._background_fit == "fill" else .5
            edit = WallpaperEditor(dialog, window, preview_picture, *transform)
            if edit.exec() == QDialog.DialogCode.Accepted:
                self._background_zoom, self._background_focus_x, self._background_focus_y = edit.result_transform()
                fit_box.setCurrentIndex(fit_box.findData("custom"))
                refresh_background_layout()

        def restore_background():
            self._background_selection = ""
            show_background("")

        background_actions.addWidget(ui.button("选择图片", choose_background, width=110))
        background_actions.addWidget(ui.button("恢复透明", restore_background, width=110))
        background_actions.addStretch()
        adjust_button = ui.button("调整大小与位置", adjust_background)
        adjust_button.setMaximumWidth(280)
        left.insertWidget(left.indexOf(fit_box), adjust_button)
        fit_box.currentIndexChanged.connect(refresh_background_layout)
        position_box.currentIndexChanged.connect(refresh_background_layout)
        show_background(self._background_selection)
        appearance_rows = card(appearance_reading, "阅读与显示")
        class AppearancePreview(QWidget):
            def paintEvent(self, event):
                from .desktop_settings_style import palette
                p = palette()
                with QPainter(self) as painter:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    area = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
                    gradient = QLinearGradient(area.topLeft(), area.bottomRight())
                    gradient.setColorAt(0, QColor(p["preview"]))
                    gradient.setColorAt(1, QColor(p["preview_end"]))
                    painter.setPen(QPen(QColor(p["preview_border"]), 1))
                    painter.setBrush(gradient)
                    painter.drawRoundedRect(area, 12, 12)
                    # The preview's glass layer follows the draft independently
                    # of the saved background, as in the supplied HTML design.
                    opacity = self_builder._appearance.glass_opacity / 100
                    painter.setBrush(QColor(255, 255, 255, round(opacity * (18 if theme.is_dark() else 70))))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawRoundedRect(area, 12, 12)

            def resizeEvent(self, event):
                super().resizeEvent(event)
                for sample in self.findChildren(ChatMessage):
                    sample.set_width(max(150, self.width()-32))

        self_builder = self
        samples = AppearancePreview()
        samples.setObjectName("appearancePreview")
        samples.setMinimumHeight(180)
        samples.setMaximumHeight(300)
        sample_layout = QVBoxLayout(samples)
        sample_layout.setContentsMargins(14, 18, 14, 18)
        from .desktop_chat import ChatMessage
        user_sample = ChatMessage("user", "", historical=True)
        user_sample.append("你好，CodePulse")
        assistant_sample = ChatMessage("assistant", "", historical=True)
        assistant_sample.append("主题与阅读效果已就绪。\n`print('hello')`")
        user_sample.footer_slot.hide()
        assistant_sample.footer_slot.hide()
        sample_layout.addWidget(user_sample)
        sample_layout.addWidget(assistant_sample)
        sample_layout.addStretch()
        preview_rows = preview_card(preview_column, "主题实时预览")
        preview_rows.addWidget(samples)
        preview_rows.addWidget(row_label("切换主题或调整滑块，预览会立即变化。", muted=True, size=11, wrap=True))
        preview_column.addStretch()
        self._background_preview_update = samples.update

        def apply_samples():
            """预览卡里的两个样例消息：永远同步、永远便宜（各一行字）。"""
            from .desktop_settings_style import palette
            ink = palette()["text"]
            for sample in (user_sample, assistant_sample):
                sample.apply_appearance(self._appearance, self.appearance_changed_fields())
                if self._preview_ink != ink:
                    cursor = QTextCursor(sample.body.document())
                    cursor.select(QTextCursor.SelectionType.Document)
                    character = QTextCharFormat()
                    character.setForeground(QColor(ink))
                    cursor.mergeCharFormat(character)
                sample.set_width(max(150, samples.width()-32))
            self._preview_ink = ink
            samples.update()
        self._theme_preview_update = apply_samples
        dialog._settings_palette_changed = apply_samples

        def flush_preview():
            """把当前草稿推给窗口。

            `live` 由控件自己的"按住"状态推出来（滑动条 `isSliderDown()` /
            步进按钮 `isDown()`），不是靠 press/release 事件先后——事件顺序一旦
            被 Qt 的接收者排序搅乱，判定就会飘。

            **不做定时器合流**：真正贵的是对话区那棵 O(消息数) 的长文本树，
            而它在拖动期间由 `live` 直接跳过；剩下的都是常量级小活，逐次同步推
            反而换来了"零延迟"的手感。攒到下一帧只会平白多一帧滞后。
            """
            window._preview_appearance(
                self._appearance,
                self.appearance_changed_fields(),
                live=self._appearance_is_live(),
            )

        self._preview_flush = flush_preview

        def preview_appearance():
            # 样例卡和窗口状态都同步更新：拖动时"看得见的"必须立刻跟上。
            apply_samples()
            flush_preview()

        appearance_sliders = {}
        for field, title, low, high, unit, description in (
            ("glass_opacity", "玻璃层不透明度", 0, 80, "%", "只调整灰白渐变层，文字保持清晰"),
            ("bubble_opacity", "消息气泡不透明度", 0, 100, "%", "50% 表示气泡背景半透明"),
            ("chat_font_size", "对话文字大小", 12, 24, "px", "同步调整输入框与对话正文"),
            ("scrollbar_width", "对话滚动条宽度", 10, 32, "px", "加宽滚动条便于拖动"),
        ):
            controls = QWidget()
            row = QHBoxLayout(controls)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setObjectName("appearance_"+field)
            slider.setAccessibleName(title)
            slider.setRange(low, high)
            slider.setSingleStep(1)
            slider.setValue(getattr(self._appearance, field))
            slider.setFixedWidth(140)
            theme.style_widget(
                slider,
                "QSlider::groove:horizontal { height:4px; background:#e0e4ea; border-radius:2px; }"
                "QSlider::sub-page:horizontal { background:#617790; border-radius:2px; }"
                "QSlider::handle:horizontal { width:12px; margin:-5px 0; background:#ffffff;"
                " border:1px solid #70849d; border-radius:6px; }"
            )
            value_label = row_label(f"{slider.value()}{unit}", size=13)
            value_label.setFixedWidth(48)
            # 步进器紧贴滑动条右侧、在数值标签之前：视线从"拖到哪儿"到"精确调一格"
            # 不用跨过数值，且两种调节方式的手感是连续的。
            increase = stepper(1, name=f"appearance_{field}_increase",
                               accessible=f"{title} 增大", tooltip=f"增大 1{unit}（长按连续调节）")
            decrease = stepper(-1, name=f"appearance_{field}_decrease",
                               accessible=f"{title} 减小", tooltip=f"减小 1{unit}（长按连续调节）")
            stepper_box = QWidget()
            stepper_box.setObjectName(f"appearance_{field}_stepper")
            stepper_box.setFixedSize(22, 40)
            stack = QVBoxLayout(stepper_box)
            stack.setContentsMargins(0, 0, 0, 0)
            stack.setSpacing(0)
            stack.addWidget(increase)
            stack.addWidget(decrease)
            row.addWidget(slider)
            row.addWidget(stepper_box)
            row.addWidget(value_label)
            setting_row(appearance_rows, title, controls, description)

            def commit(value, field=field, value_label=value_label, unit=unit,
                       slider=slider, low=low, high=high):
                """滑动条 / 步进器 / 恢复默认 三条路径唯一的落点。

                钳制只在这里做一次，所以步进器按到边界和滑动条拖到尽头是同一个
                结果；`setValue` 用信号屏蔽包住，避免写回滑动条时又绕回来。
                """
                value = max(low, min(high, int(value)))
                if value != slider.value():
                    with QSignalBlocker(slider):
                        slider.setValue(value)
                setattr(self._appearance, field, value)
                value_label.setText(f"{value}{unit}")
                # 到边界就把那一侧的按钮关掉：点不动比"点了没反应"诚实。
                self._sync_steppers(field, value)
                preview_appearance()

            def step_by(delta, slider=slider, commit=commit):
                # `slider` / `commit` 必须绑成默认参数：它们都是循环里的名字，
                # 写成闭包会晚绑定到**最后一轮**（滚动条宽度）那一对上，
                # 于是点任何一行的箭头都在改滚动条。
                commit(slider.value() + delta)

            slider.valueChanged.connect(commit)
            # 步进按钮只发"一步"，值由 commit 统一算——不在按钮里存值。
            increase.stepped.connect(step_by)
            decrease.stepped.connect(step_by)
            # 松手后再补一次（此刻 `_appearance_is_live()` 已是 False → 完整落账，
            # 把拖动期间刻意跳过的对话区重排一次性补上）。
            slider.sliderReleased.connect(self._flush_preview_now)
            increase.released.connect(self._flush_preview_now)
            decrease.released.connect(self._flush_preview_now)
            appearance_sliders[field] = slider
            self._appearance_controls[field] = slider
            self._appearance_labels[field] = (value_label, unit)
            self._appearance_steppers[field] = (increase, decrease)
            self._appearance_bounds[field] = (low, high)
            # 初值已经在边界上的（比如滚动条宽度默认 10 = 下限）一开始就该关掉一侧。
            self._sync_steppers(field, slider.value())
        family_box = QComboBox()
        family_box.setObjectName("appearance_chat_font_family")
        theme.style_widget(family_box, _combo_style(light=True))
        style_combo_popup(family_box)
        family_box.addItems(list(CHAT_FONT_CHOICES))
        family_box.setCurrentText(self._appearance.chat_font_family)
        self._appearance_controls["chat_font_family"] = family_box
        def family_changed(family):
            self._appearance.chat_font_family = family
            preview_appearance()
        family_box.currentTextChanged.connect(family_changed)
        setting_row(appearance_rows, "对话字体", family_box,
                    "应用到对话正文与输入框，代码使用等宽字体")
        def reset_appearance():
            defaults = Preferences()
            for field, slider in appearance_sliders.items():
                slider.setValue(getattr(defaults, field))
            family_box.setCurrentText(defaults.chat_font_family)
            for row in range(theme_box.count()):
                if theme_box.itemData(row) == defaults.theme:
                    theme_box.setCurrentIndex(row)
                    break
        restore_button = QPushButton("恢复默认外观")
        restore_button.setObjectName("settingsReset")
        restore_button.clicked.connect(reset_appearance)
        restore_button.setCursor(Qt.CursorShape.PointingHandCursor)
        reading_frame = appearance_rows.parentWidget()
        appearance.removeWidget(reading_frame)
        appearance.insertWidget(1, reading_frame)
        preview_appearance()
        appearance.addStretch()
        tool_grid = QGridLayout()
        tool_grid.setSpacing(14)
        tools.addLayout(tool_grid)
        tool_boxes = {}
        for index, name in enumerate(BUILTIN_TOOLS):
            box = SettingsSwitch()
            box.setObjectName(f"settingsTool_{name}")
            box.setAccessibleName(f"{tool_label(name)}（{name}）")
            box.setChecked(name in current.enabled_tools)
            tool_boxes[name] = box
            tile = QFrame()
            tile.setObjectName("settingsToolTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(20, 18, 20, 18)
            tile_layout.setSpacing(8)
            title_row = QHBoxLayout()
            title_row.addWidget(row_label(tool_label(name), size=14, bold=True), 1)
            title_row.addWidget(box)
            tile_layout.addLayout(title_row)
            tile_layout.addWidget(row_label(name, muted=True, size=12))
            tool_grid.addWidget(tile, index//2, index%2)
        tools.addStretch()
        toggles = card(general, "对话显示")
        usage_box = SettingsSwitch()
        usage_box.setObjectName("settingsUsage")
        usage_box.setAccessibleName("显示用量")
        usage_box.setChecked(bool(current.show_usage))
        setting_row(toggles, "显示用量", usage_box, "查看回复的 Token 使用量")
        elapsed_box = SettingsSwitch()
        elapsed_box.setObjectName("settingsElapsed")
        elapsed_box.setAccessibleName("显示耗时")
        elapsed_box.setChecked(bool(current.show_elapsed))
        setting_row(toggles, "显示耗时", elapsed_box, "了解每轮回复的响应速度")
        thinking_box = SettingsSwitch()
        thinking_box.setObjectName("settingsThinking")
        thinking_box.setAccessibleName("显示思考过程")
        thinking_box.setChecked(bool(current.show_thinking))
        setting_row(toggles, "显示思考过程", thinking_box, "展示模型提供的推理说明（如有）")
        general.addStretch()

        general_demo = preview_card(preview_columns["常规"], "对话效果预览")
        general_demo.addWidget(row_label("CodePulse AI", size=12, bold=True))
        general_demo.addWidget(row_label("任务已完成，回复信息会按你的偏好显示。", size=12, wrap=True))
        usage_demo = row_label("用量示例：1.2k Token", muted=True, size=11)
        elapsed_demo = row_label("耗时示例：0.8 秒", muted=True, size=11)
        thinking_demo = row_label("思考过程将按需展开", muted=True, size=11)
        for control, sample in ((usage_box, usage_demo), (elapsed_box, elapsed_demo), (thinking_box, thinking_demo)):
            general_demo.addWidget(sample)
            sample.setVisible(control.isChecked())
            control.toggled.connect(sample.setVisible)
        general_demo.addWidget(row_label("调整左侧选项，预览会同步更新。", muted=True, size=11, wrap=True))
        preview_columns["常规"].addStretch()
        model_demo = preview_card(preview_columns["模型"], "智能模型")
        model_demo.addWidget(row_label("模型由你选择", size=17, bold=True))
        model_name = row_label(provider_box.currentText(), size=13, bold=True, wrap=True)
        model_demo.addWidget(model_name)
        provider_box.currentTextChanged.connect(model_name.setText)
        model_demo.addWidget(row_label("默认模型用于新对话；连接、参数和服务地址可在模型配置中管理。", muted=True, size=11, wrap=True))
        preview_columns["模型"].addStretch()

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addWidget(row_label("没有匹配的设置", muted=True), alignment=Qt.AlignmentFlag.AlignCenter)
        pages.addWidget(empty)
        def select_page(index):
            if index >= 0:
                pages.setCurrentIndex(index)
                breadcrumb.setText(f"工作空间 / 偏好设置 / {categories.item(index).text()}")
                from .desktop_settings_style import palette
                from .desktop_settings_widgets import category_icon
                colors = palette()
                for position in range(categories.count()):
                    categories.item(position).setIcon(category_icon(position, colors["accent"] if position == index else colors["muted"]))
        categories.currentRowChanged.connect(select_page)
        categories.setCurrentRow(0)

        def filter_categories(text):
            keywords = (
                "常规权限最大工具轮数对话显示用量耗时思考过程",
                "模型接入服务商密钥apikey接口地址端点模型名添加编辑删除测试连接能力",
                "外观主题深色浅色系统明暗背景壁纸图片缩放位置适配阅读玻璃透明气泡文字字体滚动条",
                "工具内置读取写入编辑查找搜索命令 " + " ".join(BUILTIN_TOOLS),
            )
            visible = []
            for index, terms in enumerate(keywords):
                match = not text.strip() or text.strip().lower() in terms.lower()
                categories.item(index).setHidden(not match)
                if match:
                    visible.append(index)
            if visible:
                categories.setCurrentRow(visible[0])
                pages.setCurrentIndex(visible[0])
            else:
                pages.setCurrentIndex(4)
        search.textChanged.connect(filter_categories)

        footer = QFrame()
        footer.setObjectName("settingsFooter")
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(32, 14, 32, 14)
        actions.setSpacing(10)
        actions.addWidget(row_label("外观实时预览 · 保存后保留更改", muted=True, size=12))
        actions.addStretch()
        actions.addWidget(restore_button)
        restore_button.setVisible(categories.currentRow() == 2)
        categories.currentRowChanged.connect(lambda index: restore_button.setVisible(index == 2))
        # 页脚这对按钮是设置窗里唯一的"动作对"：主操作给实心强调色，次操作给
        # 白底描边，白面板上才有层级（两个都画成浅色药丸时看不出哪个是确定）。
        actions.addWidget(ui.button("取消", dialog.reject, "settingsGhost", width=76))
        actions.addWidget(ui.button("保存", dialog.accept, "settingsPrimary", width=76))
        layout.addWidget(footer)

        self._collect = lambda: Preferences(
            provider_index=provider_box.currentIndex(),
            show_usage=usage_box.isChecked(),
            theme=theme_box.currentData() or current.theme,
            max_iterations=spinner.value(),
            show_elapsed=elapsed_box.isChecked(),
            show_thinking=thinking_box.isChecked(),
            # 流式动画是终端版的偏好（终端设置页可改）；桌面设置窗没有这个开关，
            # 保存时原样带过去，免得把终端里关掉的动画又打开。
            stream_animation=current.stream_animation,
            enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_boxes[name].isChecked()) or ("read_file",),
            permission_mode=permission_box.currentData(),
            capability_mode=current.capability_mode,
            glass_opacity=self._appearance.glass_opacity,
            bubble_opacity=self._appearance.bubble_opacity,
            chat_font_size=self._appearance.chat_font_size,
            chat_font_family=self._appearance.chat_font_family,
            scrollbar_width=self._appearance.scrollbar_width,
        )
        self._appearance_samples = (user_sample, assistant_sample)
        # Apply the resolved settings palette after every control has been built.
        from .desktop_settings_style import finish_surface
        finish_surface(dialog)
        return dialog

    def appearance_changed_fields(self):
        return {name for name in APPEARANCE_FIELDS
                if getattr(self._appearance, name) != getattr(self._baseline, name)}

    def sync_saved_appearance(self, preferences):
        """Follow newer commits in controls that the user has not edited."""
        dirty = self.appearance_changed_fields()
        for name in APPEARANCE_FIELDS:
            value = getattr(preferences, name)
            # The save baseline is always the latest commit. An edited draft
            # remains visible, but choosing a previous value afterwards is a
            # new edit when another window has committed a different value.
            setattr(self._baseline, name, value)
            if name in dirty:
                continue
            setattr(self._appearance, name, value)
            control = self._appearance_controls.get(name)
            if control is not None:
                with QSignalBlocker(control):
                    if name == "theme":
                        control.setCurrentIndex(control.findData(value))
                    elif name == "chat_font_family":
                        control.setCurrentText(value)
                    else:
                        control.setValue(value)
            if name in self._appearance_labels:
                label, unit = self._appearance_labels[name]
                label.setText(f"{value}{unit}")
            if name == "theme":
                for choice in self._theme_choices:
                    choice.setChecked(choice.value == value)
            # 别的窗口把值顶到边界时，这一侧的步进按钮也要跟着变灰。
            # （`name in dirty` 的字段在上面已经 `continue` 了，用户编辑过的值
            #   与按钮状态本就一致，不必再刷。）
            self._sync_steppers(name, value)
        # 样例卡只在**已提交值真的动了**时重贴。这个回调挂在每次预览通知上，
        # 拖动时逐帧重排两张样例卡是白烧的——草稿那部分由 `preview_appearance`
        # 里的 `apply_samples()` 负责，这里只管"别的窗口提交了新值"。
        if self._synced_appearance == preferences:
            return
        self._synced_appearance = replace(preferences)
        for sample in self._appearance_samples:
            sample.apply_appearance(self.app_window._appearance_controller.effective)

    def result_changed_fields(self):
        result = self.result()
        return {name for name in PREFERENCE_FIELDS
                if getattr(result, name) != getattr(self._baseline, name)} if result else set()

    def background_changed(self):
        return self._background_selection != self._initial_background

    def background_layout_changed(self):
        return self.result_background_layout() != self._initial_background_layout

    def result(self) -> Preferences | None:
        """The edited preferences; called only after the dialog was accepted."""
        return self._collect() if self._collect is not None else None

    def result_providers(self):
        """「模型」页里的草稿 provider 列表；没有这一页时返回 None。"""
        page = self._models_page
        return page.providers() if page is not None else None

    def providers_changed(self) -> bool:
        """模型配置有没有被改动过——决定保存后要不要重载配置、重建模型下拉。"""
        page = self._models_page
        return bool(page is not None and page.providers_changed())

    def result_background(self) -> str:
        return self._background_selection

    def result_background_layout(self) -> tuple[str, str, float, float, float]:
        return (self._background_fit, self._background_position, self._background_zoom,
                self._background_focus_x, self._background_focus_y)

def _check_style() -> str:
    # 这里只产出"浅色档模板"，套用与登记交给 theme.style_widget()。
    #
    # 指示器必须显式画：只给 `QCheckBox` 上色时，Qt 在样式表接管后不再画那个
    # 方框，只剩一个光秃秃的"✓"（未勾选时干脆什么都没有），在白面板上根本
    # 认不出是复选框。
    return (
        "QCheckBox { color: #202124; font-size: 13px; background: transparent; spacing: 7px; }"
        "QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #c3cbd6;"
        " border-radius: 3px; background: #ffffff; }"
        "QCheckBox::indicator:hover { border-color: #a9bcd4; }"
        "QCheckBox::indicator:checked { background: #356c60; border-color: #356c60;"
        f' image: url("{_ASSETS}/field-check.svg"); }}'
        "QCheckBox::indicator:checked:hover { background: #253b55; border-color: #253b55; }"
        "QCheckBox::indicator:disabled { background: #f1f3f6; border-color: #e1e5ea; }"
    )


# ── 实体表单的浅色模板，由设置配色统一转换 ────────────────────
#
# 输入类控件原来那套"白玻璃"（半透明白底 + 白描边）压在白卡上等于隐形，只剩一行字。
# 这里统一成实体白面 + 可见的浅灰描边，四个控件（下拉 / 微调 / 单行 / 数值）共用
# 同一个 `light_field_sheet()`——免得各写一份、各自漂移。
# 玻璃档（默认）留给主窗口里那些压在壁纸上的控件。
LIGHT_FIELD_FILL = "#ffffff"
LIGHT_FIELD_HOVER_BG = "#f7fafd"
LIGHT_FIELD_INK = "#202124"
LIGHT_FIELD_BORDER = "#d3dae2"
LIGHT_FIELD_BORDER_HOVER = "#a9bcd4"
LIGHT_FIELD_BORDER_FOCUS = "#7fa8d8"
# 箭头复用滚动条那对三角（同一套视觉语言）。样式表里一写 `::drop-down`，
# Qt 就不再画默认箭头了，必须自己给 `::down-arrow` 指图，否则白面板上的
# 下拉/微调框看起来就是个纯文本框。
_ASSETS = (Path(__file__).parent / "assets").as_posix()


def light_field_sheet(selector: str, *, radius: int = 6, padding: str = "4px 10px",
                      extra: str = "") -> str:
    """Canonical field template, recolored by the settings surface palette."""
    return (
        f"{selector} {{ background: {LIGHT_FIELD_FILL}; border: 1px solid {LIGHT_FIELD_BORDER};"
        f" border-radius: {radius}px; padding: {padding}; color: {LIGHT_FIELD_INK};"
        " font-size: 13px; min-height: 22px; }"
        f"{selector}:hover {{ border-color: {LIGHT_FIELD_BORDER_HOVER};"
        f" background: {LIGHT_FIELD_HOVER_BG}; }}"
        f"{selector}:focus {{ border-color: {LIGHT_FIELD_BORDER_FOCUS}; }}"
        f"{extra}"
    )


# 下拉弹出列表的样式。**必须单独写**：`QComboBox` 那一条只作用于闭合态，
# 弹层是独立顶层窗口（QComboBoxPrivateContainer），不写这一条就整块保持 Qt 默认的
# 浅色底，而字色又继承了深档 —— 深色面板上一拉就是白底浅字，几乎读不出来。
# 容器自己的那圈边（弹层四周 4px）打不中任何选择器，由
# `desktop_settings_style.style_combo_popups()` 单独贴。
_COMBO_POPUP = (
    "QComboBox QAbstractItemView {{ background: {fill}; color: {ink}; border: none;"
    " outline: none; padding: 4px; selection-background-color: {selected};"
    " selection-color: {ink}; }}"
    "QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 3px 8px; border: none; }}"
    "QComboBox QAbstractItemView::item:hover {{ background: {hover}; }}"
)


def _combo_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QComboBox",
            extra=(
                "QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right;"
                " border: none; background: transparent; width: 24px; }"
                f'QComboBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg");'
                " width: 9px; height: 7px; }"
            ),
        ) + _COMBO_POPUP.format(
            fill=LIGHT_FIELD_FILL, ink=LIGHT_FIELD_INK, selected="#e8efe8", hover="#f2f5ef"
        )
    return (
        "QComboBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 4px 10px; color: #202124; font-size: 13px; min-height: 22px; }"
        "QComboBox:hover { background: rgba(255,255,255,175); }"
        "QComboBox::drop-down { border: none; background: transparent; width: 22px; }"
    ) + _COMBO_POPUP.format(
        fill="#ffffff", ink="#202124", selected="#e2edfb", hover="#f1f6fc"
    )


def _spin_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QSpinBox", padding="4px 8px",
            extra=(
                "QSpinBox::up-button, QSpinBox::down-button { width: 20px; border: none;"
                " background: transparent; }"
                "QSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; }"
                "QSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; }"
                f'QSpinBox::up-arrow {{ image: url("{_ASSETS}/scroll-up.svg"); width: 8px; height: 6px; }}'
                f'QSpinBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg"); width: 8px; height: 6px; }}'
            ),
        )
    return (
        "QSpinBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 4px 8px; color: #202124; font-size: 13px; min-height: 22px; }"
        "QSpinBox::up-button, QSpinBox::down-button { width: 18px; border: none; background: transparent; }"
    )


def resolve_window_tokens(cfg) -> int:
    """The window the agent actually uses, from the provider configuration."""
    return int(resolve_context_window(getattr(cfg, "context_window", None),
                                      getattr(cfg, "model", ""),
                                      getattr(cfg, "protocol", "")))


def preferences_path(project: Path) -> Path:
    return Path(project) / ".codepulse" / "settings.yaml"


def load_window_preferences(project: Path, provider_count: int, default_permission: str = "default", *,
                            settings=None, persist: bool = True) -> Preferences:
    source = preferences_path(project)
    preferences = load_preferences(source, provider_count, default_permission_mode=default_permission)
    if settings is None:
        return preferences
    # 只有**真的存在一份项目设置文件**时才允许把它迁移成应用级偏好。
    # 项目里没有 settings.yaml 时 `load_preferences` 返回的是一整套默认值——那不是
    # 用户意图，拿它去填应用级存储会把用户真正的偏好（主题 / 权限 / 工具开关）整份
    # 抹成默认。这个坑真实发生过：一个没有 settings.yaml 的临时项目把用户的深色主题
    # 冲成了「跟随系统」，权限从「完全访问」掉回「请求批准」。
    return _apply_stored_preferences(preferences, settings, provider_count,
                                     persist=persist, seed=source.exists())


def save_window_preferences(project: Path, preferences: Preferences, *, settings=None,
                            appearance: bool = True, changed_fields=None) -> None:
    """Commit user intent while preserving newer values outside that intent.

    ``changed_fields`` names exactly the controls the user changed. Other fields
    come from the latest application profile, including in the compatibility
    YAML file. Omitting it preserves the original complete-save API. Runtime
    saves additionally exclude appearance fields even when explicitly listed.
    """
    from .preferences import APPEARANCE_FIELDS

    fields = PREFERENCE_FIELDS
    if changed_fields is not None:
        selected = set(changed_fields)
        unknown = selected.difference(PREFERENCE_FIELDS)
        if unknown:
            raise ValueError(f"未知偏好字段：{', '.join(sorted(unknown))}")
        fields = tuple(name for name in PREFERENCE_FIELDS if name in selected)
    if not appearance:
        fields = tuple(name for name in fields if name not in APPEARANCE_FIELDS)

    target = preferences_path(project)
    if changed_fields is not None or (settings is not None and not appearance):
        # A stale window can have an older provider index too. Determine the
        # validation bound from both snapshots, so a font-only save cannot
        # inadvertently clamp the newer committed model back to index zero.
        provider_count = max(1, preferences.provider_index + 1)
        if settings is not None:
            settings.sync()
            index = _normalise_stored(settings.value("preferences/provider_index", 0), 0)
            provider_count = max(provider_count, index + 1)
        # No provider catalogue is available to this save helper; a standalone
        # YAML merge must preserve its existing index rather than infer a
        # catalogue size from the stale incoming snapshot.
        committed = (load_preferences(target, max(provider_count, 2**31))
                     if changed_fields is not None and target.exists() else preferences)
        if settings is not None:
            committed = _apply_stored_preferences(
                committed, settings, provider_count, persist=False, seed=False)
        merged_fields = (PREFERENCE_FIELDS if changed_fields is not None
                         else APPEARANCE_FIELDS)
        preferences = replace(preferences, **{
            name: getattr(committed, name) for name in merged_fields if name not in fields
        })

    if settings is None:
        save_preferences(target, preferences)
        return
    previous = target.read_bytes() if target.exists() else None
    save_preferences(target, preferences)
    try:
        if fields:
            _store_preferences(settings, preferences, fields=fields)
    except OSError:
        # Do not leave a project file claiming that an application commit which
        # failed actually succeeded. Restore the exact previous YAML bytes.
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback.tmp")
            temporary.write_bytes(previous)
            temporary.replace(target)
        raise


def _preference_key(name: str) -> str:
    return "preferences/" + name


THEME_COMMIT_KEY = "preferences/theme_committed"


def committed_theme(settings):
    """The last explicit theme commit wins over a legacy theme-only writer.

    Older desktop processes know only ``preferences/theme``. If one saves an
    obsolete snapshot later, it must not silently undo a newer explicit
    choice. New processes update both keys in the same QSettings sync.
    """
    value = settings.value(THEME_COMMIT_KEY, None)
    if isinstance(value, str) and value in {theme.LIGHT, theme.DARK, theme.SYSTEM}:
        return value
    return settings.value(_preference_key("theme"), None)


def _sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    from PySide6.QtCore import QSettings

    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法保存应用设置（{reason}）")


def _settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status.

    Qt retains the first error on a QSettings instance even after the backend
    becomes writable again. A fresh writer distinguishes a new I/O failure
    from that old error. Keep injected wrappers intact so their own storage
    contracts and error reporting continue to apply.
    """
    from PySide6.QtCore import QSettings

    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def _store_preferences(settings, preferences: Preferences, *, fields=PREFERENCE_FIELDS,
                       source="preferences-save") -> None:
    """Commit only the requested keys; restore those keys on a failed sync."""
    original = settings
    settings = _settings_for_write(settings)
    settings.sync()
    previous = {
        _preference_key(name): (settings.contains(_preference_key(name)),
                                settings.value(_preference_key(name), None))
        for name in fields
    }
    from .desktop_appearance_audit import record_appearance_event
    from .preferences import APPEARANCE_FIELDS
    appearance = {name: getattr(preferences, name) for name in fields if name in APPEARANCE_FIELDS}
    before = {name: previous[_preference_key(name)][1] for name in appearance}
    if "theme" in fields:
        previous[THEME_COMMIT_KEY] = (
            settings.contains(THEME_COMMIT_KEY), settings.value(THEME_COMMIT_KEY, None)
        )
    for name in fields:
        settings.setValue(_preference_key(name), getattr(preferences, name))
    if "theme" in fields:
        settings.setValue(THEME_COMMIT_KEY, preferences.theme)
    try:
        _sync_settings(settings)
    except OSError as exc:
        for key, (present, raw) in previous.items():
            if present:
                settings.setValue(key, raw)
            else:
                settings.remove(key)
        # QSettings.status() retains the first error. A second sync flushes the
        # restored values; that sticky status is not a new rollback failure.
        settings.sync()
        if appearance:
            record_appearance_event(settings, "preferences-save-failed", source=source,
                                    before=before, requested=appearance, error=str(exc))
        raise
    else:
        if appearance:
            record_appearance_event(settings, "preferences-saved", source=source,
                                    before=before, after=appearance)
    finally:
        if settings is not original:
            # Import values written (or rolled back) through the fresh backend.
            # The original status deliberately stays sticky; future writes
            # will use another fresh writer rather than misreporting success.
            original.sync()


def _normalise_stored(raw, current):
    """QSettings 往返会把 bool / int 变成字符串、把单元素列表变成标量，这里还原。"""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes"}:
            return True
        if value in {"0", "false", "no"}:
            return False
        return current
    if isinstance(current, int):
        if isinstance(raw, bool):
            return current
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return current
    if isinstance(current, tuple):
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return current
    return raw


def _stored_value_matches(raw, value) -> bool:
    """Compare semantic INI values without rewriting valid stringified numbers."""
    if isinstance(value, bool):
        if isinstance(raw, bool):
            return raw == value
        word = str(raw).strip().lower()
        return word in ({"1", "true", "yes"} if value else {"0", "false", "no"})
    if isinstance(value, int):
        if isinstance(raw, bool):
            return False
        try:
            return int(raw) == value
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, tuple):
        if isinstance(raw, str):
            raw = [raw]
        return isinstance(raw, (tuple, list)) and tuple(raw) == value
    return raw == value


def _apply_stored_preferences(preferences: Preferences, settings, provider_count: int,
                              *, persist: bool = True, seed: bool = True) -> Preferences:
    """偏好跟着应用走，不跟着项目 / 会话走。

    桌面端把 ``Preferences`` 存在 QSettings（应用级）里，和壁纸、窗口几何同级。
    项目目录里的 `.codepulse/settings.yaml` 仍然写（兼容 TUI 与旧文件），但**读的时候
    应用级优先**——否则新建或切换到别的会话时，模型 / 权限 / 工具开关 / 主题会跟着
    那个项目的文件一起变，而用户只是换了个会话。

    第一次（还没存过）时把当前项目里的偏好迁移过来，之后保持一致。``seed=False``
    表示"当前项目根本没有设置文件，手上这份是默认值"——那就**不要**写进应用级存储。
    """
    from .preferences import APPEARANCE_FIELDS

    # Import changes made by another window / process before consulting the
    # profile. Reading remains usable on a read-only settings backend.
    settings.sync()
    present = {}
    for name in PREFERENCE_FIELDS:
        key = _preference_key(name)
        if settings.contains(key):
            present[name] = settings.value(key, None)
        elif name in APPEARANCE_FIELDS and settings.contains("appearance/" + name):
            # Upgrade the earlier appearance-only profile without letting the
            # current project's old theme overwrite it.
            present[name] = settings.value("appearance/" + name, None)
    # The explicit commit is authoritative even when a legacy instance has
    # subsequently written a different value to the old key.
    if settings.contains(THEME_COMMIT_KEY):
        present["theme"] = committed_theme(settings)
    base = Preferences() if present else preferences
    if present and present.get("theme") is None:
        # A model / permission save can predate the first theme migration.
        # Those runtime keys do not establish an appearance profile. Preserve
        # the saved project appearance once, rather than seeding system / 40%.
        base = replace(base, **{
            name: getattr(preferences, name) for name in APPEARANCE_FIELDS
        })
    values = {}
    for name in PREFERENCE_FIELDS:
        current = getattr(base, name)
        raw = present.get(name, current)
        normalised = _normalise_stored(raw, current)
        # Validate each field separately: one malformed numeric field must not
        # reset a valid dark theme or any of the other committed settings.
        candidate = preferences_from_mapping(
            {"version": 3, name: normalised}, provider_count, fallback=base)
        values[name] = getattr(candidate, name)
    applied = replace(preferences, **values)
    migration_fields = tuple(
        name for name in PREFERENCE_FIELDS if
        not settings.contains(_preference_key(name)) or
        not _stored_value_matches(settings.value(_preference_key(name), None), values[name])
    )
    # `present` 为空 = 应用级存储从没被配置过。这种情况下**只有**手上这份偏好确实来自
    # 一份项目设置文件（`seed`）才允许把它写进去当初始值；否则那就是一整套默认值，
    # 写进去等于把用户真正的偏好抹掉。存储已经配置过时照常修复缺失 / 非法的字段。
    if persist and migration_fields and (present or seed):
        try:
            # Repair only missing / invalid fields. Do not rewrite a valid
            # theme when normalising an unrelated setting from an old reader.
            _store_preferences(settings, applied, fields=migration_fields,
                               source="preferences-migration")
        except OSError:
            import logging

            logging.getLogger(__name__).warning(
                "应用设置只读，保留已读取的主题与偏好，未能保存规范化配置", exc_info=True)
    return applied
