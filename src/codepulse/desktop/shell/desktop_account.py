"""Sidebar bottom AccountChip, right-aligned gear SettingsButton, and AccountPopup."""

from __future__ import annotations

import base64
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.account import AuthAccount
from codepulse.desktop.shell.desktop_activity_rail import CARD_LEFT, CARD_RIGHT, RAIL_WIDTH
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup
from codepulse.desktop.theme.desktop_ui import (
    KeyboardFocusMixin,
    elide,
    navigation_font,
)
from codepulse.desktop.theme.desktop_typography import (
    control_font,
    set_ui_height,
    set_ui_size,
    ui_px,
)

FOOTER_ACCOUNT_HEIGHT = 36
FOOTER_AVATAR_MAX = 30.0
AVATAR_TEXT_GAP = 8
# 侧栏顶部品牌标题 "CodePulse" 相对侧栏左缘的起点：左导航轨 + header 左边距(7) + brand 行左边距(2)。
# 账号胶囊自身从侧栏 x=CARD_LEFT 起，所以胶囊内用户名左缘 = 两者之差，与品牌标题同一对齐列。
SIDEBAR_BRAND_TEXT_LEFT = RAIL_WIDTH + 7 + 2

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
        self.setToolTip(f"{account.display_name} (@{account.username})" if account else "未登录 · 点击打开账号菜单")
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
            painter.drawText(
                QRectF(text_left, area.top(), avail, area.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elide(label, font, avail),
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
        self.setToolTip("设置 (Ctrl+,)")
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


class _PopupMenuRow(QPushButton):
    """Compact single-line action row used by the account popups."""

    def __init__(
        self,
        text: str,
        *,
        danger: bool = False,
        muted: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(text, parent)
        self._danger = danger
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        set_ui_height(self, 34)
        # 样式表里写设计态字号：全局 TypographyController 会按当前字号档统一缩放一次，
        # 这里若先 ui_px() 再交给样式表会被二次放大。
        self.setFont(control_font(12))
        if danger:
            ink = "#ef4444"
        elif muted:
            ink = theme.token("muted")
        else:
            ink = theme.token("ink")
        hover_bg = "rgba(239,68,68,0.12)" if danger else theme.token("sidebar_hover")
        self.setStyleSheet(
            f"QPushButton {{ text-align:left; padding:0 10px; border:0; border-radius:7px;"
            f" font-size:12px; font-weight:500;"
            f" background:transparent; color:{ink}; }}"
            f"QPushButton:hover {{ background:{hover_bg}; }}"
        )


class AccountPopup(WhitePopup):
    """Compact popup anchored above AccountChip (User management / Login or Sign out)."""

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
        self._on_close = on_close
        self.setObjectName("accountPopup")

        controller = window.account_controller()
        snap = controller.snapshot()
        account = controller.current_account()

        root = QVBoxLayout(self)
        inner_pad = 10
        pad = POPUP_MARGIN + inner_pad
        root.setContentsMargins(pad, pad, pad, pad)
        root.setSpacing(4)

        # Header with avatar + display name + subtitle
        header = QHBoxLayout()
        header_pad_x = 6
        header.setContentsMargins(header_pad_x, 4, header_pad_x, 8)
        header_gap = 10
        header.setSpacing(header_gap)
        avatar_size = 34
        header.addWidget(AvatarBadge(account, size=avatar_size, parent=self))

        meta = QVBoxLayout()
        meta.setSpacing(1)
        meta.addStretch(1)
        card_w = max(224, ui_px(232))
        text_w = max(60, card_w - inner_pad * 2 - header_pad_x * 2 - ui_px(avatar_size) - header_gap)
        # 样式表字号保持设计态（13/11px），缩放由全局排版控制器统一完成一次。
        name_label = QLabel()
        name_label.setFont(navigation_font(13, 600))
        name_label.setStyleSheet(
            f"color:{theme.token('ink')}; font-size:13px; font-weight:500; background:transparent;"
        )
        # 账号没有邮箱时不显示 @username 副标题行，避免重复昵称
        sub_text = (account.email or "") if account else "本地游客模式"
        name_label.setText(elide(account.display_name if account else "未登录", name_label.font(), text_w))
        meta.addWidget(name_label)
        if sub_text:
            sub_label = QLabel()
            sub_label.setFont(control_font(11))
            sub_label.setStyleSheet(
                f"color:{theme.token('muted')}; font-size:11px; font-weight:400; background:transparent;"
            )
            sub_label.setText(elide(sub_text, sub_label.font(), text_w))
            meta.addWidget(sub_label)
        meta.addStretch(1)
        header.addLayout(meta, 1)
        root.addLayout(header)

        # Show concise in-flight login status only; errors are surfaced via status
        # notifications and the Account settings page rather than cluttering this menu.
        if snap["loggingIn"]:
            status_lbl = QLabel(snap["statusText"] or "正在等待浏览器授权…")
            status_lbl.setFont(control_font(11))
            status_lbl.setWordWrap(True)
            status_lbl.setStyleSheet(
                f"color:{theme.token('accent')}; font-size:11px; font-weight:400;"
                f" padding:1px 6px; background:transparent;"
            )
            root.addWidget(status_lbl)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{theme.token('hairline')}; border:0;")
        root.addWidget(sep)
        root.addSpacing(2)

        def _add(label: str, cb: Callable[[], None], *, danger: bool = False) -> QPushButton:
            btn = _PopupMenuRow(label, danger=danger, parent=self)
            def _fire(_checked=False):
                self.close()
                cb()
            btn.clicked.connect(_fire)
            root.addWidget(btn)
            return btn

        _add("用户管理", lambda: self._window.open_settings("account"))

        if snap["loggingIn"]:
            _add("取消登录", controller.cancel_login)
        elif account is None:
            _add("登录 / 注册", lambda: controller.start_login(switch=False))
        else:
            _add("退出登录", controller.sign_out, danger=True)

        self.setFixedWidth(POPUP_MARGIN * 2 + card_w)
        self.adjustSize()

    def show_above(self, anchor: QWidget) -> None:
        self.adjustSize()
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        x = top_left.x() - POPUP_MARGIN
        y = top_left.y() - self.height() + POPUP_MARGIN - 6
        screen = anchor.screen()
        if screen is not None:
            geom = screen.availableGeometry()
            x = max(geom.left(), min(x, geom.right() - self.width()))
            y = max(geom.top(), min(y, geom.bottom() - self.height()))
        self.move(x, y)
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

    popup = AccountPopup(anchor, window=window, on_close=_clear)
    window._account_popup = popup
    popup.show_above(anchor)
    return popup
