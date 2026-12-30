"""Remember a concrete connection/model instead of its changing list position."""
from __future__ import annotations

import json

from codepulse.model_identity import model_index as model_index, model_key as model_key

DISABLED_PROVIDERS_SETTINGS_KEY = "providers/disabled_ids_json"


def provider_group_id(provider) -> str:
    """Stable provider group identifier shared by settings UI and runtime filtering."""
    return str(getattr(provider, "connection_id", "") or getattr(provider, "name", "") or "provider")


def load_disabled_provider_ids(settings) -> set[str]:
    """Load the set of disabled provider group IDs from QSettings."""
    if settings is None:
        return set()
    try:
        raw = settings.value(DISABLED_PROVIDERS_SETTINGS_KEY, "")
        if isinstance(raw, str) and raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(item).strip() for item in parsed if str(item).strip()}
    except Exception:
        pass
    return set()


def save_disabled_provider_ids(settings, disabled: set[str]) -> None:
    """Persist disabled provider group IDs into QSettings."""
    if settings is None:
        return
    try:
        cleaned = sorted({str(item).strip() for item in disabled if str(item).strip()})
        settings.setValue(DISABLED_PROVIDERS_SETTINGS_KEY, json.dumps(cleaned, ensure_ascii=False))
        settings.sync()
    except Exception:
        pass


def filter_enabled_providers(providers, settings) -> list:
    """Return only providers whose group is not disabled in QSettings."""
    items = [p for p in providers or () if not getattr(p, "untrusted", False)]
    disabled = load_disabled_provider_ids(settings)
    if not disabled:
        return items
    return [item for item in items if provider_group_id(item) not in disabled]
