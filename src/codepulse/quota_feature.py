"""Process-wide feature flag for the optional provider-quota plugin.

This module intentionally depends only on the Python standard library and
``codepulse.userdirs`` so that LLM providers and settings startup code can
check whether the plugin is enabled without importing ``provider_quota`` or
``provider_quota_cookie``.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

_LOCK = threading.Lock()
_ENABLED = False
_SCNET_CALLS: dict[str, float] = {}

# Literal filenames matching provider_quota._QUOTA_CONFIG_FILE and
# provider_quota_cookie._VAULT_DIR_NAME / _COOKIES_FILE_NAME /
# quota_browser_profiles so legacy data detection never imports heavy modules.
_QUOTA_CONFIG_FILE = "provider_quotas.json"
_VAULT_DIR_NAME = "quota_vault"
_COOKIES_FILE_NAME = "quota_cookies.v1.json"
_BROWSER_PROFILES_DIR_NAME = "quota_browser_profiles"


def is_enabled() -> bool:
    with _LOCK:
        return _ENABLED


def set_enabled(enabled: bool) -> None:
    global _ENABLED
    with _LOCK:
        _ENABLED = bool(enabled)
        if not _ENABLED:
            _SCNET_CALLS.clear()


def note_scnet_call(provider_id: str) -> None:
    """Coalesce calls by connection. Never do I/O or touch Qt on the inference thread."""
    with _LOCK:
        if _ENABLED and provider_id:
            _SCNET_CALLS[provider_id] = time.monotonic()


def take_scnet_call(provider_id: str) -> float | None:
    with _LOCK:
        return _SCNET_CALLS.pop(provider_id, None)


def reset_for_tests(enabled: bool = False) -> None:
    set_enabled(enabled)


def has_legacy_quota_data() -> bool:
    """Detect existing quota assets so upgrading users keep the feature enabled."""
    from . import userdirs

    try:
        settings_file = userdirs.path(_QUOTA_CONFIG_FILE)
        if settings_file.is_file():
            data = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (data.get("budgets") or data.get("customEndpoints")):
                return True
    except (OSError, ValueError, TypeError):
        pass
    try:
        cookies = userdirs.path(_VAULT_DIR_NAME) / _COOKIES_FILE_NAME
        if cookies.is_file():
            data = json.loads(cookies.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return True
    except (OSError, ValueError, TypeError):
        pass
    try:
        profiles = userdirs.path(_BROWSER_PROFILES_DIR_NAME)
        if profiles.is_dir() and any(p.is_dir() for p in profiles.iterdir()):
            return True
    except OSError:
        pass
    return False


def record_stream_headers_if_enabled(stream: Any, *keys: str, include_host: bool = True) -> None:
    """Called by LLM providers; imports quota code only when the plugin is on."""
    if not is_enabled():
        return
    from .provider_quota import record_stream_response_headers

    record_stream_response_headers(stream, *keys, include_host=include_host)


def record_stream_completed_if_enabled(host: str, provider_id: str) -> None:
    """Notify optional quota adapters after a completed stream without coupling llm/."""
    if not is_enabled() or not provider_id:
        return
    if host.lower() == "api.scnet.cn":
        note_scnet_call(provider_id)
