"""Desktop controller for browser SSO login, profile updates, and session events."""

from __future__ import annotations

import base64
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, Signal
from PySide6.QtGui import QImage

from codepulse.account import (
    AccountStore,
    AuthAccount,
    AuthSession,
    BrowserAuthClient,
    SignCanceled,
    describe_error,
)
from codepulse.account.protocol import (
    STEP_BROWSER_OPENED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_STARTING_SERVICE,
    STEP_TICKET_CREATED,
    STEP_WAITING,
)

STATE_IDLE = "idle"
STATE_STARTING = "starting"
STATE_WAITING = "waiting"


def avatar_file_to_data_url(path: str | Path, *, max_dim: int = 192) -> str:
    """Load an image file, center-crop & scale to square PNG data URL (<=256KB)."""
    image = QImage(str(path))
    if image.isNull():
        raise ValueError("无法读取该图片文件")
    w, h = image.width(), image.height()
    side = min(w, h)
    if side <= 0:
        raise ValueError("图片尺寸无效")
    x = (w - side) // 2
    y = (h - side) // 2
    cropped = image.copy(x, y, side, side)
    if side > max_dim:
        cropped = cropped.scaled(
            max_dim,
            max_dim,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not cropped.save(buf, "PNG"):
        raise ValueError("转换头像图片失败")
    encoded = base64.b64encode(bytes(buf.data())).decode("ascii")
    if len(encoded) > 320_000:
        # Fallback to JPEG quality 85 if PNG is unusually large.
        buf2 = QBuffer()
        buf2.open(QIODevice.OpenModeFlag.WriteOnly)
        cropped.save(buf2, "JPEG", 85)
        encoded = base64.b64encode(bytes(buf2.data())).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
    return f"data:image/png;base64,{encoded}"


class AccountController(QObject):
    """Bridges AccountStore & background PKCE login onto Qt signals."""

    changed = Signal()
    login_failed = Signal(str)
    session_expired = Signal()
    _worker_step = Signal(str, str)
    _worker_done = Signal(object)
    _worker_error = Signal(str, bool)
    _external_change = Signal()
    _refresh_change = Signal()

    def __init__(self, store: AccountStore, parent: QObject | None = None):
        super().__init__(parent)
        self.store = store
        self._login_state = STATE_IDLE
        self._status_text = ""
        self._last_error = ""
        self._cancel_event: threading.Event | None = None
        self._worker: threading.Thread | None = None
        self._closed = False
        self._watcher = None

        self._worker_step.connect(self._on_worker_step)
        self._worker_done.connect(self._on_worker_done)
        self._worker_error.connect(self._on_worker_error)
        self._external_change.connect(self._on_external_change)
        self._refresh_change.connect(self.changed.emit)

        self._unsub_auth = self.store.auth.add_listener(lambda _s: self._emit_refresh())
        self._unsub_expired = self.store.auth.on_expired(self._on_expired)
        try:
            self._watcher = self.store.watch(lambda: self._emit_external())
        except Exception:
            self._watcher = None

    def _emit_refresh(self) -> None:
        if not self._closed:
            self._refresh_change.emit()

    def _emit_external(self) -> None:
        if not self._closed:
            self._external_change.emit()

    def _on_expired(self) -> None:
        if not self._closed:
            self.session_expired.emit()
            self._refresh_change.emit()

    def _on_external_change(self) -> None:
        if self._closed:
            return
        self.store.auth.reload()
        self.changed.emit()

    @property
    def logging_in(self) -> bool:
        return self._login_state != STATE_IDLE

    @property
    def login_state(self) -> str:
        return self._login_state

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def last_error(self) -> str:
        return self._last_error

    def current_account(self) -> AuthAccount | None:
        return self.store.current()

    def saved_accounts(self) -> list[AuthAccount]:
        """Accounts remembered locally, with the active one listed first."""
        accounts: list[AuthAccount] = []
        seen: set[str] = set()
        active = self.current_account()
        if active is not None:
            seen.add(active.uid)
            accounts.append(active)
        for session in self.store.list_accounts():
            account = session.account
            if account.uid in seen:
                continue
            seen.add(account.uid)
            accounts.append(account)
        return accounts

    def switch_account(self, uid: str) -> bool:
        """Switch the active session to a remembered account."""
        if self.logging_in or self._closed:
            return False
        session = self.store.switch_account(uid)
        if session is None:
            return False
        self._last_error = ""
        self.changed.emit()
        return True

    def snapshot(self) -> dict[str, Any]:
        """Serializable view model consumed by popup and HTML settings page."""
        session = self.store.session()
        account = session.account if session is not None else None
        err = self._last_error
        if not err and self.store.last_storage_error is not None:
            err = describe_error(self.store.last_storage_error)
        return {
            "signedIn": account is not None,
            "account": account.to_dict() if account is not None else None,
            "accounts": [item.to_dict() for item in self.saved_accounts()],
            "displayName": account.display_name if account is not None else "未登录",
            "loggingIn": self.logging_in,
            "loginState": self._login_state,
            "statusText": self._status_text,
            "lastError": err,
            "serverUrl": self.store.config.server_url,
            "isLocalServer": self.store.config.is_local,
            "encryption": self.store.encryption_label(),
        }

    def start_login(self, *, switch: bool = False) -> bool:
        if self.logging_in or self._closed:
            return False
        self._last_error = ""
        self._login_state = STATE_STARTING
        self._status_text = "正在准备登录…"
        self._cancel_event = threading.Event()
        cancel_ev = self._cancel_event
        self.changed.emit()

        def _safe_emit(signal, *args) -> None:
            if self._closed:
                return
            try:
                from shiboken6 import isValid

                if not isValid(self):
                    return
                signal.emit(*args)
            except RuntimeError:
                pass

        def _run() -> None:
            client = BrowserAuthClient(self.store.config)
            try:
                session = client.sign_in(
                    switch=switch,
                    cancel_event=cancel_ev,
                    ensure_service=self.store.ensure_service,
                    on_step=lambda step, detail: _safe_emit(self._worker_step, step, detail),
                )
            except SignCanceled:
                _safe_emit(self._worker_error, "", True)
                return
            except Exception as exc:
                _safe_emit(self._worker_error, describe_error(exc), False)
                return
            _safe_emit(self._worker_done, session)

        self._worker = threading.Thread(target=_run, name="codepulse-browser-login", daemon=True)
        self._worker.start()
        return True

    def cancel_login(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._login_state != STATE_IDLE:
            self._login_state = STATE_IDLE
            self._status_text = ""
            self.changed.emit()

    def sign_out(self) -> None:
        self.cancel_login()
        self._last_error = ""
        self.store.auth.logout()
        self.changed.emit()

    def update_profile(
        self,
        *,
        nickname: str | None = None,
        avatar_url: str | None = None,
    ) -> AuthAccount:
        updated = self.store.auth.update_profile(nickname=nickname, avatar_url=avatar_url)
        self.changed.emit()
        return updated

    def set_server_url(self, server_url: str) -> str:
        cfg = self.store.set_server_url(server_url)
        self._last_error = ""
        self.changed.emit()
        return cfg.server_url

    def _on_worker_step(self, step: str, _detail: str) -> None:
        if self._closed or self._login_state == STATE_IDLE:
            return
        if step == STEP_STARTING_SERVICE:
            self._login_state = STATE_STARTING
            self._status_text = "正在连接本地登录服务…"
        elif step in {STEP_TICKET_CREATED, STEP_BROWSER_OPENED, STEP_WAITING}:
            self._login_state = STATE_WAITING
            self._status_text = "请在浏览器中完成登录授权…"
        elif step == STEP_COMPLETED:
            self._status_text = "正在保存登录状态…"
        elif step == STEP_FAILED:
            self._login_state = STATE_IDLE
        self.changed.emit()

    def _on_worker_done(self, session: AuthSession) -> None:
        if self._closed:
            return
        self._login_state = STATE_IDLE
        self._status_text = ""
        self._cancel_event = None
        try:
            self.store.auth.set_session(session)
        except Exception as exc:
            message = describe_error(exc)
            self._last_error = message
            self.login_failed.emit(message)
        else:
            self._last_error = ""
        self.changed.emit()

    def _on_worker_error(self, message: str, canceled: bool) -> None:
        if self._closed:
            return
        self._login_state = STATE_IDLE
        self._status_text = ""
        self._cancel_event = None
        if not canceled and message:
            self._last_error = message
            self.login_failed.emit(message)
        self.changed.emit()

    def close(self) -> None:
        self._closed = True
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._watcher is not None:
            try:
                self._watcher.stop()
            except Exception:
                pass
            self._watcher = None
        try:
            self._unsub_auth()
            self._unsub_expired()
        except Exception:
            pass
        self.store.close()
