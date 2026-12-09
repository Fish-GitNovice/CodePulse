"""Compact account card and authenticated profile editing inside settings."""
from __future__ import annotations

import re
import threading

from PySide6.QtCore import QObject, QRectF, Qt, Signal, QTimer
from PySide6.QtGui import QFontMetrics, QPainter
from PySide6.QtWidgets import QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.account import describe_error, masked_phone
from codepulse.desktop.settings.desktop_avatar import paint_avatar, prepare_avatar
from codepulse.desktop.theme.desktop_typography import control_font, ui_px
from codepulse.glass.form import FormCard, FormDialog, FormField, FormRow

PERSON = '<circle cx="12" cy="8" r="3.2"/><path d="M5.7 20v-1.6a6.3 6.3 0 0 1 12.6 0V20"/>'
MAIL = '<rect x="3.2" y="5" width="17.6" height="14" rx="2.6"/><path d="m4 6 8 6 8-6"/>'

NAME = "profile"
TITLE = "个人资料"
DESCRIPTION = "头像与用户名"


class ProfileRequests(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    completed = Signal()
    _result = Signal(object, str)

    def __init__(self, manager, parent):
        super().__init__(parent)
        self.manager = manager
        self.busy = False
        self._result.connect(self._deliver)

    def start(self, changes=None):
        if self.busy:
            return
        self.busy = True
        def run():
            account, error = None, ""
            try:
                account = self.manager.profile(changes)
            except Exception as exc:
                error = describe_error(exc)
            try:
                self._result.emit(account, error)
            except RuntimeError:
                pass
        threading.Thread(target=run, name="codepulse-profile", daemon=True).start()

    def _deliver(self, account, error):
        self.busy = False
        if error:
            self.failed.emit(error)
        else:
            self.succeeded.emit(account)
        self.completed.emit()


class _AvatarSurfaceMixin:
    """Shared avatar rendering surface for display badges and clickable avatar pickers."""

    def _init_avatar(self, value="", *, size=40, editable=False):
        self.value, self.editable = value, editable
        self.setFixedSize(ui_px(size), ui_px(size))
        self.setAccessibleName("修改头像" if editable else "头像")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus if editable else Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor if editable else Qt.CursorShape.ArrowCursor)

    def set_value(self, value):
        self.value = value
        self.update()

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 圆底按设备像素网格内缩 1 个**物理**像素：逻辑 1 在 150% 上是 1.5 格，
            # 圆的外缘会落在两列之间（`inside_stroke_rect` 的线宽参数收逻辑值，
            # 2 逻辑像素正好是每边半个 → 每边 1 个物理像素）。
            rect = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("sheet").lighter(126) if theme.is_dark()
                             else theme.token_color("field"))
            painter.drawEllipse(rect)
            if not paint_avatar(painter, rect, self.value):
                side = self.width() * .52
                offset = (self.width() - side) / 2
                paint_icon(painter, "account_person", theme.token("muted"), QRectF(offset, offset, side, side))
            if self.editable and self.hasFocus():
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(theme.border_pen("focus"))
                painter.drawEllipse(theme.inside_stroke_rect(painter, rect))


class ProfileBadge(_AvatarSurfaceMixin, QWidget):
    """Display-only circular avatar used on summary account cards."""

    def __init__(self, value="", *, size=40, parent=None):
        super().__init__(parent)
        self._init_avatar(value, size=size, editable=False)


class ProfileAvatar(_AvatarSurfaceMixin, QPushButton):
    def __init__(self, value="", *, size=40, parent=None, editable=False):
        super().__init__(parent)
        self._init_avatar(value, size=size, editable=editable)
        self.setAutoDefault(False)


class ElidedLabel(QLabel):
    def setText(self, text):
        self._full_text = text
        self._refresh()

    def _refresh(self):
        full = getattr(self, "_full_text", "")
        elided = self.fontMetrics().elidedText(full, Qt.TextElideMode.ElideRight, max(1, self.width()))
        super().setText(elided)
        self.setToolTip(full if elided != full else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh()


def _label(text, style, parent=None, *, elide=False):
    label = ElidedLabel(parent) if elide else QLabel(parent)
    label.setText(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    theme.style_widget(label, style + " background:transparent; border:none;")
    return label


class ProfileCard(QFrame):
    def __init__(self, account, store, window, parent=None):
        super().__init__(parent)
        self.account, self.store, self.window_ref = account, store, window
        self.editor = None
        self.setObjectName("profileAccountCard")
        self.setProperty("profileSignedIn", True)
        self.setMinimumHeight(ui_px(78))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        theme.style_widget(self, "QFrame#profileAccountCard { background:transparent;"
                           " border:1px solid transparent; border-radius:16px; }")
        row = QHBoxLayout(self)
        row.setContentsMargins(ui_px(18), ui_px(16), ui_px(18), ui_px(16))
        row.setSpacing(ui_px(12))
        self.avatar = ProfileBadge(account.avatar_url, parent=self)
        row.addWidget(self.avatar)
        identity = QVBoxLayout()
        identity.setSpacing(ui_px(4))
        self.title = _label("", "color:@ink; font-size:14px; font-weight:700;", self, elide=True)
        self.subtitle = _label("", "color:@muted; font-size:13px;", self, elide=True)
        for label in [self.title, self.subtitle]:
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        identity.addWidget(self.title)
        identity.addWidget(self.subtitle)
        row.addLayout(identity, 1)
        self.more = QPushButton("编辑", self)
        self.more.setObjectName("profileEditButton")
        self.more.setAccessibleName("编辑个人资料")
        self.more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more.setAutoDefault(False)
        theme.style_widget(self.more, "QPushButton { color:@ink; background:transparent;"
                           " border:1px solid transparent; border-radius:8px;"
                           " font-size:13px; padding:7px 14px; }")
        self.more.clicked.connect(self.open_editor)
        row.addWidget(self.more)
        self.set_account(account)

    def set_account(self, account):
        self.account = account
        self.title.setText(account.display_name)
        self.subtitle.setText(_identifier(account))
        self.avatar.set_value(account.avatar_url)

    def open_editor(self):
        if self.editor is None or not self.editor.isVisible():
            if self.editor is not None:
                self.editor.deleteLater()
            self.editor = ProfileEditor(self.store, self.account, parent=self.window())
            self.editor.saved.connect(self.set_account)
        self.editor.show()
        self.editor.raise_()
        self.editor.activateWindow()


class ProfileEditor(FormDialog):
    saved = Signal(object)

    def __init__(self, store, account, parent=None):
        super().__init__(parent, "编辑个人资料", width=424)
        self.store, self.account = store, account
        self.pending_avatar = account.avatar_url
        self._loaded = False
        self._saving = False
        self.setObjectName("profileEditor")
        self.avatar = ProfileAvatar(account.avatar_url, size=44, parent=self, editable=True)
        self.avatar.setToolTip("更换头像")
        self.avatar.clicked.connect(self.choose_avatar)
        self.change_avatar = self.add_action("更换头像", self.choose_avatar)
        avatar_row = FormRow(text="个人头像", height=72, trailing=self.change_avatar)
        avatar_row.layout().insertWidget(0, self.avatar)
        self.avatar_card = FormCard(surface="sheet_alt" if theme.is_dark() else "sheet")
        self.avatar_card.add_row(avatar_row)
        self.add_body(self.avatar_card)
        self.add_body(_label("用户名", "color:@ink_soft; font-size:14px; font-weight:700;"))
        self.username_field = FormField(icon=PERSON, initial=account.username or account.nickname,
                                        placeholder="用户名", surface="shell_bg" if theme.is_dark() else "sheet")
        self.username = self.username_field.editor
        self.username.setObjectName("profileUsername")
        self.username.setAccessibleName("用户名")
        self.username.setMaxLength(20)
        self.username.setToolTip("2–20 位字符")
        self.add_body(self.username_field)
        self.email_row = FormRow(icon=MAIL, text=account.email or "未设置邮箱", muted=True)
        self.email = self.email_row.text_label
        self.email.setToolTip(account.email or "")
        self.email_card = FormCard(surface="field")
        self.email_card.add_row(self.email_row)
        self.add_body(self.email_card)
        self.status = _label("正在同步账号资料…", "color:@muted; font-size:12px;")
        self.status.setObjectName("profileStatus")
        self.status.setWordWrap(True)
        # 同步、校验与保存共用预留的提示区；固定高度，清空或换长文案不改变窗口几何。
        status_height = max(ui_px(40), QFontMetrics(control_font(12)).lineSpacing() * 2 + ui_px(8))
        self.status.setFixedHeight(status_height)
        status_policy = self.status.sizePolicy()
        status_policy.setRetainSizeWhenHidden(True)
        self.status.setSizePolicy(status_policy)
        self.status.setMinimumWidth(0)
        self.footer_rule = QFrame(self)
        self.footer_rule.setFixedHeight(1)
        theme.style_widget(self.footer_rule, "background:@line_strong; border:0;")
        self.layout().insertWidget(self.layout().count() - 1, self.footer_rule)
        self.footer.addWidget(self.status, 1)
        self.add_footer("取消", self.reject)
        self.save_button = self.add_footer("保存", self.save, "primary")
        self.save_button.setObjectName("profileSave")
        self.save_button.setFixedWidth(max(
            self.save_button.minimumWidth(),
            *(self.save_button.fontMetrics().horizontalAdvance(text) + ui_px(32)
              for text in ("保存", "保存中…", "重新连接")),
        ))
        self.requests = ProfileRequests(store.auth, self)
        self.requests.succeeded.connect(self._success)
        self.requests.failed.connect(self._failed)
        self.requests.completed.connect(self._complete)
        self._set_enabled(False)
        QTimer.singleShot(0, self, self.reload)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            theme.paint_surface(painter, self.rect(), self.corner_radius,
                                fill=theme.token_color("sheet" if theme.is_dark() else "wash"),
                                border="border_strong")

    def reload(self):
        self._set_enabled(False)
        self.save_button.setEnabled(False)
        self._message("正在同步账号资料…")
        self.requests.start()

    def _set_enabled(self, enabled):
        for widget in [self.username, self.avatar, self.change_avatar, self.save_button]:
            widget.setEnabled(enabled)

    def _message(self, message, *, error=False):
        self.status.setText(message)
        self.status.setVisible(bool(message))
        theme.style_widget(self.status, "color:@danger_ink; font-size:12px; background:transparent;"
                           if error else "color:@muted; font-size:12px; background:transparent;")
        QTimer.singleShot(0, self, self.adjustSize)

    def choose_avatar(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择头像", "", "图片 (*.png *.jpg *.jpeg *.webp)")
        if not path:
            return
        try:
            self.pending_avatar = prepare_avatar(path)
            self.avatar.set_value(self.pending_avatar)
            self._message("头像已选择，保存后生效。")
        except (OSError, ValueError) as exc:
            self._message(str(exc), error=True)

    def save(self):
        if self.requests.busy:
            return
        if not self._loaded:
            self.reload()
            return
        username = self.username.text().strip()
        if not re.fullmatch(r"[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}", username):
            self._message("请输入 2–20 位中文、字母、数字或下划线用户名。", error=True)
            self.username.setFocus()
            return
        changes = {}
        if username != self.account.username:
            changes["username"] = username
        if self.pending_avatar != self.account.avatar_url:
            changes["avatar_url"] = self.pending_avatar
        if not changes:
            self.accept()
            return
        self._saving = True
        self._set_enabled(False)
        self.save_button.setText("保存中…")
        self._message("正在保存…")
        self.requests.start(changes)

    def _success(self, account):
        self.account = account
        self._loaded = True
        self.username.setText(account.username or account.nickname)
        self.pending_avatar = account.avatar_url
        self.avatar.set_value(account.avatar_url)
        self.email_row._full_text = account.email or "未设置邮箱"
        self.email.setText(self.email_row._full_text)
        self.email.setToolTip(account.email or "")
        self.saved.emit(account)
        if self._saving:
            self.accept()
        else:
            self._message("")

    def _failed(self, message):
        self._message(message, error=True)

    def _complete(self):
        self._saving = False
        self._set_enabled(self._loaded)
        self.save_button.setEnabled(True)
        self.save_button.setText("保存" if self._loaded else "重新连接")
        if self._loaded:
            self.username.setFocus()

    def reject(self):
        if not self._saving:
            super().reject()


def build_profile_page(page, window, *, section, option, note, actions=None):
    getter = getattr(window, "account_store", None)
    store = getter() if callable(getter) else None
    getter = getattr(window, "current_account", None)
    account = getter() if callable(getter) else store.current() if store is not None else None
    if account is None:
        card = QFrame()
        card.setObjectName("profileAccountCard")
        card.setMinimumHeight(ui_px(78))
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        theme.style_widget(card, "QFrame#profileAccountCard { background:transparent;"
                           " border:1px solid transparent; border-radius:16px; }")
        row = QHBoxLayout(card)
        row.setContentsMargins(ui_px(18), ui_px(16), ui_px(18), ui_px(16))
        row.setSpacing(ui_px(12))
        row.addWidget(ProfileBadge("", parent=card))
        identity = QVBoxLayout()
        identity.setSpacing(ui_px(4))
        title = _label("未登录", "color:@ink; font-size:14px; font-weight:500;", card, elide=True)
        title.setProperty("settingsWeight", 500)
        subtitle = _label("登录后可管理头像与用户名。", "color:@muted; font-size:13px;", card)
        subtitle.setWordWrap(True)
        identity.addWidget(title)
        identity.addWidget(subtitle)
        row.addLayout(identity, 1)
        button = QPushButton("登录", card)
        button.setObjectName("profileSignInButton")
        button.setAccessibleName("登录账号")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAutoDefault(False)
        theme.style_widget(button, "QPushButton { color:@ink; background:transparent;"
                           " border:1px solid transparent; border-radius:8px;"
                           " font-size:13px; padding:7px 14px; }"
                           "QPushButton:disabled { color:@muted; }")
        row.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        page.addWidget(card)
        notice = _label("", "color:@danger_ink; font-size:12px;")
        notice.setObjectName("profileLoginError")
        notice.setWordWrap(True)
        notice.hide()
        page.addSpacing(ui_px(8))
        page.addWidget(notice)
        page.addStretch()

        bound_login = None

        def _show_error(message):
            if message:
                notice.setText(message)
                notice.show()
            else:
                notice.clear()
                notice.hide()

        def _sync_login():
            login = getattr(window, "_browser_login", None)
            active = login is not None and login.running
            if active:
                _show_error("")
                subtitle.setText(login.status_text)
                busy = login.state in {"starting_service", "connecting", "syncing"}
                button.setEnabled(not busy)
                button.setText("登录中…" if busy else "登录")
            else:
                subtitle.setText("登录后可管理头像与用户名。")
                button.setEnabled(True)
                button.setText("登录")
                if login is not None and login.state == "failed" and getattr(login, "last_error", ""):
                    _show_error(login.last_error)

        def _bind_login():
            nonlocal bound_login
            login = getattr(window, "_browser_login", None)
            if login is None or login is bound_login:
                return
            if bound_login is not None:
                _disconnect(bound_login.changed, _sync_login)
                _disconnect(bound_login.failed, _show_error)
            bound_login = login
            login.changed.connect(_sync_login)
            login.failed.connect(_show_error)
            card.destroyed.connect(lambda: (
                _disconnect(login.changed, _sync_login),
                _disconnect(login.failed, _show_error),
            ))

        def _start_sign_in():
            _show_error("")
            sign_in = getattr(window, "sign_in", None)
            if callable(sign_in):
                sign_in()
            _bind_login()
            if getattr(window, "_browser_login", None) is None:
                getter_store = getattr(window, "account_store", None)
                current_store = getter_store() if callable(getter_store) else None
                if current_store is None:
                    _show_error("当前没有账号层，无法登录")
                return
            _sync_login()

        button.clicked.connect(_start_sign_in)
        _bind_login()
        _sync_login()
        return card
    card = ProfileCard(account, store, window)
    page.addWidget(card)
    events = getattr(window, "_account_session_events", None)
    if events is not None:
        def changed(session):
            if session is not None and session.account.identity == card.account.identity:
                card.set_account(session.account)
        events.changed.connect(changed)
        card.destroyed.connect(lambda: _disconnect(events.changed, changed))
    page.addStretch()
    return card


def _disconnect(signal, callback):
    try:
        signal.disconnect(callback)
    except (RuntimeError, TypeError):
        pass


def _identifier(account):
    if account.email:
        local, _, domain = account.email.partition("@")
        return (local[:3] + "****" + local[-2:] if len(local) > 5 else local[:1] + "****") + "@" + domain
    return masked_phone(account.phone) if account.phone else "个人账号"
