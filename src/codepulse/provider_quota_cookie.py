"""Encrypted per-provider web console Cookie vault and balance adapters.

Used by the built-in QtWebEngine login flow so users can sign in once inside
CodePulse (no manual F12 Cookie copying) and query real balances for platforms
that no longer expose a balance API to standard inference API keys (e.g.
SiliconFlow CN after the 410 deprecation of ``/v1/user/info``).

Security invariants:
- Cookies are encrypted at rest with ``AccountKeyring`` (DPAPI + AES-256-GCM)
  in an isolated vault directory (``~/.codepulse/quota_vault``).
- Raw Cookie headers never leave Python and are never returned to HTML/JS.
- Every error message strips Cookie values before logging or returning.
- Only cookies belonging to the provider's configured domain allowlist are kept.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import logging
import math
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from . import userdirs
from .account.crypto import AccountKeyring
from .account.session import KeyMismatchError

_LOG = logging.getLogger(__name__)

_VAULT_DIR_NAME = "quota_vault"
_COOKIES_FILE_NAME = "quota_cookies.v1.json"
_COOKIE_PURPOSE = "codepulse-quota-cookie-v1"
_STORE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ConsoleProfile:
    """Login page and cookie domain scope for a provider's web console."""

    login_url: str
    cookie_domains: tuple[str, ...]
    adapter: str = ""  # "siliconflow_cookie" or "" (generic / custom / snapshot)
    label: str = ""


def _vault_dir(base_dir: Path | None = None) -> Path:
    return Path(base_dir) if base_dir is not None else userdirs.path(_VAULT_DIR_NAME)


def _cookies_path(base_dir: Path | None = None) -> Path:
    return _vault_dir(base_dir) / _COOKIES_FILE_NAME


def _keyring(base_dir: Path | None = None) -> AccountKeyring:
    return AccountKeyring(_vault_dir(base_dir))


def _host_of(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    return (urlsplit(raw).hostname or "").lower()


def _registrable_suffix(host: str) -> str:
    # Unrecognized providers have no authority to extend cookie scope to a parent domain.
    return str(host or "").strip().lower().strip(".")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def domain_matches(cookie_domain: str, allowed_domains: Iterable[str]) -> bool:
    """Return True when ``cookie_domain`` belongs to any allowed suffix."""
    cd = str(cookie_domain or "").strip().lower().lstrip(".")
    if not cd:
        return False
    for allowed in allowed_domains:
        ad = str(allowed or "").strip().lower().lstrip(".")
        if not ad:
            continue
        if cd == ad or (cd.endswith("." + ad) and not _is_ip(cd) and not _is_ip(ad)):
            return True
    return False


def _matches_preset_host(
    key: str,
    host: str,
    preset_keys: Iterable[str],
    official_domains: Iterable[str],
    *,
    key_prefix: str = "",
) -> bool:
    """Match a preset by official host when ``base_url`` is given, else by preset key."""
    if host:
        return domain_matches(host, official_domains)
    if key_prefix and key.startswith(key_prefix):
        return True
    return key in preset_keys


def console_profile_for(provider_key: str, base_url: str, fallback_console_url: str = "") -> ConsoleProfile | None:
    """Return the web console login URL and cookie allowlist for a provider."""
    key = str(provider_key or "").strip().lower()
    host = _host_of(base_url)

    if _matches_preset_host(key, host, ("siliconflow",), ("siliconflow.cn", "siliconflow.com")):
        if host.endswith(".com"):
            return ConsoleProfile(
                login_url="https://cloud.siliconflow.com/me/expensebill",
                cookie_domains=("siliconflow.com",),
                adapter="siliconflow_cookie",
                label="硅基流动国际版控制台",
            )
        return ConsoleProfile(
            login_url="https://cloud.siliconflow.cn/me/expensebill",
            cookie_domains=("siliconflow.cn",),
            adapter="siliconflow_cookie",
            label="硅基流动控制台",
        )

    if _matches_preset_host(key, host, ("zhipu", "glm-coding"), ("bigmodel.cn", "z.ai")):
        if host.endswith("z.ai"):
            return ConsoleProfile(
                login_url="https://z.ai/manage-apikey/billing",
                cookie_domains=("z.ai",),
                adapter="",
                label="Z.ai 控制台",
            )
        return ConsoleProfile(
            login_url="https://open.bigmodel.cn/finance/overview",
            cookie_domains=("bigmodel.cn", "zhipu.cn"),
            adapter="",
            label="智谱开放平台控制台",
        )

    if _matches_preset_host(key, host, ("dashscope",), ("aliyuncs.com", "aliyun.com")):
        return ConsoleProfile(
            login_url="https://billing-cost.console.aliyun.com/home",
            cookie_domains=("aliyun.com", "aliyuncs.com"),
            adapter="",
            label="阿里云费用与成本",
        )

    if domain_matches(host, ("scnet.cn",)):
        return ConsoleProfile(
            login_url="https://www.scnet.cn/ui/mall/",
            cookie_domains=("scnet.cn",),
            adapter="scnet_cookie",
            label="SCNet 控制台",
        )

    if domain_matches(host, ("antdigital.com",)):
        return ConsoleProfile(
            login_url="https://maas.antdigital.com/",
            cookie_domains=("antdigital.com",),
            adapter="",
            label="蚂蚁数科 MaaS 控制台",
        )

    if _matches_preset_host(key, host, ("deepseek",), ("deepseek.com",)):
        return ConsoleProfile(
            login_url="https://platform.deepseek.com/usage",
            cookie_domains=("deepseek.com",),
            adapter="",
            label="DeepSeek 控制台",
        )

    if _matches_preset_host(key, host, ("moonshot",), ("moonshot.cn", "moonshot.ai")):
        is_ai = host.endswith(".ai")
        return ConsoleProfile(
            login_url="https://platform.moonshot.ai/console/account" if is_ai else "https://platform.moonshot.cn/console/account",
            cookie_domains=("moonshot.ai",) if is_ai else ("moonshot.cn",),
            adapter="",
            label="Kimi 控制台",
        )

    if _matches_preset_host(key, host, ("openrouter",), ("openrouter.ai",)):
        return ConsoleProfile(
            login_url="https://openrouter.ai/settings/credits",
            cookie_domains=("openrouter.ai",),
            adapter="",
            label="OpenRouter 控制台",
        )

    if _matches_preset_host(key, host, ("openai",), ("openai.com",)):
        return ConsoleProfile(
            login_url="https://platform.openai.com/settings/organization/billing/overview",
            cookie_domains=("openai.com",),
            adapter="",
            label="OpenAI 控制台",
        )

    if _matches_preset_host(key, host, ("anthropic",), ("anthropic.com",)):
        return ConsoleProfile(
            login_url="https://console.anthropic.com/settings/billing",
            cookie_domains=("anthropic.com", "claude.ai"),
            adapter="",
            label="Anthropic 控制台",
        )

    if _matches_preset_host(key, host, ("gemini",), ("generativelanguage.googleapis.com", "aistudio.google.com")):
        return ConsoleProfile(
            login_url="https://aistudio.google.com/plan_information",
            cookie_domains=("google.com", "aistudio.google.com"),
            adapter="",
            label="Google AI Studio",
        )

    if _matches_preset_host(key, host, ("minimax",), ("minimaxi.com", "minimax.chat", "minimax.io")):
        return ConsoleProfile(
            login_url="https://platform.minimaxi.com/user-center/payment/balance",
            cookie_domains=("minimaxi.com", "minimax.chat", "minimax.io"),
            adapter="",
            label="MiniMax 控制台",
        )

    if _matches_preset_host(key, host, ("kimi-coding",), ("kimi.com",)):
        return ConsoleProfile(
            login_url="https://www.kimi.com/code/console",
            cookie_domains=("kimi.com", "moonshot.cn"),
            adapter="",
            label="Kimi Code 控制台",
        )

    if _matches_preset_host(key, host, (), ("cloud.tencent.com", "tencentcloudapi.com"), key_prefix="tencent-"):
        return ConsoleProfile(
            login_url="https://console.cloud.tencent.com/tokenhub",
            cookie_domains=("tencent.com", "cloud.tencent.com", "qcloud.com"),
            adapter="",
            label="腾讯云控制台",
        )

    candidate = str(fallback_console_url or "").strip()
    if not candidate and base_url:
        parts = urlsplit(str(base_url).strip())
        if parts.scheme in {"http", "https"} and parts.netloc:
            candidate = f"{parts.scheme}://{parts.netloc}"
    if candidate:
        cand_host = _host_of(candidate)
        suffix = _registrable_suffix(cand_host)
        if suffix:
            return ConsoleProfile(
                login_url=candidate,
                cookie_domains=(suffix,),
                adapter="",
                label="提供商控制台",
            )
    return None


def safe_profile_dirname(provider_id: str) -> str:
    return hashlib.sha256(str(provider_id or "").encode("utf-8")).hexdigest()[:20]


def format_cookie_header(cookies: Mapping[str, str]) -> str:
    parts = [f"{k}={v}" for k, v in cookies.items() if k and v is not None]
    return "; ".join(parts)


def _cookie_expiry_ts(cookie_entry: Mapping[str, Any]) -> float | None:
    """Return cookie expiration timestamp in epoch seconds, or None for session cookies."""
    raw_sec = cookie_entry.get("expiresAt")
    if raw_sec is not None and not isinstance(raw_sec, bool):
        try:
            sec = float(raw_sec)
            if sec > 0 and sec == sec:
                return sec
        except (TypeError, ValueError):
            pass
    raw_ms = cookie_entry.get("_expMs")
    if raw_ms is not None and not isinstance(raw_ms, bool):
        try:
            ms = float(raw_ms)
            if ms > 0 and ms == ms:
                return ms / 1000.0
        except (TypeError, ValueError):
            pass
    return None


def cookie_matches_url(
    cookie_entry: Mapping[str, Any],
    target_url: str,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True if a stored ``{domain, path, name, value[, expiresAt]}`` cookie applies to ``target_url``."""
    from .http_redirects import http_origin
    try:
        scheme, host, _ = http_origin(target_url)
    except ValueError:
        return False
    req_path = urlsplit(target_url).path or "/"
    if scheme != "https":
        return False
    exp_ts = _cookie_expiry_ts(cookie_entry)
    if exp_ts is not None:
        cur_ts = time.time() if now_ts is None else now_ts
        if exp_ts <= cur_ts:
            return False
    raw_dom = str(cookie_entry.get("domain") or "").strip().lower()
    dom = raw_dom.lstrip(".")
    if not dom:
        return False
    host_only = not raw_dom.startswith(".")
    if host_only:
        if host != dom:
            return False
    elif not (host == dom or host.endswith("." + dom)):
        return False
    c_path = str(cookie_entry.get("path") or "/")
    if not c_path.startswith("/"):
        c_path = "/"
    if c_path == "/":
        return True
    if req_path == c_path or req_path.startswith(c_path.rstrip("/") + "/"):
        return True
    return False


def build_cookie_header_for_url(
    cookie_entries: Iterable[Mapping[str, Any]] | None,
    target_url: str,
    fallback_header: str = "",
    *,
    fallback_domain: str = "",
    now_ts: float | None = None,
) -> str:
    """Build a scoped ``Cookie`` header containing only entries matching ``target_url``.

    Flat legacy headers require an explicit saved console domain. Never infer
    that domain from the requested endpoint or from a recipe.
    """
    entries = [
        e for e in (cookie_entries or ())
        if isinstance(e, Mapping) and e.get("name")
    ]
    if not entries:
        domain = str(fallback_domain or "").strip().lstrip(".")
        if not domain or not cookie_matches_url({"domain": "." + domain}, target_url):
            return ""
        return str(fallback_header or "")
    matched = [
        e for e in entries
        if cookie_matches_url(e, target_url, now_ts=now_ts)
    ]
    if not matched:
        return ""
    # Most specific path / domain wins when names collide across subdomains (RFC 6265 order)
    matched.sort(key=lambda e: (len(str(e.get("path") or "/")), len(str(e.get("domain") or ""))), reverse=True)
    chosen: dict[str, str] = {}
    for e in matched:
        name = str(e.get("name") or "")
        if name and name not in chosen:
            chosen[name] = str(e.get("value") or "")
    return format_cookie_header(chosen)


def has_expired_cookies_for_url(
    cookie_entries: Iterable[Mapping[str, Any]] | None,
    target_url: str,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True if ``cookie_entries`` has domain/path-matching cookies that have all expired."""
    cur_ts = time.time() if now_ts is None else now_ts
    entries = [e for e in (cookie_entries or ()) if isinstance(e, Mapping) and e.get("name")]
    if not entries:
        return False
    saw_expired = False
    for e in entries:
        exp_ts = _cookie_expiry_ts(e)
        if exp_ts is not None and exp_ts <= cur_ts:
            if cookie_matches_url(e, target_url, now_ts=exp_ts - 1.0):
                saw_expired = True
        elif cookie_matches_url(e, target_url, now_ts=cur_ts):
            return False
    return saw_expired


def clear_provider_browser_profile(provider_id: str, *, profiles_root: Path | None = None) -> bool:
    """Delete the isolated persistent WebEngine profile directory for ``provider_id``."""
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    root = Path(profiles_root) if profiles_root is not None else userdirs.path("quota_browser_profiles")
    target = root / safe_profile_dirname(pid)
    if not target.exists():
        return False
    try:
        shutil.rmtree(target, ignore_errors=False)
        return True
    except OSError:
        # Fallback: best-effort cleanup when WebEngine still holds a handle on a cache file
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()


def clear_all_browser_profiles(*, profiles_root: Path | None = None) -> int:
    """Delete all persistent WebEngine profile directories (including orphans not in vault)."""
    root = Path(profiles_root) if profiles_root is not None else userdirs.path("quota_browser_profiles")
    if not root.is_dir():
        return 0
    removed = 0
    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            shutil.rmtree(child, ignore_errors=False)
            removed += 1
        except OSError:
            shutil.rmtree(child, ignore_errors=True)
            if not child.exists():
                removed += 1
    return removed


def _redact_cookie(text: str, cookie_header: str) -> str:
    clean = str(text or "")
    if cookie_header:
        clean = clean.replace(cookie_header, "••••")
        for seg in cookie_header.split(";"):
            seg = seg.strip()
            if "=" in seg:
                val = seg.split("=", 1)[1].strip()
                if len(val) >= 6:
                    clean = clean.replace(val, "••••")
    return clean[:240]


# ── Encrypted vault I/O ────────────────────────────────────────────────────


def _read_raw_vault(base_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    path = _cookies_path(base_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _LOG.debug("读取 quota_cookies.v1.json 失败", exc_info=True)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _write_raw_vault(data: dict[str, dict[str, Any]], base_dir: Path | None = None) -> None:
    from .mutations import atomic_write, file_lock

    path = _cookies_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)


def save_provider_cookies(
    provider_id: str,
    cookie_header: str,
    *,
    cookie_entries: Iterable[Mapping[str, Any]] | None = None,
    domain: str = "",
    console_url: str = "",
    extra: Mapping[str, Any] | None = None,
    snapshot: Mapping[str, Any] | None = None,
    auto_recipes: Iterable[Mapping[str, Any]] | None = None,
    replace_auto_recipes: bool = False,
    vault_dir: Path | None = None,
) -> dict[str, Any]:
    """Encrypt and store a provider's web console cookies, auto-discovered recipes, and snapshot."""
    pid = str(provider_id or "").strip()
    if not pid:
        raise ValueError("缺少提供商标识")
    clean_cookie = str(cookie_header or "").strip()
    cleaned_entries: list[dict[str, Any]] = []
    for e in (cookie_entries or ()):
        if not (isinstance(e, Mapping) and e.get("name")):
            continue
        item: dict[str, Any] = {
            "domain": str(e.get("domain") or ""),
            "path": str(e.get("path") or "/"),
            "name": str(e.get("name") or ""),
            "value": str(e.get("value") or ""),
            "secure": bool(e.get("secure", True)),
        }
        exp_ts = _cookie_expiry_ts(e)
        if exp_ts is not None:
            item["expiresAt"] = exp_ts
        cleaned_entries.append(item)
    if not clean_cookie and cleaned_entries:
        now_ts = time.time()
        flat: dict[str, str] = {}
        for e in cleaned_entries:
            exp_ts = _cookie_expiry_ts(e)
            if exp_ts is not None and exp_ts <= now_ts:
                continue
            flat[e["name"]] = e["value"]
        clean_cookie = format_cookie_header(flat)
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
        kr = _keyring(vault_dir)
        existing = vault.get(pid, {})
        record: dict[str, Any] = {
            "domain": str(domain or existing.get("domain") or ""),
            "consoleUrl": str(console_url or existing.get("consoleUrl") or ""),
            "savedAt": time.time(),
        }
        if clean_cookie:
            record["cookie"] = kr.seal_text(
                clean_cookie,
                purpose=_COOKIE_PURPOSE,
                resource=pid,
                field_path="cookie",
            )
        elif "cookie" in existing:
            record["cookie"] = existing["cookie"]
        if cleaned_entries:
            record["cookieEntries"] = kr.seal_text(
                json.dumps(cleaned_entries, ensure_ascii=False),
                purpose=_COOKIE_PURPOSE,
                resource=pid,
                field_path="cookieEntries",
            )
        elif "cookieEntries" in existing:
            record["cookieEntries"] = existing["cookieEntries"]
        if extra is not None:
            record["extra"] = kr.seal_text(
                json.dumps({k: v for k, v in extra.items() if k not in _LEGACY_SCNET_FIELDS}, ensure_ascii=False),
                purpose=_COOKIE_PURPOSE,
                resource=pid,
                field_path="extra",
            )
        elif "extra" in existing:
            record["extra"] = existing["extra"]
        if auto_recipes is not None:
            cleaned_recipes = [
                dict(r) for r in auto_recipes
                if isinstance(r, Mapping) and str(r.get("url") or "").startswith(("http://", "https://"))
            ]
            if cleaned_recipes:
                record["autoRecipes"] = kr.seal_text(
                    json.dumps(cleaned_recipes[:6], ensure_ascii=False),
                    purpose=_COOKIE_PURPOSE,
                    resource=pid,
                    field_path="autoRecipes",
                )
            elif not replace_auto_recipes and "autoRecipes" in existing:
                # Don't wipe an already-working auto recipe just because user saved from a different page
                record["autoRecipes"] = existing["autoRecipes"]
        elif not replace_auto_recipes and "autoRecipes" in existing:
            record["autoRecipes"] = existing["autoRecipes"]
        if snapshot is not None:
            record["snapshot"] = dict(snapshot)
        elif not replace_auto_recipes and "snapshot" in existing:
            record["snapshot"] = existing["snapshot"]
        vault[pid] = record
        _write_raw_vault(vault, vault_dir)
    return {
        "hasCookie": bool(record.get("cookie") or record.get("cookieEntries")),
        "domain": record["domain"],
        "consoleUrl": record["consoleUrl"],
        "savedAt": record["savedAt"],
        "hasSnapshot": bool(record.get("snapshot")),
        "hasAutoRecipes": bool(record.get("autoRecipes")),
    }


def scnet_page_snapshot(provider_id: str, *, vault_dir: Path | None = None) -> dict[str, Any]:
    with _STORE_LOCK:
        snap = _read_raw_vault(vault_dir).get(provider_id, {}).get("snapshot") or {}
        if isinstance(snap, dict) and (snap.get("quotaRecords") or snap.get("selection") == "scnet_plan"):
            return snap
        return {}


def update_scnet_page_snapshot(provider_id: str, old: dict[str, Any], new: dict[str, Any],
                               *, vault_dir: Path | None = None) -> bool:
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
        if not old or vault.get(provider_id, {}).get("snapshot") != old:
            return False
        vault[provider_id]["snapshot"] = new
        _write_raw_vault(vault, vault_dir)
        return True


def load_provider_cookie_session(
    provider_id: str,
    *,
    vault_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Decrypt and return ``{cookieHeader, cookieEntries, extra, autoRecipes, domain, consoleUrl, savedAt, snapshot}``."""
    pid = str(provider_id or "").strip()
    if not pid:
        return None
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
        record = vault.get(pid)
        if not record:
            return None
        kr = _keyring(vault_dir)
        cookie_header = ""
        cookie_entries: list[dict[str, Any]] = []
        extra: dict[str, Any] = {}
        auto_recipes: list[dict[str, Any]] = []
        try:
            if "cookie" in record:
                cookie_header = kr.unseal_text(
                    record["cookie"],
                    purpose=_COOKIE_PURPOSE,
                    resource=pid,
                    field_path="cookie",
                )
            if "cookieEntries" in record:
                raw_entries = kr.unseal_text(
                    record["cookieEntries"],
                    purpose=_COOKIE_PURPOSE,
                    resource=pid,
                    field_path="cookieEntries",
                )
                parsed_e = json.loads(raw_entries or "[]")
                if isinstance(parsed_e, list):
                    cookie_entries = [dict(e) for e in parsed_e if isinstance(e, dict) and e.get("name")]
            if "extra" in record:
                raw_extra = kr.unseal_text(
                    record["extra"],
                    purpose=_COOKIE_PURPOSE,
                    resource=pid,
                    field_path="extra",
                )
                parsed = json.loads(raw_extra or "{}")
                if isinstance(parsed, dict):
                    extra = {k: v for k, v in parsed.items() if k not in _LEGACY_SCNET_FIELDS}
            if "autoRecipes" in record:
                raw_recipes = kr.unseal_text(
                    record["autoRecipes"],
                    purpose=_COOKIE_PURPOSE,
                    resource=pid,
                    field_path="autoRecipes",
                )
                parsed_r = json.loads(raw_recipes or "[]")
                if isinstance(parsed_r, list):
                    auto_recipes = [dict(r) for r in parsed_r if isinstance(r, dict)]
        except (KeyMismatchError, ValueError, OSError):
            _LOG.debug("解密提供商 Cookie 失败: %s", pid, exc_info=True)
            return None
    return {
        "cookieHeader": cookie_header,
        "cookieEntries": cookie_entries,
        "extra": extra,
        "autoRecipes": auto_recipes,
        "domain": str(record.get("domain") or ""),
        "consoleUrl": str(record.get("consoleUrl") or ""),
        "savedAt": float(record.get("savedAt") or 0.0),
        "snapshot": dict(record["snapshot"]) if isinstance(record.get("snapshot"), dict) else None,
    }


def get_provider_cookie_meta(provider_id: str, *, vault_dir: Path | None = None) -> dict[str, Any]:
    """Return non-secret metadata safe for sending to the settings HTML UI."""
    pid = str(provider_id or "").strip()
    if not pid:
        return {"hasCookie": False, "domain": "", "consoleUrl": "", "savedAt": 0.0, "hasSnapshot": False, "hasAutoRecipes": False}
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
        record = vault.get(pid)
    if not record:
        return {"hasCookie": False, "domain": "", "consoleUrl": "", "savedAt": 0.0, "hasSnapshot": False, "hasAutoRecipes": False}
    return {
        "hasCookie": bool(record.get("cookie") or record.get("cookieEntries")),
        "domain": str(record.get("domain") or ""),
        "consoleUrl": str(record.get("consoleUrl") or ""),
        "savedAt": float(record.get("savedAt") or 0.0),
        "hasSnapshot": isinstance(record.get("snapshot"), dict),
        "hasAutoRecipes": bool(record.get("autoRecipes")),
    }


def clear_provider_cookies(provider_id: str, *, vault_dir: Path | None = None) -> bool:
    """Remove saved Cookie and snapshot for ``provider_id``."""
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
        if pid not in vault:
            return False
        vault.pop(pid, None)
        _write_raw_vault(vault, vault_dir)
    return True


def list_cookie_meta(*, vault_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    with _STORE_LOCK:
        vault = _read_raw_vault(vault_dir)
    return {
        pid: {
            "hasCookie": bool(rec.get("cookie") or rec.get("cookieEntries")),
            "domain": str(rec.get("domain") or ""),
            "consoleUrl": str(rec.get("consoleUrl") or ""),
            "savedAt": float(rec.get("savedAt") or 0.0),
            "hasSnapshot": isinstance(rec.get("snapshot"), dict),
            "hasAutoRecipes": bool(rec.get("autoRecipes")),
        }
        for pid, rec in vault.items()
    }


# ── Web console Cookie balance adapters ────────────────────────────────────


_AMOUNT_TEXT = re.compile(
    r"(?P<sign>[+-]?)\s*(?P<prefix>¥|￥|\$|€|USD|CNY|RMB|EUR)?\s*"
    r"(?P<number>[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[Ee][+-]?\d+)?)"
    r"\s*(?P<suffix>元|USD|CNY|RMB|EUR)?", re.I | re.ASCII,
)
_CURRENCY_ALIASES = {"$": "USD", "¥": "CNY", "￥": "CNY", "元": "CNY", "RMB": "CNY", "€": "EUR"}


def _parse_amount(value: object) -> tuple[float | None, str]:
    """Keep a printed currency with the value. Reject ambiguous separators and signs."""
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        return None, ""
    currency = ""
    if isinstance(value, str):
        raw = value.strip()
        match = _AMOUNT_TEXT.fullmatch(raw) if 0 < len(raw) <= 96 else None
        if not match:
            return None, ""
        sign, prefix, number, suffix = match.groups()
        labels = {s.upper() for s in (prefix, suffix) if s}
        currencies = {_CURRENCY_ALIASES.get(s, s) for s in labels}
        if len(currencies) > 1 or (sign and number.startswith(("-", "+"))):
            return None, ""
        currency = next(iter(currencies), "")
        value = sign + number.replace(",", "")
    try:
        num = float(value)
    except (ValueError, OverflowError):
        return None, ""
    return (num, currency) if math.isfinite(num) else (None, "")


def _safe_float(value: object) -> float | None:
    return _parse_amount(value)[0]


def _format_money(amount: float | None, currency: str) -> str:
    if amount is None:
        return "—"
    sym = {"CNY": "¥", "USD": "$", "EUR": "€"}.get(currency.upper(), "")
    abs_val = abs(amount)
    if abs_val == 0:
        num_str = "0.00"
    elif abs_val < 0.0001:
        num_str = f"{amount:.10f}".rstrip("0").rstrip(".") if abs_val >= 1e-10 else f"{amount:g}"
    elif abs_val >= 100:
        num_str = f"{amount:,.2f}"
    elif abs_val >= 1:
        num_str = f"{amount:.2f}"
    elif abs_val >= 0.01:
        num_str = f"{amount:.3f}"
    else:
        num_str = f"{amount:.4f}"
    return f"{sym}{num_str}" if sym else f"{num_str} {currency}".strip()


def format_quota_value(amount: float | None, currency: str = "", unit: str = "currency") -> str:
    """Format currency, points (积分), credits (点数), tokens, calls (次数), or percent cleanly."""
    if amount is None:
        return "—"
    norm_unit = str(unit or ("currency" if currency else "quota")).strip().lower()
    if 0 < abs(amount) < 0.1 and norm_unit in {"points", "credits", "quota", "percent"}:
        suffix = {"points": " 积分", "credits": " 点", "quota": " 额度", "percent": "%"}[norm_unit]
        return f"{amount:.10f}".rstrip("0").rstrip(".") + suffix if abs(amount) >= 1e-10 else f"{amount:g}{suffix}"
    if norm_unit == "percent":
        return f"{amount:.0f}%" if abs(amount - round(amount)) < 0.05 else f"{amount:.1f}%"
    if norm_unit == "tokens":
        av = abs(amount)
        sign = "-" if amount < 0 else ""
        if av >= 1_000_000_000:
            return f"{sign}{av / 1_000_000_000:.2f}B tok"
        if av >= 1_000_000:
            return f"{sign}{av / 1_000_000:.2f}M tok"
        if av >= 1_000:
            return f"{sign}{av / 1_000:.1f}K tok"
        return f"{amount:,.0f} tok"
    if norm_unit == "points":
        num_str = f"{amount:,.0f}" if float(int(amount)) == amount else f"{amount:,.2f}".rstrip("0").rstrip(".")
        return f"{num_str} 积分"
    if norm_unit == "credits":
        num_str = f"{amount:,.0f}" if float(int(amount)) == amount else f"{amount:,.2f}".rstrip("0").rstrip(".")
        return f"{num_str} 点"
    if norm_unit == "calls":
        return f"{amount:,.0f} 次"
    if norm_unit == "quota":
        num_str = f"{amount:,.0f}" if float(int(amount)) == amount else f"{amount:,.2f}".rstrip("0").rstrip(".")
        return f"{num_str} 额度"
    return _format_money(amount, currency or "CNY")


def _format_scnet_tok_short(amount: float) -> str:
    av = abs(amount)
    if av >= 1_000_000_000:
        return f"{amount / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{amount / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{amount / 1_000:.1f}K"
    return f"{amount:.0f}"


def parse_scnet_free_quota(body: Any, *, now_ts: float | None = None) -> dict[str, Any] | None:
    """Parse SCNet ``POST /acx/charge/account/llmapi/resource/list/statistics`` payload."""
    if not isinstance(body, Mapping):
        return None
    if str(body.get("code", "")) not in {"0", ""}:
        return None
    data = body.get("data")
    if not isinstance(data, Mapping):
        return None
    raw_list = data.get("list")
    cur_ts = time.time() if now_ts is None else now_ts
    by_model: dict[str, float] = {}
    records = []
    active_sum = 0.0
    total_purchase = _safe_float(data.get("totalPurchaseCount")) or 0.0
    total_used = _safe_float(data.get("totalUsed")) or 0.0
    found_item = False
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            status = str(item.get("status") or "").strip().lower()
            if status and status not in {"enable", "enabled", "active", "valid"}:
                continue
            exp_ts = _parse_timestamp_sec(item.get("expireTime"), end_of_day=True)
            if exp_ts is not None and exp_ts <= cur_ts:
                continue
            start_ts = _parse_timestamp_sec(item.get("validTime"))
            if start_ts is not None and start_ts > cur_ts:
                continue
            bal = _safe_float(item.get("balance"))
            if bal is None or bal < 0:
                continue
            model_name = str(item.get("resourceId") or "模型").strip()
            records.append({"model": model_name, "remaining": bal, "total": _safe_float(item.get("purchaseCount")),
                            "expiry": _short_time_label(item.get("expireTime")),
                            "received": _short_time_label(item.get("validTime"))})
            by_model[model_name] = by_model.get(model_name, 0.0) + bal
            active_sum += bal
            found_item = True

    total_bal = _safe_float(data.get("totalBalance"))
    if total_bal is None:
        total_bal = active_sum if found_item else None
    if total_bal is None:
        return None

    parts: list[str] = []
    for m_name, m_bal in sorted(by_model.items(), key=lambda kv: -kv[1])[:3]:
        parts.append(f"{m_name} {_format_scnet_tok_short(m_bal)}")
    if total_used > 0:
        parts.append(f"已用 {_format_scnet_tok_short(total_used)}")
    if isinstance(raw_list, list) and raw_list and active_sum != total_bal:
        # The provider's aggregate may also cover expired or unlisted grants.
        parts.append(f"本页有效明细 {_format_scnet_tok_short(active_sum)}，平台合计 {_format_scnet_tok_short(total_bal)}")
    detail = " · ".join(parts) if parts else "SCNet 免费 Token · Cookie"
    return {
        "headline": format_quota_value(total_bal, "", "tokens"),
        "detail": detail,
        "remaining": total_bal,
        "total": total_purchase if total_purchase > 0 else None,
        "used": total_used if total_used > 0 else None,
        "byModel": by_model,
        "quotaRecords": records,
    }


_LEGACY_SCNET_FIELDS = frozenset({"scnetHeaders", "scnetBody"})


def query_scnet_with_cookie(
    provider_id: str,
    cookie_header: str,
    *,
    extra: Mapping[str, Any] | None = None,
    http_post,
    console_url: str = "",
) -> dict[str, Any]:
    """Query SCNet using the scoped Cookie and fixed request parameters."""
    url = "https://www.scnet.cn/acx/charge/account/llmapi/resource/list/statistics"
    headers: dict[str, str] = {
        "Cookie": cookie_header,
        "Origin": "https://www.scnet.cn",
        "Referer": "https://www.scnet.cn/ui/mall/",
        "Content-Type": "application/json",
    }
    # Never replay headers or request data from old browser captures.
    status, body, _rh, _err = http_post(url, headers, {"pageNum": 1, "pageSize": 100})
    if status == 200 and body is not None and not _looks_like_auth_error_body(body):
        parsed = parse_scnet_free_quota(body)
        if parsed is not None:
            return {
                "providerId": provider_id,
                "status": "ok",
                "source": "cookie",
                "adapter": "scnet_cookie",
                "headline": parsed["headline"],
                "byModel": parsed["byModel"],
                "quotaRecords": parsed["quotaRecords"],
                "detail": parsed["detail"],
                "provenance": "acx/charge/account/llmapi/resource/list/statistics",
                "currency": "",
                "remaining": parsed["remaining"],
                "total": parsed["total"],
                "used": parsed["used"],
                "unit": "tokens",
                "consoleUrl": console_url or "https://www.scnet.cn/ui/mall/",
                "checkedAt": time.time(),
                "cached": False,
                "error": "",
            }
    if status in {401, 403} or (status == 200 and _looks_like_auth_error_body(body)):
        hint = f"HTTP {status}" if status != 200 else "接口要求登录"
        denied = status == 403
        reason = f"HTTP {status}" if status != 200 else "接口要求登录"
        return {
            "providerId": provider_id,
            "status": "error",
            "source": "cookie",
            "adapter": "scnet_cookie",
            "headline": "SCNet 拒绝自动查询" if denied else "SCNet 查询需要验证",
            "detail": f"{reason} · 打开「免费额度」页，等列表显示后点「自动查询」",
            "consoleUrl": console_url or "https://www.scnet.cn/ui/mall/",
            "checkedAt": time.time(),
            "cached": False,
            "error": hint,
        }
    hint = f"HTTP {status}" if status else "连接失败"
    return {
        "providerId": provider_id,
        "status": "error",
        "source": "cookie",
        "adapter": "scnet_cookie",
        "headline": "SCNet 查询失败",
        "detail": hint,
        "consoleUrl": console_url or "https://www.scnet.cn/ui/mall/",
        "checkedAt": time.time(),
        "cached": False,
        "error": hint,
    }


_SF_WALLET_SCALE = 1_000_000_000_000.0  # SiliconFlow walletd stores CNY/USD in 1e-12 units


def _sum_siliconflow_vouchers(wallets_body: Any) -> tuple[float, int]:
    """Sum active, API-applicable SiliconFlow vouchers from ``/walletd-server/api/v1/subject/wallets``."""
    if not isinstance(wallets_body, Mapping):
        return 0.0, 0
    data = wallets_body.get("data")
    if not isinstance(data, Mapping):
        return 0.0, 0
    wallets = data.get("wallets")
    if not isinstance(wallets, list):
        return 0.0, 0
    now_ms = _safe_float(data.get("current")) or (time.time() * 1000.0)
    total = 0.0
    count = 0
    for w in wallets:
        if not isinstance(w, Mapping):
            continue
        if w.get("visible") is False:
            continue
        status = w.get("status")
        if status is not None and status != 0:
            continue
        # packageId 1 = completely inapplicable, 4 = elastic GPU service only (from cpc:packages:valuation)
        pkg_id = w.get("packageId")
        if pkg_id in {1, 4}:
            continue
        not_before = _safe_float(w.get("notBefore"))
        if not_before is not None and not_before > now_ms:
            continue
        expires_at = _safe_float(w.get("expiresAt"))
        if expires_at is not None and expires_at > 0 and expires_at < now_ms:
            continue
        raw_bal = _safe_float(w.get("balance"))
        if raw_bal is None or raw_bal <= 0:
            continue
        total += raw_bal / _SF_WALLET_SCALE
        count += 1
    return total, count


def query_siliconflow_with_cookie(
    provider_id: str,
    cookie_header: str,
    *,
    base_url: str = "",
    extra: Mapping[str, Any] | None = None,
    http_get,
    console_url: str = "",
) -> dict[str, Any]:
    """Query SiliconFlow cash and active API vouchers separately via Cookie session.

    Verified endpoints:
    - ``walletd-server/api/v1/subject/profile/peek`` (cash ``financialInfo.balance``)
    - ``walletd-server/api/v1/subject/wallets`` (vouchers scaled by ``1e12``)
    - Fallback: ``biz-server/api/v1/user/info``
    """
    is_com = _host_of(base_url).endswith(".com")
    cloud_origin = "https://cloud.siliconflow.com" if is_com else "https://cloud.siliconflow.cn"
    currency = "USD" if is_com else "CNY"
    base_headers = {
        "Cookie": cookie_header,
        "Origin": cloud_origin,
        "Referer": f"{cloud_origin}/me/expensebill",
    }

    subject_id = str((extra or {}).get("subjectId") or "").strip()
    if subject_id:
        w_headers = {**base_headers, "x-subject-id": subject_id}
        w_status, w_body, _w_resp_headers, w_err = http_get(
            f"{cloud_origin}/walletd-server/api/v1/subject/profile/peek",
            w_headers,
        )
        if w_status in {401, 403} or (w_status == 200 and _looks_like_auth_error_body(w_body)):
            return {
                "providerId": provider_id,
                "status": "error",
                "source": "cookie",
                "adapter": "siliconflow_cookie",
                "headline": "登录已过期",
                "detail": "请重新点击「登录」更新 Cookie",
                "consoleUrl": console_url or f"{cloud_origin}/me/expensebill",
                "checkedAt": time.time(),
                "cached": False,
                "error": _redact_cookie(w_err or f"HTTP {w_status}", cookie_header),
            }
        cash_bal: float | None = None
        if w_status == 200 and isinstance(w_body, dict) and isinstance(w_body.get("data"), dict):
            fin = w_body["data"].get("financialInfo")
            if isinstance(fin, dict):
                cash_bal = _safe_float(fin.get("balance"))

        voucher_bal: float | None = None
        voucher_cnt = 0
        if w_status == 200:
            v_status, v_body, _v_rh, _v_err = http_get(
                f"{cloud_origin}/walletd-server/api/v1/subject/wallets",
                w_headers,
            )
            wallet_data = v_body.get("data") if isinstance(v_body, dict) else None
            if v_status == 200 and isinstance(wallet_data, dict) and isinstance(wallet_data.get("wallets"), list):
                voucher_bal, voucher_cnt = _sum_siliconflow_vouchers(v_body)

        if cash_bal is not None or voucher_cnt > 0:
            show_voucher = voucher_cnt > 0 and (cash_bal is None or cash_bal == 0)
            primary = voucher_bal if show_voucher else cash_bal
            detail_parts = [f"现金 {_format_money(cash_bal, currency)}" if cash_bal is not None else "现金未知"]
            if voucher_cnt > 0:
                label = f"代金券({voucher_cnt}张)" if voucher_cnt > 1 else "代金券"
                detail_parts.append(f"{label} {_format_money(voucher_bal, currency)}（适用范围以券面为准）")
            elif voucher_bal is None:
                detail_parts.append("代金券未知")
            return {
                "providerId": provider_id,
                "status": "ok",
                "source": "cookie",
                "adapter": "siliconflow_cookie",
                "headline": _format_money(primary, currency),
                "scope": "代金券" if show_voucher else "现金余额",
                "cashBalance": cash_bal,
                "voucherBalance": voucher_bal,
                "detail": " · ".join(detail_parts),
                "provenance": "walletd-server/api/v1/subject/wallets" if voucher_cnt > 0 else "walletd-server/api/v1/subject/profile/peek",
                "currency": currency,
                "remaining": primary,
                "unit": "currency",
                "consoleUrl": console_url or f"{cloud_origin}/me/expensebill",
                "checkedAt": time.time(),
                "cached": False,
                "error": "",
            }

    status, body, _resp_headers, err = http_get(
        f"{cloud_origin}/biz-server/api/v1/user/info",
        base_headers,
    )
    if status in {401, 403} or (status == 200 and _looks_like_auth_error_body(body)):
        return {
            "providerId": provider_id,
            "status": "error",
            "source": "cookie",
            "adapter": "siliconflow_cookie",
            "headline": "登录已过期",
            "detail": "请重新点击「登录」更新 Cookie",
            "consoleUrl": console_url or f"{cloud_origin}/me/expensebill",
            "checkedAt": time.time(),
            "cached": False,
            "error": _redact_cookie(err or f"HTTP {status}", cookie_header),
        }
    if status == 200 and isinstance(body, dict) and isinstance(body.get("data"), dict):
        data = body["data"]
        total_bal = _safe_float(data.get("totalBalance"))
        if total_bal is not None:
            gift = _safe_float(data.get("balance"))
            charge = _safe_float(data.get("chargeBalance"))
            parts = []
            if gift is not None and gift > 0:
                parts.append(f"赠送 {_format_money(gift, currency)}")
            if charge is not None:
                parts.append(f"充值 {_format_money(charge, currency)}")
            parts.append("Cookie")
            return {
                "providerId": provider_id,
                "status": "ok",
                "source": "cookie",
                "adapter": "siliconflow_cookie",
                "headline": _format_money(total_bal, currency),
                "detail": " · ".join(parts),
                "currency": currency,
                "remaining": total_bal,
                "unit": "currency",
                "consoleUrl": console_url or f"{cloud_origin}/me/expensebill",
                "checkedAt": time.time(),
                "cached": False,
                "error": "",
            }
    return {
        "providerId": provider_id,
        "status": "error",
        "source": "cookie",
        "adapter": "siliconflow_cookie",
        "headline": "Cookie 查询失败",
        "detail": _redact_cookie(err or f"HTTP {status}", cookie_header),
        "consoleUrl": console_url or f"{cloud_origin}/me/expensebill",
        "checkedAt": time.time(),
        "cached": False,
        "error": _redact_cookie(err or f"HTTP {status}", cookie_header),
    }


# ── Passive JSON auto-capture & replay ─────────────────────────────────────

_IGNORED_URL_RE = re.compile(
    r"(?:login|signin|sign-in|logout|password|passwd|captcha|oauth|authorize|register|signup|csrf|telemetry|analytics|beacon|sentry|track|metrics\.js)",
    re.I,
)
_IGNORED_KEY_RE = re.compile(
    r"(?:^id$|id$|_id|no$|num$|number$|code$|sn$|key$|hash$|sign$|uuid|gid$|uid$|pid$|cid$|"
    r"time$|timestamp|date$|gmt|expire|valid|start|end|created|updated|modified|"
    r"(?:total|page|row|item|err|fail|retry|success|user|member|click|view|used|spent)_?(?:count|cnt)$|"
    r"^count$|^cnt$|status$|errno|version|page|size$|index$|order|batch|template|rule|type$|name$|"
    r"owner|account(?!_?balance$)|phone|mobile|email|"
    r"(?:csrf|access|refresh|auth|session|id|jwt|bearer|api|secret|next|page)_?token$|^token$|"
    r"ratio|rate|min$|max$|threshold|"
    r"face|nominal|origin|initial|par|denomination|deduct|spent|consumed|used|^(?:coupon|voucher)_?amount$|"
    r"creditlimit|credit_limit|freeze|frozen|locked|paidamount|paid_amount|"
    r"discountamount|discount_amount|rebate|unbilled|invoice)",
    re.I,
)
# Match real balance, voucher, points, credits, tokens, calls, or resource-pack remaining semantics.
_MONEY_SEMANTIC_RE = re.compile(
    r"(?:balance|available|remain|left|usable|cash|gift|grant|credit|allowance|money|amount|fee|"
    r"point|points|integral|jifen|score|compute|power|token|tokens|call|calls|quota|pack|percent|pct)",
    re.I,
)
_BALANCE_KEY_RE = re.compile(
    r"(?:voucher.*(?:balance|amount|remain|left|available|usable|money)|"
    r"coupon.*(?:balance|amount|remain|left|available|usable|money)|"
    r"(?:balance|amount|remain|left|available|usable).*(?:voucher|coupon)|"
    r"(?:remain(?:ing)?|left|available|usable|free|current|valid).*(?:points?|integral|jifen|scores?|credits?|tokens?|calls?|times?|count|quota|pack|percent|pct|compute|power)|"
    r"(?:points?|integral|jifen|scores?|credits?|tokens?|calls?|pack).*(?:balance|remain(?:ing)?|left|available|usable)|"
    r"^(?:(?:account|wallet)_?balance|(?:api_?)?key_?(?:balance|remaining)|limit_?remaining|balance_?(?:usd|cny|eur))$|cash.*balance|gift.*balance|grant.*balance|charge.*balance|bonus.*balance|"
    r"total.*balance|available.*(?:balance|amount|credit|quota)|"
    r"remain(?:ing)?.*(?:balance|amount|credit|value)|left.*(?:balance|amount|credit|value)|"
    r"(?:^|_)balance(?:_?(?:in_?)?(?:cents?|fen))?$|(?<!\w)credits?$|(?<!\w)points?$|(?<!\w)integral$|(?<!\w)jifen$|"
    r"代金券.*(?:余额|剩余|可用)|余额|可用额度|剩余额度|剩余积分|可用积分|积分|点数|算力|剩余次数|可用次数|剩余量|余量|资源包)",
    re.I,
)
_SAFE_ROUTING_HEADERS: frozenset[str] = frozenset({
    "x-subject-id",
    "bigmodel-organization",
    "bigmodel-project",
    "x-tenant-id",
    "x-org-id",
    "x-workspace-id",
})


_INACTIVE_ITEM_STATUS_RE = re.compile(
    r"(?:expired|invalid|disabled|exhausted|depleted|used_up|usedup|\bused\b|closed|cancelled|canceled|void|inactive|not_active|已过期|已失效|已用完|已使用|已作废|不可用|已冻结|未生效)",
    re.I,
)
_EXPIRY_KEYS: tuple[str, ...] = (
    "expireTime", "gmtExpire", "endTime", "validEndTime", "expiredTime",
    "expirationTime", "expiryDate", "invalidTime", "effectiveEndTime",
    "expire_time", "end_time", "expired_at", "expires_at", "gmt_expire",
)
_START_KEYS: tuple[str, ...] = (
    "startTime", "gmtStart", "validStartTime", "effectiveStartTime",
    "start_time", "effective_at", "valid_from", "gmt_start",
)
_ID_KEYS: tuple[str, ...] = (
    "couponNo", "voucherNo", "couponCode", "voucherCode", "couponId", "voucherId",
    "coupon_no", "voucher_no", "coupon_id", "voucher_id",
    "instanceId", "instance_id", "packId", "pack_id", "packageId", "package_id",
    "resourceId", "resource_id", "planId", "plan_id", "grantId", "grant_id",
    "cardNo", "sn", "id",
)
_FACE_VALUE_KEYS: tuple[str, ...] = (
    "faceValue", "nominalAmount", "originAmount", "originalAmount", "parValue",
    "denomination", "couponAmount", "totalAmount", "face_value", "initialAmount",
)
_SCOPE_KEYS: tuple[str, ...] = (
    "couponName", "voucherName", "productName", "commodityName", "applicableProducts",
    "applyScope", "scopeName", "productScope", "bizType", "title", "name", "description", "desc",
)
_STATUS_KEYS: tuple[str, ...] = (
    "status", "state", "statusDesc", "statusName", "couponStatus", "voucherStatus",
)


def _parse_timestamp_sec(value: Any, *, end_of_day: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = _safe_float(value)
        if num is None or num <= 0:
            return None
        # Heuristic: >= 1e11 is milliseconds (since year 1973 in ms)
        return num / 1000.0 if num >= 1e11 else num
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit():
        num = _safe_float(s)
        if num is None or num <= 0:
            return None
        return num / 1000.0 if num >= 1e11 else num
    # ISO / YYYY-MM-DD / YYYY-MM-DD HH:MM:SS
    norm = s.replace("Z", "+00:00").replace("/", "-")
    try:
        from datetime import datetime as _dt
        if len(norm) == 10:
            day = _dt.strptime(norm, "%Y-%m-%d")
            if end_of_day:
                from datetime import timedelta
                day += timedelta(days=1)
            return day.timestamp()
        return _dt.fromisoformat(norm).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _is_item_inactive(item: Mapping[str, Any], *, now_ts: float | None = None) -> bool:
    for k in _STATUS_KEYS:
        v = item.get(k)
        if isinstance(v, str) and _INACTIVE_ITEM_STATUS_RE.search(v):
            return True
    for k in ("expired", "isExpired", "invalid", "disabled"):
        if item.get(k) is True:
            return True
    for k in ("isValid", "valid", "usable", "available", "active", "canUse"):
        if item.get(k) is False:
            return True
    cur_ts = time.time() if now_ts is None else now_ts
    for k in _EXPIRY_KEYS:
        if k in item:
            exp_ts = _parse_timestamp_sec(item.get(k), end_of_day=True)
            if exp_ts is not None and exp_ts <= cur_ts:
                return True
    for k in _START_KEYS:
        if k in item:
            start_ts = _parse_timestamp_sec(item.get(k))
            if start_ts is not None and start_ts > cur_ts:
                return True
    return False


def _short_time_label(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        ts = _parse_timestamp_sec(value)
        if ts is None:
            return ""
        try:
            from datetime import datetime as _dt
            return _dt.fromtimestamp(ts).strftime("%Y-%m-%d")
        except (OSError, ValueError, OverflowError):
            return ""
    s = str(value).strip()
    if s.isdigit():
        ts = _parse_timestamp_sec(s)
        if ts is not None:
            try:
                from datetime import datetime as _dt
                return _dt.fromtimestamp(ts).strftime("%Y-%m-%d")
            except (OSError, ValueError, OverflowError):
                return ""
    return s[:10] if len(s) >= 10 else s


def _detect_divisor(key: str, sibling_map: Mapping[str, Any] | None) -> float:
    """Detect minor-unit currency scaling (e.g. ``balanceCent`` / ``amountInFen`` / ``unit: 'FEN'``)."""
    lk = str(key or "").lower()
    if re.search(r"(?:_cents?|cents?$|in_?cents?|_fen$|in_?fen$|fen$)", lk):
        return 100.0
    if isinstance(sibling_map, Mapping):
        for uk in ("unit", "unitType", "currencyUnit", "amountUnit"):
            uv = sibling_map.get(uk)
            if isinstance(uv, str) and uv.strip().upper() in {"FEN", "CENT", "CENTS", "分"}:
                return 100.0
    return 1.0


_AUTH_ERR_CODES: frozenset[str] = frozenset({
    "401", "403", "UNAUTHORIZED", "UNAUTHENTICATED", "NOT_LOGIN", "SESSION_EXPIRED",
    "LOGIN_EXPIRED", "INVALID_SESSION", "TOKEN_EXPIRED", "AUTH_FAILED",
})
_AUTH_ERR_MSG_RE = re.compile(
    r"(?:not\s*login|unauthenticated|unauthorized|session\s*expired|login\s*expired|请登录|未登录|登录已过期|登录失效)",
    re.I,
)


def _looks_like_auth_error_body(body: Any) -> bool:
    """Detect HTTP 200 responses that wrap an authentication/session expiry error in JSON."""
    if not isinstance(body, Mapping):
        return False
    # Never flag a healthy payload that actually carries usable data
    if body.get("success") is True and body.get("data") not in (None, {}, []):
        return False
    for ck in ("code", "errorCode", "errCode", "status", "statusCode"):
        cv = body.get(ck)
        if cv is not None and str(cv).strip().upper() in _AUTH_ERR_CODES:
            return True
    if body.get("success") is False or body.get("data") is None:
        for mk in ("message", "msg", "error", "errMsg", "errorMessage"):
            mv = body.get(mk)
            if isinstance(mv, str) and _AUTH_ERR_MSG_RE.search(mv):
                return True
    return False


def _extract_item_meta(
    item: Mapping[str, Any] | None,
    *,
    fallback_item: Mapping[str, Any] | None = None,
    row_index: int | None = None,
) -> dict[str, Any]:
    """Extract transparent human-readable metadata from a voucher/balance object (with enclosing row fallback)."""
    sources = [m for m in (item, fallback_item) if isinstance(m, Mapping)]
    if not sources:
        return {}
    meta: dict[str, Any] = {}
    if row_index is not None:
        meta["rowIndex"] = row_index
    for src in sources:
        # Only explicit billing state counts. "active" and "valid" just mean eligible.
        if any(src.get(key) is True for key in ("isInUse", "inUse", "isCurrentlyUsed")):
            meta["inUse"] = True
        if "models" not in meta:
            for key in ("modelId", "modelName", "model", "models", "applicableModels", "modelIds"):
                raw = src.get(key)
                values = raw if isinstance(raw, list) else [raw]
                models = [v.strip()[:100] for v in values[:64] if isinstance(v, str) and v.strip()]
                if models:
                    meta["models"] = models
                    break
        if "idField" not in meta:
            for k in _ID_KEYS:
                v = src.get(k)
                if v is not None and not isinstance(v, (dict, list, bool)):
                    sv = str(v).strip()
                    if sv and len(sv) <= 64:
                        meta["idField"] = k
                        meta["idValue"] = sv[:64]
                        break
        if "faceValue" not in meta:
            for k in _FACE_VALUE_KEYS:
                if k in src:
                    fv = _safe_float(src.get(k))
                    if fv is not None and fv > 0:
                        meta["faceValue"] = fv
                        meta["faceKey"] = k
                        break
        if "statusText" not in meta:
            for k in _STATUS_KEYS:
                v = src.get(k)
                if v is not None and not isinstance(v, (dict, list, bool)):
                    sv = str(v).strip()
                    if sv:
                        meta["statusText"] = sv[:32]
                        break
        if "expireTime" not in meta:
            for k in _EXPIRY_KEYS:
                if k in src:
                    lbl = _short_time_label(src.get(k))
                    if lbl:
                        meta["expireTime"] = lbl
                        break
        if "startTime" not in meta:
            for k in _START_KEYS:
                if k in src:
                    lbl = _short_time_label(src.get(k))
                    if lbl:
                        meta["startTime"] = lbl
                        break
        if "scope" not in meta:
            for k in _SCOPE_KEYS:
                v = src.get(k)
                if isinstance(v, str) and v.strip():
                    meta["scope"] = v.strip()[:48]
                    break
                if isinstance(v, list) and v:
                    joined = ", ".join(str(x).strip() for x in v[:3] if isinstance(x, (str, int, float)) and str(x).strip())
                    if joined:
                        meta["scope"] = joined[:48]
                        break
    return meta


def _short_url_label(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    if not parts.netloc:
        return str(url or "")[:40]
    path = parts.path or "/"
    if len(path) > 36:
        path = "…" + path[-35:]
    return f"{parts.netloc}{path}"


def format_recipe_provenance(recipe: Mapping[str, Any]) -> str:
    """Build a compact auditable provenance string without query secrets."""
    src = _short_url_label(str(recipe.get("url") or ""))
    mode = str(recipe.get("mode") or "path")
    if mode == "match":
        mv = str(recipe.get("matchValue") or "")
        tail = mv[-6:] if len(mv) > 6 else mv
        mf = str(recipe.get("matchField") or "id")
        vp = str(recipe.get("valuePath") or recipe.get("jsonPath") or "")
        return f"锁定 {mf}=…{tail} · {vp} @ {src}"
    if mode == "sum":
        return f"合计 {recipe.get('jsonPath') or ''} @ {src}"
    return f"{recipe.get('jsonPath') or ''} @ {src}"


def _unique_active_item(rows: list[Any], key: str, value: str) -> Mapping[str, Any] | None:
    matches = [row for row in rows if isinstance(row, Mapping)
               and row.get(key) is not None and str(row[key]).strip() == value]
    if len(matches) != 1 or _is_item_inactive(matches[0]):
        return None
    return matches[0]


_PICKER_ROW_LIMIT = 200


def _extract_json_path_local(payload: Any, path_expr: str) -> Any:
    cur = payload
    for seg in path_expr.split("."):
        if isinstance(cur, Mapping):
            cur = cur.get(seg)
        elif isinstance(cur, list) and seg.isdecimal() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return None
    return cur


def _recipe_number(
    node: Any, path: str, recipe: Mapping[str, Any], parent: Any = None,
) -> tuple[float | None, str]:
    """Check the field's current units before applying the saved display scale."""
    *ancestors, key = path.split(".")
    for segment in ancestors:
        if not isinstance(node, Mapping):
            return None, "missing"
        if _is_item_inactive(node):
            return None, "not_found"
        parent, node = node, node.get(segment)
    if not isinstance(node, Mapping):
        return None, "missing"
    if _is_item_inactive(node):
        return None, "not_found"
    number, printed = _parse_amount(node.get(key))
    if number is None:
        return None, "missing"
    unit = recipe.get("unit") or ("currency" if recipe.get("currency") else "")
    currency = str(recipe.get("currency") or "").upper()
    divisor = _safe_float(recipe.get("divisor")) or 1.0
    if unit:
        explicit = _field_unit(key, node, parent, printed)
        if explicit and (explicit[0] != unit or (currency and explicit[1] != currency)):
            return None, "unit_changed"
        if unit in {"currency", "quota"} and _detect_divisor(key, node) != divisor:
            return None, "unit_changed"
    if divisor <= 0 or not _valid_quantity(number, str(unit)):
        return None, "missing"
    scaled = number / divisor
    if not math.isfinite(scaled) or abs(scaled) > 100_000_000_000:
        return None, "missing"
    return scaled, "ok"


def _active_rows(payload: Any, path: str) -> tuple[list[Any] | None, Any]:
    """Only follow named lists. A disabled parent invalidates every row beneath it."""
    node, parent = payload, None
    for segment in path.split(".") if path else ():
        if not isinstance(node, Mapping) or _is_item_inactive(node):
            return None, None
        parent, node = node, node.get(segment)
    return (node, parent) if isinstance(node, list) else (None, None)


def _recipe_sum(payload: Any, recipe: Mapping[str, Any]) -> tuple[float | None, str]:
    """Preview and refresh must cover exactly the same set of active rows."""
    parts = str(recipe.get("jsonPath") or "").split(".")
    if parts.count("*") != 1:
        return None, "missing"
    index = parts.index("*")
    rows, parent = _active_rows(payload, ".".join(parts[:index]))
    if rows is None or len(rows) > _PICKER_ROW_LIMIT:
        return None, "missing"
    tail = ".".join(parts[index + 1:])
    amounts = []
    for row in rows:
        if isinstance(row, Mapping) and _is_item_inactive(row):
            continue
        value, status = _recipe_number(row, tail, recipe, parent)
        if value is None:
            return None, status
        if value < 0 or value > 100_000_000_000:
            return None, "missing"
        amounts.append(value)
    return (math.fsum(amounts), "ok") if amounts else (None, "missing")


def resolve_recipe_value(payload: Any, recipe: Mapping[str, Any]) -> tuple[float | None, str]:
    """Resolve a single recipe value deterministically.

    Returns ``(amount, status_code)`` where ``status_code`` is:
    - ``"ok"``: value extracted
    - ``"not_found"``: pinned ``match`` item missing (never falls back to index 0)
    - ``"missing"``: field missing, incomplete or non-numeric
    - ``"unit_changed"``: saved unit, currency or scale no longer matches
    """
    mode = str(recipe.get("mode") or ("sum" if "*" in str(recipe.get("jsonPath") or "") else "path")).lower()
    if mode == "sum":
        return _recipe_sum(payload, recipe)
    target = payload
    parent = None
    match_field = str(recipe.get("matchField") or "").strip()
    match_value = str(recipe.get("matchValue") or "").strip()
    if mode == "match" or (mode == "diff" and (match_field or match_value)):
        if not (match_field and match_value):
            return None, "missing"
        list_path = str(recipe.get("listPath") or "").strip()
        rows, parent = _active_rows(payload, list_path)
        if rows is None:
            return None, "not_found"
        target = _unique_active_item(rows, match_field, match_value)
        if target is None:
            return None, "not_found"
    if mode == "diff":
        total, status = _recipe_number(target, str(recipe.get("totalPath") or ""), recipe, parent)
        if total is None:
            return None, status
        used, status = _recipe_number(target, str(recipe.get("usedPath") or ""), recipe, parent)
        if used is None:
            return None, status
        if total <= 0 or used < 0 or used > total * 1.1:
            return None, "missing"
        return total - used, "ok"
    path = recipe.get("valuePath" if mode == "match" else "jsonPath")
    return _recipe_number(target, str(path or ""), recipe, parent)


def _classify_balance_key(key: str, full_path: str) -> tuple[str, str, int]:
    """Return ``(bucket_kind, display_label, priority)`` for a discovered JSON key."""
    combined = f"{key} {full_path}".lower()
    if re.fullmatch(r"(?:api_?)?key_?(?:balance|remaining)", key, re.I) or (
        key.casefold() in {"limitremaining", "limit_remaining"} and re.search(r"(?:api_?key|(?:^|[. ])keys?[. ])", combined)
    ):
        return "key", "密钥剩余额度", 0
    if re.fullmatch(r"(?:account|wallet)_?balance", key, re.I):
        return "balance", "账户余额", 0
    if "financialinfo.balance" in combined:
        return "total", "实时余额", 0
    if any(k in combined for k in ("voucher", "coupon", "代金券", "优惠券", "抵扣券")):
        return "voucher", "代金券", 0
    if any(k in combined for k in ("percent", "pct", "百分比")):
        return "percent", "套餐剩余", 1
    if any(k in combined for k in ("token",)) and not any(k in combined for k in ("voucher", "coupon")):
        return "tokens", "Token 额度", 1
    if any(k in combined for k in ("point", "integral", "jifen", "score", "积分", "算力")):
        return "points", "积分", 1
    if any(k in combined for k in ("call", "次数")) or re.search(r"(?:remain|left|available|usable).*(?:count|times)", combined):
        return "calls", "可用次数", 1
    if any(k in combined for k in ("resource", "package", "资源包")) and any(k in combined for k in ("remain", "left", "available", "balance", "余量", "剩余", "可用")):
        return "resource_pack", "资源包", 1
    if any(k in combined for k in ("availablebalance", "available_balance", "availableamount", "available_amount", "usable")):
        return "total", "可用余额", 1
    if any(k in combined for k in ("gift", "grant", "bonus", "赠送")):
        return "gift", "赠送金", 2
    if any(k in combined for k in ("cash", "chargebalance", "charge_balance", "topped_up", "toppedup", "现金")):
        return "cash", "现金", 2
    if any(k in combined for k in ("totalbalance", "total_balance")):
        return "total", "总余额", 3
    if any(k in combined for k in ("credit", "点数")):
        return "credits", "点数", 2
    if any(k in combined for k in ("remaining", "remain", "balance", "allowance", "余额", "可用", "剩余", "余量")):
        return "balance", "余额", 2
    return "quota", "额度", 4


_UNIT_HINT_MAP: dict[str, tuple[str, str]] = {
    "POINT": ("points", ""),
    "POINTS": ("points", ""),
    "PTS": ("points", ""),
    "INTEGRAL": ("points", ""),
    "JIFEN": ("points", ""),
    "积分": ("points", ""),
    "SCORE": ("points", ""),
    "CREDIT": ("credits", ""),
    "CREDITS": ("credits", ""),
    "点数": ("credits", ""),
    "点": ("credits", ""),
    "TOKEN": ("tokens", ""),
    "TOKENS": ("tokens", ""),
    "TOK": ("tokens", ""),
    "CALL": ("calls", ""),
    "CALLS": ("calls", ""),
    "TIME": ("calls", ""),
    "TIMES": ("calls", ""),
    "次": ("calls", ""),
    "PERCENT": ("percent", ""),
    "%": ("percent", ""),
    "CNY": ("currency", "CNY"),
    "RMB": ("currency", "CNY"),
    "元": ("currency", "CNY"),
    "USD": ("currency", "USD"),
    "EUR": ("currency", "EUR"),
}


def _explicit_unit(sibling_map: Any, parent_map: Any) -> tuple[str, str] | None:
    for mapping in (sibling_map, parent_map):
        if not isinstance(mapping, Mapping):
            continue
        for key in ("unit", "unitType", "quotaUnit", "balanceUnit", "currency", "currencyCode", "currency_code"):
            value = mapping.get(key)
            if isinstance(value, str) and value.strip():
                token = value.strip().upper()
                if token in _UNIT_HINT_MAP:
                    return _UNIT_HINT_MAP[token]
                if key.startswith("currency"):
                    return "currency", token
    return None


def _valid_quantity(value: float, unit: str) -> bool:
    if unit == "percent":
        return 0 <= value <= 100
    if unit in {"tokens", "calls"}:
        return value >= 0 and value.is_integer()
    return True


def _field_unit(key: str, node: Any, parent: Any, printed: str) -> tuple[str, str] | None:
    explicit = _explicit_unit(node, parent)
    code = re.fullmatch(r"balance_?(usd|cny|eur)", key, re.I)
    if code:
        currency = code.group(1).upper()
        if printed and printed != currency:
            return "conflict", ""
        printed = currency
    # A wallet may include a currency and non-monetary fields in the same object.
    kind = _classify_balance_key(key, key)[0]
    if kind in {"tokens", "calls", "percent", "points"} and (not explicit or explicit[0] == "currency"):
        explicit = (kind, "")
    if printed:
        if explicit and explicit != ("currency", printed):
            return "conflict", ""
        return "currency", printed
    return explicit


def _infer_unit_and_currency(
    url: str,
    key: str,
    kind: str,
    sibling_map: Mapping[str, Any] | None,
    parent_map: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Infer ``(unit, currency)`` from sibling/parent unit metadata, key semantics, or domain."""
    raw = sibling_map.get(key) if sibling_map else None
    explicit = _field_unit(key, sibling_map, parent_map, _parse_amount(raw)[1])
    if explicit:
        return explicit
    # 2. Key-derived semantic kind for non-currency units
    if kind in {"points", "tokens", "calls", "percent"}:
        return kind, ""
    if kind == "credits":
        # OpenRouter credits are USD; generic Chinese/unknown credits are points/点数
        host = _host_of(url)
        if domain_matches(host, ("openrouter.ai",)) or "usd" in key.lower():
            return "currency", "USD"
        return "credits", ""
    if kind == "resource_pack":
        return "quota", ""
    # Only apply a provider default to a known console. A TLD does not imply a currency.
    host = _host_of(url)
    if domain_matches(host, ("openrouter.ai", "siliconflow.com", "moonshot.ai", "z.ai")):
        return "currency", "USD"
    if domain_matches(host, (
        "aliyun.com", "aliyuncs.com", "antdigital.com", "bigmodel.cn", "zhipu.cn",
        "scnet.cn", "siliconflow.cn", "moonshot.cn",
    )):
        return "currency", "CNY"
    return "quota", ""


def extract_routing_headers(req_headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only allowlisted non-secret routing headers from a captured request."""
    if not isinstance(req_headers, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in req_headers.items():
        sk = str(k or "").strip()
        lk = sk.lower()
        if lk in _SAFE_ROUTING_HEADERS and v is not None:
            sv = str(v).strip()
            if (
                sv
                and len(sv) <= 128
                and "\r" not in sk and "\n" not in sk
                and "\r" not in sv and "\n" not in sv
            ):
                out[lk] = sv
    return out


_SENSITIVE_SCHEMA_KEY_RE = re.compile(
    r"(?:phone|mobile|email|mail|cookie|(?:csrf|access|refresh|auth|session|id|jwt|bearer|api|secret|next|page)_?token$|^token$|"
    r"secret|password|passwd|apikey|api_key|accesskey|access_key|"
    r"signature|sign$|auth|csrf|session|idcard|id_card|realname|real_name|nick|avatar|address|ip$|"
    r"userid|user_id|accountid|account_id|subjectid|subject_id|openid|unionid|uid$|owner)",
    re.I,
)
_KEEP_NAME_KEY_RE = re.compile(
    r"(?:model|product|voucher|coupon|pack|plan|status|state|scope|type|unit|currency|title|label)",
    re.I,
)
_RELEVANT_SCHEMA_URL_RE = re.compile(
    r"(?:balance|wallet|voucher|coupon|quota|credit|free|token|pack|billing|expense|finance|cost|asset|usage|limit|plan|subscri|benefit|grant|gift|reward|equity|resource)",
    re.I,
)
_NOISE_SCHEMA_URL_RE = re.compile(
    r"(?:/landing|/package/overview|/meta/|/objects$|/catalog|/market|/docs?/|/banner|/notice|/faq)",
    re.I,
)
_NOISE_SCHEMA_KEY_RE = re.compile(
    r"(?:description|logoUrl|icon|avatar|modelContent|tags|tokenPlanRemark|packageContent)",
    re.I,
)


def _sanitize_schema_value(val: Any, *, key: str = "", depth: int = 0) -> Any:
    if depth > 6:
        return "<max_depth>"
    if val is None or isinstance(val, bool):
        return val
    lk = str(key or "")
    if lk and _SENSITIVE_SCHEMA_KEY_RE.search(lk) and not _KEEP_NAME_KEY_RE.search(lk):
        return "<redacted>"
    if isinstance(val, Mapping):
        out: dict[str, Any] = {}
        kept = 0
        for k, v in val.items():
            sk = str(k)
            if _NOISE_SCHEMA_KEY_RE.search(sk):
                continue
            if kept >= 24:
                out["..."] = f"+{len(val) - kept} keys"
                break
            out[sk] = _sanitize_schema_value(v, key=sk, depth=depth + 1)
            kept += 1
        return out
    if isinstance(val, list):
        sample = [_sanitize_schema_value(x, key=key, depth=depth + 1) for x in val[:4]]
        if len(val) > 4:
            sample.append(f"... +{len(val) - 4} items")
        return sample
    if isinstance(val, (int, float)):
        return val
    s = str(val)
    if re.search(r"sk-[A-Za-z0-9_-]{8,}", s) or re.search(r"Bearer\s+\S+", s, re.I):
        return "<secret>"
    if re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", s):
        return "<email>"
    if re.fullmatch(r"1\d{10}", s):
        return "<phone>"
    if len(s) > 48:
        return s[:48] + "…"
    return s


def sanitize_captures_for_schema(
    records: Iterable[Mapping[str, Any]],
    *,
    allowed_domains: Iterable[str] = (),
    max_endpoints: int = 12,
) -> list[dict[str, Any]]:
    """Strip cookies, query strings, catalog bloat, and PII while keeping JSON shapes for exact adapters."""
    out: list[tuple[int, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        raw_url = str(rec.get("url") or "").strip()
        if not raw_url.startswith(("http://", "https://")) or _IGNORED_URL_RE.search(raw_url):
            continue
        parts = urlsplit(raw_url)
        host = (parts.hostname or "").lower()
        if allowed_domains and not domain_matches(host, allowed_domains):
            continue
        clean_url = f"{parts.scheme}://{parts.netloc}{parts.path or '/'}"
        if _NOISE_SCHEMA_URL_RE.search(clean_url):
            continue
        if not _RELEVANT_SCHEMA_URL_RE.search(clean_url):
            continue
        method = str(rec.get("method") or "GET").upper()
        sig = (method, clean_url)
        if sig in seen:
            continue
        payload = rec.get("payload")
        if payload is None and isinstance(rec.get("body"), str):
            try:
                payload = json.loads(rec["body"])
            except Exception:
                continue
        if not isinstance(payload, (dict, list)):
            continue
        seen.add(sig)
        hdrs = rec.get("headers") if isinstance(rec.get("headers"), Mapping) else {}
        low_u = clean_url.lower()
        prio = 0 if any(k in low_u for k in ("free", "quota", "wallet", "voucher", "coupon", "balance", "benefit", "grant", "equity", "reward", "resource")) else 1
        out.append((
            prio,
            {
                "method": method,
                "url": clean_url,
                "routingHeaders": sorted(str(k).lower() for k in hdrs.keys() if str(k).lower() in _SAFE_ROUTING_HEADERS),
                "sample": _sanitize_schema_value(payload),
            },
        ))
    out.sort(key=lambda pair: pair[0])
    return [entry for _p, entry in out[:max_endpoints]]


def extract_balance_candidates_from_json(
    url: str,
    payload: Any,
    *,
    method: str = "GET",
    req_headers: Mapping[str, Any] | None = None,
    allowed_domains: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Recursively discover balance, voucher, and quota fields inside a captured JSON payload."""
    clean_url = str(url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return []
    if _IGNORED_URL_RE.search(clean_url):
        return []
    host = _host_of(clean_url)
    if allowed_domains and not domain_matches(host, allowed_domains):
        return []
    if payload is None or not isinstance(payload, (dict, list)):
        return []

    routing_headers = extract_routing_headers(req_headers)
    norm_method = str(method or "GET").upper()
    found: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    visited = 0
    max_nodes = 1200
    truncated = False

    def _maybe_add_diff_candidate(
        node: Mapping[str, Any],
        path_parts: list[str],
        parent_map: Mapping[str, Any] | None,
        list_ctx: dict[str, Any] | None,
    ) -> None:
        """Detect ``total - used`` pairs (tokens/points/credits/calls/resource packs) without an explicit remaining key."""
        pairs: tuple[tuple[str, str, str, str], ...] = (
            ("totalTokens", "usedTokens", "tokens", "Token 额度"),
            ("total_tokens", "used_tokens", "tokens", "Token 额度"),
            ("totalPoints", "usedPoints", "points", "积分"),
            ("total_points", "used_points", "points", "积分"),
            ("totalCredits", "usedCredits", "credits", "点数"),
            ("total_credits", "used_credits", "credits", "点数"),
            ("totalCalls", "usedCalls", "calls", "可用次数"),
            ("total_calls", "used_calls", "calls", "可用次数"),
            ("totalQuota", "usedQuota", "quota", "额度"),
            ("total_quota", "used_quota", "quota", "额度"),
            ("total", "used", "", "余量"),
        )
        for t_key, u_key, hint_kind, default_lbl in pairs:
            if t_key not in node or u_key not in node:
                continue
            t_num = _safe_float(node.get(t_key))
            u_num = _safe_float(node.get(u_key))
            if t_num is None or u_num is None or t_num <= 0 or u_num < 0 or u_num > t_num * 1.1:
                continue
            # Only treat generic "total"/"used" when unit metadata makes the meaning unambiguous
            if not hint_kind and not any(uk in node for uk in ("unit", "unitType", "quotaUnit", "balanceUnit")):
                continue
            json_path = ".".join([*path_parts, f"{t_key}-{u_key}"])
            if json_path in seen_paths:
                continue
            seen_paths.add(json_path)
            unit, currency = _infer_unit_and_currency(clean_url, t_key, hint_kind or "quota", node, parent_map)
            used_unit = _infer_unit_and_currency(clean_url, u_key, hint_kind or "quota", node, parent_map)
            if unit == "conflict" or used_unit != (unit, currency):
                continue
            if t_num > 100_000_000_000 or u_num > 100_000_000_000:
                continue
            if not _valid_quantity(t_num, unit) or not _valid_quantity(u_num, unit):
                continue
            divisor = _detect_divisor(t_key, node) if unit in {"currency", "quota"} else 1.0
            rem_num = (t_num - u_num) / divisor
            item_meta = _extract_item_meta(
                node,
                fallback_item=list_ctx.get("rowItem") if list_ctx else None,
                row_index=list_ctx.get("rowIndex") if list_ctx else None,
            )
            item_meta.setdefault("faceValue", t_num / divisor)
            item_meta["derivedDiff"] = True
            entry: dict[str, Any] = {
                "url": clean_url,
                "method": norm_method,
                "jsonPath": json_path,
                "mode": "diff",
                "totalPath": t_key,
                "usedPath": u_key,
                "key": f"{t_key}-{u_key}",
                "kind": hint_kind or "quota",
                "label": f"{default_lbl} (总量-已用)",
                "unit": unit,
                "currency": currency,
                "amount": rem_num,
                "divisor": divisor,
                "headline": format_quota_value(rem_num, currency, unit),
                "headers": routing_headers,
                "sourceKind": "api",
                "replayable": norm_method == "GET",
                "meta": item_meta,
                "_priority": 1,
                "_is_remaining": 0,
                "_is_decimal": 0,
                "_is_sum": 0,
            }
            if list_ctx and item_meta.get("idField") and item_meta.get("idValue"):
                list_len = len(list_ctx["listParts"])
                rel_prefix = path_parts[list_len + 1:]
                entry["listPath"] = ".".join(list_ctx["listParts"])
                entry["matchField"] = item_meta["idField"]
                entry["matchValue"] = item_meta["idValue"]
                entry["totalPath"] = ".".join([*rel_prefix, t_key])
                entry["usedPath"] = ".".join([*rel_prefix, u_key])
            else:
                entry["totalPath"] = ".".join([*path_parts, t_key])
                entry["usedPath"] = ".".join([*path_parts, u_key])
            found.append(entry)
            break

    def _walk(
        node: Any,
        path_parts: list[str],
        parent_map: Mapping[str, Any] | None,
        list_ctx: dict[str, Any] | None,
    ) -> None:
        nonlocal visited, truncated
        if visited >= max_nodes or len(path_parts) > 10:
            truncated = True
            return
        visited += 1
        if isinstance(node, Mapping):
            if _is_item_inactive(node):
                return
            _maybe_add_diff_candidate(node, path_parts, parent_map, list_ctx)
            for k, v in node.items():
                sk = str(k)
                if isinstance(v, (dict, list)):
                    _walk(v, [*path_parts, sk], node, list_ctx)
                    continue
                if isinstance(v, bool) or v is None:
                    continue
                if _IGNORED_KEY_RE.search(sk):
                    continue
                if not _BALANCE_KEY_RE.search(sk):
                    continue
                if not _MONEY_SEMANTIC_RE.search(sk) and not any(w in sk for w in ("余额", "剩余", "可用", "积分", "点数", "算力", "次数", "余量", "资源包")):
                    continue
                num = _safe_float(v)
                if num is None:
                    continue
                json_path = ".".join([*path_parts, sk])
                if json_path in seen_paths:
                    continue
                kind, label, prio = _classify_balance_key(sk, json_path)
                unit, currency = _infer_unit_and_currency(clean_url, sk, kind, node, parent_map)
                divisor = _detect_divisor(sk, node) if unit in {"currency", "quota"} else 1.0
                if divisor > 1.0:
                    num = num / divisor
                is_quantity_unit = unit in {"tokens", "points", "credits", "calls"} or kind == "resource_pack"
                if is_quantity_unit:
                    # Tokens/points/calls legitimately reach millions (e.g. 500,000 or 20,000,000 tokens).
                    if abs(num) > 100_000_000_000:
                        continue
                else:
                    # For currency/voucher strings, reject plain long digit codes (e.g. "923888210745").
                    if divisor == 1.0 and isinstance(v, str):
                        sv = v.replace(",", "").strip()
                        if re.fullmatch(r"\d{7,}", sv):
                            continue
                    if abs(num) > 1_000_000:
                        continue
                    # Pure integers >= 100,000 in currency/voucher fields are almost always IDs/codes/timestamps
                    if divisor == 1.0 and abs(num) >= 100_000 and float(int(num)) == num:
                        continue
                if unit == "conflict" or not _valid_quantity(num, unit):
                    continue
                seen_paths.add(json_path)
                # Filter noisy "quota" fields unless they have a recognizable non-zero balance/voucher meaning
                if kind == "quota" and num == 0:
                    continue
                # Prefer explicit remaining/balance fields over generic amount fields (e.g. 21.93 over faceValue 300)
                low_sk = sk.lower()
                is_remaining = 0 if any(w in low_sk for w in ("remain", "left", "available", "balance", "usable", "余额", "剩余", "可用", "余量")) else 1
                is_decimal = 0 if float(int(num)) != num else 1
                headline = format_quota_value(num, currency, unit)
                item_meta = _extract_item_meta(
                    node,
                    fallback_item=list_ctx.get("rowItem") if list_ctx else None,
                    row_index=list_ctx.get("rowIndex") if list_ctx else None,
                )
                entry: dict[str, Any] = {
                    "url": clean_url,
                    "method": norm_method,
                    "jsonPath": json_path,
                    "mode": "path",
                    "key": sk,
                    "kind": kind,
                    "label": label,
                    "unit": unit,
                    "currency": currency,
                    "amount": num,
                    "headline": headline,
                    "headers": routing_headers,
                    "sourceKind": "api",
                    "replayable": norm_method == "GET",
                    "meta": item_meta,
                    "_priority": prio,
                    "_is_remaining": is_remaining,
                    "_is_decimal": is_decimal,
                    "_is_sum": 0,
                }
                if divisor != 1.0:
                    entry["divisor"] = divisor
                if list_ctx and item_meta.get("idField") and item_meta.get("idValue"):
                    list_len = len(list_ctx["listParts"])
                    value_parts = [*path_parts[list_len + 1:], sk]
                    if value_parts:
                        entry["mode"] = "match"
                        entry["listPath"] = ".".join(list_ctx["listParts"])
                        entry["matchField"] = item_meta["idField"]
                        entry["matchValue"] = item_meta["idValue"]
                        entry["valuePath"] = ".".join(value_parts)
                found.append(entry)
        elif isinstance(node, list):
            if len(node) > _PICKER_ROW_LIMIT:
                truncated = True
            for i, item in enumerate(node[:_PICKER_ROW_LIMIT]):
                next_ctx = (
                    {"listParts": list(path_parts), "rowIndex": i, "rowItem": item}
                    if isinstance(item, Mapping) else list_ctx
                )
                _walk(item, [*path_parts, str(i)], parent_map, next_ctx)

    _walk(payload, [], None, None)

    # Build optional wildcard sum candidates at the END so the user may explicitly opt in.
    # Never silently replace or outrank single records!
    wildcard_groups: dict[str, list[dict[str, Any]]] = {}
    for item in found:
        if item.get("mode") == "diff":
            continue
        parts = item["jsonPath"].split(".")
        if sum(p.isdigit() for p in parts) == 1:
            w_path = ".".join("*" if p.isdigit() else p for p in parts)
            wildcard_groups.setdefault(w_path, []).append(item)
    sum_candidates: list[dict[str, Any]] = []
    for w_path, group in wildcard_groups.items():
        unit_sigs = {(g.get("unit", "currency"), g.get("currency", "")) for g in group}
        if len(group) >= 2 and len(unit_sigs) == 1 and group[0].get("unit") != "percent":
            template = dict(group[0])
            template["jsonPath"] = w_path
            template["mode"] = "sum"
            total_amt, _ = _recipe_sum(payload, template)
            if total_amt is None or total_amt != math.fsum(g["amount"] for g in group):
                continue
            template.pop("listPath", None)
            template.pop("matchField", None)
            template.pop("matchValue", None)
            template.pop("valuePath", None)
            template["meta"] = {"itemCount": len(group), "isSum": True}
            template["amount"] = total_amt
            template["headline"] = format_quota_value(total_amt, template.get("currency", ""), template.get("unit", "currency"))
            template["label"] = f"{template['label']} ({len(group)}项合计)"
            template["_is_sum"] = 1  # ALWAYS ranked below single records
            sum_candidates.append(template)

    # Preserve distinct records for the searchable picker, even when the model is late in the list.
    singles = [it for it in found if not it.get("_is_sum")]
    singles.sort(key=lambda x: (
        0 if x["amount"] > 0 else (1 if x["amount"] < 0 else 2),
        x["_is_remaining"],
        0 if x["replayable"] else 1,
        x["_priority"],
        x["_is_decimal"],
        abs(x["amount"]),
    ))
    sum_candidates.sort(key=lambda x: (x["_is_remaining"], x["_priority"], x["amount"]))
    combined = singles[:_PICKER_ROW_LIMIT] + sum_candidates[:4]
    for item in combined:
        if truncated or len(singles) > _PICKER_ROW_LIMIT or len(sum_candidates) > 4:
            item["partialResults"] = True
        # Array indexes change on renewal or reordering. Do not advertise a durable binding.
        if item.get("mode") != "sum" and any(s.isdigit() for s in item["jsonPath"].split(".")):
            list_path = item.get("listPath") or ""
            rows = _extract_json_path_local(payload, list_path) if list_path else payload
            if (not item.get("matchValue") or not isinstance(rows, list)
                    or any(s.isdigit() for s in list_path.split("."))
                    or _unique_active_item(rows, item["matchField"], item["matchValue"]) is None):
                item["replayable"] = False
        item.pop("_priority", None)
        item.pop("_is_remaining", None)
        item.pop("_is_decimal", None)
        item.pop("_is_sum", None)
    return combined


def recipe_from_candidate(cand: Mapping[str, Any], *, pinned: bool = True) -> dict[str, Any] | None:
    """Convert a selected candidate dict into a deterministic, auditable replay recipe."""
    if not isinstance(cand, Mapping):
        return None
    url = str(cand.get("url") or "").strip()
    json_path = str(cand.get("jsonPath") or "").strip()
    if not (url.startswith(("http://", "https://")) and json_path):
        return None
    if not cand.get("replayable", False) or str(cand.get("method") or "GET").upper() != "GET":
        return None
    mode = str(cand.get("mode") or ("sum" if "*" in json_path else "path")).lower()
    unit = str(cand.get("unit") or ("currency" if cand.get("currency") else "quota")).lower()
    currency = str(cand.get("currency") or "").upper() if unit == "currency" else ""
    recipe: dict[str, Any] = {
        "url": url,
        "jsonPath": json_path,
        "mode": mode,
        "kind": str(cand.get("kind") or "balance"),
        "label": str(cand.get("label") or "余额"),
        "unit": unit,
        "currency": currency,
        "headers": dict(cand.get("headers") or {}),
        "pinned": bool(pinned),
    }
    div = _safe_float(cand.get("divisor"))
    if div and div > 1.0:
        recipe["divisor"] = div
    if mode == "match":
        for k in ("listPath", "matchField", "matchValue", "valuePath"):
            v = str(cand.get(k) or "").strip()
            if not v and k != "listPath":
                return None
            recipe[k] = v
    elif mode == "diff":
        for k in ("totalPath", "usedPath"):
            v = str(cand.get(k) or "").strip()
            if not v:
                return None
            recipe[k] = v
        for k in ("listPath", "matchField", "matchValue"):
            v = str(cand.get(k) or "").strip()
            if v:
                recipe[k] = v
    return recipe


def select_auto_recipes(candidates: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Select the best distinct read-only ``GET`` balance/voucher recipes (never auto-sums)."""
    replayable = [
        dict(c) for c in candidates
        if isinstance(c, Mapping) and c.get("replayable") and str(c.get("method") or "GET").upper() == "GET"
        and str(c.get("url") or "").startswith(("http://", "https://"))
        and str(c.get("jsonPath") or "").strip()
        and str(c.get("mode") or "") != "sum"
        and "*" not in str(c.get("jsonPath") or "")
    ]
    if not replayable:
        return []
    selected: list[dict[str, Any]] = []
    seen_buckets: set[tuple[str, str]] = set()
    # Keep at most 1 recipe per (kind, url) and at most 4 total (e.g., voucher + cash + total)
    for c in replayable:
        sig = (str(c.get("kind") or "balance"), str(c.get("url") or ""))
        if sig in seen_buckets:
            continue
        seen_buckets.add(sig)
        recipe = recipe_from_candidate(c, pinned=False)
        if recipe is not None:
            selected.append(recipe)
        if len(selected) >= 4:
            break
    return selected


def _bucket_priority(bucket: Mapping[str, Any]) -> tuple[bool, bool, bool]:
    return (
        bucket.get("kind") != "total",
        not _safe_float(bucket.get("amount")),
        bucket.get("kind") != "voucher",
    )


def _summarize_buckets_with_unit(buckets: Iterable[Mapping[str, Any]]) -> tuple[str, str, float | None, str, str]:
    """Turn captured/replayed buckets into ``(headline, detail, primary_amount, currency, primary_unit)``.

    Safety rules:
    - Never sums amounts with different currencies (e.g. USD + CNY).
    - Keeps cash, gifts and vouchers separate even for the same URL.
    - Prefers explicit ``total`` over individual sub-buckets when both exist.
    """
    items = [dict(b) for b in buckets if isinstance(b, Mapping) and _safe_float(b.get("amount")) is not None]
    if not items:
        return "", "", None, "", ""
    default_currency = str(items[0].get("currency") or "").upper()
    # Even in one response, cash and vouchers can have different restrictions.
    parts: list[str] = []
    ordered = sorted(items, key=_bucket_priority)
    primary = ordered[0]
    p_amt = _safe_float(primary.get("amount")) or 0.0
    p_unit = str(primary.get("unit") or ("currency" if primary.get("currency") else "quota")).lower()
    p_cur = str(primary.get("currency") or (default_currency if p_unit == "currency" else "")).upper()
    for b in ordered:
        lbl = str(b.get("label") or "余额")
        amt = _safe_float(b.get("amount")) or 0.0
        b_unit = str(b.get("unit") or ("currency" if b.get("currency") else p_unit)).lower()
        b_cur = str(b.get("currency") or (p_cur if b_unit == "currency" else "")).upper()
        seg = f"{lbl} {format_quota_value(amt, b_cur, b_unit)}"
        if seg not in parts:
            parts.append(seg)
    return format_quota_value(p_amt, p_cur, p_unit), " · ".join(parts[:3]), p_amt, p_cur, p_unit


def summarize_buckets(buckets: Iterable[Mapping[str, Any]]) -> tuple[str, str, float | None, str]:
    """Turn captured/replayed buckets into ``(headline, detail, primary_amount, currency)``."""
    headline, detail, primary_amount, currency, _unit = _summarize_buckets_with_unit(buckets)
    return headline, detail, primary_amount, currency


def query_auto_recipes_with_cookie(
    provider_id: str,
    cookie_header: str,
    recipes: Iterable[Mapping[str, Any]],
    *,
    cookie_entries: Iterable[Mapping[str, Any]] | None = None,
    fallback_domain: str = "",
    http_get,
    console_url: str = "",
) -> dict[str, Any] | None:
    """Replay locked/saved read-only ``GET`` balance/voucher recipes using scoped Cookies."""
    recipe_list = [dict(r) for r in recipes if isinstance(r, Mapping) and str(r.get("url") or "").startswith(("http://", "https://"))]
    if not recipe_list or (not cookie_header and not cookie_entries):
        return None

    # Cache GET responses by URL so multiple fields on the same endpoint only hit the server once.
    resp_cache: dict[str, tuple[int, Any, str]] = {}
    buckets: list[dict[str, Any]] = []
    saw_auth_error = False
    saw_pinned_not_found = False
    last_err = ""
    last_cookie_hdr = cookie_header

    for r in recipe_list:
        url = str(r["url"])
        if url not in resp_cache:
            scoped_cookie = build_cookie_header_for_url(
                cookie_entries, url, fallback_header=cookie_header, fallback_domain=fallback_domain,
            )
            if not scoped_cookie:
                if has_expired_cookies_for_url(cookie_entries, url):
                    saw_auth_error = True
                    last_err = "登录已过期（Cookie 已过期）"
                else:
                    last_err = "无适用于该接口域名的 Cookie"
                resp_cache[url] = (0, None, last_err)
                continue
            last_cookie_hdr = scoped_cookie
            origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            headers = {
                "Cookie": scoped_cookie,
                "Origin": origin,
                "Referer": console_url or origin,
            }
            extra_h = r.get("headers")
            if isinstance(extra_h, Mapping):
                for hk, hv in extra_h.items():
                    sk = str(hk or "").strip()
                    sv = str(hv or "").strip()
                    if (
                        sk.lower() in _SAFE_ROUTING_HEADERS
                        and sv
                        and "\r" not in sk and "\n" not in sk
                        and "\r" not in sv and "\n" not in sv
                    ):
                        headers[sk] = sv
            status, body, _rh, err = http_get(url, headers)
            resp_cache[url] = (status, body, err)
        status, body, err = resp_cache[url]
        if status in {401, 403}:
            saw_auth_error = True
            last_err = err or f"HTTP {status}"
            continue
        if status != 200 or body is None:
            last_err = err or f"HTTP {status}"
            continue
        if _looks_like_auth_error_body(body):
            saw_auth_error = True
            last_err = "登录已过期（接口返回鉴权错误）"
            continue
        num, val_status = resolve_recipe_value(body, r)
        if val_status == "unit_changed" and r.get("pinned"):
            return {
                "providerId": provider_id, "status": "error", "source": "auto_cookie",
                "adapter": "auto_cookie", "headline": "额度单位已变化",
                "detail": "币种、单位或金额换算方式已变化，请重新选择额度",
                "consoleUrl": console_url, "checkedAt": time.time(), "cached": False, "error": "",
            }
        if val_status == "not_found" and r.get("pinned"):
            saw_pinned_not_found = True
            last_err = f"未找到已锁定条目 {r.get('matchField')}={r.get('matchValue')}"
            continue
        if num is None:
            continue
        unit = str(r.get("unit") or ("currency" if r.get("currency") else "currency")).lower()
        cur = str(r.get("currency") or ("CNY" if unit == "currency" else "")).upper()
        buckets.append({
            "kind": str(r.get("kind") or "balance"),
            "label": str(r.get("label") or "余额"),
            "amount": num,
            "unit": unit,
            "currency": cur,
            "headline": format_quota_value(num, cur, unit),
            "url": url,
            "pinned": bool(r.get("pinned")),
            "mode": str(r.get("mode") or "path"),
            "provenance": format_recipe_provenance(r),
        })

    if buckets:
        primary = min(buckets, key=_bucket_priority)
        headline, detail, amount, currency, primary_unit = _summarize_buckets_with_unit(buckets)
        primary_unit = primary_unit or ("currency" if currency else "quota")
        is_pinned = any(b.get("pinned") for b in buckets)
        if is_pinned and len(buckets) == 1 and buckets[0].get("mode") == "match":
            tag = "已锁定单条"
        elif is_pinned and len(buckets) == 1 and buckets[0].get("mode") == "diff":
            tag = "总量-已用"
        elif is_pinned:
            tag = "已锁定字段"
        else:
            tag = "自动捕捉"
        return {
            "providerId": provider_id,
            "status": "ok",
            "source": "auto_cookie",
            "adapter": "auto_cookie",
            "headline": headline,
            "detail": f"{detail} · {tag}" if detail else f"{tag} · Cookie",
            "provenance": primary.get("provenance", ""),
            "scope": {"cash": "现金余额", "gift": "赠送额度", "voucher": "代金券", "total": "总额", "key": "密钥限额"}.get(
                primary.get("kind"), "控制台字段",
            ),
            "currency": currency,
            "remaining": amount,
            "unit": primary_unit,
            "buckets": buckets,
            "consoleUrl": console_url,
            "checkedAt": time.time(),
            "cached": False,
            "error": "",
        }
    if saw_auth_error:
        return {
            "providerId": provider_id,
            "status": "error",
            "source": "auto_cookie",
            "adapter": "auto_cookie",
            "headline": "登录已过期",
            "detail": "请点击「重新登录」更新登录态",
            "consoleUrl": console_url,
            "checkedAt": time.time(),
            "cached": False,
            "error": _redact_cookie(last_err, last_cookie_hdr),
        }
    if saw_pinned_not_found:
        return {
            "providerId": provider_id,
            "status": "error",
            "source": "auto_cookie",
            "adapter": "auto_cookie",
            "headline": "锁定项已失效或未找到",
            "detail": "该记录已失效、编号重复或未找到，请重新选择额度",
            "consoleUrl": console_url,
            "checkedAt": time.time(),
            "cached": False,
            "error": _redact_cookie(last_err, last_cookie_hdr),
        }
    return None
