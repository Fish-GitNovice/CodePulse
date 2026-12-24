"""Unified provider quota, balance, rate-limit window, and local budget queries.

Four-tier lookup strategy so adding new providers never requires rewriting the UI:
1. Built-in verified adapters for providers exposing balance/key APIs to standard keys
   (DeepSeek, Moonshot/Kimi, SiliconFlow, OpenRouter).
2. Generic OneAPI/NewAPI-style billing probe for custom ``openai-compat`` relays
   (negative-cached when unsupported so it does not spam 404/401/403 endpoints).
3. Passively captured rate-limit headers from recent chat responses (zero extra calls).
4. Optional user-configured custom JSON endpoint template and/or local budget tracking
   backed by ``usage_stats`` telemetry.

Security invariants:
- API keys never leave Python and are redacted from every error string and payload.
- Optional per-provider budgets and custom endpoint templates live in
  ``~/.codepulse/provider_quotas.json`` (no secrets stored).
- JSON path extraction uses simple dotted key / index lookup (never ``eval``).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
from contextlib import contextmanager
import hashlib
import http.client
import io
import json
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
import httpx
import zlib

from . import userdirs
from .provider_quota_cookie import (
    _format_money,
    _redact_cookie,
    build_cookie_header_for_url,
    console_profile_for,
    domain_matches,
    get_provider_cookie_meta,
    has_expired_cookies_for_url,
    list_cookie_meta,
    load_provider_cookie_session,
    query_auto_recipes_with_cookie,
    query_scnet_with_cookie,
    query_siliconflow_with_cookie,
)
from .http_redirects import same_http_origin
from .public_http import PinnedTransport, http_url, open_public_stream
from .usage_stats import (
    _APPROX_CNY_PER_USD,
    model_price,
    collect_usage_dataset,
    format_tokens_compact,
)

_LOG = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 6.0
MAX_RESPONSE_BYTES = 512 * 1024
POSITIVE_CACHE_TTL_SEC = 60.0
NEGATIVE_CACHE_TTL_SEC = 3600.0
TRANSIENT_ERROR_CACHE_TTL_SEC = 30.0
RATE_LIMIT_TTL_SEC = 300.0
_ONEAPI_UNLIMITED_THRESHOLD = 100_000_000.0
_QUOTA_CONFIG_FILE = "provider_quotas.json"
_HTTP_4XX_NON_TRANSIENT_RE = re.compile(r"\bHTTP 4(?!08\b|29\b)\d\d\b")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


@dataclass(frozen=True)
class RateLimitSnapshot:
    """Latest rate-limit window values captured passively from LLM HTTP headers."""

    remaining_tokens: int | None = None
    limit_tokens: int | None = None
    reset_tokens: str = ""
    remaining_requests: int | None = None
    limit_requests: int | None = None
    captured_at: float = 0.0


@dataclass(frozen=True)
class QuotaSettings:
    """Non-secret user settings stored per provider id."""

    budgets: dict[str, dict[str, Any]]
    custom_endpoints: dict[str, dict[str, Any]]


_STORE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_HEADER_LOCK = threading.Lock()

_QUOTA_CACHE: dict[str, tuple[float, float, str, dict[str, Any]]] = {}  # id -> (ts, ttl, fp, payload)
_QUOTA_GENERATIONS: dict[str, int] = {}
_LATEST_QUERIES: dict[str, object] = {}
_GLOBAL_GENERATION: int = 0
_RATE_LIMITS: dict[str, RateLimitSnapshot] = {}

_CONSOLE_URLS: dict[str, str] = {
    "deepseek": "https://platform.deepseek.com/usage",
    "moonshot": "https://platform.moonshot.cn/console/account",
    "siliconflow": "https://cloud.siliconflow.cn/account/ak",
    "openrouter": "https://openrouter.ai/settings/credits",
    "openai": "https://platform.openai.com/settings/organization/billing/overview",
    "anthropic": "https://console.anthropic.com/settings/billing",
    "gemini": "https://aistudio.google.com/plan_information",
    "dashscope": "https://billing-cost.console.aliyun.com/",
    "zhipu": "https://open.bigmodel.cn/usercenter/proj-mgmt/rate-limits",
    "glm-coding": "https://open.bigmodel.cn/usercenter/proj-mgmt/rate-limits",
    "minimax": "https://platform.minimaxi.com/user-center/payment/balance",
    "kimi-coding": "https://www.kimi.com/code/console",
    "tencent-tokenhub": "https://console.cloud.tencent.com/tokenhub",
    "tencent-tokenhub-sg": "https://console.cloud.tencent.com/tokenhub",
    "tencent-coding": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan-hy": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan-pro": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan-lite": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan-pro-sg": "https://console.cloud.tencent.com/tokenhub",
    "tencent-token-plan-lite-sg": "https://console.cloud.tencent.com/tokenhub",
}

_KNOWN_UNSUPPORTED_PRESETS: frozenset[str] = frozenset({
    "openai",
    "anthropic",
    "gemini",
    "dashscope",
    "minimax",
    "kimi-coding",
    "tencent-tokenhub",
    "tencent-tokenhub-sg",
    "tencent-coding",
    "tencent-token-plan",
    "tencent-token-plan-hy",
    "tencent-token-plan-pro",
    "tencent-token-plan-lite",
    "tencent-token-plan-pro-sg",
    "tencent-token-plan-lite-sg",
})


# ── Helpers ────────────────────────────────────────────────────────────────


def quota_settings_path() -> Path:
    return userdirs.path(_QUOTA_CONFIG_FILE)


def _mask_secret(text: str, api_key: str) -> str:
    clean = str(text or "")
    key = str(api_key or "").strip()
    if key and key != "local":
        clean = clean.replace(key, "••••")
    return clean[:240]


def _safe_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _safe_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return None


def _origin_of(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _host_of(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    return (urlsplit(raw).hostname or "").lower()


def estimate_remaining_tokens(
    amount: float | None, currency: str, model: str, *, timestamp: float | None = None,
) -> int | None:
    """Reference estimate for 80% uncached input and 20% output."""
    if amount is None or not math.isfinite(amount) or amount <= 0:
        return None
    price = model_price(model, currency.upper(), timestamp)
    if price is None:
        return None
    tokens = amount * 1_000_000 / (0.8 * price.fresh + 0.2 * price.output)
    return int(tokens) if math.isfinite(tokens) else None


def _match_scnet_grant(saved: dict[str, Any], rows: list[dict[str, Any]]) -> int | None:
    old = saved.get("quotaRecords") or []
    index = saved.get("selectedRecord")
    if not isinstance(index, int) or not 0 <= index < len(old):
        return None
    grant = old[index]
    if not grant.get("model") or not grant.get("total") or not grant.get("expiry"):
        return None
    def matches(row: dict[str, Any]) -> bool:
        return all(row.get(k) == grant.get(k) for k in ("model", "total", "expiry", "received"))

    found = [i for i, row in enumerate(rows) if matches(row)]
    return found[0] if len(found) == 1 and sum(map(matches, old)) == 1 else None


def _apply_model_quota(payload: dict[str, Any], model: str) -> None:
    if "selectedRecord" in payload:
        return
    by_model = payload.get("byModel")
    if payload.get("adapter") != "scnet_cookie" or not isinstance(by_model, dict) or not by_model:
        return
    if "accountQuota" not in payload:
        payload["accountQuota"] = {k: payload.get(k) for k in ("headline", "remaining", "total", "used", "detail")}
    account = payload["accountQuota"]
    payload.update(account)
    payload["scope"] = "全部模型合计"
    full_name = model.strip().casefold()
    target = full_name.rsplit("/", 1)[-1]
    records = payload.get("quotaRecords") or []
    if records:
        matching = [r for r in records if r["model"].casefold() == full_name]
        if not matching and target:
            matching = [r for r in records if ("/" not in full_name or "/" not in r["model"])
                        and r["model"].casefold().rsplit("/", 1)[-1] == target]
        if len(matching) != 1:
            payload.update(
                headline=f"{len(by_model)} 个模型 · {len(records)} 条", remaining=None, total=None, used=None,
                scope="查看模型额度", detail=f"{model} 有多条额度，请重选一条" if matching else "点击查看各模型额度",
            )
            return
        row = matching[0]
        payload.update(scope="当前模型", remaining=row["remaining"], total=row.get("total"), used=None,
                       headline=f"{format_tokens_compact(int(row['remaining']))} tok",
                       detail=f"{row['model']} · 点击查看 {len(records)} 条额度")
        return
    values = [v for name, v in by_model.items() if name.strip().casefold() == full_name]
    if not values and target:
        values = [v for name, v in by_model.items()
                  if ("/" not in full_name or "/" not in name) and name.strip().casefold().rsplit("/", 1)[-1] == target]
    if len(values) == 1:
        payload.update(
            scope="当前模型", remaining=values[0], total=None, used=None,
            headline=f"{format_tokens_compact(int(values[0]))} tok",
            detail=f"{model} · 全部模型合计 {account['headline']}",
        )


def _update_estimate(payload: dict[str, Any], model: str) -> None:
    # A voucher, dashboard field or snapshot may have its own eligibility rules.
    payload["estimatedTokens"] = None
    payload.pop("estimateBasis", None)
    if (payload.get("status") != "ok" or payload.get("unit") != "currency"
            or payload.get("source") != "builtin" or payload.get("available") is False):
        return
    now = time.time()
    currency = str(payload.get("currency") or "")
    amount = _safe_float(payload.get("remaining"))
    key_remaining = _safe_float(payload.get("keyRemaining"))
    if key_remaining is not None and amount is not None:
        amount = min(key_remaining, amount)
    tokens = estimate_remaining_tokens(amount, currency, model, timestamp=now)
    price = model_price(model, currency, now)
    if tokens is not None and price:
        payload["estimatedTokens"] = tokens
        payload["estimateBasis"] = f"{model} · {price.basis} · 输入 80% 未命中缓存 / 输出 20%"
        if key_remaining is not None:
            payload["estimateBasis"] += " · 受当前密钥限额约束"


def extract_json_path(payload: Any, path_expr: str) -> Any:
    """Safely extract a nested field via dotted path (e.g. ``data.balance`` or ``items.0.val``)."""
    cur = payload
    for segment in str(path_expr or "").strip().split("."):
        seg = segment.strip()
        if not seg:
            continue
        if isinstance(cur, Mapping):
            if seg not in cur:
                return None
            cur = cur[seg]
        elif isinstance(cur, list):
            if not seg.isdigit():
                return None
            idx = int(seg)
            if idx < 0 or idx >= len(cur):
                return None
            cur = cur[idx]
        else:
            return None
    return cur


_OFFICIAL_NO_ONEAPI_HOST_SUFFIXES: tuple[str, ...] = (
    "openai.com",
    "anthropic.com",
    "googleapis.com",
    "aliyuncs.com",
    "minimaxi.com",
    "minimax.chat",
    "minimax.io",
    "kimi.com",
    "cloud.tencent.com",
    "tencentcloudapi.com",
    "bigmodel.cn",
    "z.ai",
)


def _host_matches_suffixes(host: str, suffixes: Iterable[str]) -> bool:
    clean = str(host or "").strip().lower().strip(".")
    if not clean:
        return False
    for suffix in suffixes:
        s = suffix.strip().lower().strip(".")
        if clean == s or clean.endswith("." + s):
            return True
    return False


def _should_skip_oneapi_probe(provider_key: str, base_url: str) -> bool:
    """Skip OneAPI/NewAPI billing probe only for official non-OneAPI hosts."""
    key = str(provider_key or "").strip().lower()
    host = _host_of(base_url)
    if not host:
        return key in _KNOWN_UNSUPPORTED_PRESETS or key in {"zhipu", "glm-coding"}
    return _host_matches_suffixes(host, _OFFICIAL_NO_ONEAPI_HOST_SUFFIXES)


def _console_url_for(provider_key: str, base_url: str) -> str:
    host = _host_of(base_url)
    if host == "api.moonshot.ai":
        return "https://platform.moonshot.ai/console/account"
    if host == "api.siliconflow.com":
        return "https://cloud.siliconflow.com/account/ak"
    if provider_key in _CONSOLE_URLS:
        return _CONSOLE_URLS[provider_key]
    if host.endswith("deepseek.com"):
        return _CONSOLE_URLS["deepseek"]
    if host.endswith("openrouter.ai"):
        return _CONSOLE_URLS["openrouter"]
    if host.endswith("moonshot.cn"):
        return _CONSOLE_URLS["moonshot"]
    if host.endswith("siliconflow.cn"):
        return _CONSOLE_URLS["siliconflow"]
    return ""


def _resolve_console_url(provider_key: str, base_url: str, cookie_console_url: str = "") -> str:
    """Resolve console URL consistently across overview and live queries."""
    url = _console_url_for(provider_key, base_url)
    if url:
        return url
    saved = str(cookie_console_url or "").strip()
    has_valid_saved = bool(saved and _origin_of(saved))
    profile = console_profile_for(provider_key, base_url)
    if profile is not None and profile.login_url:
        if has_valid_saved and profile.label == "提供商控制台":
            return saved
        return profile.login_url
    if has_valid_saved:
        return saved
    return ""


def _base_payload(
    provider_id: str,
    *,
    status: str,
    source: str = "none",
    adapter: str = "",
    headline: str = "",
    detail: str = "",
    currency: str = "",
    remaining: float | None = None,
    total: float | None = None,
    used: float | None = None,
    unit: str = "",
    console_url: str = "",
    error: str = "",
    cached: bool = False,
    budget: dict[str, Any] | None = None,
    custom_endpoint: dict[str, Any] | None = None,
    transient: bool | None = None,
    scope: str = "",
    checked_at: float | None = None,
    remaining_pct: float | None = None,
) -> dict[str, Any]:
    if checked_at is None:
        checked_at = time.time() if status in {"ok", "window", "local_budget", "error"} else 0.0
    out: dict[str, Any] = {
        "scope": scope,
        "remainingPct": remaining_pct,
        "providerId": provider_id,
        "status": status,
        "source": source,
        "adapter": adapter,
        "headline": headline,
        "detail": detail,
        "currency": currency,
        "remaining": remaining,
        "total": total,
        "used": used,
        "unit": unit,
        "estimatedTokens": None,
        "consoleUrl": console_url,
        "error": error,
        "checkedAt": checked_at,
        "cached": cached,
        "budget": budget,
        "customEndpoint": custom_endpoint,
    }
    if transient is not None:
        out["transient"] = bool(transient)
    return out


# ── Local JSON store (budgets & custom endpoints) ──────────────────────────


def load_quota_settings(path: Path | None = None) -> QuotaSettings:
    target = path or quota_settings_path()
    with _STORE_LOCK:
        if not target.is_file():
            return QuotaSettings(budgets={}, custom_endpoints={})
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            _LOG.debug("读取 provider_quotas.json 失败", exc_info=True)
            return QuotaSettings(budgets={}, custom_endpoints={})
    if not isinstance(raw, dict):
        return QuotaSettings(budgets={}, custom_endpoints={})
    budgets_raw = raw.get("budgets")
    custom_raw = raw.get("customEndpoints")
    budgets = {
        str(k): dict(v)
        for k, v in (budgets_raw.items() if isinstance(budgets_raw, dict) else ())
        if isinstance(v, dict)
    }
    custom_endpoints = {
        str(k): dict(v)
        for k, v in (custom_raw.items() if isinstance(custom_raw, dict) else ())
        if isinstance(v, dict)
    }
    return QuotaSettings(budgets=budgets, custom_endpoints=custom_endpoints)


def _save_quota_settings(settings: QuotaSettings, path: Path | None = None) -> None:
    target = path or quota_settings_path()
    with _STORE_LOCK:
        existing: dict[str, Any] = {}
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = dict(raw)
            except Exception:
                _LOG.debug("读取现有 provider_quotas.json 失败，将重写", exc_info=True)
        existing["budgets"] = settings.budgets
        existing["customEndpoints"] = settings.custom_endpoints
        target.parent.mkdir(parents=True, exist_ok=True)
        from .mutations import atomic_write

        atomic_write(target, json.dumps(existing, ensure_ascii=False, indent=2), mode=0o600)


def _normalize_budget_entry(
    limit: float | None,
    unit: str = "tokens",
    period: str = "month",
) -> dict[str, Any] | None:
    if limit is None or limit <= 0:
        return None
    norm_unit = str(unit or "tokens").lower()
    if norm_unit not in {"tokens", "usd", "cny"}:
        norm_unit = "tokens"
    norm_period = str(period or "month").lower()
    if norm_period not in {"month", "total"}:
        norm_period = "month"
    return {"limit": float(limit), "unit": norm_unit, "period": norm_period}


def _normalize_custom_endpoint_entry(
    url: str,
    json_path: str = "data.balance",
    currency: str = "USD",
    header: str = "Authorization",
    prefix: str = "Bearer ",
) -> dict[str, Any] | None:
    clean_url = str(url or "").strip()
    if not clean_url:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in clean_url):
        raise ValueError("自定义查询地址包含非法控制字符")
    try:
        parts = urlsplit(clean_url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("自定义查询地址必须是有效的 http(s) URL") from exc
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("自定义查询地址必须是有效的 http(s) URL（不含账号密码且端口合法）")
    if parts.scheme != "https" and parts.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("非本机自定义查询地址必须使用 HTTPS")
    clean_path = str(json_path or "").strip()
    if not clean_path:
        raise ValueError("请填写 JSON 字段路径（例如 data.balance）")
    clean_currency = str(currency or "").strip().upper()[:8]
    clean_header = str(header or "Authorization").strip() or "Authorization"
    if not _HEADER_NAME_RE.fullmatch(clean_header):
        raise ValueError("鉴权请求头名称格式无效")
    clean_prefix = str(prefix if prefix is not None else "Bearer ")
    if any(ord(c) < 32 or ord(c) == 127 for c in clean_prefix):
        raise ValueError("鉴权请求头值前缀包含非法控制字符")
    return {
        "url": clean_url,
        "jsonPath": clean_path,
        "currency": clean_currency,
        "header": clean_header,
        "prefix": clean_prefix,
    }


def save_provider_budget(
    provider_id: str,
    limit: float | None,
    unit: str = "tokens",
    period: str = "month",
    *,
    path: Path | None = None,
) -> dict[str, Any] | None:
    """Persist or clear a local budget for ``provider_id``. Returns normalized dict or None."""
    pid = str(provider_id or "").strip()
    if not pid:
        raise ValueError("缺少提供商标识")
    entry = _normalize_budget_entry(limit, unit=unit, period=period)
    settings = load_quota_settings(path)
    if entry is None:
        settings.budgets.pop(pid, None)
    else:
        settings.budgets[pid] = entry
    _save_quota_settings(settings, path)
    invalidate_quota_cache(pid)
    return entry


def save_provider_custom_endpoint(
    provider_id: str,
    url: str,
    json_path: str = "data.balance",
    currency: str = "USD",
    header: str = "Authorization",
    prefix: str = "Bearer ",
    *,
    path: Path | None = None,
) -> dict[str, Any] | None:
    """Persist or clear a declarative custom balance query endpoint for ``provider_id``."""
    pid = str(provider_id or "").strip()
    if not pid:
        raise ValueError("缺少提供商标识")
    entry = _normalize_custom_endpoint_entry(
        url,
        json_path=json_path,
        currency=currency,
        header=header,
        prefix=prefix,
    )
    settings = load_quota_settings(path)
    if entry is None:
        settings.custom_endpoints.pop(pid, None)
    else:
        settings.custom_endpoints[pid] = entry
    _save_quota_settings(settings, path)
    invalidate_quota_cache(pid)
    return entry


def save_provider_quota_config(
    provider_id: str,
    *,
    has_budget: bool = False,
    budget: Mapping[str, Any] | None = None,
    has_custom_endpoint: bool = False,
    custom_endpoint: Mapping[str, Any] | None = None,
    path: Path | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate and atomically persist budget and custom endpoint together (no partial writes)."""
    pid = str(provider_id or "").strip()
    if not pid:
        raise ValueError("缺少提供商标识")
    next_budget: dict[str, Any] | None = None
    if has_budget and isinstance(budget, Mapping) and budget.get("limit") not in (None, "", 0, "0"):
        limit_val = float(budget.get("limit"))
        if limit_val != limit_val:
            raise ValueError("预算上限格式无效")
        next_budget = _normalize_budget_entry(
            limit_val,
            unit=str(budget.get("unit") or "tokens"),
            period=str(budget.get("period") or "month"),
        )
    next_custom: dict[str, Any] | None = None
    if has_custom_endpoint and isinstance(custom_endpoint, Mapping) and str(custom_endpoint.get("url") or "").strip():
        next_custom = _normalize_custom_endpoint_entry(
            str(custom_endpoint.get("url") or ""),
            json_path=str(custom_endpoint.get("jsonPath") or "data.balance"),
            currency=str(custom_endpoint.get("currency") or "USD"),
            header=str(custom_endpoint.get("header") or "Authorization"),
            prefix=str(custom_endpoint.get("prefix") if custom_endpoint.get("prefix") is not None else "Bearer "),
        )
    settings = load_quota_settings(path)
    if has_budget:
        if next_budget is None:
            settings.budgets.pop(pid, None)
        else:
            settings.budgets[pid] = next_budget
    if has_custom_endpoint:
        if next_custom is None:
            settings.custom_endpoints.pop(pid, None)
        else:
            settings.custom_endpoints[pid] = next_custom
    _save_quota_settings(settings, path)
    invalidate_quota_cache(pid)
    return next_budget, next_custom


def clear_provider_quota_settings(provider_id: str, *, path: Path | None = None) -> bool:
    """Remove persisted budget and custom endpoint entries for ``provider_id``."""
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    settings = load_quota_settings(path)
    removed_budget = settings.budgets.pop(pid, None) is not None
    removed_custom = settings.custom_endpoints.pop(pid, None) is not None
    if removed_budget or removed_custom:
        _save_quota_settings(settings, path)
    invalidate_quota_cache(pid)
    return removed_budget or removed_custom


def clear_all_provider_quota_settings(path: Path | None = None) -> bool:
    """Clear all saved budgets and custom endpoints while preserving the JSON file and unknown fields."""
    target = Path(path) if path is not None else quota_settings_path()
    changed = False
    with _STORE_LOCK:
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
            data = dict(raw) if isinstance(raw, dict) else {}
            had_budgets = bool(data.get("budgets"))
            had_custom = bool(data.get("customEndpoints"))
            changed = had_budgets or had_custom
            if changed:
                data["budgets"] = {}
                data["customEndpoints"] = {}
                target.parent.mkdir(parents=True, exist_ok=True)
                from .mutations import atomic_write

                atomic_write(target, json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)
    invalidate_quota_cache(None)
    return changed


# ── Cache & passive rate-limit headers ─────────────────────────────────────


def _quota_fingerprint(
    provider_key: str,
    protocol: str,
    base_url: str,
    api_key: str,
    enabled: bool,
) -> str:
    raw = "\0".join((
        str(provider_key or "").strip().lower(),
        str(protocol or "").strip().lower(),
        str(base_url or "").strip(),
        str(api_key or "").strip(),
        "1" if enabled else "0",
    ))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_transient_http_status(status: int) -> bool:
    return status == 0 or status in {408, 429} or status >= 500


def _cache_ttl_for_result(payload: Mapping[str, Any]) -> float:
    st = str(payload.get("status") or "")
    if st in {"ok", "window", "local_budget"}:
        return POSITIVE_CACHE_TTL_SEC
    if st == "error":
        transient = payload.get("transient")
        if transient is True:
            return TRANSIENT_ERROR_CACHE_TTL_SEC
        if transient is False:
            return NEGATIVE_CACHE_TTL_SEC
        headline = str(payload.get("headline") or "")
        if headline in {"登录已过期", "鉴权失败", "锁定项已失效或未找到", "锁定券已失效或未找到", "字段未找到"}:
            return NEGATIVE_CACHE_TTL_SEC
        err_text = f"{payload.get('error') or ''} {payload.get('detail') or ''}"
        if _HTTP_4XX_NON_TRANSIENT_RE.search(err_text):
            return NEGATIVE_CACHE_TTL_SEC
        return TRANSIENT_ERROR_CACHE_TTL_SEC
    return NEGATIVE_CACHE_TTL_SEC


def quota_cache_generation(provider_id: str) -> tuple[int, int]:
    """Return monotonic invalidation generation ``(global_gen, pid_gen)`` for ``provider_id``."""
    pid = str(provider_id or "").strip()
    with _CACHE_LOCK:
        return (_GLOBAL_GENERATION, _QUOTA_GENERATIONS.get(pid, 0))


def begin_quota_query(provider_id: str) -> object:
    """Reserve the write before dispatching a worker, independent of completion order."""
    ticket = object()
    with _CACHE_LOCK:
        _LATEST_QUERIES[provider_id] = ticket
    return ticket


def is_current_quota_query(provider_id: str, ticket: object) -> bool:
    with _CACHE_LOCK:
        return _LATEST_QUERIES.get(provider_id) is ticket


def invalidate_quota_cache(
    provider_id: str | None = None,
    *,
    extra_rate_limit_keys: Iterable[str] = (),
) -> None:
    global _GLOBAL_GENERATION
    # Take both locks in the same order as adapter_get. No new request
    # can publish a fresh window halfway through clearing the old one.
    with _CACHE_LOCK, _HEADER_LOCK:
        if provider_id is None:
            _GLOBAL_GENERATION += 1
            _QUOTA_CACHE.clear()
            _LATEST_QUERIES.clear()
            _USAGE_DATASET_CACHE.clear()
            _USAGE_PENDING.clear()
            _RATE_LIMITS.clear()
        else:
            pid = str(provider_id).strip()
            _QUOTA_GENERATIONS[pid] = _QUOTA_GENERATIONS.get(pid, 0) + 1
            _QUOTA_CACHE.pop(pid, None)
            _LATEST_QUERIES.pop(pid, None)
            keys = [pid.lower(), *(str(k or "").strip().lower() for k in extra_rate_limit_keys)]
            for k in keys:
                if k:
                    _RATE_LIMITS.pop(k, None)


def get_cached_quota(
    provider_id: str, *, fingerprint: str | None = None, model: str | None = None,
    local_context: tuple[Any, Any, Any] | None = None,
) -> dict[str, Any] | None:
    now = time.time()
    with _CACHE_LOCK:
        hit = _QUOTA_CACHE.get(provider_id)
        if hit is None:
            return None
        ts, ttl, stored_fp, payload = hit
        if now < ts or now - ts > ttl:
            return None
        if fingerprint is not None and stored_fp and stored_fp != fingerprint:
            return None
        out = dict(payload)
        out["cached"] = True
    stored_context = out.pop("_localContext", None)
    if stored_context is not None and local_context is not None:
        if stored_context != _local_context(provider_id, *local_context):
            return None
    if out.get("source") == "headers" and now - out.get("checkedAt", 0) > RATE_LIMIT_TTL_SEC:
        return None
    # The account balance is shared by models, their token prices are not.
    if model is not None:
        _update_estimate(out, model)
        _apply_model_quota(out, model)
    return out


def cached_quota_alert_summary(
    *,
    warn_pct: float = 20.0,
    danger_pct: float = 10.0,
) -> tuple[str | None, str]:
    """Inspect in-memory non-expired quota cache for low-remaining alerts (zero I/O).

    Returns ``(tone, note)`` where ``tone`` is ``"danger"``, ``"warning"``, or ``None``.
    """
    now = time.time()
    lowest_pct: float | None = None
    lowest_label = ""
    with _CACHE_LOCK:
        items = list(_QUOTA_CACHE.items())
    for provider_id, (ts, ttl, _fp, payload) in items:
        if now < ts or now - ts > ttl or not isinstance(payload, Mapping):
            continue
        if payload.get("source") == "headers" and now - float(payload.get("checkedAt") or 0) > RATE_LIMIT_TTL_SEC:
            continue
        if str(payload.get("status") or "") not in {"ok", "window", "local_budget"}:
            continue
        raw_pct = payload.get("remainingPct")
        if raw_pct is None or isinstance(raw_pct, bool):
            continue
        try:
            pct = float(raw_pct)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pct):
            continue
        pct = max(0.0, min(100.0, pct))
        if lowest_pct is None or pct < lowest_pct:
            lowest_pct = pct
            lowest_label = str(
                payload.get("providerName")
                or payload.get("providerLabel")
                or payload.get("headline")
                or provider_id
            ).strip()
    if lowest_pct is None or lowest_pct > warn_pct:
        return None, ""
    tone = "danger" if lowest_pct <= danger_pct else "warning"
    label = lowest_label or "提供商"
    return tone, f"{label} 剩余 {lowest_pct:.0f}%"


def _store_cache(
    provider_id: str,
    payload: dict[str, Any],
    ttl: float,
    *,
    fingerprint: str = "",
    ticket: object | None = None,
    local_context: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    stored = dict(payload)
    if local_context is not None:
        stored["_localContext"] = local_context
    with _CACHE_LOCK:
        if ticket is not None and _LATEST_QUERIES.get(provider_id) is not ticket:
            return payload
        _QUOTA_CACHE[provider_id] = (time.time(), ttl, fingerprint, stored)
    return payload


def record_rate_limit_headers(key: str, headers: Mapping[str, Any]) -> None:
    """Passively record rate-limit window headers returned by an LLM call."""
    ident = str(key or "").strip().lower()
    if not ident or not headers:
        return
    lower = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    rem_tok = _safe_int(
        lower.get("x-ratelimit-remaining-tokens")
        or lower.get("anthropic-ratelimit-tokens-remaining")
        or lower.get("anthropic-ratelimit-input-tokens-remaining")
    )
    lim_tok = _safe_int(
        lower.get("x-ratelimit-limit-tokens")
        or lower.get("anthropic-ratelimit-tokens-limit")
        or lower.get("anthropic-ratelimit-input-tokens-limit")
    )
    reset_tok = (
        lower.get("x-ratelimit-reset-tokens")
        or lower.get("anthropic-ratelimit-tokens-reset")
        or ""
    ).strip()
    rem_req = _safe_int(
        lower.get("x-ratelimit-remaining-requests")
        or lower.get("anthropic-ratelimit-requests-remaining")
    )
    lim_req = _safe_int(
        lower.get("x-ratelimit-limit-requests")
        or lower.get("anthropic-ratelimit-requests-limit")
    )
    if rem_tok is None and lim_tok is None and rem_req is None and lim_req is None:
        return
    snap = RateLimitSnapshot(
        remaining_tokens=rem_tok,
        limit_tokens=lim_tok,
        reset_tokens=reset_tok,
        remaining_requests=rem_req,
        limit_requests=lim_req,
        captured_at=time.time(),
    )
    with _HEADER_LOCK:
        _RATE_LIMITS[ident] = snap


def record_stream_response_headers(stream: Any, *keys: str, include_host: bool = True) -> None:
    """Best-effort capture of rate-limit headers from an opened SDK stream."""
    try:
        resp = getattr(stream, "response", None)
        headers = getattr(resp, "headers", None)
        if not headers:
            return
        candidates = list(keys)
        if include_host:
            resp_url = getattr(resp, "url", None)
            if resp_url is not None:
                host = getattr(resp_url, "host", None)
                if host:
                    candidates.append(str(host))
        for key in candidates:
            if key:
                record_rate_limit_headers(str(key), headers)
    except Exception:
        _LOG.debug("记录响应头限流信息失败", exc_info=True)


def get_rate_limit_snapshot(
    *keys: str,
    max_age_sec: float = RATE_LIMIT_TTL_SEC,
    now_ts: float | None = None,
) -> RateLimitSnapshot | None:
    cur_ts = time.time() if now_ts is None else now_ts
    with _HEADER_LOCK:
        for key in keys:
            ident = str(key or "").strip().lower()
            if not ident or ident not in _RATE_LIMITS:
                continue
            snap = _RATE_LIMITS[ident]
            if snap.captured_at <= 0 or (cur_ts - snap.captured_at) > max_age_sec:
                _RATE_LIMITS.pop(ident, None)
                continue
            return snap
    return None


def clear_rate_limit_snapshots() -> None:
    with _HEADER_LOCK:
        _RATE_LIMITS.clear()


# ── HTTP transport ─────────────────────────────────────────────────────────


def _http_get_json(
    url: str,
    headers: Mapping[str, str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, Any] | list[Any] | None, dict[str, str], str]:
    return _quota_json(url, headers, timeout=timeout)


def _http_post_json(
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, Any] | list[Any] | None, dict[str, str], str]:
    data = json.dumps(dict(payload or {}), ensure_ascii=False).encode("utf-8")
    return _quota_json(url, headers, data=data, timeout=timeout)


@contextmanager
def _local_quota_stream(host, address, url, method, data, headers, timeout):
    with httpx.Client(transport=PinnedTransport(host, address), trust_env=False, timeout=timeout,
                      follow_redirects=False) as client:
        with client.stream(method, url, content=data, headers=headers) as response:
            yield response


def _quota_json(url: str, headers: Mapping[str, str], *, timeout: float, data: bytes | None = None):
    """Recheck and pin each hop. The only local exception is an explicit loopback URL."""
    req_headers = {"Accept": "application/json", "User-Agent": "CodePulse-Quota/1.0", **headers}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req_headers["Accept-Encoding"] = "gzip"
    has_cookie = any(str(k).lower() == "cookie" and v for k, v in req_headers.items())
    original = url
    try:
        for _ in range(5):
            parts = urlsplit(http_url(url, allow_custom_ports=True))
            method = "POST" if data is not None else "GET"
            host = parts.hostname or ""
            if host in {"127.0.0.1", "::1", "localhost"}:
                address = "127.0.0.1" if host == "localhost" else host
                stream = _local_quota_stream(host, address, url, method, data, req_headers, timeout)
            elif parts.scheme != "https":
                return 0, None, {}, "非本机查询地址必须使用 HTTPS"
            else:
                stream = open_public_stream(url, method=method, content=data, headers=req_headers,
                                            allow_custom_ports=True, timeout=timeout)
            with stream as resp:
                status = resp.status_code
                resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                if status in {301, 302, 303, 307, 308} and resp_headers.get("location"):
                    url = urljoin(url, resp_headers["location"])
                    if not same_http_origin(original, url):
                        return 401 if has_cookie else status, None, resp_headers, "跨域重定向已拦截"
                    if has_cookie and any(t in urlsplit(url).path.lower() for t in (
                        "/login", "/signin", "/sign-in", "/oauth", "/passport", "/sso",
                    )):
                        return 401, None, resp_headers, "HTTP 401 (redirected to login)"
                    if status in {301, 302, 303}:
                        data = None
                        for hname in [k for k in req_headers if str(k).lower() == "content-type"]:
                            req_headers.pop(hname, None)
                    continue
                if not 200 <= status < 300:
                    return status, None, resp_headers, f"HTTP {status}"
                raw = bytearray()
                for chunk in resp.iter_raw(65536):
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        return status, None, resp_headers, "响应体超过上限"
                    raw.extend(chunk)
                break
        else:
            return 0, None, {}, "查询重定向次数过多"
    except (httpx.HTTPError, OSError, ValueError, http.client.HTTPException) as exc:
        return 0, None, {}, str(exc)
    if "gzip" in resp_headers.get("content-encoding", "").lower():
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = gz.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return status, None, resp_headers, "解压后响应体超过上限"
        except (OSError, EOFError, zlib.error):
            return status, None, resp_headers, "gzip 解压失败"
    try:
        parsed = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except Exception:
        return status, None, resp_headers, "响应不是有效的 JSON"
    if not isinstance(parsed, (dict, list)):
        return status, None, resp_headers, "响应格式不支持"
    return status, parsed, resp_headers, ""


# ── Adapters ───────────────────────────────────────────────────────────────


def _incomplete_balance(provider_id: str, adapter: str, console_url: str, reason: str) -> dict[str, Any]:
    return _base_payload(
        provider_id, status="error", source="builtin", adapter=adapter,
        headline="余额未知", detail=reason, error=reason, transient=True, console_url=console_url,
    )


def _adapter_deepseek(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.deepseek.com"
    status, body, _headers, err = http_get(
        f"{origin}/user/balance",
        {"Authorization": f"Bearer {api_key}"},
    )
    if status != 200 or not isinstance(body, dict):
        return _base_payload(
            provider_id,
            status="unsupported" if status in {404, 405} else "error",
            source="builtin",
            adapter="deepseek",
            headline="查询失败" if status not in {404, 405} else "不支持自动查询",
            detail=_mask_secret(err or f"HTTP {status}", api_key),
            console_url=console_url,
            error=_mask_secret(err or f"HTTP {status}", api_key),
            transient=None if status in {404, 405} else _is_transient_http_status(status),
        )
    infos = body.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="deepseek",
            headline="无余额数据",
            detail="接口未返回 balance_infos 字段",
            console_url=console_url,
        )
    balances: dict[str, float] = {}
    parts: list[str] = []
    for entry in infos:
        if not isinstance(entry, dict):
            return _incomplete_balance(provider_id, "deepseek", console_url, "余额列表格式异常")
        cur = str(entry.get("currency") or "").strip().upper()
        amount = _safe_float(entry.get("total_balance"))
        if not cur or cur in balances or amount is None:
            return _incomplete_balance(provider_id, "deepseek", console_url, "币种重复、缺失或余额无效")
        balances[cur] = amount
        for field, label in (("granted_balance", "赠送"), ("topped_up_balance", "充值")):
            value = _safe_float(entry.get(field))
            if value is not None:
                parts.append(f"{label} {_format_money(value, cur)}")
    available = body.get("is_available") is not False
    if not available:
        parts.insert(0, "账户当前不可用")
    # Keep each wallet in its billing currency. A scalar would silently drop a wallet.
    currency = next(iter(balances)) if len(balances) == 1 else ""
    result = _base_payload(
        provider_id, status="ok", source="builtin", adapter="deepseek",
        scope="账户余额" if available else "账户不可用",
        headline=" / ".join(_format_money(value, cur) for cur, value in balances.items()),
        detail=" · ".join(parts), currency=currency, remaining=balances.get(currency),
        unit="currency", console_url=console_url,
    )
    result["balances"] = balances
    result["available"] = available
    return result


def _adapter_moonshot(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.moonshot.cn"
    currency = "USD" if _host_of(origin).endswith(".ai") else "CNY"
    status, body, _headers, err = http_get(
        f"{origin}/v1/users/me/balance",
        {"Authorization": f"Bearer {api_key}"},
    )
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        return _base_payload(
            provider_id,
            status="unsupported" if status in {404, 405} else "error",
            source="builtin",
            adapter="moonshot",
            headline="查询失败" if status not in {404, 405} else "不支持自动查询",
            detail=_mask_secret(err or f"HTTP {status}", api_key),
            console_url=console_url,
            error=_mask_secret(err or f"HTTP {status}", api_key),
            transient=None if status in {404, 405} else _is_transient_http_status(status),
        )
    data = body["data"]
    avail = _safe_float(data.get("available_balance"))
    if body.get("code") not in (None, 0, "0", 200, "200") or body.get("error"):
        return _incomplete_balance(provider_id, "moonshot", console_url, "服务商返回业务错误，请在控制台核对")
    if avail is None:
        return _incomplete_balance(provider_id, "moonshot", console_url, "缺少有效的 available_balance")
    voucher = _safe_float(data.get("voucher_balance"))
    cash = _safe_float(data.get("cash_balance"))
    parts: list[str] = []
    if voucher is not None and voucher > 0:
        parts.append(f"代金券 {_format_money(voucher, currency)}")
    if cash is not None:
        parts.append(f"现金 {_format_money(cash, currency)}")
    return _base_payload(
        provider_id,
        status="ok",
        source="builtin",
        adapter="moonshot",
        scope="可用余额（含券）" if voucher is not None and voucher > 0 else "账户余额",
        headline=_format_money(avail, currency),
        detail=" · ".join(parts) or "Kimi 账户余额",
        currency=currency,
        remaining=avail,
        unit="currency",
        console_url=console_url,
    )


def _adapter_siliconflow(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.siliconflow.cn"
    # https://docs.siliconflow.cn/docs/release-notes/overview — retired 2026-08-14.
    if _host_of(origin) == "api.siliconflow.cn":
        return _base_payload(
            provider_id, status="unsupported", source="builtin", adapter="siliconflow",
            headline="接口已下线", detail="请前往控制台查看，或设置本地预算", console_url=console_url,
        )
    currency = "USD" if _host_of(origin).endswith(".com") else "CNY"
    status, body, _headers, err = http_get(
        f"{origin}/v1/user/info",
        {"Authorization": f"Bearer {api_key}"},
    )
    if status in {404, 405, 410}:
        return _base_payload(
            provider_id,
            status="unsupported",
            source="builtin",
            adapter="siliconflow",
            headline="接口已下线" if status == 410 else "未开放余额接口",
            detail="请前往控制台查看，或设置本地预算" if status == 410 else "可设本地预算或去控制台查看",
            console_url=console_url,
        )
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="siliconflow",
            headline="查询失败",
            detail=_mask_secret(err or f"HTTP {status}", api_key),
            console_url=console_url,
            error=_mask_secret(err or f"HTTP {status}", api_key),
            transient=_is_transient_http_status(status),
        )
    data = body["data"]
    total_bal = _safe_float(data.get("totalBalance"))
    if total_bal is None:
        return _incomplete_balance(provider_id, "siliconflow", console_url, "缺少有效的 totalBalance")
    gift = _safe_float(data.get("balance"))
    charge = _safe_float(data.get("chargeBalance"))
    parts: list[str] = []
    if gift is not None and gift > 0:
        parts.append(f"赠送 {_format_money(gift, currency)}")
    if charge is not None:
        parts.append(f"充值 {_format_money(charge, currency)}")
    return _base_payload(
        provider_id,
        status="ok",
        source="builtin",
        adapter="siliconflow",
        headline=_format_money(total_bal, currency),
        detail=" · ".join(parts) or "硅基流动账户余额",
        currency=currency,
        remaining=total_bal,
        unit="currency",
        console_url=console_url,
    )


def _adapter_zhipu(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any] | None:
    """Query Zhipu/BigModel Coding Plan quota monitor endpoint.

    Returns ``None`` only when the monitor endpoint returns HTTP 200 with no
    active quota limits (e.g. pay-as-you-go key) or 404/405, so auth/network/5xx
    errors are surfaced directly instead of being disguised as unsupported.
    """
    origin = _origin_of(base_url) or "https://open.bigmodel.cn"
    url = f"{origin}/api/monitor/usage/quota/limit"
    status, body, _headers, err = http_get(url, {"Authorization": api_key})
    if status in {401, 403}:
        status, body, _headers, err = http_get(url, {"Authorization": f"Bearer {api_key}"})
    if status in {404, 405}:
        return None
    if status != 200:
        detail = _mask_secret(err or f"HTTP {status}", api_key)
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="zhipu",
            headline="鉴权失败" if status in {401, 403} else "查询失败",
            detail=detail,
            console_url=console_url,
            error=detail,
            transient=_is_transient_http_status(status),
        )
    if not isinstance(body, dict):
        detail = _mask_secret(err or "响应格式不支持", api_key)
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="zhipu",
            headline="查询失败",
            detail=detail,
            console_url=console_url,
            error=detail,
            transient=True,
        )
    err_obj = body.get("error")
    body_code = body.get("code")
    body_success = body.get("success")
    is_auth_code = body_code in {401, 403} or str(body_code or "") in {"401", "403", "1001", "1002", "1003", "1004"}
    if isinstance(err_obj, dict) or is_auth_code or body_success is False or (body_code not in (None, 0, 200, "0", "200") and not isinstance(body.get("data"), dict)):
        raw_msg = (
            str(err_obj.get("message") or err_obj.get("code") or "")
            if isinstance(err_obj, dict)
            else str(body.get("msg") or body.get("message") or f"code {body_code}")
        )
        detail = _mask_secret(raw_msg or "查询失败", api_key)
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="zhipu",
            headline="鉴权失败" if is_auth_code else "查询失败",
            detail=detail,
            console_url=console_url,
            error=detail,
            transient=False if (is_auth_code or isinstance(err_obj, dict)) else True,
        )
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    limits = data.get("limits")
    if not isinstance(limits, list) or not limits:
        return None
    tok_limit = next(
        (x for x in limits if isinstance(x, dict) and str(x.get("type", "")).upper() == "TOKENS_LIMIT"),
        next((x for x in limits if isinstance(x, dict)), None),
    )
    if not isinstance(tok_limit, dict):
        return None
    usage_total = _safe_float(tok_limit.get("usage"))
    remaining = _safe_float(tok_limit.get("remaining"))
    pct_used = _safe_float(tok_limit.get("percentage"))
    if pct_used is not None and not 0 <= pct_used <= 100:
        pct_used = None
    is_tokens = str(tok_limit.get("type", "")).upper() == "TOKENS_LIMIT"
    level = str(data.get("level") or "").strip()
    reset_ms = _safe_float(tok_limit.get("nextResetTime"))
    if remaining is not None and usage_total is not None and usage_total > 0 and is_tokens:
        headline = f"剩 {format_tokens_compact(int(max(0.0, remaining)))} tok"
    elif pct_used is not None:
        rem_pct = max(0, min(100, int(round(100 - pct_used))))
        headline = f"套餐剩 {rem_pct}%" if is_tokens else f"次数剩 {rem_pct}%"
    else:
        return None
    parts: list[str] = []
    if level:
        parts.append(level.upper())
    if pct_used is not None:
        parts.append(f"已用 {int(round(pct_used))}%")
    if reset_ms and reset_ms > 0:
        try:
            reset_dt = datetime.fromtimestamp(reset_ms / 1000.0)
            parts.append(f"重置 {reset_dt.strftime('%H:%M')}")
        except (OSError, ValueError, OverflowError):
            pass
    return _base_payload(
        provider_id,
        status="window",
        source="builtin",
        adapter="zhipu",
        headline=headline,
        detail=" · ".join(parts) or "智谱套餐额度",
        remaining=remaining,
        total=usage_total,
        remaining_pct=100 - pct_used if pct_used is not None else None,
        unit="tokens" if is_tokens else "calls",
        scope="套餐额度" if is_tokens else "次数额度",
        console_url=console_url,
    )


def _adapter_openrouter(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://openrouter.ai"
    auth = {"Authorization": f"Bearer {api_key}"}
    account = None
    # 1) Management key: total account credits
    status, body, _headers, err = http_get(f"{origin}/api/v1/credits", auth)
    if status == 200:
        if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
            return _incomplete_balance(provider_id, "openrouter", console_url, "账户余额响应格式异常")
        data = body["data"]
        total_credits = _safe_float(data.get("total_credits"))
        total_usage = _safe_float(data.get("total_usage"))
        if total_credits is None or total_usage is None or total_usage < 0:
            return _incomplete_balance(provider_id, "openrouter", console_url, "账户总额或已用金额缺失或无效")
        rem = total_credits - total_usage
        account = _base_payload(
            provider_id,
            status="ok",
            source="builtin",
            adapter="openrouter",
            scope="账户余额",
            headline=_format_money(rem, "USD"),
            detail=f"总额 {_format_money(total_credits, 'USD')} · 已用 {_format_money(total_usage, 'USD')}",
            currency="USD",
            remaining=rem,
            total=total_credits,
            used=total_usage,
            unit="currency",
            console_url=console_url,
        )
    # 2) Standard API key: per-key usage & limit_remaining
    k_status, k_body, _headers, k_err = http_get(f"{origin}/api/v1/key", auth)
    if account is not None:
        if k_status == 200 and isinstance(k_body, dict) and isinstance(k_body.get("data"), dict):
            key_data = k_body["data"]
            key_rem = _safe_float(key_data.get("limit_remaining"))
            key_limit = _safe_float(key_data.get("limit"))
            if key_rem is not None and (key_limit is None or key_limit >= key_rem):
                account["keyRemaining"] = key_rem
                account["detail"] += f" · 当前密钥剩 {_format_money(key_rem, 'USD')}"
        return account
    if k_status == 200 and isinstance(k_body, dict) and isinstance(k_body.get("data"), dict):
        data = k_body["data"]
        limit = _safe_float(data.get("limit"))
        rem = _safe_float(data.get("limit_remaining"))
        usage = _safe_float(data.get("usage"))
        if rem is not None:
            reset = data.get("limit_reset")
            period = {"daily": "今日", "weekly": "本周", "monthly": "本月", None: "累计"}.get(str(reset) if reset else None, "本期")
            # usage is lifetime spend. Only the difference reflects this limit's BYOK policy.
            if limit is not None and (limit < 0 or rem > limit):
                return _incomplete_balance(provider_id, "openrouter", console_url, "密钥剩余额度与限额不一致")
            counted = limit - rem if limit is not None else None
            parts = ["仅此密钥"]
            if counted is not None:
                parts.append(f"{period}已用 {_format_money(counted, 'USD')} / {_format_money(limit, 'USD')}")
            return _base_payload(
                provider_id, status="ok", source="builtin", adapter="openrouter",
                scope=f"密钥限额 · {period}", headline=_format_money(rem, "USD"),
                detail=" · ".join(parts), currency="USD", remaining=rem, total=limit,
                used=counted, unit="currency", console_url=console_url,
            )
        if usage is None or data.get("limit") is not None or data.get("limit_remaining") is not None:
            return _incomplete_balance(provider_id, "openrouter", console_url, "密钥剩余额度或用量缺失")
        return _base_payload(
            provider_id, status="ok", source="builtin", adapter="openrouter", scope="密钥累计用量",
            headline=f"已用 {_format_money(usage, 'USD')}",
            detail="未返回密钥限额，账户余额需管理密钥", currency="USD",
            used=usage, unit="currency", console_url=console_url,
        )
    detail = _mask_secret(k_err or err or f"HTTP {k_status or status}", api_key)
    final_status = k_status if (k_status != 200 and k_status != 0) else (k_status if k_err else status)
    return _base_payload(
        provider_id,
        status="error",
        source="builtin",
        adapter="openrouter",
        headline="查询失败",
        detail=detail,
        console_url=console_url,
        error=detail,
        transient=_is_transient_http_status(final_status),
    )


def _adapter_custom_endpoint(
    provider_id: str,
    api_key: str,
    custom: dict[str, Any],
    http_get,
    console_url: str,
    cookie_header: str = "",
) -> dict[str, Any]:
    url = str(custom.get("url") or "").strip()
    json_path = str(custom.get("jsonPath") or "").strip()
    currency = str(custom.get("currency") or "").strip().upper()
    header_name = str(custom.get("header") or "Authorization").strip() or "Authorization"
    prefix = str(custom.get("prefix") if custom.get("prefix") is not None else "Bearer ")
    headers = {header_name: f"{prefix}{api_key}"} if api_key else {}
    if cookie_header and not any(k.lower() == "cookie" for k in headers):
        headers["Cookie"] = cookie_header
    status, body, _headers, err = http_get(url, headers)
    if status != 200 or body is None:
        detail = _redact_cookie(_mask_secret(err or f"HTTP {status}", api_key), cookie_header)
        return _base_payload(
            provider_id,
            status="error",
            source="custom",
            adapter="custom",
            headline="自定义查询失败",
            detail=detail,
            console_url=console_url,
            error=detail,
            custom_endpoint=custom,
            transient=_is_transient_http_status(status),
        )
    raw_val = extract_json_path(body, json_path)
    num = _safe_float(raw_val)
    if num is not None:
        headline = _format_money(num, currency) if currency else f"{num:g}"
        return _base_payload(
            provider_id,
            status="ok",
            source="custom",
            adapter="custom",
            headline=headline,
            detail=f"自定义接口 · {json_path}",
            currency=currency,
            remaining=num,
            unit="currency" if currency else "",
            console_url=console_url,
            custom_endpoint=custom,
        )
    if not currency and isinstance(raw_val, str) and raw_val.strip():
        return _base_payload(
            provider_id,
            status="ok",
            source="custom",
            adapter="custom",
            headline=str(raw_val)[:40],
            detail=f"自定义接口 · {json_path}",
            console_url=console_url,
            custom_endpoint=custom,
        )
    return _base_payload(
        provider_id,
        status="error",
        source="custom",
        adapter="custom",
        headline="字段未找到" if raw_val is None else "金额无效",
        detail=f"请检查响应路径 {json_path} 和币种设置",
        console_url=console_url,
        custom_endpoint=custom,
    )


def _adapter_oneapi_relay(
    provider_id: str,
    api_key: str,
    base_url: str,
    http_get,
    console_url: str,
) -> dict[str, Any] | None:
    """Probe OneAPI/NewAPI compatible billing endpoints on custom openai-compat relays."""
    origin = _origin_of(base_url)
    if not origin:
        return None
    auth = {"Authorization": f"Bearer {api_key}"}
    status, body, _headers, _err = http_get(f"{origin}/v1/dashboard/billing/subscription", auth)
    if status != 200 or not isinstance(body, dict) or "hard_limit_usd" not in body:
        return None
    hard_limit = _safe_float(body.get("hard_limit_usd"))
    if hard_limit is None or hard_limit < 0:
        return None
    # Query usage for the last 90 days (standard OneAPI window).
    end_dt = datetime.now(timezone.utc) + timedelta(days=1)
    start_dt = end_dt - timedelta(days=90)
    u_url = (
        f"{origin}/v1/dashboard/billing/usage"
        f"?start_date={start_dt.strftime('%Y-%m-%d')}&end_date={end_dt.strftime('%Y-%m-%d')}"
    )
    u_status, u_body, _u_headers, _u_err = http_get(u_url, auth)
    used_usd: float | None = None
    if u_status == 200 and isinstance(u_body, dict):
        raw_cents = _safe_float(u_body.get("total_usage"))
        if raw_cents is not None and raw_cents >= 0:
            used_usd = raw_cents / 100.0
    if hard_limit >= _ONEAPI_UNLIMITED_THRESHOLD:
        detail = f"不限额 · 90天已用 {_format_money(used_usd, 'USD')}" if used_usd is not None else "中转站不限额"
        return _base_payload(
            provider_id,
            status="ok",
            source="relay",
            adapter="oneapi_billing",
            headline="不限额",
            detail=detail,
            currency="USD",
            used=used_usd,
            unit="currency",
            console_url=console_url,
        )
    if used_usd is None:
        reason = f"HTTP {u_status}" if u_status != 200 else "未返回有效用量"
        detail = f"限额 {_format_money(hard_limit, 'USD')} · 用量查询失败（{reason}）"
        return _base_payload(
            provider_id, status="error", source="relay", adapter="oneapi_billing",
            headline="余额未知", detail=detail, error=reason, total=hard_limit, currency="USD",
            unit="currency", console_url=console_url, transient=u_status == 200 or _is_transient_http_status(u_status),
        )
    rem = max(0.0, hard_limit - used_usd)
    detail = f"限额 {_format_money(hard_limit, 'USD')} − 近90天用量 {_format_money(used_usd, 'USD')}，账期可能不同"
    return _base_payload(
        provider_id,
        status="ok",
        source="relay",
        adapter="oneapi_billing",
        scope="中转估算",
        headline=_format_money(rem, "USD"),
        detail=detail,
        currency="USD",
        remaining=rem,
        total=hard_limit,
        used=used_usd,
        unit="currency",
        console_url=console_url,
    )


def _format_rate_limit_fallback(
    provider_id: str,
    snap: RateLimitSnapshot,
    console_url: str,
) -> dict[str, Any]:
    parts: list[str] = []
    if snap.remaining_tokens is not None:
        if snap.limit_tokens:
            headline = f"窗口剩 {format_tokens_compact(snap.remaining_tokens)}"
            parts.append(f"限额 {format_tokens_compact(snap.limit_tokens)} tok")
        else:
            headline = f"窗口剩 {format_tokens_compact(snap.remaining_tokens)} tok"
    elif snap.remaining_requests is not None:
        headline = f"窗口剩 {snap.remaining_requests} 次"
        if snap.limit_requests:
            parts.append(f"限额 {snap.limit_requests} 次")
    else:
        headline = "已记录限流头"
    by_request = snap.remaining_tokens is None and snap.remaining_requests is not None
    if snap.reset_tokens and not by_request:
        parts.append(f"重置 {snap.reset_tokens}")
    parts.append("速率窗口 · 非总余额")
    return _base_payload(
        provider_id,
        status="window",
        source="headers",
        adapter="headers",
        headline=headline,
        detail=" · ".join(parts),
        remaining=snap.remaining_requests if by_request else snap.remaining_tokens,
        total=snap.limit_requests if by_request else snap.limit_tokens,
        unit="calls" if by_request else "tokens",
        checked_at=snap.captured_at,
        console_url=console_url,
    )


_USAGE_DATASET_CACHE_TTL_SEC = 10.0
_USAGE_DATASET_CACHE: dict[tuple[str, ...], tuple[float, Any]] = {}


def _normalize_projects(project_or_projects: Any) -> list[tuple[Path, str]]:
    """Normalize a single Path/str or an iterable of Path/(Path, name) into ``(Path, name)`` pairs."""
    if not project_or_projects:
        return []
    items: Iterable[Any]
    if isinstance(project_or_projects, (Path, str)):
        items = (project_or_projects,)
    else:
        items = project_or_projects
    out: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, tuple) and len(item) == 2:
            raw_path, raw_name = item
        else:
            raw_path, raw_name = item, ""
        if not raw_path:
            continue
        p = Path(raw_path)
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen:
            continue
        seen.add(key)
        name = str(raw_name or p.name or key)
        out.append((p, name))
    return out


_USAGE_PENDING: dict[tuple[str, ...], Future[Any]] = {}


def _get_usage_dataset(projects: list[tuple[Path, str]]) -> Any | None:
    if not projects:
        return None
    cache_key = tuple(str(p) for p, _ in projects)
    with _CACHE_LOCK:
        hit = _USAGE_DATASET_CACHE.get(cache_key)
        if hit is not None and time.monotonic() - hit[0] < _USAGE_DATASET_CACHE_TTL_SEC:
            if datetime.fromtimestamp(hit[1].scanned_at).date() == datetime.now().date():
                return hit[1]
        pending = _USAGE_PENDING.get(cache_key)
        owner = pending is None
        if pending is None:
            pending = _USAGE_PENDING[cache_key] = Future()
    if not owner:
        return pending.result()
    dataset = None
    try:
        dataset = collect_usage_dataset(projects, strict=True)
    except Exception:
        _LOG.debug("汇总本地用量失败", exc_info=True)
    finally:
        with _CACHE_LOCK:
            if _USAGE_PENDING.get(cache_key) is pending:
                del _USAGE_PENDING[cache_key]
                if dataset is not None:
                    if len(_USAGE_DATASET_CACHE) >= 8:
                        _USAGE_DATASET_CACHE.pop(next(iter(_USAGE_DATASET_CACHE)))
                    _USAGE_DATASET_CACHE[cache_key] = (time.monotonic(), dataset)
        pending.set_result(dataset)
    return dataset


def _format_remaining_pct(remaining: float, limit: float) -> str:
    if limit <= 0:
        return "0%"
    raw = max(0.0, min(100.0, (remaining / limit) * 100.0))
    if 0.0 < raw < 0.05:
        return "<0.1%"
    if 99.95 <= raw < 100.0:
        return ">99.9%"
    if 0.0 < raw < 1.0 or 99.0 < raw < 100.0:
        return f"{raw:.1f}%"
    return f"{int(round(raw))}%"


@dataclass(frozen=True)
class _LocalUsage:
    tokens: int | None = None
    cost: float | None = None
    reason: str = ""
    scanned_at: float = 0.0


def _usage_owners(groups: Mapping[str, Any]) -> dict[str, set[str]]:
    """Writers record config.name. Legacy labels are safe only within a single account."""
    names: dict[str, set[str]] = {}
    aliases: dict[str, set[str]] = {}
    for pid, configs in groups.items():
        for config in configs if isinstance(configs, (tuple, list)) else [configs]:
            for attr in ("name", "display_name", "provider", "protocol", "model"):
                label = str(getattr(config, attr, "") or "").strip().casefold()
                if label:
                    index = names if attr == "name" else aliases
                    index.setdefault(label, set()).add(pid)
    return {**aliases, **names}


def _local_context(
    provider_id: str, project: Any, provider_cfg: Any, groups: Mapping[str, Any] | None,
) -> tuple[Any, ...]:
    """Keep project and label ownership changes out of unrelated remote balance cache keys."""
    paths = tuple(str(path) for path, _ in _normalize_projects(project))
    owners = _usage_owners({**(groups or {}), provider_id: provider_cfg})
    return paths, owners, datetime.now().strftime("%Y-%m")


def _compute_local_usage_for_provider(
    project: Any,
    provider_cfg: Any,
    period: str,
    *,
    provider_id: str,
    groups: Mapping[str, Any] | None = None,
    currency: str = "USD",
) -> _LocalUsage:
    projects = _normalize_projects(project)
    if not projects or not provider_cfg:
        return _LocalUsage(reason="缺少项目或提供商配置")
    owners = _usage_owners({**(groups or {}), provider_id: provider_cfg})
    if not any(provider_id in ids for ids in owners.values()):
        return _LocalUsage(reason="缺少可匹配的提供商名称")
    dataset = _get_usage_dataset(projects)
    if dataset is None:
        return _LocalUsage(reason="读取本地用量失败，请检查项目目录后刷新")
    scanned_at = dataset.scanned_at
    month = datetime.fromtimestamp(scanned_at).strftime("%Y-%m-") if period == "month" else ""
    tokens = 0
    cost = 0.0
    unknown_price = False
    for ev in dataset.events:
        if not ev.day.startswith(month) or ev.total_tokens <= 0:
            continue
        label = (ev.provider or "").strip().casefold()
        matches = owners.get(label, set())
        if not label:
            matches = owners.get(ev.model.strip().casefold(), set())
        if provider_id not in matches:
            continue
        if len(matches) > 1:
            return _LocalUsage(reason="用量归属不明，多个账号共用同一记录标签", scanned_at=scanned_at)
        tokens += ev.total_tokens
        price = model_price(ev.model, currency, ev.timestamp)
        if currency == "USD" and ev.cost_usd is not None:
            cost += ev.cost_usd
        elif price is not None:
            cost += price.cost(ev.input_tokens, ev.output_tokens, ev.cached_tokens)
        elif ev.cost_usd is not None:
            cost += ev.cost_usd * _APPROX_CNY_PER_USD
        else:
            unknown_price = True
    if unknown_price or not math.isfinite(cost):
        return _LocalUsage(tokens, None, f"已用 {format_tokens_compact(tokens)} tok，部分模型缺少价格", scanned_at)
    return _LocalUsage(tokens, cost, scanned_at=scanned_at)


def _apply_local_budget_fallback(
    provider_id: str,
    provider_cfg: Any,
    budget: dict[str, Any],
    project: Any,
    console_url: str,
    groups: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    limit = _safe_float(budget.get("limit")) or 0.0
    unit = str(budget.get("unit") or "tokens").lower()
    period = str(budget.get("period") or "month").lower()
    period_label = "本月" if period == "month" else "累计"
    currency = "CNY" if unit == "cny" else "USD"
    usage = _compute_local_usage_for_provider(
        project, provider_cfg, period, provider_id=provider_id, groups=groups, currency=currency,
    )
    used_tokens = usage.tokens
    if used_tokens is None or (unit != "tokens" and usage.cost is None):
        return _base_payload(
            provider_id, status="error", source="local_budget", adapter="local_budget",
            headline="预算剩余未知", detail=usage.reason, error=usage.reason, transient=True,
            total=limit, console_url=console_url, budget=budget,
        )
    if unit == "tokens":
        rem = max(0.0, limit - used_tokens)
        pct_text = _format_remaining_pct(rem, limit)
        return _base_payload(
            provider_id,
            status="local_budget",
            checked_at=usage.scanned_at,
            source="local_budget",
            adapter="local_budget",
            headline=f"{period_label}剩 {pct_text}",
            detail=f"已用 {format_tokens_compact(int(used_tokens))} / {format_tokens_compact(int(limit))} tok（本地统计）",
            remaining=rem,
            total=limit,
            used=float(used_tokens),
            unit="tokens",
            console_url=console_url,
            budget=budget,
        )
    used_cur = usage.cost
    assert used_cur is not None
    rem = max(0.0, limit - used_cur)
    pct_text = _format_remaining_pct(rem, limit)
    return _base_payload(
        provider_id,
        status="local_budget",
        checked_at=usage.scanned_at,
        source="local_budget",
        adapter="local_budget",
        headline=f"{period_label}约剩 {_format_money(rem, currency)}",
        detail=f"按模型参考价估算 {_format_money(used_cur, currency)} / 预算 {_format_money(limit, currency)}（{pct_text} 剩余）",
        currency=currency,
        remaining=rem,
        total=limit,
        used=used_cur,
        unit="currency",
        console_url=console_url,
        budget=budget,
    )


def _attach_settings(
    payload: dict[str, Any],
    budget: dict[str, Any] | None,
    custom: dict[str, Any] | None,
    cookie_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out = dict(payload)
    out["budget"] = budget
    out["customEndpoint"] = custom
    if cookie_meta is not None:
        out["cookieMeta"] = cookie_meta
    return out


def _format_cookie_snapshot(
    provider_id: str,
    snapshot: Mapping[str, Any],
    console_url: str,
) -> dict[str, Any] | None:
    headline = str(snapshot.get("headline") or "").strip()
    if not headline:
        return None
    ts = _safe_float(snapshot.get("capturedAt")) or 0.0
    if ts <= 0 or ts > time.time() + 60:
        ts = 0.0
    detail = str(snapshot.get("detail") or "").strip() or "控制台读取"
    result = _base_payload(
        provider_id,
        status="ok",
        source="cookie_snapshot",
        adapter="cookie_snapshot",
        checked_at=ts,
        headline=headline,
        detail=detail,
        currency=str(snapshot.get("currency") or ""),
        remaining=_safe_float(snapshot.get("amount")),
        unit=str(snapshot.get("unit") or ("currency" if snapshot.get("currency") else "")),
        console_url=console_url,
    )
    records = snapshot.get("quotaRecords")
    if snapshot.get("pageSync"):
        issue = snapshot.get("syncIssue") if snapshot.get("resumeSync", True) else "stopped"
        warnings = {
            "login": "需要登录或验证，已暂停同步",
            "retry": "暂时无法更新，后台将自动重试",
            "reselect": "原额度无法唯一匹配，请重选额度",
            "stopped": "已停止同步，显示上次余额",
        }
        if issue in warnings:
            result.update(syncIssue=issue, refreshWarning=warnings[issue])
        elif time.time() - ts > 100:
            result.update(syncIssue="stale", refreshWarning="快照未更新，请检查定时同步和登录状态")
    if snapshot.get("selection") == "scnet_plan" and snapshot.get("unit") == "credits":
        result.update(scope="Token Plan", total=snapshot.get("total"), used=snapshot.get("used"),
                      quotaRecords=records, freeCapturedAt=snapshot.get("freeCapturedAt"))
        return result
    if isinstance(records, list) and records and snapshot.get("unit") == "tokens":
        result["quotaRecords"] = records
        index = snapshot.get("selectedRecord")
        if isinstance(index, int) and 0 <= index < len(records):
            result["selectedRecord"] = index
            result["scope"] = records[index]["model"]
            result["total"] = records[index].get("total")
            # A small request is invisible at the precision of a compact M-token headline.
            remaining = records[index].get("remaining")
            if isinstance(remaining, int) and remaining == result["remaining"]:
                result["headline"] = f"{remaining:,} tok"
            result["detail"] = f"已选单条 · 点击查看 {len(records)} 条额度"
    if snapshot.get("selection") == "scnet_page" and snapshot.get("unit") == "tokens":
        result["adapter"] = "scnet_cookie"
        result["byModel"] = snapshot.get("byModel") or {}
        result["scope"] = "全部模型合计"
    return result


# ── Main public query API ──────────────────────────────────────────────────


def _unsupported_payload(
    provider_id: str,
    *,
    headline: str = "未开放余额接口",
    console_url: str = "",
    provider_cfg: Any = None,
    groups: Mapping[str, Any] | None = None,
    project: Any = None,
    budget: dict[str, Any] | None = None,
    custom_endpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a concise unsupported payload enriched with local token usage."""
    usage = _compute_local_usage_for_provider(project, provider_cfg, "month", provider_id=provider_id, groups=groups)
    used_tokens = usage.tokens or 0
    if usage.tokens is None:
        detail = usage.reason
    elif used_tokens > 0:
        detail = f"本月本地已用 {format_tokens_compact(used_tokens)} tok"
    else:
        detail = "本月暂无本地调用 · 可设预算"
    return _base_payload(
        provider_id,
        status="unsupported",
        source="none",
        checked_at=usage.scanned_at,
        headline=headline,
        detail=detail,
        used=float(used_tokens) if used_tokens > 0 else None,
        unit="tokens" if used_tokens > 0 else "",
        console_url=console_url,
        budget=budget,
        custom_endpoint=custom_endpoint,
    )


def resolve_builtin_adapter(provider_key: str, base_url: str) -> str:
    key = str(provider_key or "").strip().lower()
    host = _host_of(base_url)
    if host:
        if domain_matches(host, ("deepseek.com",)) and host == "api.deepseek.com":
            return "deepseek"
        if host in {"api.moonshot.cn", "api.moonshot.ai"}:
            return "moonshot"
        if host in {"api.siliconflow.cn", "api.siliconflow.com"}:
            return "siliconflow"
        if host == "openrouter.ai":
            return "openrouter"
        if host in {"open.bigmodel.cn", "api.z.ai"}:
            return "zhipu"
        # Non-official custom relay host: do not force a preset's official balance adapter.
        return ""
    if key == "deepseek":
        return "deepseek"
    if key == "moonshot":
        return "moonshot"
    if key == "siliconflow":
        return "siliconflow"
    if key == "openrouter":
        return "openrouter"
    if key in {"zhipu", "glm-coding"}:
        return "zhipu"
    return ""


def query_provider_quota(
    provider_id: str,
    *,
    provider_key: str = "",
    protocol: str = "openai-compat",
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    enabled: bool = True,
    provider_cfg: Any = None,
    groups: Mapping[str, Any] | None = None,
    project: Any = None,
    force: bool = False,
    settings_path: Path | None = None,
    vault_dir: Path | None = None,
    http_get=None,
    http_post=None,
    ticket: object | None = None,
    refresh_started: float | None = None,
) -> dict[str, Any]:
    """Query one provider's remaining balance/quota using the multi-tier fallback strategy."""
    clean_key = str(api_key or "").strip()
    fp = _quota_fingerprint(provider_key, protocol, base_url, clean_key, bool(enabled))

    if not enabled:
        settings = load_quota_settings(settings_path)
        budget = settings.budgets.get(provider_id)
        custom = settings.custom_endpoints.get(provider_id)
        cookie_meta = get_provider_cookie_meta(provider_id, vault_dir=vault_dir)
        console_url = _resolve_console_url(provider_key, base_url, str(cookie_meta.get("consoleUrl") or ""))
        payload = _base_payload(
            provider_id,
            status="disabled",
            headline="已停用",
            detail="启用后再查询额度",
            console_url=console_url,
            budget=budget,
            custom_endpoint=custom,
        )
        return _attach_settings(payload, budget, custom, cookie_meta)

    if not force:
        cached = get_cached_quota(provider_id, fingerprint=fp, model=model, local_context=(project, provider_cfg, groups))
        if cached is not None and cached.get("status") != "disabled":
            return cached

    if ticket is None:
        ticket = begin_quota_query(provider_id)
    settings = load_quota_settings(settings_path)
    budget = settings.budgets.get(provider_id)
    custom = settings.custom_endpoints.get(provider_id)
    cookie_meta = get_provider_cookie_meta(provider_id, vault_dir=vault_dir)
    cookie_session = load_provider_cookie_session(provider_id, vault_dir=vault_dir) if cookie_meta.get("hasCookie") or cookie_meta.get("hasSnapshot") else None
    cookie_header = str((cookie_session or {}).get("cookieHeader") or "")
    cookie_entries = list((cookie_session or {}).get("cookieEntries") or [])
    cookie_domain = str((cookie_session or {}).get("domain") or "")
    auto_recipes = list((cookie_session or {}).get("autoRecipes") or [])
    cookie_console_url = str((cookie_session or {}).get("consoleUrl") or cookie_meta.get("consoleUrl") or "")
    console_url = _resolve_console_url(provider_key, base_url, cookie_console_url)
    getter = http_get or _http_get_json

    def adapter_get(url, headers):
        result = getter(url, headers)
        # Keep the check and write together. An invalidated or superseded
        # request must not repopulate the rate-limit window either.
        with _CACHE_LOCK:
            if _LATEST_QUERIES.get(provider_id) is ticket:
                record_rate_limit_headers(provider_id, result[2])
        return result

    def _commit(payload: dict[str, Any], ttl: float | None = None) -> dict[str, Any]:
        attached = _attach_settings(payload, budget, custom, cookie_meta)
        _update_estimate(attached, model)
        _apply_model_quota(attached, model)
        use_ttl = _cache_ttl_for_result(attached) if ttl is None else ttl
        context = None
        if attached.get("source") == "local_budget" or attached.get("status") == "unsupported":
            context = _local_context(provider_id, project, provider_cfg, groups)
            use_ttl = min(use_ttl, POSITIVE_CACHE_TTL_SEC)
        return _store_cache(provider_id, attached, use_ttl, fingerprint=fp, ticket=ticket, local_context=context)

    def _refresh_local_data() -> None:
        if force and project:
            cache_key = tuple(str(p) for p, _ in _normalize_projects(project))
            with _CACHE_LOCK:
                hit = _USAGE_DATASET_CACHE.get(cache_key)
                if hit is not None and (refresh_started is None or hit[0] < refresh_started):
                    _USAGE_DATASET_CACHE.pop(cache_key, None)

    # Respect the explicit picker choice. Never switch to another wallet when a selection fails.
    selected = (cookie_session or {}).get("snapshot")
    if isinstance(selected, dict) and selected.get("pageSync") and _host_of(base_url) == "api.scnet.cn":
        page = _format_cookie_snapshot(provider_id, selected, console_url)
        if page and (page.get("quotaRecords") or page.get("scope") == "Token Plan"):
            if selected.get("selection") != "scnet_plan":
                page["detail"] = "来自免费额度页 · 点击查看明细"
            if not page.get("refreshWarning") and selected.get("checkingAfterCall"):
                page["detail"] = "调用后核对中 · 官网余额暂未变化"
            return _commit(page, TRANSIENT_ERROR_CACHE_TTL_SEC)
    if isinstance(selected, dict) and selected.get("selection") == "snapshot":
        snapshot = _format_cookie_snapshot(provider_id, selected, console_url)
        if snapshot is not None:
            if ("selectedRecord" in snapshot and _host_of(base_url) == "api.scnet.cn"
                    and (cookie_header or cookie_entries)):
                sc_cookie = build_cookie_header_for_url(
                    cookie_entries, "https://www.scnet.cn/", fallback_header=cookie_header, fallback_domain=cookie_domain,
                )
                if not sc_cookie:
                    snapshot["refreshWarning"] = "当前登录信息不适用于此控制台，请重新登录。显示原快照"
                    return _commit(snapshot, TRANSIENT_ERROR_CACHE_TTL_SEC)
                live = query_scnet_with_cookie(
                    provider_id, sc_cookie,
                    extra=(cookie_session or {}).get("extra") or {}, http_post=http_post or _http_post_json,
                    console_url=console_url or "https://www.scnet.cn/ui/mall/",
                )
                rows = live.get("quotaRecords") or []
                idx = _match_scnet_grant(snapshot, rows)
                if live.get("status") == "ok" and idx is not None:
                    row = rows[idx]
                    live.update(selectedRecord=idx, remaining=row["remaining"], total=row["total"],
                                scope=row["model"], used=None, detail="已同步选中额度",
                                headline=f"{int(row['remaining']):,} tok")
                    return _commit(live)
                snapshot["refreshWarning"] = ("额度无法唯一匹配，请重新选择" if rows else "控制台未同步，显示原快照")
                return _commit(snapshot, TRANSIENT_ERROR_CACHE_TTL_SEC)
            return _commit(snapshot)
    if isinstance(selected, dict) and selected.get("selection") == "binding":
        pinned = [r for r in auto_recipes if isinstance(r, dict) and r.get("pinned")]
        if len(pinned) == 1 and (cookie_header or cookie_entries):
            result = query_auto_recipes_with_cookie(
                provider_id, cookie_header, pinned, cookie_entries=cookie_entries, fallback_domain=cookie_domain,
                http_get=getter, console_url=console_url,
            )
            if result is not None:
                return _commit(result)
        return _commit(_base_payload(
            provider_id, status="error", source="auto_cookie", headline="所选额度未更新",
            detail="请刷新重试，或在控制台重新选择额度", transient=True, console_url=console_url,
        ))

    # Tier 4a: Explicit custom endpoint template overrides auto-detection (and sends scoped saved Cookie if any)
    if custom:
        # 本地设置可能来自旧版本，发送凭据之前重新校验。
        try:
            custom = _normalize_custom_endpoint_entry(
                custom.get("url", ""), custom.get("jsonPath", "data.balance"),
                custom.get("currency", "USD"), custom.get("header", "Authorization"), custom.get("prefix", "Bearer "),
            )
            if not custom:
                raise ValueError("缺少自定义查询地址")
        except ValueError as exc:
            return _commit(_base_payload(
                provider_id, status="error", source="custom", headline="自定义查询地址无效",
                detail=str(exc), error=str(exc), console_url=console_url,
            ))
        scoped_custom_cookie = build_cookie_header_for_url(
            cookie_entries,
            str(custom.get("url") or ""),
            fallback_header=cookie_header, fallback_domain=cookie_domain,
        )
        res = _adapter_custom_endpoint(provider_id, clean_key, custom, adapter_get, console_url, cookie_header=scoped_custom_cookie)
        return _commit(res)

    if not clean_key or clean_key == "local":
        if (cookie_header or cookie_entries) and auto_recipes:
            auto_res = query_auto_recipes_with_cookie(
                provider_id,
                cookie_header,
                auto_recipes,
                cookie_entries=cookie_entries, fallback_domain=cookie_domain,
                http_get=getter,
                console_url=console_url,
            )
            if auto_res is not None:
                if auto_res.get("status") == "ok":
                    return _commit(auto_res, POSITIVE_CACHE_TTL_SEC)
                if auto_res.get("headline") in {"登录已过期", "锁定项已失效或未找到", "锁定券已失效或未找到"}:
                    return _commit(auto_res, NEGATIVE_CACHE_TTL_SEC)
        if cookie_session and isinstance(cookie_session.get("snapshot"), dict):
            snap_res = _format_cookie_snapshot(provider_id, cookie_session["snapshot"], console_url)
            if snap_res is not None:
                return _commit(snap_res, POSITIVE_CACHE_TTL_SEC)
        if budget:
            _refresh_local_data()
            res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url, groups)
            return _commit(res)
        payload = _base_payload(
            provider_id,
            status="no_key",
            headline="未配置密钥",
            detail="本地或无密钥端点无远端余额",
            console_url=console_url,
            budget=budget,
            custom_endpoint=custom,
        )
        return _commit(payload, NEGATIVE_CACHE_TTL_SEC)

    # Tier 1: Verified built-in adapters
    builtin = resolve_builtin_adapter(provider_key, base_url)
    if builtin == "deepseek":
        res = _adapter_deepseek(provider_id, clean_key, base_url, adapter_get, console_url)
        return _commit(res)
    if builtin == "moonshot":
        res = _adapter_moonshot(provider_id, clean_key, base_url, adapter_get, console_url)
        return _commit(res)
    if builtin == "siliconflow":
        extra_meta = (cookie_session or {}).get("extra") or {}
        sf_cloud_url = "https://cloud.siliconflow.com/" if _host_of(base_url).endswith(".com") else "https://cloud.siliconflow.cn/"
        sf_cookie = build_cookie_header_for_url(cookie_entries, sf_cloud_url, fallback_header=cookie_header, fallback_domain=cookie_domain)
        sf_cookie_expired = (not sf_cookie) and has_expired_cookies_for_url(cookie_entries, sf_cloud_url)
        has_pinned_recipe = any(bool(r.get("pinned")) for r in auto_recipes)
        auto_recipes_tried = False
        # If the user explicitly locked a specific voucher/field/pack, always honor it first
        # (e.g. SiliconFlow cash wallet may be ¥0 while an active voucher holds ¥8.85).
        if has_pinned_recipe and (cookie_header or cookie_entries):
            auto_recipes_tried = True
            auto_res = query_auto_recipes_with_cookie(
                provider_id,
                cookie_header,
                auto_recipes,
                cookie_entries=cookie_entries, fallback_domain=cookie_domain,
                http_get=getter,
                console_url=console_url,
            )
            if auto_res is not None:
                return _commit(auto_res)
        cookie_tried = False
        cookie_err_res: dict[str, Any] | None = None
        # When subjectId is known (and no user-pinned recipe overrides it), prefer walletd-server
        # (query_siliconflow_with_cookie already falls back to biz-server internally).
        if sf_cookie and extra_meta.get("subjectId"):
            cookie_tried = True
            c_res = query_siliconflow_with_cookie(
                provider_id,
                sf_cookie,
                base_url=base_url,
                extra=extra_meta,
                http_get=getter,
                console_url=console_url,
            )
            if c_res.get("status") == "ok" or c_res.get("headline") == "登录已过期":
                return _commit(c_res)
            cookie_err_res = c_res
        # Next try auto-captured recipes
        if not auto_recipes_tried and (cookie_header or cookie_entries) and auto_recipes:
            auto_res = query_auto_recipes_with_cookie(
                provider_id,
                cookie_header,
                auto_recipes,
                cookie_entries=cookie_entries, fallback_domain=cookie_domain,
                http_get=getter,
                console_url=console_url,
            )
            if auto_res is not None:
                if auto_res.get("status") == "ok" or auto_res.get("headline") in {"登录已过期", "锁定项已失效或未找到", "锁定券已失效或未找到"}:
                    return _commit(auto_res)
        # Fallback to built-in Cookie adapter (biz-server) only when not already tried above
        if sf_cookie and not cookie_tried:
            cookie_tried = True
            c_res = query_siliconflow_with_cookie(
                provider_id,
                sf_cookie,
                base_url=base_url,
                extra=extra_meta,
                http_get=getter,
                console_url=console_url,
            )
            if c_res.get("status") == "ok" or c_res.get("headline") == "登录已过期":
                return _commit(c_res)
            cookie_err_res = c_res
        if sf_cookie_expired and cookie_err_res is None:
            return _commit(
                _base_payload(
                    provider_id,
                    status="error",
                    source="cookie",
                    adapter="siliconflow_cookie",
                    headline="登录已过期",
                    detail="保存的 Cookie 已过期，请重新点击「重登」",
                    console_url=console_url,
                    error="登录已过期（Cookie 已过期）",
                    transient=False,
                ),
                NEGATIVE_CACHE_TTL_SEC,
            )
        # Fallback to standard inference API adapter (/v1/user/info), then snapshot / local budget
        res = _adapter_siliconflow(provider_id, clean_key, base_url, adapter_get, console_url)
        if res["status"] == "ok":
            return _commit(res)
        if res["status"] == "unsupported" and cookie_session and isinstance(cookie_session.get("snapshot"), dict):
            snap_res = _format_cookie_snapshot(provider_id, cookie_session["snapshot"], console_url)
            if snap_res is not None:
                return _commit(snap_res, POSITIVE_CACHE_TTL_SEC)
        if res["status"] in {"unsupported", "error"} and budget and (res["status"] == "unsupported" or cookie_err_res is not None):
            _refresh_local_data()
            res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url, groups)
            return _commit(res)
        if res["status"] == "unsupported":
            if cookie_err_res is not None:
                return _commit(cookie_err_res)
            _refresh_local_data()
            res = _unsupported_payload(
                provider_id,
                headline=res["headline"],
                console_url=console_url,
                provider_cfg=provider_cfg,
                groups=groups,
                project=project,
                budget=budget,
                custom_endpoint=custom,
            )
        return _commit(res)
    if builtin == "zhipu":
        zp = _adapter_zhipu(provider_id, clean_key, base_url, adapter_get, console_url)
        if zp is not None:
            return _commit(zp)
    if builtin == "openrouter":
        res = _adapter_openrouter(provider_id, clean_key, base_url, adapter_get, console_url)
        return _commit(res)

    # Tier 2: Generic OneAPI/NewAPI billing probe for non-official openai-compat relays
    if str(protocol or "") == "openai-compat" and not _should_skip_oneapi_probe(provider_key, base_url):
        relay = _adapter_oneapi_relay(provider_id, clean_key, base_url, adapter_get, console_url)
        if relay is not None:
            return _commit(relay)

    # Tier 2a: Verified SCNet Cookie adapter (free-quota model token balances)
    if (_host_of(base_url) == "scnet.cn" or _host_of(base_url).endswith(".scnet.cn")) and (cookie_header or cookie_entries):
        sc_cookie = build_cookie_header_for_url(cookie_entries, "https://www.scnet.cn/", fallback_header=cookie_header, fallback_domain=cookie_domain)
        if sc_cookie:
            poster = http_post or _http_post_json
            sc_res = query_scnet_with_cookie(
                provider_id,
                sc_cookie,
                extra=(cookie_session or {}).get("extra") or {},
                http_post=poster,
                console_url=console_url or "https://www.scnet.cn/ui/mall/",
            )
            if (sc_res.get("status") == "error" and isinstance(selected, dict)
                    and selected.get("selection") == "scnet_page" and selected.get("unit") == "tokens"):
                page = _format_cookie_snapshot(provider_id, selected, console_url)
                if page and page["checkedAt"] and page["remaining"] is not None:
                    page["refreshWarning"] = sc_res["headline"] + " · " + sc_res["detail"]
                    return _commit(page, TRANSIENT_ERROR_CACHE_TTL_SEC)
            return _commit(sc_res)
        if has_expired_cookies_for_url(cookie_entries, "https://www.scnet.cn/"):
            return _commit(
                _base_payload(
                    provider_id,
                    status="error",
                    source="cookie",
                    adapter="scnet_cookie",
                    headline="登录已过期",
                    detail="保存的登录已过期，请点击「重新登录」",
                    console_url=console_url or "https://www.scnet.cn/ui/mall/",
                    error="登录已过期（Cookie 已过期）",
                    transient=False,
                ),
                NEGATIVE_CACHE_TTL_SEC,
            )

    # Tier 2b: Auto-captured console JSON GET recipes (works for 百炼代金券 / 智谱 / 蚂蚁数科 / any relay!)
    if (cookie_header or cookie_entries) and auto_recipes:
        auto_res = query_auto_recipes_with_cookie(
            provider_id,
            cookie_header,
            auto_recipes,
            cookie_entries=cookie_entries, fallback_domain=cookie_domain,
            http_get=getter,
            console_url=console_url,
        )
        if auto_res is not None:
            if auto_res.get("status") == "ok":
                return _commit(auto_res, POSITIVE_CACHE_TTL_SEC)
            # If login expired or pinned item vanished, surface that clearly instead of hiding behind stale snapshot
            if auto_res.get("headline") in {"登录已过期", "锁定项已失效或未找到", "锁定券已失效或未找到"}:
                return _commit(auto_res, NEGATIVE_CACHE_TTL_SEC)

    # Tier 2b: Console snapshot captured via built-in WebEngine login window
    if cookie_session and isinstance(cookie_session.get("snapshot"), dict):
        snap_res = _format_cookie_snapshot(provider_id, cookie_session["snapshot"], console_url)
        if snap_res is not None:
            return _commit(snap_res, POSITIVE_CACHE_TTL_SEC)

    # Tier 3: Local budget (if explicitly configured) takes precedence over window headers
    if budget:
        _refresh_local_data()
        res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url, groups)
        return _commit(res)

    # Tier 4b: Passively captured rate-limit headers from recent chat responses
    snap = get_rate_limit_snapshot(provider_id, provider_key, _host_of(base_url))
    if snap is not None:
        res = _format_rate_limit_fallback(provider_id, snap, console_url)
        return _commit(res)

    # Unsupported via standard inference API key
    _refresh_local_data()
    res = _unsupported_payload(
        provider_id,
        console_url=console_url,
        provider_cfg=provider_cfg,
        groups=groups,
        project=project,
        budget=budget,
        custom_endpoint=custom,
    )
    return _commit(res, NEGATIVE_CACHE_TTL_SEC)


def build_cached_quota_overview(
    provider_groups: Iterable[Mapping[str, Any]],
    *,
    settings_path: Path | None = None,
    vault_dir: Path | None = None,
    provider_cfgs: Mapping[str, Any] | None = None,
    api_keys: Mapping[str, str] | None = None,
    project: Any = None,
) -> dict[str, dict[str, Any]]:
    """Build immediate non-blocking snapshot for initial HTML render (cache + snapshots + budgets + headers)."""
    settings = load_quota_settings(settings_path)
    cookie_metas = list_cookie_meta(vault_dir=vault_dir)
    out: dict[str, dict[str, Any]] = {}
    for row in provider_groups:
        pid = str(row.get("id") or "")
        if not pid:
            continue
        budget = settings.budgets.get(pid)
        custom = settings.custom_endpoints.get(pid)
        cookie_meta = cookie_metas.get(pid) or {"hasCookie": False, "domain": "", "consoleUrl": "", "savedAt": 0.0, "hasSnapshot": False, "hasAutoRecipes": False}
        provider_key = str(row.get("providerKey") or "")
        protocol = str(row.get("protocol") or "openai-compat")
        base_url = str(row.get("url") or "")
        enabled = bool(row.get("enabled", True))
        console_url = _resolve_console_url(provider_key, base_url, str(cookie_meta.get("consoleUrl") or ""))
        if not enabled:
            out[pid] = _attach_settings(_base_payload(
                pid,
                status="disabled",
                headline="已停用",
                detail="启用后再查询额度",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            ), budget, custom, cookie_meta)
            continue
        # Verify cache fingerprint when API key is provided; otherwise compare URL/key/protocol/enabled
        # via a key-matched check so external config edits cannot surface stale balances.
        fp: str | None = None
        if api_keys is not None and pid in api_keys:
            fp = _quota_fingerprint(provider_key, protocol, base_url, str(api_keys[pid] or "").strip(), enabled)
        elif provider_cfgs and pid in provider_cfgs:
            cfgs_for_pid = provider_cfgs[pid]
            first_cfg = cfgs_for_pid[0] if isinstance(cfgs_for_pid, (list, tuple)) and cfgs_for_pid else cfgs_for_pid
            cfg_key = str(getattr(first_cfg, "api_key", "") or "").strip()
            cfg_proto = str(getattr(first_cfg, "protocol", protocol) or protocol)
            if cfg_key and not cfg_key.startswith("${"):
                fp = _quota_fingerprint(provider_key, cfg_proto, base_url, cfg_key, enabled)
        models = row.get("models") or ()
        model = str(models[0]) if isinstance(models, (list, tuple)) and models else None
        if provider_cfgs and pid in provider_cfgs:
            entries = provider_cfgs[pid]
            first = entries[0] if isinstance(entries, (list, tuple)) and entries else entries
            model = getattr(first, "model", model)
        cached = get_cached_quota(
            pid, fingerprint=fp, model=model, local_context=(project, (provider_cfgs or {}).get(pid), provider_cfgs),
        )
        if cached is not None and cached.get("status") != "disabled":
            if fp is None:
                # Without a known api_key, still reject cache entries whose consoleUrl/origin changed.
                cached_console = str(cached.get("consoleUrl") or "")
                if cached_console and console_url and cached_console != console_url:
                    cached = None
        if cached is not None and cached.get("status") != "disabled":
            out[pid] = _attach_settings(cached, budget, custom, cookie_meta)
            continue
        # Match query_provider_quota() tier order: cookie snapshot > local budget > rate-limit headers
        if cookie_meta.get("hasSnapshot"):
            session = load_provider_cookie_session(pid, vault_dir=vault_dir)
            if session and isinstance(session.get("snapshot"), dict):
                snap_res = _format_cookie_snapshot(pid, session["snapshot"], console_url)
                if snap_res is not None:
                    _apply_model_quota(snap_res, model or "")
                    out[pid] = _attach_settings(snap_res, budget, custom, cookie_meta)
                    continue
        if budget:
            out[pid] = _attach_settings(_base_payload(
                pid,
                status="idle",
                source="local_budget",
                headline="待刷新",
                detail="点击刷新查看本地预算剩余",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            ), budget, custom, cookie_meta)
            continue
        snap = get_rate_limit_snapshot(pid, provider_key, _host_of(base_url))
        if snap is not None:
            out[pid] = _attach_settings(_format_rate_limit_fallback(pid, snap, console_url), budget, custom, cookie_meta)
            continue
        if (
            provider_key in _KNOWN_UNSUPPORTED_PRESETS
            and _should_skip_oneapi_probe(provider_key, base_url)
            and not custom
            and not cookie_meta.get("hasAutoRecipes")
        ):
            cfg = (provider_cfgs or {}).get(pid)
            if project and cfg:
                # Session IO belongs to the refresh worker, never the Qt render path.
                out[pid] = _attach_settings(_base_payload(
                    pid, status="idle", headline="待统计", detail="刷新查看本地用量", console_url=console_url,
                ), budget, custom, cookie_meta)
                continue
            out[pid] = _attach_settings(_unsupported_payload(
                pid,
                console_url=console_url,
                provider_cfg=cfg,
                groups=provider_cfgs,
                project=project,
                budget=budget,
                custom_endpoint=custom,
            ), budget, custom, cookie_meta)
        else:
            out[pid] = _attach_settings(_base_payload(
                pid,
                status="idle",
                headline="未查询",
                detail="点击刷新查询余额",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            ), budget, custom, cookie_meta)
    return out
