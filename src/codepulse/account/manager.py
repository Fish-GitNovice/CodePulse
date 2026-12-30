"""Thread-safe session lifecycle manager with background token refresh."""

from __future__ import annotations

import random
import threading
import time
from typing import Callable

from .protocol import BrowserAuthClient
from .session import (
    MIN_REFRESH_DELAY_SECONDS,
    REFRESH_FALLBACK_SECONDS,
    REFRESH_JITTER_SECONDS,
    REFRESH_LEAD_SECONDS,
    AuthAccount,
    AuthSession,
    UnauthorizedError,
    UnreachableError,
)
from .storage import FileSessionStorage


class AuthManager:
    """Coordinates session caching, encrypted persistence, refresh, and listeners."""

    def __init__(
        self,
        storage: FileSessionStorage,
        client: BrowserAuthClient,
        *,
        clock: Callable[[], float] = time.time,
        auto_refresh: bool = True,
    ):
        self.storage = storage
        self.client = client
        self._clock = clock
        self._auto_refresh = auto_refresh
        self._lock = threading.RLock()
        self._session: AuthSession | None = None
        self._loaded = False
        self._closed = False
        self._listeners: list[Callable[[AuthSession | None], None]] = []
        self._expired_listeners: list[Callable[[], None]] = []
        self._timer: threading.Timer | None = None

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._session = self.storage.load()
            self._loaded = True
            if self._session is not None and self._auto_refresh:
                self._schedule_refresh_locked(self._session)

    def session(self) -> AuthSession | None:
        with self._lock:
            self._ensure_loaded()
            return self._session

    def reload(self) -> AuthSession | None:
        with self._lock:
            self._session = self.storage.load()
            self._loaded = True
            session = self._session
            if session is not None and self._auto_refresh:
                self._schedule_refresh_locked(session)
            else:
                self._cancel_timer_locked()
            listeners = list(self._listeners)
        self._emit(listeners, session)
        return session

    def set_session(self, session: AuthSession) -> AuthSession:
        self._commit_session(session)
        return session

    def clear_session(self, *, notify_expired: bool = False) -> None:
        self._commit_session(None, notify_expired=notify_expired)

    def _commit_session(
        self, session: AuthSession | None, *, expected: AuthSession | None = None,
        notify_expired: bool = False, forget: bool = False,
    ) -> AuthSession | None:
        with self._lock:
            if expected is not None:
                if self._closed or self._session != expected:
                    return self._session
                applied, session = self.storage.replace_if_current(expected, session, forget=forget)
                notify_expired = notify_expired and applied
            elif session is None:
                self.storage.clear()
            else:
                self.storage.save(session)
            self._session = session
            self._loaded = True
            if session is not None and self._auto_refresh:
                self._schedule_refresh_locked(session)
            else:
                self._cancel_timer_locked()
            listeners = list(self._listeners)
            expired_listeners = list(self._expired_listeners) if notify_expired else []
        self._emit(listeners, session)
        for cb in expired_listeners:
            try:
                cb()
            except Exception:
                pass
        return session

    def logout(self) -> None:
        with self._lock:
            self._ensure_loaded()
            current = self._session
        if current is not None:
            self._commit_session(None, expected=current, forget=True)
            self.client.logout(current.tokens.access_token, current.tokens.refresh_token)

    def refresh_now(self) -> AuthSession | None:
        with self._lock:
            self._ensure_loaded()
            current = self._session
        if current is None or not current.tokens.refresh_token:
            return current
        try:
            refreshed = self.client.refresh(current.tokens.refresh_token)
        except UnauthorizedError:
            return self._commit_session(None, expected=current, notify_expired=True)
        except UnreachableError:
            with self._lock:
                if not self._closed and self._auto_refresh and self._session == current:
                    self._schedule_refresh_locked(current, retry=True)
            return current
        return self._commit_session(refreshed, expected=current)

    def update_profile(
        self,
        *,
        nickname: str | None = None,
        avatar_url: str | None = None,
    ) -> AuthAccount:
        current = self.session()
        if current is None:
            raise UnauthorizedError("当前未登录")
        try:
            updated = self.client.update_profile(
                current.tokens.access_token,
                nickname=nickname,
                avatar_url=avatar_url,
            )
        except UnauthorizedError:
            refreshed = self.refresh_now()
            if refreshed is None or refreshed.account.uid != current.account.uid or refreshed.server_url != current.server_url:
                raise
            updated = self.client.update_profile(
                refreshed.tokens.access_token,
                nickname=nickname,
                avatar_url=avatar_url,
            )
            current = refreshed
        # A concurrent token rotation is independent of a profile edit. Rebase
        # only if identity and profile still match the original request.
        for _ in range(3):
            stored = self._commit_session(current.with_account(updated), expected=current)
            if stored is None or stored.server_url != current.server_url or stored.account.uid != current.account.uid:
                raise UnauthorizedError("账号已切换，请重新查看当前资料")
            if stored.account == updated:
                return updated
            if stored.account != current.account or stored == current:
                break
            current = stored
        raise RuntimeError("账号资料已变化，请刷新后确认更新结果")

    def sync_profile(self) -> AuthAccount | None:
        current = self.session()
        if current is None:
            return None
        try:
            fresh = self.client.fetch_me(current.tokens.access_token)
        except UnauthorizedError:
            refreshed = self.refresh_now()
            return refreshed.account if refreshed is not None else None
        except UnreachableError:
            return current.account
        if fresh != current.account:
            self._commit_session(current.with_account(fresh), expected=current)
        return fresh

    def add_listener(self, callback: Callable[[AuthSession | None], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._listeners.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    def on_expired(self, callback: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._expired_listeners.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._expired_listeners.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    def update_client(self, client: BrowserAuthClient) -> None:
        with self._lock:
            self.client = client

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel_timer_locked()
            self._listeners.clear()
            self._expired_listeners.clear()

    def _emit(self, listeners: list[Callable[[AuthSession | None], None]], session: AuthSession | None) -> None:
        for cb in listeners:
            try:
                cb(session)
            except Exception:
                pass

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule_refresh_locked(self, session: AuthSession, *, retry: bool = False) -> None:
        self._cancel_timer_locked()
        if self._closed or not session.tokens.refresh_token or not session.tokens.expires_at:
            return
        if retry:
            delay = max(MIN_REFRESH_DELAY_SECONDS, REFRESH_FALLBACK_SECONDS) + random.uniform(0, REFRESH_JITTER_SECONDS * 0.25)
        else:
            remaining = session.tokens.expires_at - self._clock()
            ttl = (
                session.tokens.expires_at - session.tokens.issued_at
                if session.tokens.issued_at > 0 and session.tokens.expires_at > session.tokens.issued_at
                else 0.0
            )
            lead: float = float(REFRESH_LEAD_SECONDS)
            if 0.0 < ttl <= REFRESH_LEAD_SECONDS:
                lead = max(MIN_REFRESH_DELAY_SECONDS, ttl * 0.15)
            if remaining > lead:
                delay = remaining - lead + random.uniform(0, min(REFRESH_JITTER_SECONDS, lead * 0.25))
            else:
                delay = max(MIN_REFRESH_DELAY_SECONDS, REFRESH_FALLBACK_SECONDS)
        timer = threading.Timer(delay, self._background_refresh)
        timer.daemon = True
        timer.name = "codepulse-auth-refresh"
        self._timer = timer
        timer.start()

    def _background_refresh(self) -> None:
        with self._lock:
            if self._closed:
                return
            current = self._session
        try:
            self.refresh_now()
        except Exception:
            with self._lock:
                if not self._closed and self._auto_refresh and self._session is not None and self._session == current:
                    self._schedule_refresh_locked(self._session, retry=True)
