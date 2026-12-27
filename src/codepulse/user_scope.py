"""Canonical request/task identity scope for multi-user isolation.

When no :class:`UserScope` is bound (``current_user_scope() is None``), CodePulse
operates in backwards-compatible single-OS-account local workbench mode. When a
scope is bound (multi-user Web server, scoped automation run, or explicit user
API calls), storage, memory, sessions, caches, terminals, turn hub keys, and
browser profiles partition strictly by ``(tenant_id, user_id)``.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import re

VALID_ROLES = frozenset({"user", "admin"})
DEFAULT_TENANT_ID = "default"
_SAFE_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def normalize_tenant_id(value: str | None) -> str:
    raw = str(value or DEFAULT_TENANT_ID).strip()
    if not raw or ".." in raw or not _SAFE_SCOPE_ID_RE.match(raw):
        raise ValueError("无效的 tenant_id")
    return raw


def normalize_user_id(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw or ".." in raw or not _SAFE_SCOPE_ID_RE.match(raw):
        raise ValueError("无效的 user_id")
    return raw


def normalize_role(value: str | None) -> str:
    raw = str(value or "user").strip().lower()
    if raw not in VALID_ROLES:
        raise ValueError(f"无效的角色：{raw}")
    return raw


def scope_hash(tenant_id: str, user_id: str, *, length: int = 24) -> str:
    """Return a deterministic filesystem-safe digest for ``(tenant_id, user_id)``."""
    tid = normalize_tenant_id(tenant_id)
    uid = normalize_user_id(user_id)
    payload = f"{tid}\0{uid}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:length]


@dataclass(frozen=True)
class UserScope:
    """Authenticated user identity and role bound to a request or background job."""

    user_id: str
    tenant_id: str = DEFAULT_TENANT_ID
    role: str = "user"
    username: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", normalize_user_id(self.user_id))
        object.__setattr__(self, "tenant_id", normalize_tenant_id(self.tenant_id))
        object.__setattr__(self, "role", normalize_role(self.role))

    @property
    def key(self) -> tuple[str, str]:
        return (self.tenant_id, self.user_id)

    @property
    def digest(self) -> str:
        return scope_hash(self.tenant_id, self.user_id)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @classmethod
    def from_account(cls, account: object) -> UserScope:
        if isinstance(account, dict):
            uid = str(account.get("uid") or account.get("id") or "")
            tenant_id = str(account.get("tenant_id") or DEFAULT_TENANT_ID)
            role = str(account.get("role") or "user")
            username = str(account.get("username") or "")
        else:
            uid = str(getattr(account, "uid", "") or getattr(account, "id", "") or "")
            tenant_id = str(getattr(account, "tenant_id", "") or DEFAULT_TENANT_ID)
            role = str(getattr(account, "role", "") or "user")
            username = str(getattr(account, "username", "") or "")
        return cls(user_id=uid, tenant_id=tenant_id, role=role, username=username)


_CURRENT_USER_SCOPE: ContextVar[UserScope | None] = ContextVar("codepulse_user_scope", default=None)


def current_user_scope() -> UserScope | None:
    return _CURRENT_USER_SCOPE.get()


@contextmanager
def bind_user_scope(scope: UserScope | None) -> Iterator[None]:
    """Bind *scope* to the current context (async task / thread copy) and restore on exit."""
    token = _CURRENT_USER_SCOPE.set(scope)
    try:
        yield
    finally:
        _CURRENT_USER_SCOPE.reset(token)


def resolve_user_key(
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> tuple[str, str]:
    """Resolve ``(tenant_id, user_id)`` from explicit args or the active ContextVar."""
    if user_id is not None and str(user_id).strip():
        return (normalize_tenant_id(tenant_id), normalize_user_id(user_id))
    active = _CURRENT_USER_SCOPE.get()
    if active is not None:
        return active.key
    return ("", "")


def is_admin(scope: UserScope | None = None) -> bool:
    eff = _CURRENT_USER_SCOPE.get() if scope is None else scope
    return bool(eff is not None and eff.role == "admin")
