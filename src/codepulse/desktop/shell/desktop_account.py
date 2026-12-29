"""Sidebar bottom AccountChip, right-aligned gear SettingsButton, and AccountPopup."""

from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import replace
from datetime import date
from math import ceil
from typing import Callable

from PySide6.QtCore import QByteArray, QEvent, QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.account import AuthAccount
from codepulse.desktop.shell.desktop_activity_rail import CARD_LEFT, CARD_RIGHT, RAIL_WIDTH
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import (
    PopupToggle,
    WhitePopup,
    paint_popup_shadow,
    popup_open,
    register_hover_popup,
)
from codepulse.desktop.theme.desktop_typography import (
    _ink_row_bounds,
    control_font,
    draw_text_centred,
    set_ui_height,
    set_ui_size,
    ui_px,
    visual_centre_shift,
)
from codepulse.desktop.theme.desktop_ui import (
    KeyboardFocusMixin,
    elide,
    navigation_font,
)
from codepulse.desktop.theme.svg_icon import svg_pixmap, wrap_body

FOOTER_ACCOUNT_HEIGHT = 36
FOOTER_AVATAR_MAX = 30.0
AVATAR_TEXT_GAP = 8
# 侧栏顶部品牌标题 "CodePulse" 相对侧栏左缘的起点：左导航轨 + _SidebarHeader.LEFT_MARGIN(4) + brand 行左边距(2)。
# 账号胶囊自身从侧栏 x=CARD_LEFT 起，所以胶囊内用户名左缘 = 两者之差，与品牌标题同一对齐列。
SIDEBAR_BRAND_TEXT_LEFT = RAIL_WIDTH + 4 + 2

AVATAR_COLORS = (
    "#3b82f6",
    "#6366f1",
    "#0ea5e9",
    "#10b981",
    "#f59e0b",
    "#ec4899",
    "#8b5cf6",
)


def _avatar_tint(seed: str) -> QColor:
    if not seed:
        return QColor("#64748b")
    idx = sum(ord(ch) for ch in seed) % len(AVATAR_COLORS)
    return QColor(AVATAR_COLORS[idx])


def _decode_avatar_pixmap(avatar_url: str) -> QPixmap | None:
    if not avatar_url or not avatar_url.startswith("data:image/"):
        return None
    try:
        _meta, b64 = avatar_url.split(",", 1)
        data = base64.b64decode(b64)
        image = QImage.fromData(data)
        if image.isNull():
            return None
        return QPixmap.fromImage(image)
    except Exception:
        return None


def paint_avatar(
    painter: QPainter,
    rect: QRectF,
    account: AuthAccount | None,
    *,
    pixmap: QPixmap | None = None,
) -> None:
    """Paint a crisp circular avatar (uploaded photo, monogram, or guest ring)."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

    clip = QPainterPath()
    clip.addEllipse(rect)

    if pixmap is not None and not pixmap.isNull():
        painter.setClipPath(clip)
        painter.drawPixmap(rect.toRect(), pixmap)
        painter.restore()
        return

    if account is not None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_avatar_tint(account.uid or account.username))
        painter.drawEllipse(rect)
        font = navigation_font(max(9, round(rect.height() * 0.46)), 650)
        painter.setFont(font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, account.initials)
    else:
        bg = theme.token_color("sidebar_hover")
        painter.setBrush(bg)
        painter.setPen(theme.token_color("hairline"))
        painter.drawEllipse(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        # Subtle user silhouette
        ink = theme.token_color("muted")
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        cx = rect.center().x()
        head_r = rect.width() * 0.17
        head_cy = rect.top() + rect.height() * 0.37
        painter.drawEllipse(QRectF(cx - head_r, head_cy - head_r, head_r * 2, head_r * 2))
        body = QRectF(cx - rect.width() * 0.28, rect.top() + rect.height() * 0.58, rect.width() * 0.56, rect.height() * 0.36)
        painter.save()
        painter.setClipPath(clip)
        painter.drawRoundedRect(body, body.height() * 0.5, body.height() * 0.5)
        painter.restore()

    painter.restore()


class AvatarBadge(QWidget):
    """Standalone circular avatar widget used inside AccountPopup header."""

    def __init__(self, account: AuthAccount | None = None, size: int = 36, parent: QWidget | None = None):
        super().__init__(parent)
        self._account = account
        self._pixmap = _decode_avatar_pixmap(account.avatar_url) if account else None
        set_ui_size(self, size)

    def set_account(self, account: AuthAccount | None) -> None:
        self._account = account
        self._pixmap = _decode_avatar_pixmap(account.avatar_url) if account else None
        self.update()

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            paint_avatar(painter, QRectF(self.rect()), self._account, pixmap=self._pixmap)


class AccountChip(KeyboardFocusMixin, QPushButton):
    """Sidebar footer capsule displaying circular avatar + username/guest state."""

    def __init__(self, account: AuthAccount | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self._hovered = False
        self._compact = False
        self._account: AuthAccount | None = None
        self._pixmap: QPixmap | None = None
        self._status_override: str = ""
        self.setObjectName("accountChip")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, FOOTER_ACCOUNT_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.set_account(account)

    def is_compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            from codepulse.desktop.shell.desktop_activity_rail import RailIconButton

            self.setProperty("_typographyControlWidth", None)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn_w = max(RailIconButton.BOX_SIZE, RAIL_WIDTH - CARD_LEFT - CARD_RIGHT)
            self.setFixedWidth(btn_w)
            set_ui_height(self, FOOTER_ACCOUNT_HEIGHT)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.setMinimumWidth(0)
            self.setMaximumWidth(16777215)
            set_ui_height(self, FOOTER_ACCOUNT_HEIGHT)
        self.updateGeometry()
        self.update()

    def set_account(self, account: AuthAccount | None, *, status_text: str = "") -> None:
        self._account = account
        self._status_override = status_text
        self._pixmap = _decode_avatar_pixmap(account.avatar_url) if account else None
        label = status_text or (account.display_name if account is not None else "未登录")
        self.setAccessibleName(f"账号：{label}")
        self.setToolTip(f"{account.display_name} (@{account.username})" if account else "未登录")
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            if self._compact:
                box_size = float(min(self.width(), self.height()))
                box = QRectF(
                    (self.width() - box_size) / 2.0,
                    (self.height() - box_size) / 2.0,
                    box_size,
                    box_size,
                )
                wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))
                if hovered or self.isDown():
                    fill = theme.token_color("session_selected" if self.isDown() else "sidebar_hover")
                    if wallpaper_fx:
                        fill = QColor(fill)
                        fill.setAlpha(95 if self.isDown() else 65)
                    theme.paint_surface(painter, box, box.width() / 2.0, fill=fill, border=None)
                avatar_size = min(FOOTER_AVATAR_MAX, max(20.0, box_size - 6.0))
                avatar_rect = QRectF(
                    box.center().x() - avatar_size / 2.0,
                    box.center().y() - avatar_size / 2.0,
                    avatar_size,
                    avatar_size,
                )
                paint_avatar(painter, avatar_rect, self._account, pixmap=self._pixmap)
                return

            area = QRectF(self.rect()).adjusted(0, theme.SIDEBAR_ROW_GAP, 0, -theme.SIDEBAR_ROW_GAP)
            if hovered or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("session_selected" if self.isDown() else "sidebar_hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, area, 0.0), 7, 7)

            avatar_size = min(FOOTER_AVATAR_MAX, max(20.0, area.height() - 4.0))
            # Pin the avatar center to the exact same far-left rail axis used in collapsed mode
            # so toggling the sidebar causes zero horizontal jump.
            avatar_center_in_chip = (RAIL_WIDTH - CARD_LEFT - CARD_RIGHT) / 2.0
            left_pad = avatar_center_in_chip - avatar_size / 2.0
            avatar_rect = QRectF(left_pad, area.center().y() - avatar_size / 2.0, avatar_size, avatar_size)
            paint_avatar(painter, avatar_rect, self._account, pixmap=self._pixmap)

            # 用户名左缘与上方 "CodePulse" 品牌标题同列（换算到胶囊坐标系）。
            brand_text_left = SIDEBAR_BRAND_TEXT_LEFT - CARD_LEFT
            text_left = max(brand_text_left, left_pad + avatar_size + AVATAR_TEXT_GAP)
            right_pad = 8
            avail = max(1, int(self.width() - text_left - right_pad))
            label = self._status_override or (self._account.display_name if self._account is not None else "未登录")
            ink_token = "ink" if (self._account is not None or hovered) else "session_title"
            font = navigation_font(13, 500)
            painter.setFont(font)
            painter.setPen(theme.token_color(ink_token))
            draw_text_centred(
                painter,
                QRectF(text_left, area.top(), avail, area.height()),
                elide(label, font, avail),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )


class GearSettingsButton(KeyboardFocusMixin, QPushButton):
    """Compact icon-only gear button anchored at the far right of the sidebar footer."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._hovered = False
        self._compact = False
        self.setCheckable(True)
        self.setObjectName("settingsButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_size(self, FOOTER_ACCOUNT_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setToolTip("设置 · Ctrl+,")
        self.setAccessibleName("设置")

    def is_compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            from codepulse.desktop.shell.desktop_activity_rail import RailIconButton

            self.setProperty("_typographyControlWidth", None)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn_w = max(RailIconButton.BOX_SIZE, RAIL_WIDTH - CARD_LEFT - CARD_RIGHT)
            self.setFixedWidth(btn_w)
            set_ui_height(self, theme.SIDEBAR_ROW_HEIGHT)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            set_ui_size(self, FOOTER_ACCOUNT_HEIGHT)
        self.updateGeometry()
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            checked = self.isChecked()
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            if self._compact:
                from codepulse.desktop.shell.desktop_activity_rail import RailIconButton
                from codepulse.desktop.shell.desktop_aether import glyph

                box_size = float(min(RailIconButton.BOX_SIZE, self.width(), self.height()))
                box = QRectF(
                    (self.width() - box_size) / 2.0,
                    (self.height() - box_size) / 2.0,
                    box_size,
                    box_size,
                )
                wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))
                if checked or hovered or self.isDown():
                    fill = theme.token_color("session_selected")
                    if wallpaper_fx:
                        fill = QColor(fill)
                        fill.setAlpha(95 if checked else 65)
                    theme.paint_surface(painter, box, box.width() / 2.0, fill=fill, border=None)
                icon_size = 20
                ink = "ink" if (checked or hovered or self.isDown()) else "muted"
                ix = round(box.center().x() - icon_size / 2.0)
                iy = round(box.center().y() - icon_size / 2.0)
                glyph("settings", theme.token(ink), self.devicePixelRatioF(), icon_size).paint(
                    painter, ix, iy, icon_size, icon_size,
                )
                return

            box_size = float(min(self.width(), self.height()))
            box = QRectF(
                (self.width() - box_size) / 2.0,
                (self.height() - box_size) / 2.0,
                box_size,
                box_size,
            )
            wallpaper_fx = bool(getattr(self.window(), "_wallpaper_effects_active", False))
            if checked or hovered or self.isDown():
                fill = theme.token_color("session_selected" if checked else "sidebar_hover")
                if wallpaper_fx:
                    fill = QColor(fill)
                    fill.setAlpha(95 if checked else 65)
                theme.paint_surface(painter, box, box.width() / 2.0, fill=fill, border=None)
            icon_size = 20
            ink = "ink" if (checked or hovered or self.isDown()) else "session_title"
            ix = round(box.center().x() - icon_size / 2.0)
            iy = round(box.center().y() - icon_size / 2.0)
            from codepulse.desktop.shell.desktop_aether import glyph
            glyph("settings", theme.token(ink), self.devicePixelRatioF(), icon_size).paint(
                painter, ix, iy, icon_size, icon_size,
            )


POPUP_CARD_INSET = CARD_LEFT
POPUP_DEFAULT_CARD_WIDTH = 242
POPUP_MAX_CARD_WIDTH = 384
POPUP_MIN_CARD_WIDTH = 196
POPUP_INNER_PAD = 6
POPUP_ROW_HEIGHT = 28
POPUP_ACCOUNT_ROW_HEIGHT = 26
POPUP_STAT_HEIGHT = 39

_POPUP_ICONS: dict[str, str] = {
    "user": (
        '<circle cx="12" cy="8.5" r="3.6"/>'
        '<path d="M5.2 19.2a6.8 6.8 0 0 1 13.6 0"/>'
    ),
    "switch": (
        '<path d="M7 7h11m0 0-3-3m3 3-3 3"/>'
        '<path d="M17 17H6m0 0 3-3m-3 3 3 3"/>'
    ),
    "theme_light": (
        '<circle cx="12" cy="12" r="4"/>'
        '<path d="M12 2.5v2M12 19.5v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4'
        'M2.5 12h2M19.5 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>'
    ),
    "theme_dark": (
        '<path d="M19.5 14.5A7.5 7.5 0 0 1 9.5 4.5a7.5 7.5 0 1 0 10 10Z"/>'
    ),
    "keyboard": (
        '<rect x="3" y="6" width="18" height="12" rx="2.5"/>'
        '<path d="M7 10h.01M10.5 10h.01M14 10h.01M17 10h.01M8 14h8"/>'
    ),
    "login": (
        '<path d="M14 4.5h3.5a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H14"/>'
        '<path d="M10 8.5 13.5 12 10 15.5M4.5 12h9"/>'
    ),
    "logout": (
        '<path d="M10 4.5H6.5a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2H10"/>'
        '<path d="M15.5 8.5 19 12l-3.5 3.5M10 12h9"/>'
    ),
    "cancel": (
        '<circle cx="12" cy="12" r="8"/>'
        '<path d="m9.2 9.2 5.6 5.6m0-5.6-5.6 5.6"/>'
    ),
}


def _resolve_sidebar(anchor: QWidget | None, window) -> QWidget | None:
    sidebar = getattr(window, "navigation_sidebar", None)
    if isinstance(sidebar, QWidget) and isValid(sidebar):
        return sidebar
    current = anchor.parentWidget() if isinstance(anchor, QWidget) and isValid(anchor) else None
    while current is not None and isValid(current):
        if current.objectName() == "aetherSidebar" or hasattr(current, "is_collapsed"):
            return current
        current = current.parentWidget()
    return None


def _is_sidebar_collapsed(sidebar: QWidget | None) -> bool:
    if sidebar is None or not isValid(sidebar):
        return True
    checker = getattr(sidebar, "is_collapsed", None)
    if callable(checker):
        return bool(checker())
    return bool(sidebar.isHidden() or sidebar.width() <= RAIL_WIDTH + 20)


def _compute_card_width(anchor: QWidget | None, window) -> int:
    """Keep AccountPopup aligned to the left rail and inside the expanded sidebar."""
    sidebar = _resolve_sidebar(anchor, window)
    if sidebar is not None and not _is_sidebar_collapsed(sidebar) and sidebar.width() > 140:
        avail = sidebar.width() - POPUP_CARD_INSET * 2
        return max(POPUP_MIN_CARD_WIDTH, min(POPUP_MAX_CARD_WIDTH, avail))
    return POPUP_DEFAULT_CARD_WIDTH


def _active_model_info(window) -> tuple[str, str]:
    """Return concise ``(label, tooltip)`` for the currently selected model."""
    providers = list(getattr(window, "providers", None) or ())
    if not providers:
        return "未配置", "未配置模型"
    idx = getattr(window, "provider_index", None)
    if not isinstance(idx, int) or not (0 <= idx < len(providers)):
        prefs = getattr(window, "preferences", None)
        if prefs is not None:
            try:
                from codepulse.desktop.chat.desktop_model_selection import model_index

                idx = model_index(providers, prefs)
            except Exception:
                idx = 0
        else:
            idx = 0
    idx = min(max(int(idx), 0), len(providers) - 1)
    provider = providers[idx]
    label = ""
    full_label = ""
    try:
        from codepulse.provider_catalog import model_display_name

        full_label = str(model_display_name(provider) or "").strip()
        label = str(model_display_name(provider, compact=True) or "").strip()
    except Exception:
        label = ""
        full_label = ""
    if not full_label:
        full_label = str(
            getattr(provider, "display_name", "")
            or getattr(provider, "model", "")
            or getattr(provider, "name", "")
            or "已配置"
        ).strip()
    if not label:
        label = full_label
    provider_name = str(getattr(provider, "name", "") or "").strip()
    if provider_name and provider_name != full_label:
        tip = f"{full_label} · {provider_name}"
    else:
        tip = full_label
    return label, tip


def _today_usage_info(window) -> tuple[str, str]:
    """Return concise ``(value, tooltip)`` for today's cached usage (zero network I/O)."""
    try:
        from codepulse.desktop.shell.desktop_activity_rail import _cached_usage_dataset
        from codepulse.usage_stats import format_cost_usd, format_tokens_compact

        rail = getattr(window, "left_rail", None)
        dataset = _cached_usage_dataset(window, rail)
        today_tokens = int(getattr(dataset, "today_tokens", 0) or 0) if dataset is not None else 0
        if today_tokens > 0:
            tok_txt = format_tokens_compact(today_tokens)
            today_str = date.today().isoformat()
            today_cost = sum(
                float(getattr(ev, "cost_usd", 0.0) or 0.0)
                for ev in getattr(dataset, "events", ())
                if getattr(ev, "day", "") == today_str
            )
            if today_cost > 0.0:
                return tok_txt, f"今日 {tok_txt} · {format_cost_usd(today_cost)}"
            return tok_txt, f"今日 {tok_txt} tokens"
    except Exception:
        pass
    return "0", "今日暂无用量"


def _shortcuts_hint(window) -> str:
    try:
        from codepulse.desktop.shell.desktop_shortcuts import shortcut_map

        return shortcut_map(getattr(window, "_settings", None)).get("openShortcuts", "Ctrl+/")
    except Exception:
        return "Ctrl+/"


def _open_shortcuts(window) -> None:
    bar = getattr(window, "window_bar", None)
    shortcuts_fn = getattr(bar, "shortcuts", None) if bar is not None else None
    if callable(shortcuts_fn):
        shortcuts_fn()
        return
    open_settings = getattr(window, "open_settings", None)
    if callable(open_settings):
        open_settings("shortcuts")


def _open_usage(window) -> None:
    open_usage = getattr(window, "_open_usage", None)
    if callable(open_usage):
        open_usage()
        return
    open_settings = getattr(window, "open_settings", None)
    if callable(open_settings):
        open_settings("account")


def _switch_theme(window, target: str) -> None:
    if target not in (theme.LIGHT, theme.DARK) or theme.current() == target:
        return
    prefs = getattr(window, "preferences", None)
    apply_settings = getattr(window, "_apply_settings", None)
    dismiss_topbar = getattr(window, "_dismiss_topbar_menu", None)
    if prefs is not None and callable(apply_settings) and callable(dismiss_topbar):
        try:
            from codepulse.desktop.theme.desktop_theme_transition import toggle_theme

            if (target == theme.LIGHT) == theme.is_dark():
                toggle_theme(window)
                return
            apply_settings(replace(prefs, theme=target), changed_fields={"theme"}, announce=False)
            return
        except Exception:
            pass
    apply_theme = getattr(window, "apply_theme", None)
    if callable(apply_theme):
        apply_theme(target)
        return
    theme.set_theme(target, app=QApplication.instance())


_POPUP_SVG_CACHE_LIMIT = 64
_POPUP_SVG_RENDERERS: OrderedDict[tuple[str, str], QSvgRenderer] = OrderedDict()
_TEXT_INK_MID_CACHE: OrderedDict[tuple[str, float, int, str], float] = OrderedDict()


def _svg_renderer(name: str, color: str) -> QSvgRenderer | None:
    body = _POPUP_ICONS.get(name)
    if not body:
        return None
    key = (name, color)
    renderer = _POPUP_SVG_RENDERERS.get(key)
    if renderer is not None:
        _POPUP_SVG_RENDERERS.move_to_end(key)
        return renderer
    renderer = QSvgRenderer(QByteArray(wrap_body(body, color).encode("utf-8")))
    _POPUP_SVG_RENDERERS[key] = renderer
    while len(_POPUP_SVG_RENDERERS) > _POPUP_SVG_CACHE_LIMIT:
        _POPUP_SVG_RENDERERS.popitem(last=False)
    return renderer


def _snap_painter_y(painter: QPainter) -> None:
    """Align axis-aligned widget painting to an integer device pixel row."""
    dt = painter.deviceTransform()
    if abs(dt.m12()) > 1e-6 or abs(dt.m21()) > 1e-6 or dt.m22() <= 0.0:
        return
    frac_y = dt.dy() - round(dt.dy())
    if abs(frac_y) > 1e-3:
        painter.translate(0.0, -frac_y / dt.m22())


def _text_ink_mid_y(font: QFont, rect_h: float, dpr: float, text: str) -> float:
    """Return the rendered ink vertical centre of draw_text_centred within rect_h."""
    ratio = max(1.0, float(dpr) or 1.0)
    hp = max(1, round(rect_h * ratio))
    if QApplication.instance() is None or rect_h <= 0.0:
        return rect_h / 2.0
    key = (font.key(), round(ratio, 3), hp, text)
    cached = _TEXT_INK_MID_CACHE.get(key)
    if cached is not None:
        _TEXT_INK_MID_CACHE.move_to_end(key)
        return cached
    box_w = max(24.0, QFontMetricsF(font).horizontalAdvance(text) + 4.0)
    image = QImage(
        max(1, round(box_w * ratio)),
        hp,
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as probe:
        probe.setFont(font)
        probe.setPen(QColor(255, 255, 255))
        draw_text_centred(probe, QRectF(0.0, 0.0, box_w, rect_h), text)
    bounds = _ink_row_bounds(image, 25)
    mid = ((bounds[0] + bounds[1]) / 2.0 + 0.5) / ratio if bounds is not None else rect_h / 2.0
    _TEXT_INK_MID_CACHE[key] = mid
    while len(_TEXT_INK_MID_CACHE) > _POPUP_SVG_CACHE_LIMIT:
        _TEXT_INK_MID_CACHE.popitem(last=False)
    return mid


def _paint_icon(
    painter: QPainter,
    name: str,
    color: str,
    rect: QRectF,
    dpr: float,
    size: int = 14,
    *,
    center_y: float | None = None,
) -> None:
    ratio = max(1.0, float(dpr) or 1.0)
    if center_y is not None:
        renderer = _svg_renderer(name, color)
        if renderer is None:
            return
        x = round((rect.left() + (rect.width() - size) / 2.0) * ratio) / ratio
        y = center_y - size / 2.0
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(x, y, float(size), float(size)))
        painter.restore()
        return
    body = _POPUP_ICONS.get(name)
    if not body:
        return
    pm = svg_pixmap(body, color, dpr=ratio, width=size, height=size)
    w = pm.width() / ratio
    h = pm.height() / ratio
    x = round((rect.left() + (rect.width() - w) / 2.0) * ratio) / ratio
    y = round((rect.top() + (rect.height() - h) / 2.0) * ratio) / ratio
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
    painter.drawPixmap(QPointF(x, y), pm)
    painter.restore()


_STAT_INK_SHIFT_CACHE: OrderedDict[tuple, float] = OrderedDict()


def _centred_ink_shift_x(
    font: QFont,
    text: str,
    area_width: float,
    pad_x: float,
    avail: int,
    dpr: float,
) -> float:
    """Measure the rasterized horizontal ink offset so centred text stays visually symmetric."""
    if not text:
        return 0.0
    ratio = max(1.0, float(dpr) or 1.0)
    raw_w = max(1, round(area_width * ratio))
    key = (font.key(), text, raw_w, pad_x, avail, round(ratio, 3))
    cached = _STAT_INK_SHIFT_CACHE.get(key)
    if cached is not None:
        _STAT_INK_SHIFT_CACHE.move_to_end(key)
        return cached
    metrics = QFontMetricsF(font)
    raw_h = max(1, round((ceil(metrics.height()) + 8) * ratio))
    img = QImage(raw_w, raw_h, QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(ratio)
    img.fill(Qt.GlobalColor.transparent)
    with QPainter(img) as probe:
        probe.setRenderHint(QPainter.RenderHint.Antialiasing)
        probe.setFont(font)
        probe.setPen(Qt.GlobalColor.black)
        probe.drawText(
            QRectF(pad_x, 0.0, float(avail), img.height() / ratio),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            text,
        )
    first = last = None
    for x in range(raw_w):
        if any(img.pixelColor(x, y).alpha() > 40 for y in range(raw_h)):
            first = x
            break
    if first is not None:
        for x in range(raw_w - 1, -1, -1):
            if any(img.pixelColor(x, y).alpha() > 40 for y in range(raw_h)):
                last = x
                break
    if first is None or last is None:
        shift = metrics.horizontalAdvance(text) / 2.0 - metrics.tightBoundingRect(text).center().x()
    else:
        shift = round((raw_w - 1 - (first + last)) / 2.0) / ratio
    _STAT_INK_SHIFT_CACHE[key] = shift
    while len(_STAT_INK_SHIFT_CACHE) > 128:
        _STAT_INK_SHIFT_CACHE.popitem(last=False)
    return shift


class _QuickStatTile(KeyboardFocusMixin, QPushButton):
    """Compact clickable 2-line metric tile (今日用量 / 当前模型)."""

    _PAD_X = 8.0
    _VALUE_FONT_SIZE = 12
    _VALUE_FONT_WEIGHT = 500
    _CAPTION_FONT_SIZE = 10
    _SHRINK_STEPS = (11.5, 11.0, 10.5, 10.0)

    def __init__(
        self,
        caption: str,
        value: str,
        *,
        tooltip: str = "",
        object_name: str = "accountStatTile",
        align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft,
        shrink_to_fit: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(caption, parent)
        self._caption = caption
        self._value = value
        self._align = align
        self._shrink_to_fit = bool(shrink_to_fit)
        self._value_font_size: float | None = None
        self._hovered = False
        self.setObjectName(object_name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        set_ui_height(self, POPUP_STAT_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(f"{caption}：{value}")
        if tooltip:
            self.setToolTip(tooltip)

    def preferred_width(self, *, max_width: int | None = None) -> int:
        cap_w = QFontMetricsF(navigation_font(self._CAPTION_FONT_SIZE, 400)).horizontalAdvance(self._caption)
        val_w = QFontMetricsF(navigation_font(self._VALUE_FONT_SIZE, self._VALUE_FONT_WEIGHT)).horizontalAdvance(self._value)
        width = ceil(max(cap_w, val_w)) + ceil(self._PAD_X * 2)
        if max_width is not None:
            width = min(width, max(1, int(max_width)))
        return max(1, width)

    def set_value_font_size(self, size: float | None) -> bool:
        if self._value_font_size == size:
            return False
        self._value_font_size = size
        self.update()
        return True

    def _fitted_value_size(self, avail: int, cap_font: QFont) -> float:
        size = float(self._VALUE_FONT_SIZE)
        font = navigation_font(size, self._VALUE_FONT_WEIGHT)
        if not self._shrink_to_fit or ceil(QFontMetricsF(font).horizontalAdvance(self._value)) <= avail:
            return size
        min_px = max(10, cap_font.pixelSize())
        for step in self._SHRINK_STEPS:
            candidate = navigation_font(step, self._VALUE_FONT_WEIGHT)
            if candidate.pixelSize() < min_px:
                break
            size = step
            if ceil(QFontMetricsF(candidate).horizontalAdvance(self._value)) <= avail:
                break
        return size

    def _fitted_value_font(self, avail: int, cap_font: QFont) -> QFont:
        return navigation_font(self._fitted_value_size(avail, cap_font), self._VALUE_FONT_WEIGHT)

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            area = QRectF(self.rect())
            if theme.is_dark():
                fill_token = (
                    "sidebar_action_pressed" if self.isDown()
                    else ("artifact_pill_hover" if hovered else "sidebar_hover")
                )
            else:
                fill_token = (
                    "artifact_pill_bg" if self.isDown()
                    else ("hover" if hovered else "sheet_alt")
                )
            theme.paint_surface(painter, area, 8, fill=theme.token_color(fill_token), border=None)

            pad_x = self._PAD_X
            avail = max(1, int(area.width() - pad_x * 2))
            pad_y = 3.5
            inner_h = max(1.0, area.height() - pad_y * 2)
            top_h = inner_h * 0.44
            bot_h = inner_h - top_h
            flags = self._align | Qt.AlignmentFlag.AlignVCenter

            cap_font = navigation_font(self._CAPTION_FONT_SIZE, 400)
            painter.setFont(cap_font)
            painter.setPen(theme.token_color("muted" if theme.is_dark() else "session_meta"))
            draw_text_centred(
                painter,
                QRectF(pad_x, area.top() + pad_y, avail, top_h),
                elide(self._caption, cap_font, avail),
                flags,
            )

            val_font = (
                navigation_font(self._value_font_size, self._VALUE_FONT_WEIGHT)
                if self._value_font_size is not None
                else self._fitted_value_font(avail, cap_font)
            )
            painter.setFont(val_font)
            painter.setPen(theme.token_color("ink"))
            # Use one script-independent shift so adjacent tiles share a baseline across Latin/CJK values.
            val_rect = QRectF(pad_x, area.top() + pad_y + top_h, avail, bot_h)
            val_text = elide(self._value, val_font, avail)
            if self._align & Qt.AlignmentFlag.AlignHCenter:
                # Centre the rasterized glyphs in device pixels across DPRs and redirected renders.
                dev_dpr = painter.device().devicePixelRatioF() or self.devicePixelRatioF() or 1.0
                dpr = max(1.0, dev_dpr, abs(painter.deviceTransform().m11()))
                val_rect.translate(_centred_ink_shift_x(val_font, val_text, area.width(), pad_x, avail, dpr), 0.0)
            painter.save()
            painter.translate(0.0, -visual_centre_shift(val_font))
            painter.drawText(val_rect, flags, val_text)
            painter.restore()


class _SavedAccountRow(KeyboardFocusMixin, QPushButton):
    """Compact one-click switcher row for a remembered local account."""

    def __init__(self, account: AuthAccount, parent: QWidget | None = None):
        super().__init__(account.display_name, parent)
        self._account = account
        self._pixmap = _decode_avatar_pixmap(account.avatar_url)
        self._hovered = False
        self.setObjectName("accountQuickSwitchRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        set_ui_height(self, POPUP_ACCOUNT_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(f"切换到 {account.display_name}")
        self.setToolTip(f"切换到 {account.display_name}")

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            area = QRectF(self.rect())
            if hovered or self.isDown():
                fill = theme.token_color("selected" if self.isDown() else "sidebar_hover")
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(area, 7, 7)

            av_size = 18.0
            av_rect = QRectF(8.0, area.center().y() - av_size / 2.0, av_size, av_size)
            paint_avatar(painter, av_rect, self._account, pixmap=self._pixmap)

            hint_text = "切换"
            hint_font = navigation_font(10, 400)
            hint_w = round(QFontMetricsF(hint_font).horizontalAdvance(hint_text)) + 6
            text_left = av_rect.right() + 7.0
            avail = max(1, int(area.width() - text_left - hint_w - 8.0))

            name_font = navigation_font(12, 500)
            painter.setFont(name_font)
            painter.setPen(theme.token_color("ink"))
            draw_text_centred(
                painter,
                QRectF(text_left, area.top(), avail, area.height()),
                elide(self._account.display_name, name_font, avail),
            )

            painter.setFont(hint_font)
            painter.setPen(theme.token_color("ink_soft" if hovered else "faint"))
            draw_text_centred(
                painter,
                QRectF(area.right() - hint_w - 8.0, area.top(), hint_w, area.height()),
                hint_text,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )


class _PopupMenuRow(KeyboardFocusMixin, QPushButton):
    """Compact icon + label + optional trailing-hint action row."""

    def __init__(
        self,
        text: str,
        *,
        icon_name: str = "",
        trailing: str = "",
        danger: bool = False,
        accent: bool = False,
        muted: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(text, parent)
        self._icon_name = icon_name
        self._trailing = trailing
        self._danger = danger
        self._accent = accent
        self._muted = muted
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        set_ui_height(self, POPUP_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(f"{text} ({trailing})" if trailing else text)

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove) and not self._hovered:
            self._hovered = True
            self.update()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate) and self._hovered:
            self._hovered = False
            self.update()
        return super().event(event)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            area = QRectF(self.rect())

            if hovered or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                if self._danger:
                    if self.isDown():
                        fill = QColor(theme.token_color("danger_ink"))
                        fill.setAlpha(44 if theme.is_dark() else 36)
                    else:
                        fill = theme.token_color("danger_soft")
                elif self._accent:
                    accent_col = theme.token_color("accent")
                    fill = QColor(accent_col)
                    fill.setAlpha(40 if self.isDown() else 24)
                else:
                    fill = theme.token_color("selected" if self.isDown() else "sidebar_hover")
                painter.setBrush(fill)
                painter.drawRoundedRect(area, 7, 7)

            if self._danger:
                if hovered or self.isDown():
                    ink_hex = theme.token("danger_ink")
                    icon_hex = ink_hex
                else:
                    ink_hex = theme.token("ink_soft")
                    icon_hex = theme.token("muted")
            elif self._accent:
                ink_hex = theme.token("accent")
                icon_hex = ink_hex
            elif self._muted:
                ink_hex = theme.token("muted")
                icon_hex = ink_hex
            else:
                ink_hex = theme.token("ink")
                icon_hex = theme.token("ink" if hovered else "muted")

            # Snap row contents (icon, label, trailing hint) to one integer device row
            # so fractional-DPR layout offsets never push icon and text out of phase.
            painter.save()
            _snap_painter_y(painter)
            dpr = self.devicePixelRatioF()
            label_font = navigation_font(12, 500)
            label_text = self.text()
            icon_center_y = area.top() + _text_ink_mid_y(
                label_font, area.height(), dpr, label_text,
            )

            left = 8.0
            if self._icon_name:
                icon_box = QRectF(left, area.top(), 16.0, area.height())
                _paint_icon(
                    painter, self._icon_name, icon_hex, icon_box, dpr, size=14, center_y=icon_center_y,
                )
                left += 22.0

            right_reserve = 8.0
            if self._trailing:
                hint_font = navigation_font(10, 400)
                hint_w = round(QFontMetricsF(hint_font).horizontalAdvance(self._trailing)) + 8
                painter.setFont(hint_font)
                painter.setPen(theme.token_color("faint"))
                draw_text_centred(
                    painter,
                    QRectF(area.right() - hint_w - 8.0, area.top(), hint_w, area.height()),
                    self._trailing,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )
                right_reserve += hint_w + 4.0

            avail = max(1, int(area.width() - left - right_reserve))
            painter.setFont(label_font)
            painter.setPen(QColor(ink_hex))
            draw_text_centred(
                painter,
                QRectF(left, area.top(), avail, area.height()),
                elide(label_text, label_font, avail),
            )
            painter.restore()


class _ThemeSegmentTrack(QWidget):
    """Crisp custom-painted rounded track hosting Light / Dark segments."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("accountThemeTrack")

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            track_fill = theme.token_color("canvas" if theme.is_dark() else "sheet_alt")
            theme.paint_surface(
                painter,
                QRectF(self.rect()),
                7,
                fill=track_fill,
                border=None,
            )


class _ThemeSegmentButton(KeyboardFocusMixin, QPushButton):
    """Single compact Light/Dark pill segment inside _ThemeSwitchRow."""

    def __init__(self, label: str, *, active: bool, parent: QWidget | None = None):
        super().__init__(label, parent)
        self._active = bool(active)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setCheckable(True)
        self.setChecked(self._active)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(0, 0)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(f"切换到{label}主题")

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            if self._active:
                if theme.is_dark():
                    fill = theme.token_color("artifact_pill_hover")
                    border = theme.token_color("border_strong")
                else:
                    fill = theme.token_color("sheet")
                    border = QColor(0, 0, 0, 12)
                theme.paint_surface(painter, rect, 5, fill=fill, border=border)
            elif self.isDown():
                theme.paint_surface(painter, rect, 5, fill=theme.token_color("sidebar_action_pressed"), border=None)
            elif self._hovered or self.underMouse() or self.paints_keyboard_focus():
                painter.setPen(Qt.PenStyle.NoPen)
                hover_fill = theme.token_color("hover") if theme.is_dark() else QColor(0, 0, 0, 8)
                painter.setBrush(hover_fill)
                painter.drawRoundedRect(rect, 5, 5)
            font = navigation_font(10, 500 if self._active else 400)
            painter.setFont(font)
            if self._active or self._hovered:
                text_color = theme.token_color("ink")
            else:
                text_color = theme.token_color("muted" if theme.is_dark() else "session_meta")
            painter.setPen(text_color)
            draw_text_centred(painter, rect, self.text(), Qt.AlignmentFlag.AlignCenter)


class _ThemeSwitchRow(QWidget):
    """Compact inline appearance row with Light / Dark segmented pill."""

    def __init__(self, on_pick: Callable[[str], None], parent: QWidget | None = None):
        super().__init__(parent)
        self._is_dark = theme.is_dark()
        set_ui_height(self, POPUP_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6)
        layout.addStretch(1)

        self._track = _ThemeSegmentTrack(self)
        self._track.setFixedSize(ui_px(80), ui_px(24))
        track_layout = QHBoxLayout(self._track)
        track_layout.setContentsMargins(2, 2, 2, 2)
        track_layout.setSpacing(0)

        light_btn = _ThemeSegmentButton("浅色", active=not self._is_dark, parent=self._track)
        dark_btn = _ThemeSegmentButton("深色", active=self._is_dark, parent=self._track)
        light_btn.setObjectName("accountThemeLight")
        dark_btn.setObjectName("accountThemeDark")
        light_btn.clicked.connect(lambda _checked=False: on_pick(theme.LIGHT))
        dark_btn.clicked.connect(lambda _checked=False: on_pick(theme.DARK))
        track_layout.addWidget(light_btn, 1)
        track_layout.addWidget(dark_btn, 1)
        layout.addWidget(self._track, 0, Qt.AlignmentFlag.AlignVCenter)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            _snap_painter_y(painter)
            area = QRectF(self.rect())
            dpr = self.devicePixelRatioF()
            label_font = navigation_font(12, 500)
            icon_center_y = area.top() + _text_ink_mid_y(label_font, area.height(), dpr, "外观主题")
            icon_box = QRectF(8.0, area.top(), 16.0, area.height())
            icon_name = "theme_dark" if self._is_dark else "theme_light"
            _paint_icon(
                painter, icon_name, theme.token("muted"), icon_box, dpr, size=14, center_y=icon_center_y,
            )
            text_left = 30.0
            track_left = float(self._track.x()) if self._track.x() > 0 else area.right() - self._track.width() - 6.0
            avail = max(1, int(track_left - text_left - 6.0))
            painter.setFont(label_font)
            painter.setPen(theme.token_color("ink"))
            draw_text_centred(
                painter,
                QRectF(text_left, area.top(), avail, area.height()),
                elide("外观主题", label_font, avail),
            )


class AccountPopup(WhitePopup):
    """Compact sidebar-contained popup anchored above AccountChip."""

    corner_radius = 12

    def __init__(
        self,
        anchor: QWidget,
        *,
        window,
        on_close: Callable[[], None] | None = None,
    ):
        super().__init__(anchor)
        self._window = window
        self._anchor = anchor
        self._shown_anchor: QWidget | None = None
        self._on_close = on_close
        self.setObjectName("accountPopup")

        controller = window.account_controller()
        snap = controller.snapshot()
        account = controller.current_account()
        self._card_width = _compute_card_width(anchor, window)

        root = QVBoxLayout(self)
        inner_pad = POPUP_INNER_PAD
        pad = POPUP_CARD_INSET + inner_pad
        root.setContentsMargins(pad, pad, pad, pad)
        root.setSpacing(1)

        def _add_divider() -> None:
            wrap = QHBoxLayout()
            wrap.setContentsMargins(8, 3, 8, 3)
            sep = QFrame(self)
            sep.setFrameShape(QFrame.Shape.HLine)
            sep.setFixedHeight(1)
            sep.setStyleSheet(f"background:{theme.token('divider')}; border:0;")
            wrap.addWidget(sep)
            root.addLayout(wrap)

        # 1. Compact identity header (avatar + name, optional email)
        header = QHBoxLayout()
        header_pad_x = 8
        header.setContentsMargins(header_pad_x, 3, header_pad_x, 5)
        header_gap = 9
        header.setSpacing(header_gap)
        avatar_size = 30
        header.addWidget(AvatarBadge(account, size=avatar_size, parent=self), 0, Qt.AlignmentFlag.AlignVCenter)

        content_w = max(80, self._card_width - inner_pad * 2 - header_pad_x * 2 - ui_px(avatar_size) - header_gap)
        display_name = account.display_name if account else "未登录"
        email_text = account.email.strip() if account is not None else ""

        name_label = QLabel(self)
        name_label.setFont(navigation_font(14, 400))
        theme.apply_stylesheet(
            name_label,
            f"color:{theme.token('ink')}; font-size:14px; font-weight:400; background:transparent;",
        )
        name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        name_label.setText(elide(display_name, name_label.font(), content_w))
        name_label.setToolTip(display_name)

        if email_text and email_text.casefold() != display_name.casefold():
            meta = QVBoxLayout()
            meta.setContentsMargins(0, 0, 0, 0)
            meta.setSpacing(1)
            meta.addWidget(name_label)

            sub_label = QLabel(self)
            sub_label.setFont(control_font(11))
            theme.apply_stylesheet(
                sub_label,
                f"color:{theme.token('muted')}; font-size:11px; font-weight:400; background:transparent;",
            )
            sub_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            sub_label.setText(elide(email_text, sub_label.font(), content_w))
            sub_label.setToolTip(email_text)
            meta.addWidget(sub_label)
            header.addLayout(meta, 1)
        else:
            header.addWidget(name_label, 1, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Show concise in-flight login status only; errors are surfaced via status
        # notifications and the Account settings page rather than cluttering this menu.
        if snap["loggingIn"]:
            status_lbl = QLabel(snap["statusText"] or "正在等待浏览器授权…", self)
            status_lbl.setFont(control_font(11))
            status_lbl.setWordWrap(True)
            theme.apply_stylesheet(
                status_lbl,
                f"color:{theme.token('accent')}; font-size:11px; font-weight:400;"
                f" padding:1px 8px 3px 8px; background:transparent;",
            )
            root.addWidget(status_lbl)

        # 2. Compact 2-cell live status tiles (Today's usage | Active model)
        stats_row = QHBoxLayout()
        stats_row.setContentsMargins(0, 2, 0, 4)
        stats_row.setSpacing(6)
        usage_val, usage_tip = _today_usage_info(window)
        model_val, model_tip = _active_model_info(window)

        usage_tile = _QuickStatTile(
            "今日用量",
            usage_val,
            tooltip=usage_tip,
            object_name="accountStatUsage",
            align=Qt.AlignmentFlag.AlignHCenter,
            parent=self,
        )
        model_tile = _QuickStatTile(
            "当前模型",
            model_val,
            tooltip=model_tip,
            object_name="accountStatModel",
            shrink_to_fit=True,
            parent=self,
        )

        def _fire_action(cb: Callable[[], None]):
            def _run(_checked=False):
                self.close()
                cb()
            return _run

        usage_tile.clicked.connect(_fire_action(lambda: _open_usage(self._window)))
        model_tile.clicked.connect(_fire_action(lambda: self._window.open_settings("models")))
        usage_tile.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._stats_row = stats_row
        self._usage_tile = usage_tile
        self._model_tile = model_tile
        stats_row.addWidget(usage_tile, 0)
        stats_row.addWidget(model_tile, 1)
        self._update_stat_tile_widths()
        root.addLayout(stats_row)

        # 3. Remembered accounts one-click quick-switch (only when other accounts exist)
        other_accounts = [
            item for item in controller.saved_accounts()
            if account is None or item.uid != account.uid
        ][:3]
        if other_accounts and not snap["loggingIn"]:
            _add_divider()
            cap = QLabel("快速切换", self)
            cap.setFont(control_font(10))
            theme.apply_stylesheet(
                cap,
                f"color:{theme.token('faint')}; font-size:10px; font-weight:500;"
                f" padding:1px 8px; background:transparent;",
            )
            root.addWidget(cap)
            for saved in other_accounts:
                row = _SavedAccountRow(saved, parent=self)
                row.clicked.connect(_fire_action(lambda uid=saved.uid: controller.switch_account(uid)))
                root.addWidget(row)

        def _add(
            label: str,
            cb: Callable[[], None],
            *,
            icon_name: str = "",
            trailing: str = "",
            danger: bool = False,
            accent: bool = False,
        ) -> QPushButton:
            btn = _PopupMenuRow(
                label,
                icon_name=icon_name,
                trailing=trailing,
                danger=danger,
                accent=accent,
                parent=self,
            )
            btn.clicked.connect(_fire_action(cb))
            root.addWidget(btn)
            return btn

        # 4. Account management actions
        _add_divider()
        _add("用户管理", lambda: self._window.open_settings("account"), icon_name="user")
        if account is not None and not snap["loggingIn"]:
            _add("切换账号", lambda: controller.start_login(switch=True), icon_name="switch")

        # 5. Quick workspace utilities (Theme segmented switch + Keyboard shortcuts)
        _add_divider()

        def _on_pick_theme(target: str) -> None:
            if target == theme.current():
                return
            win_ref = self._window
            self.close()
            QTimer.singleShot(0, lambda t=target, w=win_ref: _switch_theme(w, t))

        root.addWidget(_ThemeSwitchRow(_on_pick_theme, parent=self))
        _add("快捷键", lambda: _open_shortcuts(self._window), icon_name="keyboard", trailing=_shortcuts_hint(window))

        # 6. Primary auth action
        _add_divider()
        if snap["loggingIn"]:
            _add("取消登录", controller.cancel_login, icon_name="cancel")
        elif account is None:
            _add("登录 / 注册", lambda: controller.start_login(switch=False), icon_name="login", accent=True)
        else:
            _add("退出登录", controller.sign_out, icon_name="logout", danger=True)

        self.setFixedWidth(POPUP_CARD_INSET * 2 + self._card_width)
        self.adjustSize()

    @property
    def card_width(self) -> int:
        return self._card_width

    def _card_rect(self) -> QRectF:
        return QRectF(self.rect()).adjusted(
            POPUP_CARD_INSET, POPUP_CARD_INSET, -POPUP_CARD_INSET, -POPUP_CARD_INSET,
        )

    def _press_on_trigger(self, event) -> bool:
        if self._card_rect().toRect().contains(event.position().toPoint()):
            return False
        trigger = self.trigger
        try:
            if not isinstance(trigger, QWidget):
                return False
            return trigger.rect().contains(trigger.mapFromGlobal(event.globalPosition().toPoint()))
        except RuntimeError:
            return False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.windowType() == Qt.WindowType.Popup:
            register_hover_popup(self, inset=POPUP_CARD_INSET)

    def paintEvent(self, _event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = self._card_rect()
            paint_popup_shadow(painter, surface, self.corner_radius, ring=POPUP_CARD_INSET)
            if theme.paint_animation_surface(self, painter, surface, self.corner_radius, backdrop=True):
                return
            theme.paint_surface(
                painter,
                surface,
                self.corner_radius,
                fill=theme.token_color("sheet"),
                border=self._card_border(),
            )

    def _update_stat_tile_widths(self) -> bool:
        margins = self._stats_row.contentsMargins()
        inner_w = self._card_width - POPUP_INNER_PAD * 2 - margins.left() - margins.right()
        row_avail = max(1, inner_w - self._stats_row.spacing())
        usage_w = self._usage_tile.preferred_width(max_width=max(1, int(row_avail * 0.42)))
        changed = False
        if self._usage_tile.width() != usage_w or self._usage_tile.minimumWidth() != usage_w or self._usage_tile.maximumWidth() != usage_w:
            self._usage_tile.setFixedWidth(usage_w)
            changed = True
        model_w = max(1, row_avail - usage_w)
        cap_font = navigation_font(_QuickStatTile._CAPTION_FONT_SIZE, 400)
        shared_size = min(
            tile._fitted_value_size(max(1, int(tile_w - tile._PAD_X * 2)), cap_font)
            for tile, tile_w in ((self._usage_tile, usage_w), (self._model_tile, model_w))
        )
        for tile in (self._usage_tile, self._model_tile):
            if tile.set_value_font_size(shared_size):
                changed = True
        return changed

    def refresh_typography(self) -> bool:
        changed = super().refresh_typography()
        if self._anchor is not None and isValid(self._anchor):
            self._card_width = _compute_card_width(self._anchor, self._window)
        if self._update_stat_tile_widths():
            changed = True
        target_w = POPUP_CARD_INSET * 2 + self._card_width
        if self.width() != target_w or self.minimumWidth() != target_w or self.maximumWidth() != target_w:
            self.setFixedWidth(target_w)
            changed = True
        layout = self.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
            self.adjustSize()
        if self._shown_anchor is not None and isValid(self._shown_anchor) and self.isVisible():
            self._position_above(self._shown_anchor)
        return changed

    def _position_above(self, anchor: QWidget) -> None:
        self.adjustSize()
        anchor_top_left = anchor.mapToGlobal(QPoint(0, 0))
        sidebar = _resolve_sidebar(anchor, self._window)
        if sidebar is not None and not _is_sidebar_collapsed(sidebar) and sidebar.width() > 140:
            sb_left = sidebar.mapToGlobal(QPoint(0, 0)).x()
            # Keep the outer popup flush with the sidebar so the card aligns left
            # with CARD_LEFT (rail/AccountChip edge) and stays inside the sidebar right edge.
            x = sb_left
        else:
            x = anchor_top_left.x() - POPUP_CARD_INSET
        y = anchor_top_left.y() - self.height() + POPUP_CARD_INSET - 6
        screen = anchor.screen() or QApplication.primaryScreen()
        if screen is not None:
            geom = screen.availableGeometry()
            x = max(geom.left(), min(x, geom.right() + 1 - self.width()))
            y = max(geom.top(), min(y, geom.bottom() + 1 - self.height()))
        self.move(x, y)

    def show_above(self, anchor: QWidget) -> None:
        self._shown_anchor = anchor
        self._position_above(anchor)
        self.show()
        self.raise_()

    def closeEvent(self, event) -> None:
        if self._on_close is not None:
            cb, self._on_close = self._on_close, None
            cb()
        super().closeEvent(event)


def open_account_menu(anchor: QWidget, window) -> AccountPopup:
    """Toggle/open the AccountPopup above *anchor*."""
    existing = getattr(window, "_account_popup", None)
    if existing is not None:
        try:
            existing.close()
        except RuntimeError:
            pass
        window._account_popup = None

    def _clear():
        window._account_popup = None

    def _close_current():
        cur = getattr(window, "_account_popup", None)
        if popup_open(cur):
            cur.close()

    PopupToggle.attach(
        anchor,
        lambda: popup_open(getattr(window, "_account_popup", None)),
        _close_current,
    )

    popup = AccountPopup(anchor, window=window, on_close=_clear)
    window._account_popup = popup
    popup.show_above(anchor)
    return popup
