"""Remote `marketplace.json` plugin registry discovery and installation."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re

from codepulse.plugins.installer import (
    PluginInstallError,
    download_bytes,
    install_from_url,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore

DEFAULT_MARKETPLACE_URL_ENV = "CODEPULSE_PLUGIN_MARKETPLACE_URL"
_VERSION_PART_RE = re.compile(r"\d+")


def parse_version(version: str) -> tuple[int, ...]:
    """Parse semantic/numeric version string (e.g. 'v1.10.2') into a comparable int tuple."""
    nums = tuple(int(part) for part in _VERSION_PART_RE.findall(str(version or "")))
    return nums or (0,)


def is_newer_version(remote: str, local: str) -> bool:
    """Return True when *remote* version is strictly greater than *local* version."""
    r = parse_version(remote)
    l_ver = parse_version(local)
    max_len = max(len(r), len(l_ver))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l_ver + (0,) * (max_len - len(l_ver))
    return r_pad > l_pad


def configured_registry_urls(store: PluginStore | None = None) -> tuple[str, ...]:
    """Return all configured remote marketplace.json URLs (env override + user-saved)."""
    urls: list[str] = []
    env_raw = os.environ.get(DEFAULT_MARKETPLACE_URL_ENV, "").strip()
    if env_raw:
        for item in env_raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in urls:
                urls.append(cleaned)
    active_store = store or PluginStore()
    for url in active_store.list_registries():
        if url not in urls:
            urls.append(url)
    return tuple(urls)


@dataclass(frozen=True)
class MarketplaceEntry:
    """One discoverable plugin item shown in the Marketplace tab."""

    id: str
    name: str
    version: str
    description: str
    category: str = "效率工具"
    author: str = "CodePulse"
    capabilities: tuple[str, ...] = ()
    download_url: str = ""
    registry_name: str = ""


def parse_marketplace_json(data: bytes, *, registry_url: str = "") -> list[MarketplaceEntry]:
    """Parse a remote `marketplace.json` index document."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginInstallError(f"解析市场清单失败：{exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("plugins"), list):
        raise PluginInstallError("市场清单格式无效：需要包含 plugins 数组的 JSON 对象")
    reg_name = str(doc.get("name") or registry_url or "自定义市场").strip()
    entries: list[MarketplaceEntry] = []
    for item in doc["plugins"]:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip().lower()
        name = str(item.get("name") or pid).strip()
        download_url = str(item.get("download_url") or item.get("url") or "").strip()
        if not pid or not download_url:
            continue
        raw_caps = item.get("capabilities") or ()
        caps = tuple(str(c).strip() for c in raw_caps if str(c).strip()) if isinstance(raw_caps, list) else ()
        entries.append(
            MarketplaceEntry(
                id=pid,
                name=name,
                version=str(item.get("version") or "1.0.0").strip(),
                description=str(item.get("description") or "").strip(),
                category=str(item.get("category") or "效率工具").strip() or "效率工具",
                author=str(item.get("author") or "").strip(),
                capabilities=caps,
                download_url=download_url,
                registry_name=reg_name,
            )
        )
    return entries


def fetch_marketplace_index(registry_url: str) -> list[MarketplaceEntry]:
    """Download and parse a remote `marketplace.json` index over safe public HTTP(S)."""
    data = download_bytes(registry_url)
    return parse_marketplace_json(data, registry_url=registry_url)


def fetch_all_registries(
    store: PluginStore | None = None,
) -> tuple[list[MarketplaceEntry], list[tuple[str, str]]]:
    """Fetch every configured remote marketplace registry; isolate per-registry failures."""
    entries: list[MarketplaceEntry] = []
    errors: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for url in configured_registry_urls(store):
        try:
            fetched = fetch_marketplace_index(url)
        except (PluginInstallError, OSError, ValueError) as exc:
            errors.append((url, str(exc)))
            continue
        for entry in fetched:
            if entry.id not in seen_ids:
                entries.append(entry)
                seen_ids.add(entry.id)
    return entries, errors


def install_marketplace_entry(
    entry: MarketplaceEntry,
    store: PluginStore,
    *,
    enable: bool = True,
) -> InstalledPlugin:
    """Install a plugin entry from its remote download URL."""
    if not entry.download_url:
        raise PluginInstallError(f"插件 {entry.id} 缺少下载地址")
    return install_from_url(entry.download_url, store, enable=enable)
