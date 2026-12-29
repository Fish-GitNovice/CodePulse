"""High-level AccountStore facade rooted at ``~/.codepulse/account/``.

Design choice (mature desktop app model):
- Never mutates ``os.environ["CODEPULSE_HOME"]``.
- Never moves or hides existing root conversations when signing in/out.
- Machine-level model keys, themes, and shortcuts stay shared; account
  identity, encrypted tokens, profile, and endpoint config live cleanly
  under ``<home>/account/``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .. import userdirs
from .local_runner import ensure_local_service
from .manager import AuthManager
from .protocol import BrowserAuthClient
from .session import (
    AuthAccount,
    AuthConfig,
    AuthSession,
    normalize_server_url,
)
from .storage import FileSessionStorage


class AccountStore:
    """Owns the account config, encrypted session storage, and AuthManager."""

    def __init__(
        self,
        *,
        account_dir: Path | None = None,
        client: BrowserAuthClient | None = None,
        auto_refresh: bool = True,
    ):
        self.account_dir = (
            Path(account_dir).expanduser()
            if account_dir is not None
            else userdirs.home() / "account"
        )
        self.storage = FileSessionStorage(self.account_dir)
        self._custom_client = client
        self._auto_refresh = auto_refresh
        self._config: AuthConfig | None = None
        self._manager: AuthManager | None = None

    @property
    def config(self) -> AuthConfig:
        if self._config is None:
            self._config = AuthConfig.load(self.account_dir)
        return self._config

    @property
    def auth(self) -> AuthManager:
        if self._manager is None:
            client = self._custom_client or BrowserAuthClient(self.config)
            self._manager = AuthManager(
                self.storage,
                client,
                auto_refresh=self._auto_refresh,
            )
        return self._manager

    @property
    def last_storage_error(self) -> Any:
        return self.storage.last_error

    def session(self) -> AuthSession | None:
        return self.auth.session()

    def current(self) -> AuthAccount | None:
        session = self.session()
        return session.account if session is not None else None

    def list_accounts(self) -> list[AuthSession]:
        """Every remembered signed-in account, newest first."""
        return self.storage.load_accounts()

    def switch_account(self, uid: str) -> AuthSession | None:
        """Activate a remembered account without a new browser sign-in."""
        target = str(uid or "").strip()
        if not target:
            return None
        active = self.session()
        if active is not None and active.account.uid == target:
            return active
        session = self.storage.switch_to(target)
        if session is None:
            return None
        self.auth.set_session(session)
        return session

    def forget_account(self, uid: str) -> None:
        """Drop a remembered account (used when signing out)."""
        target = str(uid or "").strip()
        if target:
            self.storage.remove_account(target)

    def encryption_label(self) -> str:
        return self.storage.encryption_label()

    def set_server_url(self, server_url: str) -> AuthConfig:
        normalized = normalize_server_url(server_url)
        updated = AuthConfig(
            server_url=normalized,
            poll_interval=self.config.poll_interval,
            poll_timeout=self.config.poll_timeout,
            http_timeout=self.config.http_timeout,
            auto_start_local=self.config.auto_start_local,
        )
        updated.save(self.account_dir)
        self._config = updated
        if self._custom_client is None and self._manager is not None:
            self._manager.update_client(BrowserAuthClient(updated))
        return updated

    def ensure_service(self) -> None:
        if self._custom_client is not None:
            return
        ensure_local_service(self.config, self.account_dir)

    def watch(self, callback: Callable[[], None]) -> Any:
        return self.storage.watcher(callback).start()

    def close(self) -> None:
        if self._manager is not None:
            self._manager.close()
