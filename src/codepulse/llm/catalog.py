"""Explicit model discovery for the settings editor; never sends a generation."""
from __future__ import annotations

from typing import Any

from ..config import ProviderConfig
from . import disable_redirects


def list_provider_models(cfg: ProviderConfig) -> list[str]:
    options: dict[str, Any] = dict(api_key=cfg.api_key, timeout=15.0, max_retries=0)
    if cfg.base_url:
        options["base_url"] = cfg.base_url
    if cfg.headers:
        options["default_headers"] = cfg.headers
    if cfg.protocol == "anthropic":
        from anthropic import Anthropic
        client_ctx: Any = disable_redirects(Anthropic(**options))
    else:
        from openai import OpenAI
        client_ctx = disable_redirects(OpenAI(**options))
    with client_ctx as client:
        # Both SDKs iterate pages automatically. Bound unusually large catalogs.
        result: set[str] = set()
        for model in client.models.list():
            if model.id:
                result.add(str(model.id))
            if len(result) >= 2000:
                break
    return sorted(result, key=str.casefold)
