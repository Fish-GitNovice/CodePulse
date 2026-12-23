"""Remote `marketplace.json` plugin registry discovery and installation."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from codepulse import userdirs
from codepulse.plugins.installer import (
    PluginInstallError,
    download_bytes,
    inspect_archive_bytes,
    install_from_bytes,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore
from .integrity import require_https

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
    registry_url: str = ""
    sha256: str = ""
    signature_ed25519: str = ""
    _verified: _VerifiedEntry | None = field(default=None, compare=False, repr=False)

    @property
    def registry_verified(self) -> bool:
        return self._verified is not None and self._verified.original == self


@dataclass(frozen=True)
class _VerifiedEntry:
    """Bind verified metadata to the local key without retaining the entire index."""

    original: MarketplaceEntry
    public_key: str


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
        require_https(download_url)
        digest = str(item.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise PluginInstallError(f"市场未提供插件 {pid} 的有效 SHA-256")
        if not str(item.get("version") or "").strip():
            raise PluginInstallError(f"市场未提供插件 {pid} 的版本")
        raw_caps = item.get("capabilities") or ()
        caps = tuple(str(c).strip() for c in raw_caps if str(c).strip()) if isinstance(raw_caps, list) else ()
        entries.append(
            MarketplaceEntry(
                id=pid,
                name=name,
                version=str(item["version"]).strip(),
                description=str(item.get("description") or "").strip(),
                category=str(item.get("category") or "效率工具").strip() or "效率工具",
                author=str(item.get("author") or "").strip(),
                capabilities=caps,
                download_url=download_url,
                registry_name=reg_name,
                registry_url=registry_url,
                sha256=digest,
                signature_ed25519=str(item.get("signature_ed25519") or "").strip(),
            )
        )
    return entries


def _local_keys(filename: str) -> dict[str, str]:
    try:
        keys = json.loads(userdirs.path(filename).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise PluginInstallError(f"无法读取市场公钥配置 {filename}") from exc
    if not isinstance(keys, dict) or any(
        not name or name != name.strip() or not isinstance(key, str) or not key for name, key in keys.items()
    ):
        raise PluginInstallError(f"市场公钥配置 {filename} 格式无效")
    return keys


def _verify_signature(public_key: str, signature: str | bytes, data: bytes, subject: str) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), data)
    except (InvalidSignature, ValueError) as exc:
        raise PluginInstallError(f"{subject} 的 Ed25519 签名验证失败") from exc


def _index_key(registry_url: str) -> str | None:
    keys = _local_keys("marketplace-index-keys.json")
    for url in keys:
        require_https(url)
    return keys.get(registry_url)


def fetch_marketplace_index(registry_url: str) -> list[MarketplaceEntry]:
    """Verify an optional locally pinned detached signature over the unparsed index."""
    registry_url = require_https(registry_url)
    key = _index_key(registry_url)
    data = download_bytes(registry_url)
    if key:
        parts = urlsplit(registry_url)
        signature_url = parts._replace(path=(parts.path or "/") + ".sig", fragment="").geturl()
        signature = download_bytes(signature_url, max_bytes=1024)
        _verify_signature(key, signature.strip(), data, "市场清单")
    entries = parse_marketplace_json(data, registry_url=registry_url)
    return [replace(entry, _verified=_VerifiedEntry(entry, key)) for entry in entries] if key else entries


def check_marketplace_entry(entry: MarketplaceEntry) -> None:
    require_https(entry.download_url)
    key = _index_key(require_https(entry.registry_url)) if entry.registry_url else None
    if key is None and entry._verified is None:
        return
    if entry._verified is None or entry._verified.public_key != key or not entry.registry_verified:
        raise PluginInstallError("市场清单或可信公钥已变更，请刷新市场后重新确认")


def fetch_all_registries(
    store: PluginStore | None = None,
) -> tuple[list[MarketplaceEntry], list[tuple[str, str]]]:
    """Fetch every configured remote marketplace registry; isolate per-registry failures."""
    entries: list[MarketplaceEntry] = []
    errors: list[tuple[str, str]] = []
    sources: dict[str, str] = {}
    conflicts: set[str] = set()
    for url in configured_registry_urls(store):
        try:
            fetched = fetch_marketplace_index(url)
        except (PluginInstallError, OSError, ValueError) as exc:
            errors.append((url, str(exc)))
            continue
        for entry in fetched:
            if entry.id in sources:
                conflicts.add(entry.id)
                errors.append((url, f"插件 ID 冲突：{entry.id}，已暂时隐藏，另一来源为 {sources[entry.id]}"))
                continue
            entries.append(entry)
            sources[entry.id] = url
    return [item for item in entries if item.id not in conflicts], errors


def _verify_publisher(entry: MarketplaceEntry, data: bytes) -> bool:
    """Use only local per-plugin public keys. A signed package cannot supply its own key."""
    keys = _local_keys("marketplace-keys.json")
    if any(name != name.lower() for name in keys):
        raise PluginInstallError("市场公钥配置必须按小写插件 ID 指定公钥")
    if entry.id not in keys:
        if entry.signature_ed25519:
            raise PluginInstallError(f"请先在 marketplace-keys.json 中配置 {entry.id} 的受信任公钥")
        return False
    if not entry.signature_ed25519:
        raise PluginInstallError(f"{entry.id} 已配置发布者公钥，必须提供 Ed25519 签名")
    _verify_signature(keys[entry.id], entry.signature_ed25519, data, entry.id)
    return True


def check_marketplace_trust(entry: MarketplaceEntry, data: bytes) -> bool:
    """Recheck local trust without extracting the archive on the UI thread."""
    check_marketplace_entry(entry)
    if not re.fullmatch(r"[a-f0-9]{64}", entry.sha256):
        raise PluginInstallError("市场未提供有效的 SHA-256，无法验证插件包")
    if hashlib.sha256(data).hexdigest() != entry.sha256:
        raise PluginInstallError("插件包 SHA-256 与市场清单不一致")
    return _verify_publisher(entry, data)


def verify_marketplace_package(entry: MarketplaceEntry, data: bytes):
    """Check the exact bytes displayed for approval and later installed."""
    verified = check_marketplace_trust(entry, data)
    inspect = inspect_archive_bytes(data)
    if inspect.manifest.id != entry.id or inspect.manifest.version != entry.version:
        raise PluginInstallError("插件 ID 或版本与市场清单不一致")
    return replace(inspect, publisher_verified=verified)


def install_marketplace_entry(
    entry: MarketplaceEntry,
    store: PluginStore,
    *,
    enable: bool = False,
) -> InstalledPlugin:
    """Install a plugin entry from its remote download URL."""
    if not entry.download_url:
        raise PluginInstallError(f"插件 {entry.id} 缺少下载地址")
    check_marketplace_entry(entry)
    data = download_bytes(entry.download_url)
    inspection = verify_marketplace_package(entry, data)
    if check_marketplace_trust(entry, data) != inspection.publisher_verified:
        raise PluginInstallError("发布者公钥已变更，请重新确认")
    return install_from_bytes(data, store, enable=enable, source=entry.download_url)
