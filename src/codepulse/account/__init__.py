"""CodePulse account system (PKCE browser SSO + DPAPI/AES-256-GCM storage)."""

from .manager import AuthManager
from .protocol import BrowserAuthClient, generate_pkce
from .session import (
    DEFAULT_SERVER_URL,
    AuthAccount,
    AuthConfig,
    AuthError,
    AuthSession,
    AuthTokens,
    BrowserOpenError,
    KeyMismatchError,
    LocalServiceUnavailableError,
    SignCanceled,
    SignError,
    SignTimeout,
    UnauthorizedError,
    UnreachableError,
    describe_error,
    is_loopback_url,
    normalize_server_url,
)
from .storage import FileSessionStorage
from .store import AccountStore

__all__ = [
    "AccountStore",
    "AuthAccount",
    "AuthConfig",
    "AuthError",
    "AuthManager",
    "AuthSession",
    "AuthTokens",
    "BrowserAuthClient",
    "BrowserOpenError",
    "DEFAULT_SERVER_URL",
    "FileSessionStorage",
    "KeyMismatchError",
    "LocalServiceUnavailableError",
    "SignCanceled",
    "SignError",
    "SignTimeout",
    "UnauthorizedError",
    "UnreachableError",
    "describe_error",
    "generate_pkce",
    "is_loopback_url",
    "normalize_server_url",
]
