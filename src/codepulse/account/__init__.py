"""账号层：外部浏览器 SSO、加密会话、按身份隔离的用户目录。

对外只暴露这几件事，界面层不需要知道文件格式与协议细节：

* :class:`AccountStore` —— 账号层门面（会话、身份目录、端点配置）
* :class:`AuthManager` —— 会话内存真源、刷新调度、401 兜底
* :class:`ExternalLinkAuthProvider` —— 协议客户端（state → 轮询 → 令牌）
* :func:`activate` —— 把 ``CODEPULSE_HOME`` 指到该身份的数据目录

参考服务端在 :mod:`codepulse.account.server`，用
``python -m codepulse.account.server --write-config`` 起一台本机的对端。
"""
from .manager import AuthManager, describe_error
from .protocol import (
    AuthConfig, ExternalLinkAuthProvider, ERROR_TEXT, error_text, load_device_nonce,
)
from .session import (
    AuthAccount, AuthError, AuthSession, AuthTokens, BrowserOpenError, SignCanceled,
    SignError, SignIpLimitError, SignLicenseError, SignTimeout, UnauthorizedError,
    UnreachableError, LocalServiceUnavailableError, masked_phone,
)
from .store import (
    AccountStore, activate, account_home, deactivate, describe, migrate_legacy,
    refresh_default_paths, seed_guest_config, seed_model_config, signed_in_at,
)
from .storage import FileSessionStorage, SessionWatcher, StorageError, StaleRevision

__all__ = [
    "AccountStore", "AuthManager", "AuthConfig", "ExternalLinkAuthProvider",
    "AuthAccount", "AuthSession", "AuthTokens", "AuthError", "BrowserOpenError",
    "SignCanceled", "SignError", "SignIpLimitError", "SignLicenseError", "SignTimeout",
    "UnauthorizedError", "UnreachableError", "LocalServiceUnavailableError", "StorageError", "StaleRevision",
    "FileSessionStorage", "SessionWatcher", "masked_phone", "describe", "describe_error",
    "error_text", "ERROR_TEXT", "load_device_nonce", "activate", "account_home",
    "deactivate", "migrate_legacy", "refresh_default_paths", "seed_guest_config",
    "seed_model_config", "signed_in_at",
]
