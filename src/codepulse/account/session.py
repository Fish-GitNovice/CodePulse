"""Data models, config, and errors for the CodePulse account system.

This module has no network, disk-crypto, or Qt dependencies so every layer
(protocol, storage, server client, desktop UI) shares one clean contract.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..mutations import atomic_write, file_lock

DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
CONFIG_FILENAME = "auth.json"

# Refresh tokens proactively when within 1 day of expiry (fallback 5 min).
REFRESH_LEAD_SECONDS = 86_400
REFRESH_FALLBACK_SECONDS = 300
REFRESH_JITTER_SECONDS = 120
MIN_REFRESH_DELAY_SECONDS = 15


# ── Errors ──────────────────────────────────────────────────────────────
class AuthError(RuntimeError):
    """Base error for authentication and profile operations."""

    kind = "unknown"

    def __init__(self, message: str = "", *, status: int | None = None):
        super().__init__(message or self.kind)
        self.status = status


class SignError(AuthError):
    """Server explicitly rejected the sign-in or profile request."""

    kind = "server"


class SignCanceled(AuthError):
    """User canceled an in-flight sign-in flow."""

    kind = "canceled"


class SignTimeout(AuthError):
    """Browser sign-in ticket expired before approval."""

    kind = "timeout"


class UnauthorizedError(AuthError):
    """Access or refresh token is invalid or revoked."""

    kind = "unauthorized"


class UnreachableError(AuthError):
    """Auth server could not be reached."""

    kind = "unreachable"


class LocalServiceUnavailableError(UnreachableError):
    """Local loopback auth server failed to start or respond."""

    kind = "local_unavailable"


class BrowserOpenError(AuthError):
    """System browser could not be opened for authorization."""

    kind = "browser"


class KeyMismatchError(AuthError):
    """Local encryption key changed or cannot decrypt the saved session."""

    kind = "key_mismatch"


def describe_error(exc: BaseException) -> str:
    """Return a concise, user-facing Chinese error message."""
    if isinstance(exc, SignCanceled):
        return "已取消登录"
    if isinstance(exc, SignTimeout):
        return "浏览器授权已超时，请重试"
    if isinstance(exc, BrowserOpenError):
        return "无法打开系统浏览器，请手动访问授权地址"
    if isinstance(exc, LocalServiceUnavailableError):
        return str(exc) or "本地登录服务未能启动，请稍后重试"
    if isinstance(exc, UnreachableError):
        return "无法连接到登录服务，请检查网络或服务地址"
    if isinstance(exc, UnauthorizedError):
        return "登录状态已失效，请重新登录"
    if isinstance(exc, KeyMismatchError):
        return "本地加密密钥已变更，请重新登录"
    message = str(exc).strip()
    return message or "登录失败，请稍后重试"


def is_loopback_url(url: str) -> bool:
    """Return True if *url* points to localhost / loopback."""
    try:
        host = (urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def normalize_server_url(url: str) -> str:
    """Validate and normalize an auth service base URL."""
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_SERVER_URL
    from ..http_redirects import http_origin

    scheme, _, _ = http_origin(raw)
    parsed = urlsplit(raw)
    if parsed.query or parsed.fragment:
        raise ValueError("账号服务地址不能包含查询参数或片段")
    if scheme != "https" and not is_loopback_url(raw):
        raise ValueError("远程账号服务必须使用 HTTPS")
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


# ── Config ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AuthConfig:
    """Client endpoint configuration loaded from ``<account>/auth.json``."""

    server_url: str = DEFAULT_SERVER_URL
    poll_interval: float = 1.0
    poll_timeout: float = 300.0
    http_timeout: float = 15.0
    auto_start_local: bool = True

    @property
    def is_local(self) -> bool:
        return is_loopback_url(self.server_url)

    @classmethod
    def load(cls, account_dir: Path) -> "AuthConfig":
        path = account_dir / CONFIG_FILENAME
        raw: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, json.JSONDecodeError):
                raw = {}
        env_url = os.environ.get("CODEPULSE_AUTH_URL", "").strip()
        url_value = env_url or raw.get("server_url") or DEFAULT_SERVER_URL
        try:
            server_url = normalize_server_url(str(url_value))
        except ValueError:
            server_url = DEFAULT_SERVER_URL
        return cls(
            server_url=server_url,
            poll_interval=max(0.2, float(raw.get("poll_interval", 1.0))),
            poll_timeout=max(10.0, float(raw.get("poll_timeout", 300.0))),
            http_timeout=max(3.0, float(raw.get("http_timeout", 15.0))),
            auto_start_local=bool(raw.get("auto_start_local", True)),
        )

    def save(self, account_dir: Path) -> Path:
        account_dir.mkdir(parents=True, exist_ok=True)
        path = account_dir / CONFIG_FILENAME
        payload = {
            "server_url": normalize_server_url(self.server_url),
            "poll_interval": self.poll_interval,
            "poll_timeout": self.poll_timeout,
            "http_timeout": self.http_timeout,
            "auto_start_local": self.auto_start_local,
        }
        with file_lock(path):
            atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2), mode=0o600)
        return path


# ── Entities ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AuthAccount:
    """Public profile of an authenticated user."""

    uid: str
    username: str
    nickname: str = ""
    email: str = ""
    avatar_url: str = ""
    role: str = "user"
    tenant_id: str = "default"

    @property
    def display_name(self) -> str:
        return (self.nickname or self.username or self.email or "已登录用户").strip()

    @property
    def initials(self) -> str:
        text = self.display_name
        return text[:1].upper() if text else "?"

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "username": self.username,
            "nickname": self.nickname,
            "email": self.email,
            "avatar_url": self.avatar_url,
            "role": self.role,
            "tenant_id": self.tenant_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuthAccount":
        uid = str(data.get("uid") or data.get("id") or "").strip()
        username = str(data.get("username") or "").strip()
        if not uid:
            raise ValueError("account payload missing uid")
        raw_role = str(data.get("role") or "user").strip().lower()
        role = raw_role if raw_role in {"user", "admin"} else "user"
        tenant_id = str(data.get("tenant_id") or "default").strip() or "default"
        return cls(
            uid=uid,
            username=username or uid,
            nickname=str(data.get("nickname") or "").strip(),
            email=str(data.get("email") or "").strip(),
            avatar_url=str(data.get("avatar_url") or "").strip(),
            role=role,
            tenant_id=tenant_id,
        )


@dataclass(frozen=True)
class AuthTokens:
    """Opaque bearer access token and rotating refresh token."""

    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    issued_at: float = field(default_factory=time.time)

    def has_usable_token(self) -> bool:
        return bool(self.access_token.strip())

    def is_expired(self, now: float | None = None) -> bool:
        if not self.expires_at:
            return False
        current = time.time() if now is None else now
        return current >= self.expires_at

    def needs_refresh(self, now: float | None = None, lead_seconds: float = REFRESH_LEAD_SECONDS) -> bool:
        if not self.refresh_token or not self.expires_at:
            return False
        current = time.time() if now is None else now
        return (self.expires_at - current) <= lead_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": float(self.expires_at or 0.0),
            "issued_at": float(self.issued_at or 0.0),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuthTokens":
        access = str(data.get("access_token") or "").strip()
        if not access:
            raise ValueError("token payload missing access_token")
        return cls(
            access_token=access,
            refresh_token=str(data.get("refresh_token") or "").strip(),
            expires_at=float(data.get("expires_at") or 0.0),
            issued_at=float(data.get("issued_at") or 0.0),
        )


@dataclass(frozen=True)
class AuthSession:
    """Active authenticated session persisted in encrypted local storage."""

    account: AuthAccount
    tokens: AuthTokens
    server_url: str = DEFAULT_SERVER_URL
    updated_at: float = field(default_factory=time.time)

    def with_account(self, account: AuthAccount) -> "AuthSession":
        return replace(self, account=account, updated_at=time.time())

    def with_tokens(self, tokens: AuthTokens, account: AuthAccount | None = None) -> "AuthSession":
        return replace(
            self,
            account=account if account is not None else self.account,
            tokens=tokens,
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_url": self.server_url,
            "updated_at": float(self.updated_at or 0.0),
            "account": self.account.to_dict(),
            "tokens": self.tokens.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuthSession":
        account = AuthAccount.from_dict(dict(data.get("account") or {}))
        tokens = AuthTokens.from_dict(dict(data.get("tokens") or {}))
        return cls(
            account=account,
            tokens=tokens,
            server_url=str(data.get("server_url") or DEFAULT_SERVER_URL).rstrip("/"),
            updated_at=float(data.get("updated_at") or 0.0),
        )
