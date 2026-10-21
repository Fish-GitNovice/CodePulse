"""Explicit model discovery for the settings editor; never sends a generation."""
from __future__ import annotations

from ..config import ProviderConfig


def list_provider_models(cfg: ProviderConfig) -> list[str]:
    if cfg.protocol == "anthropic":
        from anthropic import Anthropic as Client
    else:
        from openai import OpenAI as Client
    options = dict(api_key=cfg.api_key, timeout=15.0, max_retries=0)
    if cfg.base_url:
        options["base_url"] = cfg.base_url
    if cfg.headers:
        options["default_headers"] = cfg.headers
    with Client(**options) as client:
        # Both SDKs iterate pages automatically. Bound unusually large catalogs.
        result = set()
        for model in client.models.list():
            if model.id:
                result.add(str(model.id))
            if len(result) >= 2000:
                break
    return sorted(result, key=str.casefold)
