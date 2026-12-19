"""Far-left vertical navigation rail (activity bar) for CodePulse desktop workbench."""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import QFrame, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin


RAIL_WIDTH = 50
CARD_LEFT = 8
CARD_RIGHT = 4
END_FADE_PX = 14.0

RAIL_ICONS: dict[str, str] = {
    "rail_bell": (
        '<path d="M6.5 16.5h11l-1.4-1.8a2 2 0 0 1-.4-1.2V10.5a3.7 3.7 0 0 0-7.4 0v3'
        'a2 2 0 0 1-.4 1.2L6.5 16.5Z"/>'
        '<path d="M10.2 18.8a2 2 0 0 0 3.6 0"/>'
    ),
    "rail_pulse": (
        '<path d="M4.5 12h3.2l1.9-5.2 3.4 10.4 2.1-5.2h4.4"/>'
    ),
    "rail_puzzle": (
        '<path d="M6 6h3.9a2.1 2.1 0 1 1 4.2 0h2.4a1.5 1.5 0 0 1 1.5 1.5v3.4'
        'a2.1 2.1 0 1 1 0 4.2V18a1.5 1.5 0 0 1-1.5 1.5h-2.4'
        'a2.1 2.1 0 1 0-4.2 0H6a1.5 1.5 0 0 1-1.5-1.5v-2.9'
        'a2.1 2.1 0 1 0 0-4.2V7.5A1.5 1.5 0 0 1 6 6Z"/>'
    ),
    "rail_usage": (
        '<path d="M6.35 18.85a8 8 0 1 1 11.3 0"/>'
        '<path d="M11.8 13.6 15.4 10"/>'
    ),
}


def ensure_rail_icons() -> None:
    """Register rail-specific SVG glyphs into the shared desktop icon registry."""
    from codepulse.desktop.shell.desktop_aether import _ensure_icons_registered
    from codepulse.desktop.workspace.desktop_workspace import ICONS

    _ensure_icons_registered()
    for key, body in RAIL_ICONS.items():
        if key not in ICONS:
            ICONS[key] = body


class RailIconButton(KeyboardFocusMixin, QPushButton):
    """Compact icon button for the far-left vertical activity rail."""

    BOX_SIZE = 32
    ICON_SIZE = 22

    def __init__(
        self,
        title: str,
        symbol: str,
        tooltip: str = "",
        *,
        checkable: bool = False,
        object_name: str = "railIconButton",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(title, parent)
        self.symbol = symbol
        self._badge_tone: str | None = None
        self._hovered = False
        self.setObjectName(object_name)
        self.setCheckable(checkable)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        if tooltip:
            self.setToolTip(tooltip)
        width = max(self.BOX_SIZE, RAIL_WIDTH - CARD_LEFT - CARD_RIGHT)
        self.setFixedSize(width, self.BOX_SIZE)

    def set_badge_tone(self, tone: str | None) -> None:
        if tone == self._badge_tone:
            return
        self._badge_tone = tone
        self.update()

    def badge_tone(self) -> str | None:
        return self._badge_tone

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def hideEvent(self, event) -> None:
        self._hovered = False
        super().hideEvent(event)

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.update()
        return super().event(event)

    def _icon_box_rect(self) -> QRectF:
        box = float(self.BOX_SIZE)
        left = (self.width() - box) / 2.0
        return QRectF(left, 0.0, box, box)

    def paintEvent(self, event) -> None:
        from codepulse.desktop.shell.desktop_aether import glyph

        ensure_rail_icons()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            checked = self.isChecked()
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            box = self._icon_box_rect()
            wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))

            if checked or hovered:
                fill = theme.token_color("session_selected")
                if wallpaper_fx:
                    fill = QColor(fill)
                    fill.setAlpha(95 if checked else 65)
                theme.paint_surface(painter, box, box.width() / 2.0, fill=fill, border=None)

            active = checked or hovered or self.isDown()
            ink_token = "ink" if active else "muted"
            icon_size = self.ICON_SIZE
            icon_x = round(box.center().x() - icon_size / 2.0)
            icon_y = round(box.center().y() - icon_size / 2.0)
            glyph(self.symbol, theme.token(ink_token), self.devicePixelRatioF(), size=icon_size).paint(
                painter, icon_x, icon_y, icon_size, icon_size,
            )

            if self._badge_tone:
                dot_color = theme.token_color(self._badge_tone)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(dot_color)
                painter.drawEllipse(QPointF(box.right() - 6.5, box.top() + 6.5), 2.8, 2.8)


def paint_rail_right_divider(
    painter: QPainter,
    widget: QWidget,
    *,
    width: int | None = None,
) -> None:
    """Draw the crisp 1-physical-pixel vertical separator aligned to the rail's right edge."""
    rail_width = RAIL_WIDTH if width is None else width
    if rail_width <= 0 or widget.height() <= 0:
        return
    xform = painter.deviceTransform()
    scale_x = float(xform.m11()) or 1.0
    phys_w = math.ceil(rail_width * scale_x)
    line_x = max(0.0, (phys_w - 1) / scale_x)
    divider = theme.token_color("sidebar_border")
    if getattr(widget.window(), "_wallpaper_effects_active", False):
        divider = QColor(divider)
        divider.setAlpha(min(divider.alpha(), 140))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.fillRect(QRectF(line_x, 0.0, 1.0 / scale_x, float(widget.height())), divider)
    painter.restore()


class RailDivider(QWidget):
    """Subtle horizontal 1-physical-pixel separator splitting rail event and view zones."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(RAIL_WIDTH - CARD_LEFT - CARD_RIGHT, 9)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event) -> None:
        color = QColor(theme.token_color("rail_border"))
        if getattr(self.window(), "_wallpaper_effects_active", False):
            color.setAlpha(min(color.alpha(), 110))
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            scale = float(painter.deviceTransform().m22()) or 1.0
            px = 1.0 / scale
            y = round(self.height() / 2.0 * scale) / scale
            painter.fillRect(QRectF(6.0, y, max(0.0, float(self.width() - 12)), px), color)


class LeftActivityRail(QFrame):
    """Slim vertical icon rail inside the left edge of the navigation sidebar."""

    WIDTH = RAIL_WIDTH
    CARD_LEFT = CARD_LEFT
    CARD_RIGHT = CARD_RIGHT
    END_FADE_PX = END_FADE_PX
    BADGE_REFRESH_INTERVAL = 2.5

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self.w = window
        self._last_badge_check = 0.0
        self.setObjectName("leftActivityRail")
        self.setFixedWidth(self.WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(self.CARD_LEFT, 8, self.CARD_RIGHT, 8)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        self.inbox_button = RailIconButton(
            "收件箱",
            "rail_bell",
            "收件箱（待授权 / 失败 / 已完成）",
            checkable=True,
            object_name="aetherInbox",
            parent=self,
        )
        layout.addWidget(self.inbox_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.runtime_button = RailIconButton(
            "运行与诊断",
            "rail_pulse",
            "运行与诊断（后台进程 / 异常 / 体检）",
            checkable=True,
            object_name="aetherRuntime",
            parent=self,
        )
        layout.addWidget(self.runtime_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.divider = RailDivider(self)
        layout.addWidget(self.divider, 0, Qt.AlignmentFlag.AlignHCenter)

        self.schedules_button = RailIconButton(
            "定时任务",
            "clock",
            "定时任务",
            checkable=True,
            object_name="aetherSchedules",
            parent=self,
        )
        layout.addWidget(self.schedules_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.plugins_button = RailIconButton(
            "插件",
            "rail_puzzle",
            "插件市场与扩展",
            checkable=True,
            object_name="aetherPlugins",
            parent=self,
        )
        layout.addWidget(self.plugins_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.usage_button = RailIconButton(
            "用量",
            "rail_usage",
            "用量统计",
            checkable=True,
            object_name="aetherUsage",
            parent=self,
        )
        layout.addWidget(self.usage_button, 0, Qt.AlignmentFlag.AlignHCenter)

        layout.addStretch(1)

    def bind_window(self, window) -> None:
        """Connect rail buttons to live SilverDesktopApp actions."""
        self.w = window
        self.inbox_button.clicked.connect(window._open_inbox)
        self.runtime_button.clicked.connect(window._open_runtime)
        self.schedules_button.clicked.connect(window._open_automation)
        self.plugins_button.clicked.connect(window._open_plugins)
        self.usage_button.clicked.connect(window._open_usage)

    def _refresh_badges(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_badge_check > 0.0 and (now - self._last_badge_check) < self.BADGE_REFRESH_INTERVAL:
            return
        self._last_badge_check = now
        try:
            from codepulse.desktop.shell.desktop_inbox import automation_badge_tone, inbox_badge_tone
            self.inbox_button.set_badge_tone(inbox_badge_tone(self.w))
            self.schedules_button.set_badge_tone(automation_badge_tone(self.w))
        except Exception:
            pass
        try:
            from codepulse.desktop.shell.desktop_runtime_panel import runtime_badge_tone
            self.runtime_button.set_badge_tone(runtime_badge_tone(self.w))
        except Exception:
            pass

    def sync_state(self) -> None:
        """Synchronize checked states and subtle status badges with the window."""
        w = self.w
        dest = (
            w.active_destination()
            if callable(getattr(w, "active_destination", None))
            else "chat"
        )
        settings = w._settings_dialog is not None
        plugin_config = bool(settings and getattr(w._settings_dialog, "_plugin_id", None))

        states = (
            (self.inbox_button, dest == "inbox"),
            (self.runtime_button, dest == "runtime"),
            (self.schedules_button, dest == "schedules"),
            (self.plugins_button, dest == "plugins" or plugin_config),
            (self.usage_button, dest == "usage"),
        )
        for btn, checked in states:
            if btn.isChecked() != bool(checked):
                btn.setChecked(bool(checked))

        self._refresh_badges()

    def refresh_theme(self) -> None:
        self.update()
        for child in self.findChildren(QWidget):
            child.update()

    def card_rect(self) -> QRectF:
        """Return the inset open-ended vertical layer bounds for the activity rail."""
        width = max(0.0, float(self.width() - self.CARD_LEFT - self.CARD_RIGHT))
        return QRectF(float(self.CARD_LEFT), 0.0, width, float(self.height()))

    @staticmethod
    def _open_end_gradient(color: QColor, height: float, fade_px: float) -> QLinearGradient:
        grad = QLinearGradient(0.0, 0.0, 0.0, height)
        clear = QColor(color)
        clear.setAlpha(0)
        safe_h = max(1.0, height)
        edge = min(0.1, 1.0 / safe_h)
        ratio = max(edge, min(0.45, fade_px / safe_h))
        grad.setColorAt(0.0, clear)
        if edge > 0.0:
            grad.setColorAt(edge, clear)
        grad.setColorAt(ratio, color)
        grad.setColorAt(1.0 - ratio, color)
        if edge > 0.0:
            grad.setColorAt(1.0 - edge, clear)
        grad.setColorAt(1.0, clear)
        return grad

    def paintEvent(self, event) -> None:
        bounds = self.card_rect()
        if bounds.isEmpty():
            return
        wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))
        fill = QColor(theme.token_color("rail_surface"))
        border = QColor(theme.token_color("rail_border"))
        if wallpaper_fx:
            fill.setAlpha(120 if theme.is_dark() else 170)
            border.setAlpha(min(border.alpha(), 110))
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            scale = float(painter.deviceTransform().m11()) or 1.0
            px = 1.0 / scale
            h = bounds.height()
            painter.fillRect(bounds, self._open_end_gradient(fill, h, self.END_FADE_PX))
            edge_brush = self._open_end_gradient(border, h, self.END_FADE_PX)
            painter.fillRect(QRectF(bounds.left(), 0.0, px, h), edge_brush)
            painter.fillRect(QRectF(bounds.right() - px, 0.0, px, h), edge_brush)
