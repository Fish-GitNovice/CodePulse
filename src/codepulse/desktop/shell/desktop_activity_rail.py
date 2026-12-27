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
    "rail_chat": (
        '<path d="M5.5 7.2A2.7 2.7 0 0 1 8.2 4.5h7.6a2.7 2.7 0 0 1 2.7 2.7v6.2'
        'a2.7 2.7 0 0 1-2.7 2.7h-5.3L6.6 19a.55.55 0 0 1-.88-.44v-2.6'
        'a2.7 2.7 0 0 1-.22-1.08V7.2Z"/>'
    ),
    "rail_search": (
        '<circle cx="10.8" cy="10.8" r="5.6"/>'
        '<path d="M15.1 15.1 19.3 19.3"/>'
    ),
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
    """Subtle horizontal 1-physical-pixel separator splitting rail zones."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(RAIL_WIDTH - CARD_LEFT - CARD_RIGHT, 7)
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


def plugin_badge_status(window) -> tuple[str | None, str]:
    """Return ``(badge_tone, tooltip)`` for the Plugins rail icon using cached remote entries."""
    base_tip = "插件"
    page = getattr(window, "_plugins_page", None)
    entries = getattr(page, "_remote_market_entries", ()) if page is not None else ()
    if not entries:
        return None, base_tip
    try:
        from codepulse.plugins.marketplace import is_newer_version
        from codepulse.plugins.store import PluginStore

        store = page.store if hasattr(page, "store") else PluginStore()
        installed = {p.id: p.version for p in store.list_installed()}
        updates = sum(
            1
            for entry in entries
            if entry.id in installed and is_newer_version(entry.version, installed[entry.id])
        )
    except Exception:
        return None, base_tip
    if updates > 0:
        return "accent", f"{base_tip} · {updates} 可更新"
    return None, base_tip


def _cached_usage_dataset(window, rail: "LeftActivityRail | None" = None):
    """Return an in-memory or mtime-cached UsageDataset without triggering any scan."""
    page = getattr(window, "_usage_page", None)
    dataset = getattr(page, "_dataset", None) if page is not None else None
    if dataset is not None:
        return dataset
    try:
        from codepulse.desktop.shell.desktop_usage import _snapshot_path
        from codepulse.usage_stats import load_usage_snapshot

        snap_path = _snapshot_path()
        if snap_path is None or not snap_path.is_file():
            return None
        st = snap_path.stat()
        key = (str(snap_path), st.st_mtime_ns, st.st_size)
        if rail is not None and getattr(rail, "_usage_snap_key", None) == key:
            return getattr(rail, "_usage_snap_dataset", None)
        loaded = load_usage_snapshot(snap_path)
        if rail is not None:
            rail._usage_snap_key = key
            rail._usage_snap_dataset = loaded
        return loaded
    except Exception:
        return None


def usage_badge_status(
    window,
    rail: "LeftActivityRail | None" = None,
) -> tuple[str | None, str]:
    """Return ``(badge_tone, tooltip)`` for the Usage rail icon (zero network I/O)."""
    base_tip = "用量"
    tone: str | None = None
    quota_note = ""
    try:
        from codepulse import quota_feature

        if quota_feature.is_enabled():
            from codepulse.provider_quota import cached_quota_alert_summary

            tone, quota_note = cached_quota_alert_summary()
    except Exception:
        tone, quota_note = None, ""

    summary_suffix = ""
    try:
        dataset = _cached_usage_dataset(window, rail)
        if dataset is not None and int(getattr(dataset, "today_tokens", 0) or 0) > 0:
            from datetime import date
            from codepulse.usage_stats import format_cost_usd, format_tokens_compact

            today_tokens = int(dataset.today_tokens)
            today_str = date.today().isoformat()
            today_cost = sum(
                float(getattr(ev, "cost_usd", 0.0) or 0.0)
                for ev in getattr(dataset, "events", ())
                if getattr(ev, "day", "") == today_str
            )
            tok_txt = format_tokens_compact(today_tokens)
            if today_cost > 0.0:
                summary_suffix = f" · 今日 {tok_txt} · {format_cost_usd(today_cost)}"
            else:
                summary_suffix = f" · 今日 {tok_txt}"
    except Exception:
        summary_suffix = ""

    tip = f"{base_tip}{summary_suffix}"
    if quota_note:
        tip = f"{tip}\n{quota_note}"
    return tone, tip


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
        self._usage_snap_key: tuple[str, int, int] | None = None
        self._usage_snap_dataset = None
        self.setObjectName("leftActivityRail")
        self.setFixedWidth(self.WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(self.CARD_LEFT, 8, self.CARD_RIGHT, 8)
        layout.setSpacing(5)
        layout.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        self.chat_button = RailIconButton(
            "对话",
            "rail_chat",
            "对话",
            checkable=True,
            object_name="aetherChat",
            parent=self,
        )
        layout.addWidget(self.chat_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.search_button = RailIconButton(
            "搜索与命令",
            "rail_search",
            "搜索 · Ctrl+K",
            checkable=True,
            object_name="aetherSearch",
            parent=self,
        )
        layout.addWidget(self.search_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.top_divider = RailDivider(self)
        layout.addWidget(self.top_divider, 0, Qt.AlignmentFlag.AlignHCenter)

        self.inbox_button = RailIconButton(
            "收件箱",
            "rail_bell",
            "收件箱",
            checkable=True,
            object_name="aetherInbox",
            parent=self,
        )
        layout.addWidget(self.inbox_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.runtime_button = RailIconButton(
            "运行与诊断",
            "rail_pulse",
            "运行与诊断",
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
            "插件",
            checkable=True,
            object_name="aetherPlugins",
            parent=self,
        )
        layout.addWidget(self.plugins_button, 0, Qt.AlignmentFlag.AlignHCenter)

        self.usage_button = RailIconButton(
            "用量",
            "rail_usage",
            "用量",
            checkable=True,
            object_name="aetherUsage",
            parent=self,
        )
        layout.addWidget(self.usage_button, 0, Qt.AlignmentFlag.AlignHCenter)

        layout.addStretch(1)

    def bind_window(self, window) -> None:
        """Connect rail buttons to live SilverDesktopApp actions."""
        self.w = window
        self.chat_button.clicked.connect(window._open_home)
        self.search_button.clicked.connect(window._open_command_palette)
        self.inbox_button.clicked.connect(window._open_inbox)
        self.runtime_button.clicked.connect(window._open_runtime)
        self.schedules_button.clicked.connect(window._open_automation)
        self.plugins_button.clicked.connect(window._open_plugins)
        self.usage_button.clicked.connect(window._open_usage)

    def set_search_shortcut(self, sequence: str) -> None:
        seq = str(sequence or "").strip()
        tip = f"搜索 · {seq}" if seq else "搜索"
        if self.search_button.toolTip() != tip:
            self.search_button.setToolTip(tip)

    @staticmethod
    def _set_tooltip_if_changed(button: RailIconButton, text: str) -> None:
        if button.toolTip() != text:
            button.setToolTip(text)

    def _refresh_badges(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_badge_check > 0.0 and (now - self._last_badge_check) < self.BADGE_REFRESH_INTERVAL:
            return
        self._last_badge_check = now
        try:
            from codepulse.desktop.shell.desktop_inbox import (
                automation_badge_tone,
                collect_inbox_items,
                inbox_badge_tone,
                unseen_automation_runs,
            )

            inbox_items = collect_inbox_items(self.w)
            self.inbox_button.set_badge_tone(inbox_badge_tone(self.w))
            self._set_tooltip_if_changed(
                self.inbox_button,
                f"收件箱 · {len(inbox_items)} 项" if inbox_items else "收件箱",
            )

            current_project = getattr(self.w, "project", None)
            self.schedules_button.set_badge_tone(automation_badge_tone(self.w, project=current_project))
            dismissed: set[str] = getattr(self.w, "_inbox_dismissed_keys", set())
            unseen = [
                r for r in unseen_automation_runs(current_project, limit=10)
                if f"auto:{r.get('id')}" not in dismissed
            ]
            self._set_tooltip_if_changed(
                self.schedules_button,
                f"定时任务 · {len(unseen)} 未读" if unseen else "定时任务",
            )
        except Exception:
            pass
        try:
            from codepulse.background_registry import pending_records
            from codepulse.desktop.shell.desktop_runtime_panel import runtime_badge_tone
            from codepulse.tool.static_preview import previews

            rt_tone = runtime_badge_tone(self.w)
            self.runtime_button.set_badge_tone(rt_tone)
            if rt_tone == "warning":
                rt_tip = "运行与诊断 · 有异常"
            else:
                live = len(pending_records()) + (len(previews.active()) if hasattr(previews, "active") else 0)
                rt_tip = f"运行与诊断 · {live} 活跃" if live > 0 else "运行与诊断"
            self._set_tooltip_if_changed(self.runtime_button, rt_tip)
        except Exception:
            pass
        try:
            p_tone, p_tip = plugin_badge_status(self.w)
            self.plugins_button.set_badge_tone(p_tone)
            self._set_tooltip_if_changed(self.plugins_button, p_tip)
        except Exception:
            pass
        try:
            u_tone, u_tip = usage_badge_status(self.w, self)
            self.usage_button.set_badge_tone(u_tone)
            self._set_tooltip_if_changed(self.usage_button, u_tip)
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
        palette_open = (
            bool(w.is_command_palette_open())
            if callable(getattr(w, "is_command_palette_open", None))
            else False
        )

        states = (
            (self.chat_button, not palette_open and dest == "chat"),
            (self.search_button, palette_open),
            (self.inbox_button, not palette_open and dest == "inbox"),
            (self.runtime_button, not palette_open and dest == "runtime"),
            (self.schedules_button, not palette_open and dest == "schedules"),
            (self.plugins_button, not palette_open and (dest == "plugins" or plugin_config)),
            (self.usage_button, not palette_open and dest == "usage"),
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
