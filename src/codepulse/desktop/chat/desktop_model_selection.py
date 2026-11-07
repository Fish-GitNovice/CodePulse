"""Remember a concrete connection/model instead of its changing list position."""
from __future__ import annotations

import hashlib
import json


def model_key(provider) -> str:
    """Stable across sorting, display-name edits, and credential rotation.

    Hash the endpoint as well: a URL can contain credentials. No API keys,
    headers, or raw connection URLs are copied into the preference profile.
    """
    identity = [
        getattr(provider, 'connection_id', '') or getattr(provider, 'name', ''),
        getattr(provider, 'protocol', 'openai-compat'),
        str(getattr(provider, 'base_url', None) or '').rstrip('/'),
        provider.model,
    ]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode('utf-8')).hexdigest()


def model_index(providers, preferences) -> int:
    if preferences.provider_key:
        # A temporary workspace may not offer the preferred model. Keep its
        # identity intact so returning to the original catalogue restores it.
        return next((index for index, item in enumerate(providers)
                     if model_key(item) == preferences.provider_key), 0)
    return min(max(preferences.provider_index, 0), max(0, len(providers)-1))
