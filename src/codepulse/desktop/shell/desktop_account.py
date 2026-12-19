"""Sidebar bottom AccountChip, right-aligned gear SettingsButton, AccountPopup and UserManagerPopup."""

from __future__ import annotations

import base64
import threading
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPainterPath, QPixmap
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
        self._account: AuthAccount | None = None
        self._pixmap: QPixmap | None = None
        self._status_override: str = ""
        self.setObjectName("accountChip")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, theme.SIDEBAR_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.set_account(account)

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
            area = QRectF(self.rect()).adjusted(0, theme.SIDEBAR_ROW_GAP, 0, -theme.SIDEBAR_ROW_GAP)
            if hovered or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("session_selected" if self.isDown() else "sidebar_hover"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, area, 0.0), 7, 7)

            avatar_size = min(22, max(18, int(area.height() - 6)))
            left_pad = 8
            avatar_rect = QRectF(left_pad, area.center().y() - avatar_size / 2, avatar_size, avatar_size)
            paint_avatar(painter, avatar_rect, self._account, pixmap=self._pixmap)

            text_left = left_pad + avatar_size + 8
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
        self.setCheckable(True)
        self.setObjectName("settingsButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_size(self, theme.SIDEBAR_ROW_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setToolTip("设置 (Ctrl+,)")
        self.setAccessibleName("设置")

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
            area = QRectF(self.rect()).adjusted(0, theme.SIDEBAR_ROW_GAP, 0, -theme.SIDEBAR_ROW_GAP)
            if checked or hovered or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                token = "session_selected" if checked else "sidebar_hover"
                painter.setBrush(theme.token_color(token))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, area, 0.0), 7, 7)
            icon_size = 16
            ink = "ink" if (checked or hovered or self.isDown()) else "session_title"
            ix = round(area.center().x() - icon_size / 2)
            iy = round(area.center().y() - icon_size / 2)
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
        set_ui_height(self, 30)
        self.setFont(control_font(12.5))
        if danger:
            ink = "#ef4444"
        elif muted:
            ink = theme.token("muted")
        else:
            ink = theme.token("ink")
        hover_bg = "rgba(239,68,68,0.12)" if danger else theme.token("sidebar_hover")
        self.setStyleSheet(
            f"QPushButton {{ text-align:left; padding:0 10px; border:0; border-radius:7px;"
            f" background:transparent; color:{ink}; }}"
            f"QPushButton:hover {{ background:{hover_bg}; }}"
        )


class AccountPopup(WhitePopup):
    """Compact popup anchored above AccountChip (User manager / Login or Sign out)."""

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
        pad = POPUP_MARGIN + 7
        root.setContentsMargins(pad, pad, pad, pad)
        root.setSpacing(3)

        # Header with avatar + display name + subtitle
        header = QHBoxLayout()
        header.setContentsMargins(3, 1, 3, 5)
        header.setSpacing(8)
        header.addWidget(AvatarBadge(account, size=28, parent=self))

        meta = QVBoxLayout()
        meta.setSpacing(0)
        card_w = max(184, ui_px(190))
        text_w = max(60, card_w - 42)
        name_label = QLabel()
        name_label.setFont(navigation_font(13, 600))
        name_label.setStyleSheet(f"color:{theme.token('ink')}; background:transparent;")
        sub_text = (
            (account.email or f"@{account.username}")
            if account
            else "本地游客模式"
        )
        sub_label = QLabel()
        sub_label.setFont(control_font(11))
        sub_label.setStyleSheet(f"color:{theme.token('muted')}; background:transparent;")
        name_label.setText(elide(account.display_name if account else "未登录", name_label.font(), text_w))
        sub_label.setText(elide(sub_text, sub_label.font(), text_w))
        meta.addWidget(name_label)
        meta.addWidget(sub_label)
        header.addLayout(meta, 1)
        root.addLayout(header)

        # In-flight login banner or error message
        if snap["loggingIn"]:
            status_lbl = QLabel(snap["statusText"] or "正在等待浏览器授权…")
            status_lbl.setFont(control_font(11))
            status_lbl.setWordWrap(True)
            status_lbl.setStyleSheet(f"color:{theme.token('accent')}; padding:1px 5px; background:transparent;")
            root.addWidget(status_lbl)
        elif snap["lastError"]:
            err_lbl = QLabel(snap["lastError"])
            err_lbl.setFont(control_font(11))
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet("color:#ef4444; padding:1px 5px; background:transparent;")
            root.addWidget(err_lbl)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{theme.token('hairline')}; border:0;")
        root.addWidget(sep)

        def _add(label: str, cb: Callable[[], None], *, danger: bool = False) -> QPushButton:
            btn = _PopupMenuRow(label, danger=danger, parent=self)
            def _fire(_checked=False):
                self.close()
                cb()
            btn.clicked.connect(_fire)
            root.addWidget(btn)
            return btn

        _add("用户管理", lambda: open_user_manager(self._anchor, self._window))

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


# ── User manager ────────────────────────────────────────────────────────
class _AccountRow(QPushButton):
    """One remembered account row: avatar + name + subtitle + active marker."""

    def __init__(self, account: AuthAccount, *, active: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self._account = account
        self._active = active
        self._pixmap = _decode_avatar_pixmap(account.avatar_url)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setStyleSheet("QPushButton { background: transparent; border: 0; padding: 0; }")
        set_ui_height(self, 40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        sub = account.email or f"@{account.username}"
        self.setToolTip(f"{account.display_name} · {sub}")
        self.setAccessibleName(f"账号 {account.display_name}")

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
            if self._hovered or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("sidebar_hover"))
                painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
            avatar = 24
            avatar_rect = QRectF(8, rect.center().y() - avatar / 2, avatar, avatar)
            paint_avatar(painter, avatar_rect, self._account, pixmap=self._pixmap)

            text_left = 8 + avatar + 8
            right_pad = 8
            marker_w = 0
            if self._active:
                marker_font = control_font(10.5)
                marker = "当前"
                marker_w = QFontMetrics(marker_font).horizontalAdvance(marker) + 12
                painter.setFont(marker_font)
                painter.setPen(theme.token_color("accent"))
                painter.drawText(
                    QRectF(rect.right() - right_pad - marker_w, rect.top(), marker_w, rect.height()),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    marker,
                )
            avail = max(1, int(rect.width() - text_left - right_pad - marker_w))
            name_font = navigation_font(12.5, 600 if self._active else 500)
            painter.setFont(name_font)
            painter.setPen(theme.token_color("ink"))
            half = rect.height() / 2
            painter.drawText(
                QRectF(text_left, rect.top() + 2, avail, half - 2),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elide(self._account.display_name, name_font, avail),
            )
            sub_font = control_font(10.5)
            painter.setFont(sub_font)
            painter.setPen(theme.token_color("muted"))
            sub_text = self._account.email or f"@{self._account.username}"
            painter.drawText(
                QRectF(text_left, rect.center().y(), avail, half - 2),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elide(sub_text, sub_font, avail),
            )


class _ProviderUsageRow(QWidget):
    """One configured provider line: name/model on the left, token total on the right."""

    def __init__(self, row, parent: QWidget | None = None):
        super().__init__(parent)
        self._row = row
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(8)

        left = QVBoxLayout()
        left.setSpacing(0)
        name_lbl = QLabel(row.name)
        name_lbl.setFont(navigation_font(12.5, 500))
        name_lbl.setStyleSheet(f"color:{theme.token('ink')}; background:transparent;")
        left.addWidget(name_lbl)
        if row.model and row.model != row.name:
            model_lbl = QLabel(row.model)
            model_lbl.setFont(control_font(10.5))
            model_lbl.setStyleSheet(f"color:{theme.token('muted')}; background:transparent;")
            left.addWidget(model_lbl)
        layout.addLayout(left, 1)

        from codepulse.usage_stats import format_tokens_compact, format_tokens_exact

        tokens_lbl = QLabel(format_tokens_compact(row.total_tokens))
        tokens_lbl.setFont(navigation_font(12.5, 600 if row.total_tokens else 400))
        color = theme.token("ink") if row.total_tokens else theme.token("faint")
        tokens_lbl.setStyleSheet(f"color:{color}; background:transparent;")
        tokens_lbl.setToolTip(
            f"{format_tokens_exact(row.total_tokens)} tokens · {row.requests} 次请求"
        )
        layout.addWidget(tokens_lbl, 0, Qt.AlignmentFlag.AlignVCenter)


def _configured_providers(window) -> list:
    providers = getattr(window, "providers", None)
    if not providers:
        return []
    try:
        return list(providers)
    except TypeError:
        return []


class UserManagerPopup(WhitePopup):
    """Account switcher plus per-provider local token usage."""

    corner_radius = 14
    _usage_ready = Signal(object)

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
        self.setObjectName("userManagerPopup")
        self._controller = window.account_controller()
        self._providers = _configured_providers(window)
        self._events: tuple | None = None
        self._usage_loading = False
        self._body: QWidget | None = None
        self._usage_ready.connect(self._on_usage_ready)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(POPUP_MARGIN + 8, POPUP_MARGIN + 8, POPUP_MARGIN + 8, POPUP_MARGIN + 8)
        self._root.setSpacing(0)
        self.setFixedWidth(POPUP_MARGIN * 2 + max(272, ui_px(284)))

        self._start_usage_lookup()
        self._build()
        self.adjustSize()

    # ── usage data ────────────────────────────────────────────────────
    def _start_usage_lookup(self) -> None:
        if not self._providers:
            return
        events: tuple | None = None
        try:
            from codepulse.desktop.shell.desktop_usage import _snapshot_path
            from codepulse.usage_stats import load_usage_snapshot

            snap = _snapshot_path()
            if snap is not None:
                dataset = load_usage_snapshot(snap)
                if dataset is not None:
                    events = tuple(dataset.events)
        except Exception:
            events = None
        if events is not None:
            self._events = events
            return
        try:
            from codepulse.desktop.shell.desktop_usage import collect_usage_projects

            projects = collect_usage_projects(self._window)
        except Exception:
            projects = []
        if not projects:
            return
        self._usage_loading = True

        def _run() -> None:
            found: tuple = ()
            try:
                from codepulse.usage_stats import scan_usage_dataset

                result = scan_usage_dataset(projects)
                dataset = getattr(result, "dataset", None)
                if dataset is not None:
                    found = tuple(dataset.events)
            except Exception:
                found = ()
            try:
                self._usage_ready.emit(found)
            except RuntimeError:
                pass

        threading.Thread(target=_run, name="codepulse-provider-usage", daemon=True).start()

    def _on_usage_ready(self, events) -> None:
        self._usage_loading = False
        self._events = tuple(events or ())
        try:
            if not self.isVisible():
                return
            self._build()
            self.adjustSize()
            self._place_above()
        except RuntimeError:
            pass

    # ── layout ────────────────────────────────────────────────────────
    def _build(self) -> None:
        if self._body is not None:
            self._body.setParent(None)
            self._body.deleteLater()
        self._body = QWidget(self)
        self._body.setStyleSheet("background: transparent;")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self._root.addWidget(self._body)

        accounts = self._controller.saved_accounts()
        current = self._controller.current_account()
        current_uid = current.uid if current is not None else ""

        # Section: accounts
        title_row = QHBoxLayout()
        title_row.setContentsMargins(6, 0, 6, 4)
        title = QLabel("用户管理")
        title.setFont(navigation_font(13.5, 600))
        title.setStyleSheet(f"color:{theme.token('ink')}; background:transparent;")
        title_row.addWidget(title, 1)
        count_lbl = QLabel(f"{len(accounts)} 个账号" if accounts else "")
        count_lbl.setFont(control_font(10.5))
        count_lbl.setStyleSheet(f"color:{theme.token('muted')}; background:transparent;")
        title_row.addWidget(count_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(title_row)

        if accounts:
            for account in accounts:
                row = _AccountRow(account, active=account.uid == current_uid, parent=self._body)
                row.clicked.connect(
                    lambda _checked=False, uid=account.uid: self._switch_account(uid)
                )
                body.addWidget(row)
        else:
            empty = QLabel("还没有保存的账号，登录后会自动记住")
            empty.setFont(control_font(11))
            empty.setStyleSheet(f"color:{theme.token('muted')}; padding:4px 6px; background:transparent;")
            empty.setWordWrap(True)
            body.addWidget(empty)

        if self._controller.logging_in:
            status = QLabel(self._controller.status_text or "正在等待浏览器授权…")
            status.setFont(control_font(11))
            status.setWordWrap(True)
            status.setStyleSheet(f"color:{theme.token('accent')}; padding:2px 6px; background:transparent;")
            body.addWidget(status)
            cancel = _PopupMenuRow("取消登录", parent=self._body)
            cancel.clicked.connect(lambda _checked=False: self._controller.cancel_login())
            body.addWidget(cancel)
        else:
            add_row = _PopupMenuRow("＋ 添加账号", muted=True, parent=self._body)
            add_row.clicked.connect(lambda _checked=False: self._add_account())
            body.addWidget(add_row)

        body.addWidget(self._separator())

        # Section: provider token usage
        usage_head = QHBoxLayout()
        usage_head.setContentsMargins(6, 0, 6, 2)
        usage_title = QLabel("提供商 Token 用量")
        usage_title.setFont(control_font(11.5))
        usage_title.setStyleSheet(f"color:{theme.token('muted')}; background:transparent;")
        usage_head.addWidget(usage_title, 1)
        usage_hint = QLabel("本机累计")
        usage_hint.setFont(control_font(10.5))
        usage_hint.setStyleSheet(f"color:{theme.token('faint')}; background:transparent;")
        usage_head.addWidget(usage_hint, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(usage_head)

        if not self._providers:
            hint = QLabel("尚未配置模型提供商")
            hint.setFont(control_font(11))
            hint.setStyleSheet(f"color:{theme.token('muted')}; padding:4px 6px; background:transparent;")
            body.addWidget(hint)
        elif self._events is None:
            hint = QLabel("正在统计用量…" if self._usage_loading else "暂无用量数据")
            hint.setFont(control_font(11))
            hint.setStyleSheet(f"color:{theme.token('muted')}; padding:4px 6px; background:transparent;")
            body.addWidget(hint)
        else:
            from codepulse.usage_stats import provider_usage_rows

            rows = provider_usage_rows(self._providers, self._events)
            for row in rows:
                body.addWidget(_ProviderUsageRow(row, parent=self._body))
            note = QLabel("仅统计本机累计消耗")
            note.setFont(control_font(10))
            note.setStyleSheet(f"color:{theme.token('faint')}; padding:4px 6px 0 6px; background:transparent;")
            body.addWidget(note)

    def _separator(self) -> QFrame:
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background:{theme.token('hairline')}; border:0; margin:5px 0;")
        return sep

    # ── actions ───────────────────────────────────────────────────────
    def _switch_account(self, uid: str) -> None:
        if not self._controller.switch_account(uid):
            return
        try:
            self._build()
            self.adjustSize()
            self._place_above()
        except RuntimeError:
            pass

    def _add_account(self) -> None:
        self.close()
        self._controller.start_login(switch=True)

    # ── placement ─────────────────────────────────────────────────────
    def _place_above(self) -> None:
        anchor = self._anchor
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        x = top_left.x() - POPUP_MARGIN
        y = top_left.y() - self.height() + POPUP_MARGIN - 6
        screen = anchor.screen()
        if screen is not None:
            geom = screen.availableGeometry()
            x = max(geom.left(), min(x, geom.right() - self.width()))
            y = max(geom.top(), min(y, geom.bottom() - self.height()))
        self.move(x, y)

    def show_above(self, anchor: QWidget) -> None:
        self.adjustSize()
        self._place_above()
        self.show()
        self.raise_()

    def closeEvent(self, event) -> None:
        if self._on_close is not None:
            cb, self._on_close = self._on_close, None
            cb()
        super().closeEvent(event)


def open_user_manager(anchor: QWidget, window) -> UserManagerPopup:
    """Toggle/open the UserManagerPopup above *anchor*."""
    existing = getattr(window, "_user_manager_popup", None)
    if existing is not None:
        try:
            existing.close()
        except RuntimeError:
            pass
        window._user_manager_popup = None

    def _clear():
        window._user_manager_popup = None

    popup = UserManagerPopup(anchor, window=window, on_close=_clear)
    window._user_manager_popup = popup
    popup.show_above(anchor)
    return popup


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
