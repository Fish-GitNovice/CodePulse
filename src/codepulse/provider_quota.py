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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request as UrlRequest, build_opener

from . import userdirs
from .public_http import proxy_url_for
from .usage_stats import (
    _MODEL_PRICING_PER_M,
    _model_matches_pattern,
    collect_usage_dataset,
    estimate_event_cost_usd,
    format_tokens_compact,
    provider_usage_rows,
)

_LOG = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 6.0
MAX_RESPONSE_BYTES = 256 * 1024
POSITIVE_CACHE_TTL_SEC = 60.0
NEGATIVE_CACHE_TTL_SEC = 3600.0
_APPROX_CNY_PER_USD = 7.2
_ONEAPI_UNLIMITED_THRESHOLD = 100_000_000.0
_QUOTA_CONFIG_FILE = "provider_quotas.json"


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

_QUOTA_CACHE: dict[str, tuple[float, float, dict[str, Any]]] = {}  # id -> (ts, ttl, payload)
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
    if num != num:  # NaN
        return None
    return num


def _safe_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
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


def _currency_symbol(currency: str) -> str:
    cur = str(currency or "").upper()
    if cur == "CNY":
        return "¥"
    if cur == "USD":
        return "$"
    return ""


def _format_money(amount: float | None, currency: str) -> str:
    if amount is None:
        return "—"
    sym = _currency_symbol(currency)
    abs_val = abs(amount)
    if abs_val >= 100:
        formatted = f"{amount:,.2f}"
    elif abs_val >= 1:
        formatted = f"{amount:.2f}"
    elif abs_val >= 0.01:
        formatted = f"{amount:.3f}"
    else:
        formatted = f"{amount:.4f}"
    if sym:
        return f"{sym}{formatted}"
    return f"{formatted} {currency}".strip()


def estimate_remaining_tokens(amount: float | None, currency: str, model: str) -> int | None:
    """Rough token estimate for a remaining currency balance using public rates."""
    if amount is None or amount <= 0 or not model:
        return None
    cur = str(currency or "").upper()
    if cur == "USD":
        usd = amount
    elif cur == "CNY":
        usd = amount / _APPROX_CNY_PER_USD
    else:
        return None
    low = model.strip().lower()
    for patterns, (p_in, p_out, _p_cache) in _MODEL_PRICING_PER_M:
        if any(_model_matches_pattern(low, pat) for pat in patterns):
            # Blended assumption: typical coding session is input-heavy (80% in / 20% out).
            blended_per_m = 0.8 * p_in + 0.2 * p_out
            if blended_per_m <= 0:
                return None
            return max(0, int((usd / blended_per_m) * 1_000_000))
    return None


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
    estimated_tokens: int | None = None,
    console_url: str = "",
    error: str = "",
    cached: bool = False,
    budget: dict[str, Any] | None = None,
    custom_endpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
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
        "estimatedTokens": estimated_tokens,
        "consoleUrl": console_url,
        "error": error,
        "checkedAt": time.time(),
        "cached": cached,
        "budget": budget,
        "customEndpoint": custom_endpoint,
    }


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
    data = {
        "budgets": settings.budgets,
        "customEndpoints": settings.custom_endpoints,
    }
    with _STORE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)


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
    settings = load_quota_settings(path)
    if limit is None or limit <= 0:
        settings.budgets.pop(pid, None)
        _save_quota_settings(settings, path)
        invalidate_quota_cache(pid)
        return None
    norm_unit = str(unit or "tokens").lower()
    if norm_unit not in {"tokens", "usd", "cny"}:
        norm_unit = "tokens"
    norm_period = str(period or "month").lower()
    if norm_period not in {"month", "total"}:
        norm_period = "month"
    entry = {"limit": float(limit), "unit": norm_unit, "period": norm_period}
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
    settings = load_quota_settings(path)
    clean_url = str(url or "").strip()
    if not clean_url:
        settings.custom_endpoints.pop(pid, None)
        _save_quota_settings(settings, path)
        invalidate_quota_cache(pid)
        return None
    parts = urlsplit(clean_url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("自定义查询地址必须是有效的 http(s) URL")
    clean_path = str(json_path or "").strip()
    if not clean_path:
        raise ValueError("请填写 JSON 字段路径（例如 data.balance）")
    clean_currency = str(currency or "").strip().upper()[:8]
    entry = {
        "url": clean_url,
        "jsonPath": clean_path,
        "currency": clean_currency,
        "header": str(header or "Authorization").strip() or "Authorization",
        "prefix": str(prefix if prefix is not None else "Bearer "),
    }
    settings.custom_endpoints[pid] = entry
    _save_quota_settings(settings, path)
    invalidate_quota_cache(pid)
    return entry


# ── Cache & passive rate-limit headers ─────────────────────────────────────


def invalidate_quota_cache(provider_id: str | None = None) -> None:
    with _CACHE_LOCK:
        if provider_id is None:
            _QUOTA_CACHE.clear()
            _USAGE_DATASET_CACHE.clear()
        else:
            _QUOTA_CACHE.pop(provider_id, None)


def get_cached_quota(provider_id: str) -> dict[str, Any] | None:
    now = time.time()
    with _CACHE_LOCK:
        hit = _QUOTA_CACHE.get(provider_id)
        if hit is None:
            return None
        ts, ttl, payload = hit
        if now - ts > ttl:
            return None
        out = dict(payload)
        out["cached"] = True
        return out


def _store_cache(provider_id: str, payload: dict[str, Any], ttl: float) -> dict[str, Any]:
    with _CACHE_LOCK:
        _QUOTA_CACHE[provider_id] = (time.time(), ttl, dict(payload))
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


def record_stream_response_headers(stream: Any, *keys: str) -> None:
    """Best-effort capture of rate-limit headers from an opened SDK stream."""
    try:
        resp = getattr(stream, "response", None)
        headers = getattr(resp, "headers", None)
        if not headers:
            return
        candidates = list(keys)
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


def get_rate_limit_snapshot(*keys: str) -> RateLimitSnapshot | None:
    with _HEADER_LOCK:
        for key in keys:
            ident = str(key or "").strip().lower()
            if ident and ident in _RATE_LIMITS:
                return _RATE_LIMITS[ident]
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
    """Perform a bounded GET request returning ``(status, json_body, headers, err)``."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return 0, None, {}, "无效的查询 URL"
    req_headers = {"Accept": "application/json", "User-Agent": "CodePulse-Quota/1.0"}
    req_headers.update(headers)
    req = UrlRequest(url, headers=req_headers, method="GET")
    proxy = proxy_url_for(url)
    opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            raw = resp.read(MAX_RESPONSE_BYTES)
    except HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        resp_headers = {str(k).lower(): str(v) for k, v in (exc.headers.items() if exc.headers else ())}
        return status, None, resp_headers, f"HTTP {status}"
    except (URLError, TimeoutError, OSError) as exc:
        return 0, None, {}, str(getattr(exc, "reason", None) or exc)
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return status, None, resp_headers, "响应不是有效的 JSON"
    if not isinstance(parsed, (dict, list)):
        return status, None, resp_headers, "响应格式不支持"
    return status, parsed, resp_headers, ""


# ── Adapters ───────────────────────────────────────────────────────────────


def _adapter_deepseek(
    provider_id: str,
    api_key: str,
    base_url: str,
    model: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.deepseek.com"
    status, body, resp_headers, err = http_get(
        f"{origin}/user/balance",
        {"Authorization": f"Bearer {api_key}"},
    )
    record_rate_limit_headers(provider_id, resp_headers)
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
    chosen = next(
        (i for i in infos if isinstance(i, dict) and str(i.get("currency", "")).upper() == "CNY"),
        next((i for i in infos if isinstance(i, dict)), None),
    )
    if not isinstance(chosen, dict):
        return _base_payload(
            provider_id,
            status="error",
            source="builtin",
            adapter="deepseek",
            headline="无余额数据",
            console_url=console_url,
        )
    currency = str(chosen.get("currency") or "CNY").upper()
    total_bal = _safe_float(chosen.get("total_balance"))
    granted = _safe_float(chosen.get("granted_balance"))
    topped = _safe_float(chosen.get("topped_up_balance"))
    parts: list[str] = []
    if granted is not None and granted > 0:
        parts.append(f"赠送 {_format_money(granted, currency)}")
    if topped is not None:
        parts.append(f"充值 {_format_money(topped, currency)}")
    if body.get("is_available") is False:
        parts.append("余额不足")
    return _base_payload(
        provider_id,
        status="ok",
        source="builtin",
        adapter="deepseek",
        headline=_format_money(total_bal, currency),
        detail=" · ".join(parts) or "DeepSeek 账户余额",
        currency=currency,
        remaining=total_bal,
        unit="currency",
        estimated_tokens=estimate_remaining_tokens(total_bal, currency, model),
        console_url=console_url,
    )


def _adapter_moonshot(
    provider_id: str,
    api_key: str,
    base_url: str,
    model: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.moonshot.cn"
    currency = "USD" if _host_of(origin).endswith(".ai") else "CNY"
    status, body, resp_headers, err = http_get(
        f"{origin}/v1/users/me/balance",
        {"Authorization": f"Bearer {api_key}"},
    )
    record_rate_limit_headers(provider_id, resp_headers)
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
        )
    data = body["data"]
    avail = _safe_float(data.get("available_balance"))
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
        headline=_format_money(avail, currency),
        detail=" · ".join(parts) or "Kimi 账户余额",
        currency=currency,
        remaining=avail,
        unit="currency",
        estimated_tokens=estimate_remaining_tokens(avail, currency, model),
        console_url=console_url,
    )


def _adapter_siliconflow(
    provider_id: str,
    api_key: str,
    base_url: str,
    model: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://api.siliconflow.cn"
    currency = "USD" if _host_of(origin).endswith(".com") else "CNY"
    status, body, resp_headers, err = http_get(
        f"{origin}/v1/user/info",
        {"Authorization": f"Bearer {api_key}"},
    )
    record_rate_limit_headers(provider_id, resp_headers)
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
        )
    data = body["data"]
    total_bal = _safe_float(data.get("totalBalance"))
    if total_bal is None:
        total_bal = _safe_float(data.get("balance"))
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
        estimated_tokens=estimate_remaining_tokens(total_bal, currency, model),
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

    Returns ``None`` when the key is a pay-as-you-go key with no monitor quota
    limits so the caller can fall back to local usage/budget cleanly.
    """
    origin = _origin_of(base_url) or "https://open.bigmodel.cn"
    url = f"{origin}/api/monitor/usage/quota/limit"
    status, body, resp_headers, _err = http_get(url, {"Authorization": api_key})
    if status in {401, 403}:
        status, body, resp_headers, _err = http_get(url, {"Authorization": f"Bearer {api_key}"})
    record_rate_limit_headers(provider_id, resp_headers)
    if status != 200 or not isinstance(body, dict):
        return None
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
    level = str(data.get("level") or "").strip()
    reset_ms = _safe_float(tok_limit.get("nextResetTime"))
    if remaining is not None and usage_total is not None and usage_total > 0 and str(tok_limit.get("type", "")).upper() == "TOKENS_LIMIT":
        headline = f"剩 {format_tokens_compact(int(max(0.0, remaining)))} tok"
    elif pct_used is not None:
        rem_pct = max(0, min(100, int(round(100 - pct_used))))
        headline = f"套餐剩 {rem_pct}%"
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
        unit="tokens",
        console_url=console_url,
    )


def _adapter_openrouter(
    provider_id: str,
    api_key: str,
    base_url: str,
    model: str,
    http_get,
    console_url: str,
) -> dict[str, Any]:
    origin = _origin_of(base_url) or "https://openrouter.ai"
    auth = {"Authorization": f"Bearer {api_key}"}
    # 1) Management key: total account credits
    status, body, resp_headers, err = http_get(f"{origin}/api/v1/credits", auth)
    record_rate_limit_headers(provider_id, resp_headers)
    if status == 200 and isinstance(body, dict) and isinstance(body.get("data"), dict):
        data = body["data"]
        total_credits = _safe_float(data.get("total_credits"))
        total_usage = _safe_float(data.get("total_usage")) or 0.0
        if total_credits is not None:
            rem = max(0.0, total_credits - total_usage)
            return _base_payload(
                provider_id,
                status="ok",
                source="builtin",
                adapter="openrouter",
                headline=_format_money(rem, "USD"),
                detail=f"总额 {_format_money(total_credits, 'USD')} · 已用 {_format_money(total_usage, 'USD')}",
                currency="USD",
                remaining=rem,
                total=total_credits,
                used=total_usage,
                unit="currency",
                estimated_tokens=estimate_remaining_tokens(rem, "USD", model),
                console_url=console_url,
            )
    # 2) Standard API key: per-key usage & limit_remaining
    k_status, k_body, k_headers, k_err = http_get(f"{origin}/api/v1/key", auth)
    record_rate_limit_headers(provider_id, k_headers)
    if k_status == 200 and isinstance(k_body, dict) and isinstance(k_body.get("data"), dict):
        data = k_body["data"]
        limit = _safe_float(data.get("limit"))
        rem = _safe_float(data.get("limit_remaining"))
        usage = _safe_float(data.get("usage")) or 0.0
        if rem is not None:
            detail_parts = [f"Key 已用 {_format_money(usage, 'USD')}"]
            if limit is not None:
                detail_parts.append(f"限额 {_format_money(limit, 'USD')}")
            return _base_payload(
                provider_id,
                status="ok",
                source="builtin",
                adapter="openrouter",
                headline=_format_money(rem, "USD"),
                detail=" · ".join(detail_parts),
                currency="USD",
                remaining=rem,
                total=limit,
                used=usage,
                unit="currency",
                estimated_tokens=estimate_remaining_tokens(rem, "USD", model),
                console_url=console_url,
            )
        return _base_payload(
            provider_id,
            status="ok",
            source="builtin",
            adapter="openrouter",
            headline=f"已用 {_format_money(usage, 'USD')}",
            detail="当前 Key 未设限额（总余额需管理 Key）",
            currency="USD",
            used=usage,
            unit="currency",
            console_url=console_url,
        )
    detail = _mask_secret(k_err or err or f"HTTP {k_status or status}", api_key)
    return _base_payload(
        provider_id,
        status="error",
        source="builtin",
        adapter="openrouter",
        headline="查询失败",
        detail=detail,
        console_url=console_url,
        error=detail,
    )


def _adapter_custom_endpoint(
    provider_id: str,
    api_key: str,
    model: str,
    custom: dict[str, Any],
    http_get,
    console_url: str,
) -> dict[str, Any]:
    url = str(custom.get("url") or "").strip()
    json_path = str(custom.get("jsonPath") or "").strip()
    currency = str(custom.get("currency") or "").strip().upper()
    header_name = str(custom.get("header") or "Authorization").strip() or "Authorization"
    prefix = str(custom.get("prefix") if custom.get("prefix") is not None else "Bearer ")
    headers = {header_name: f"{prefix}{api_key}"} if api_key else {}
    status, body, resp_headers, err = http_get(url, headers)
    record_rate_limit_headers(provider_id, resp_headers)
    if status != 200 or body is None:
        detail = _mask_secret(err or f"HTTP {status}", api_key)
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
            estimated_tokens=estimate_remaining_tokens(num, currency, model) if currency else None,
            console_url=console_url,
            custom_endpoint=custom,
        )
    if raw_val is not None:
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
        headline="字段未找到",
        detail=f"响应中不存在路径：{json_path}",
        console_url=console_url,
        custom_endpoint=custom,
    )


def _adapter_oneapi_relay(
    provider_id: str,
    api_key: str,
    base_url: str,
    model: str,
    http_get,
    console_url: str,
) -> dict[str, Any] | None:
    """Probe OneAPI/NewAPI compatible billing endpoints on custom openai-compat relays."""
    origin = _origin_of(base_url)
    if not origin:
        return None
    auth = {"Authorization": f"Bearer {api_key}"}
    status, body, resp_headers, _err = http_get(f"{origin}/v1/dashboard/billing/subscription", auth)
    record_rate_limit_headers(provider_id, resp_headers)
    if status != 200 or not isinstance(body, dict) or "hard_limit_usd" not in body:
        return None
    hard_limit = _safe_float(body.get("hard_limit_usd"))
    if hard_limit is None:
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
        if raw_cents is not None:
            used_usd = max(0.0, raw_cents / 100.0)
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
    rem = max(0.0, hard_limit - (used_usd or 0.0))
    detail = (
        f"总额 {_format_money(hard_limit, 'USD')} · 90天已用 {_format_money(used_usd or 0.0, 'USD')}"
        if used_usd is not None
        else f"总额 {_format_money(hard_limit, 'USD')}（未返回已用量）"
    )
    return _base_payload(
        provider_id,
        status="ok",
        source="relay",
        adapter="oneapi_billing",
        headline=_format_money(rem, "USD"),
        detail=detail,
        currency="USD",
        remaining=rem,
        total=hard_limit,
        used=used_usd,
        unit="currency",
        estimated_tokens=estimate_remaining_tokens(rem, "USD", model),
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
    if snap.reset_tokens:
        parts.append(f"重置 {snap.reset_tokens}")
    parts.append("速率窗口 · 非总余额")
    return _base_payload(
        provider_id,
        status="window",
        source="headers",
        adapter="headers",
        headline=headline,
        detail=" · ".join(parts),
        remaining=float(snap.remaining_tokens) if snap.remaining_tokens is not None else None,
        total=float(snap.limit_tokens) if snap.limit_tokens is not None else None,
        unit="tokens",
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


def _get_usage_dataset(projects: list[tuple[Path, str]]) -> Any | None:
    if not projects:
        return None
    cache_key = tuple(str(p) for p, _ in projects)
    now = time.time()
    with _CACHE_LOCK:
        hit = _USAGE_DATASET_CACHE.get(cache_key)
        if hit is not None and now - hit[0] < _USAGE_DATASET_CACHE_TTL_SEC:
            return hit[1]
    try:
        dataset = collect_usage_dataset(projects)
    except Exception:
        _LOG.debug("汇总本地用量失败", exc_info=True)
        return None
    with _CACHE_LOCK:
        _USAGE_DATASET_CACHE[cache_key] = (now, dataset)
    return dataset


def _format_remaining_pct(remaining: float, limit: float) -> str:
    if limit <= 0:
        return "0%"
    raw = max(0.0, min(100.0, (remaining / limit) * 100.0))
    if 0.0 < raw < 1.0 or 99.0 < raw < 100.0:
        return f"{raw:.1f}%"
    return f"{int(round(raw))}%"


def _compute_local_usage_for_provider(
    project: Any,
    provider_cfg: Any,
    period: str,
) -> tuple[int, float]:
    """Return ``(tokens, estimated_usd)`` consumed locally for one provider (or group of configs)."""
    projects = _normalize_projects(project)
    if not projects or provider_cfg is None:
        return 0, 0.0
    dataset = _get_usage_dataset(projects)
    if dataset is None:
        return 0, 0.0
    events = dataset.events
    if period == "month":
        month_prefix = datetime.now().strftime("%Y-%m-")
        events = tuple(ev for ev in events if ev.day.startswith(month_prefix))
    cfg_list = list(provider_cfg) if isinstance(provider_cfg, (list, tuple)) else [provider_cfg]
    if not cfg_list:
        return 0, 0.0
    rows = provider_usage_rows(cfg_list, events)
    matched: set[str] = set()
    total_tokens = 0
    for row in rows:
        total_tokens += int(row.total_tokens)
        matched.update(row.matched_providers)
    cost_usd = 0.0
    for ev in events:
        if (ev.provider or "").strip() not in matched:
            continue
        if ev.cost_usd is not None:
            cost_usd += float(ev.cost_usd)
        else:
            est = estimate_event_cost_usd(ev.model, ev.input_tokens, ev.output_tokens, ev.cached_tokens)
            if est is not None:
                cost_usd += est
    return total_tokens, cost_usd


def _apply_local_budget_fallback(
    provider_id: str,
    provider_cfg: Any,
    budget: dict[str, Any],
    project: Any,
    console_url: str,
) -> dict[str, Any]:
    limit = _safe_float(budget.get("limit")) or 0.0
    unit = str(budget.get("unit") or "tokens").lower()
    period = str(budget.get("period") or "month").lower()
    period_label = "本月" if period == "month" else "累计"
    used_tokens, used_usd = _compute_local_usage_for_provider(project, provider_cfg, period)
    if unit == "tokens":
        rem = max(0.0, limit - used_tokens)
        pct_text = _format_remaining_pct(rem, limit)
        return _base_payload(
            provider_id,
            status="local_budget",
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
    currency = "CNY" if unit == "cny" else "USD"
    used_cur = used_usd * _APPROX_CNY_PER_USD if currency == "CNY" else used_usd
    rem = max(0.0, limit - used_cur)
    pct_text = _format_remaining_pct(rem, limit)
    return _base_payload(
        provider_id,
        status="local_budget",
        source="local_budget",
        adapter="local_budget",
        headline=f"{period_label}约剩 {_format_money(rem, currency)}",
        detail=f"已估用 {_format_money(used_cur, currency)} / 预算 {_format_money(limit, currency)}（{pct_text} 剩余）",
        currency=currency,
        remaining=rem,
        total=limit,
        used=used_cur,
        unit="currency",
        console_url=console_url,
        budget=budget,
    )


def _attach_settings(payload: dict[str, Any], budget: dict[str, Any] | None, custom: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(payload)
    out["budget"] = budget
    out["customEndpoint"] = custom
    return out


# ── Main public query API ──────────────────────────────────────────────────


def _unsupported_payload(
    provider_id: str,
    *,
    headline: str = "未开放余额接口",
    console_url: str = "",
    provider_cfg: Any = None,
    project: Any = None,
    budget: dict[str, Any] | None = None,
    custom_endpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a concise unsupported payload enriched with local token usage."""
    used_tokens, _used_usd = _compute_local_usage_for_provider(project, provider_cfg, "month") if provider_cfg is not None else (0, 0.0)
    if used_tokens > 0:
        detail = f"本月本地已用 {format_tokens_compact(used_tokens)} tok"
    else:
        detail = "本月暂无本地调用 · 可设预算"
    return _base_payload(
        provider_id,
        status="unsupported",
        source="none",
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
    if key == "deepseek" or host == "api.deepseek.com":
        return "deepseek"
    if key == "moonshot" or host in {"api.moonshot.cn", "api.moonshot.ai"}:
        return "moonshot"
    if key == "siliconflow" or host in {"api.siliconflow.cn", "api.siliconflow.com"}:
        return "siliconflow"
    if key == "openrouter" or host == "openrouter.ai":
        return "openrouter"
    if key in {"zhipu", "glm-coding"} or host in {"open.bigmodel.cn", "api.z.ai"}:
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
    project: Any = None,
    force: bool = False,
    settings_path: Path | None = None,
    http_get=None,
) -> dict[str, Any]:
    """Query one provider's remaining balance/quota using the four-tier fallback strategy."""
    if not force:
        cached = get_cached_quota(provider_id)
        if cached is not None:
            return cached

    settings = load_quota_settings(settings_path)
    budget = settings.budgets.get(provider_id)
    custom = settings.custom_endpoints.get(provider_id)
    console_url = _console_url_for(provider_key, base_url)
    getter = http_get or _http_get_json

    if not enabled:
        payload = _base_payload(
            provider_id,
            status="disabled",
            headline="已停用",
            detail="启用后再查询额度",
            console_url=console_url,
            budget=budget,
            custom_endpoint=custom,
        )
        return _store_cache(provider_id, payload, POSITIVE_CACHE_TTL_SEC)

    clean_key = str(api_key or "").strip()

    # Tier 4a: Explicit custom endpoint template overrides auto-detection
    if custom:
        res = _adapter_custom_endpoint(provider_id, clean_key, model, custom, getter, console_url)
        res = _attach_settings(res, budget, custom)
        ttl = POSITIVE_CACHE_TTL_SEC if res["status"] == "ok" else NEGATIVE_CACHE_TTL_SEC
        return _store_cache(provider_id, res, ttl)

    if not clean_key or clean_key == "local":
        if budget:
            res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url)
            res = _attach_settings(res, budget, custom)
            return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC)
        payload = _base_payload(
            provider_id,
            status="no_key",
            headline="未配置密钥",
            detail="本地或无密钥端点无远端余额",
            console_url=console_url,
            budget=budget,
            custom_endpoint=custom,
        )
        return _store_cache(provider_id, payload, NEGATIVE_CACHE_TTL_SEC)

    # Tier 1: Verified built-in adapters
    builtin = resolve_builtin_adapter(provider_key, base_url)
    if builtin == "deepseek":
        res = _adapter_deepseek(provider_id, clean_key, base_url, model, getter, console_url)
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC if res["status"] == "ok" else NEGATIVE_CACHE_TTL_SEC)
    if builtin == "moonshot":
        res = _adapter_moonshot(provider_id, clean_key, base_url, model, getter, console_url)
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC if res["status"] == "ok" else NEGATIVE_CACHE_TTL_SEC)
    if builtin == "siliconflow":
        res = _adapter_siliconflow(provider_id, clean_key, base_url, model, getter, console_url)
        if res["status"] == "unsupported" and budget:
            res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url)
        elif res["status"] == "unsupported":
            res = _unsupported_payload(
                provider_id,
                headline=res["headline"],
                console_url=console_url,
                provider_cfg=provider_cfg,
                project=project,
                budget=budget,
                custom_endpoint=custom,
            )
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC if res["status"] in {"ok", "local_budget"} else NEGATIVE_CACHE_TTL_SEC)
    if builtin == "zhipu":
        zp = _adapter_zhipu(provider_id, clean_key, base_url, getter, console_url)
        if zp is not None:
            zp = _attach_settings(zp, budget, custom)
            return _store_cache(provider_id, zp, POSITIVE_CACHE_TTL_SEC)
    if builtin == "openrouter":
        res = _adapter_openrouter(provider_id, clean_key, base_url, model, getter, console_url)
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC if res["status"] == "ok" else NEGATIVE_CACHE_TTL_SEC)

    # Tier 2: Generic OneAPI/NewAPI billing probe for unknown openai-compat relays
    if str(protocol or "") == "openai-compat" and provider_key not in _KNOWN_UNSUPPORTED_PRESETS:
        relay = _adapter_oneapi_relay(provider_id, clean_key, base_url, model, getter, console_url)
        if relay is not None:
            relay = _attach_settings(relay, budget, custom)
            return _store_cache(provider_id, relay, POSITIVE_CACHE_TTL_SEC)

    # Tier 3: Local budget (if explicitly configured) takes precedence over window headers
    if budget:
        res = _apply_local_budget_fallback(provider_id, provider_cfg, budget, project, console_url)
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC)

    # Tier 4b: Passively captured rate-limit headers from recent chat responses
    snap = get_rate_limit_snapshot(provider_id, provider_key, _host_of(base_url))
    if snap is not None:
        res = _format_rate_limit_fallback(provider_id, snap, console_url)
        res = _attach_settings(res, budget, custom)
        return _store_cache(provider_id, res, POSITIVE_CACHE_TTL_SEC)

    # Unsupported via standard inference API key
    res = _unsupported_payload(
        provider_id,
        console_url=console_url,
        provider_cfg=provider_cfg,
        project=project,
        budget=budget,
        custom_endpoint=custom,
    )
    return _store_cache(provider_id, res, NEGATIVE_CACHE_TTL_SEC)


def build_cached_quota_overview(
    provider_groups: Iterable[Mapping[str, Any]],
    *,
    settings_path: Path | None = None,
    provider_cfgs: Mapping[str, Any] | None = None,
    project: Any = None,
) -> dict[str, dict[str, Any]]:
    """Build immediate non-blocking snapshot for initial HTML render (cache + budgets + headers)."""
    settings = load_quota_settings(settings_path)
    out: dict[str, dict[str, Any]] = {}
    for row in provider_groups:
        pid = str(row.get("id") or "")
        if not pid:
            continue
        budget = settings.budgets.get(pid)
        custom = settings.custom_endpoints.get(pid)
        provider_key = str(row.get("providerKey") or "")
        base_url = str(row.get("url") or "")
        console_url = _console_url_for(provider_key, base_url)
        cached = get_cached_quota(pid)
        if cached is not None:
            out[pid] = _attach_settings(cached, budget, custom)
            continue
        snap = get_rate_limit_snapshot(pid, provider_key, _host_of(base_url))
        if snap is not None:
            out[pid] = _attach_settings(_format_rate_limit_fallback(pid, snap, console_url), budget, custom)
            continue
        if not row.get("enabled", True):
            out[pid] = _base_payload(
                pid,
                status="disabled",
                headline="已停用",
                detail="启用后再查询额度",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            )
            continue
        if budget:
            out[pid] = _base_payload(
                pid,
                status="idle",
                source="local_budget",
                headline="待刷新",
                detail="点击刷新查看本地预算剩余",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            )
        elif provider_key in _KNOWN_UNSUPPORTED_PRESETS and not custom:
            cfg = (provider_cfgs or {}).get(pid)
            out[pid] = _unsupported_payload(
                pid,
                console_url=console_url,
                provider_cfg=cfg,
                project=project,
                budget=budget,
                custom_endpoint=custom,
            )
        else:
            out[pid] = _base_payload(
                pid,
                status="idle",
                headline="未查询",
                detail="点击刷新查询余额",
                console_url=console_url,
                budget=budget,
                custom_endpoint=custom,
            )
    return out
