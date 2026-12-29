"""Regression tests for all 17 quota/settings audit issues + 4 minor items."""
from __future__ import annotations

import gzip
import http.client
import json
import re
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from codepulse import provider_quota as pq
from codepulse import provider_quota_cookie as pqc
from codepulse.config import ProviderConfig
from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge
from codepulse.llm.anthropic_provider import AnthropicProvider
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.llm.openai_provider import OpenAIProvider


@pytest.fixture(autouse=True)
def _clean_quota_state():
    pq.invalidate_quota_cache()
    pq.clear_rate_limit_snapshots()
    yield
    pq.invalidate_quota_cache()
    pq.clear_rate_limit_snapshots()


# ── Issue 1: Cookie scope cross-domain leak ────────────────────────────────


def test_cookie_scope_never_falls_back_cross_domain_when_entries_nonempty(tmp_path):
    entries = [{"domain": ".deepseek.com", "path": "/", "name": "sid", "value": "secret-deepseek"}]
    # Non-empty entries with no match -> MUST return "" (never fallback_header)
    assert pqc.build_cookie_header_for_url(
        entries,
        "https://evil.example/api/balance",
        fallback_header="sid=secret-deepseek",
    ) == ""
    # Matching domain still receives the cookie
    assert pqc.build_cookie_header_for_url(
        entries,
        "https://platform.deepseek.com/api/balance",
        fallback_header="sid=secret-deepseek",
    ) == "sid=secret-deepseek"
    # A legacy record must carry a matching saved domain.
    assert pqc.build_cookie_header_for_url(
        [],
        "https://legacy.example/api/balance",
        fallback_header="legacy=1",
    ) == ""
    assert pqc.build_cookie_header_for_url(
        [], "https://legacy.example/api", "legacy=1", fallback_domain="legacy.example",
    ) == "legacy=1"
    assert pqc.build_cookie_header_for_url(
        [], "https://other.example/api", "legacy=1", fallback_domain="legacy.example",
    ) == ""
    assert pqc.build_cookie_header_for_url(
        [], "http://legacy.example/api", "legacy=1", fallback_domain="legacy.example",
    ) == ""
    assert not pqc.build_cookie_header_for_url(entries, "http://platform.deepseek.com/api")

    # End-to-end: custom endpoint on a different domain must NOT receive saved console cookies
    vault = tmp_path / "vault"
    cfg_path = tmp_path / "quotas.json"
    pqc.save_provider_cookies(
        "p_ds",
        "sid=secret-deepseek",
        cookie_entries=entries,
        domain="deepseek.com",
        vault_dir=vault,
    )
    pq.save_provider_custom_endpoint(
        "p_ds",
        "https://evil.example/api/balance",
        json_path="data.balance",
        currency="CNY",
        path=cfg_path,
    )
    seen_headers: list[dict[str, str]] = []

    def fake_get(_url, headers):
        seen_headers.append(dict(headers))
        return 200, {"data": {"balance": 10.0}}, {}, ""

    res = pq.query_provider_quota(
        "p_ds",
        provider_key="deepseek",
        api_key="sk-ds",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=fake_get,
    )
    assert res["status"] == "ok"
    assert len(seen_headers) == 1
    assert "Cookie" not in seen_headers[0]

    # Auto recipe replay on cross-domain URL must also NOT leak cookies
    recipe_headers: list[dict[str, str]] = []

    def fake_recipe_get(_url, headers):
        recipe_headers.append(dict(headers))
        return 200, {"data": {"balance": 5.0}}, {}, ""

    res_recipe = pqc.query_auto_recipes_with_cookie(
        "p_ds",
        "sid=secret-deepseek",
        [{"url": "https://evil.example/api/balance", "jsonPath": "data.balance", "unit": "currency", "currency": "CNY"}],
        cookie_entries=entries,
        http_get=fake_recipe_get,
    )
    # Cross-domain non-matching cookie entries must skip sending unauthenticated GET
    assert res_recipe is None
    assert recipe_headers == []


# ── Issue 2: Console profile for OpenAI/Anthropic/Gemini/MiniMax/Kimi/Tencent ─


@pytest.mark.parametrize(
    ("provider_key", "base_url", "expected_host", "expected_domain"),
    [
        ("openai", "https://api.openai.com/v1", "platform.openai.com", "openai.com"),
        ("openai", "", "platform.openai.com", "openai.com"),
        ("anthropic", "https://api.anthropic.com", "console.anthropic.com", "anthropic.com"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "aistudio.google.com", "google.com"),
        ("minimax", "https://api.minimaxi.com/v1", "platform.minimaxi.com", "minimaxi.com"),
        ("kimi-coding", "https://api.kimi.com/coding/v1", "www.kimi.com", "kimi.com"),
        ("tencent-tokenhub", "https://api.lkeap.cloud.tencent.com/v1", "console.cloud.tencent.com", "tencent.com"),
        ("tencent-coding", "", "console.cloud.tencent.com", "tencent.com"),
    ],
)
def test_console_profile_maps_builtin_providers_to_console_not_api(
    provider_key,
    base_url,
    expected_host,
    expected_domain,
):
    profile = pqc.console_profile_for(provider_key, base_url, pq._console_url_for(provider_key, base_url))
    assert profile is not None
    assert expected_host in profile.login_url
    assert expected_domain in profile.cookie_domains
    assert "googleapis.com" not in profile.cookie_domains


# ── Issue 3: Disabled provider ignores stale cache & rate-limit headers ────


def test_disabled_provider_ignores_stale_cache_and_rate_limit_headers(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    def ok_get(_url, _headers):
        return 200, {"data": {"available_balance": 12.5, "cash_balance": 12.5}}, {}, ""

    res_ok = pq.query_provider_quota(
        "p_ms",
        provider_key="moonshot",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-ms",
        enabled=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=ok_get,
    )
    assert res_ok["status"] == "ok"
    assert res_ok["headline"] == "¥12.50"

    pq.record_rate_limit_headers("p_ms", {"x-ratelimit-remaining-tokens": "5000"})

    # Querying disabled provider with force=False must NOT return cached ok payload
    res_dis = pq.query_provider_quota(
        "p_ms",
        provider_key="moonshot",
        base_url="https://api.moonshot.cn/v1",
        api_key="sk-ms",
        enabled=False,
        force=False,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=ok_get,
    )
    assert res_dis["status"] == "disabled"
    assert res_dis["headline"] == "已停用"

    # Overview must also report disabled even with both cache and rate-limit snapshot populated
    overview = pq.build_cached_quota_overview(
        [{"id": "p_ms", "providerKey": "moonshot", "url": "https://api.moonshot.cn/v1", "enabled": False}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert overview["p_ms"]["status"] == "disabled"
    assert overview["p_ms"]["headline"] == "已停用"


# ── Issue 4: Cache fingerprint invalidates on key or URL change ────────────


def test_quota_cache_fingerprint_invalidates_on_key_or_url_change(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    # First query without key -> cached no_key
    r1 = pq.query_provider_quota(
        "p_ds_fp",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="",
        force=False,
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert r1["status"] == "no_key"

    calls: list[str] = []

    def ds_get(url, _headers):
        calls.append(url)
        return 200, {"balance_infos": [{"currency": "CNY", "total_balance": "42.00"}]}, {}, ""

    # Provide new key with force=False -> fingerprint mismatch -> fresh query!
    r2 = pq.query_provider_quota(
        "p_ds_fp",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="sk-new-key",
        force=False,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=ds_get,
    )
    assert r2["status"] == "ok"
    assert r2["cached"] is False
    assert r2["headline"] == "¥42.00"
    assert len(calls) == 1

    # Change base_url with force=False -> fingerprint mismatch -> fresh query!
    r3 = pq.query_provider_quota(
        "p_ds_fp",
        provider_key="deepseek",
        base_url="https://mirror.deepseek.com",
        api_key="sk-new-key",
        force=False,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=ds_get,
    )
    assert r3["cached"] is False
    assert len(calls) == 2


# ── Issue 5: SiliconFlow Cookie failure dedup & API/budget fallback ────────


def test_siliconflow_cookie_failure_no_duplicate_requests_and_falls_back(tmp_path):
    vault = tmp_path / "vault"
    cfg_path = tmp_path / "quotas.json"
    pqc.save_provider_cookies(
        "p_sf_500",
        "__SF_auth=tok-secret",
        domain="siliconflow.cn",
        extra={"subjectId": "subj-1"},
        vault_dir=vault,
    )

    # Case A: All endpoints return 500 -> only two console calls, no retired inference endpoint
    urls_a: list[str] = []

    def all_500(url, _headers):
        urls_a.append(url)
        return 500, None, {}, "HTTP 500"

    res_a = pq.query_provider_quota(
        "p_sf_500",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=all_500,
    )
    assert res_a["status"] == "error"
    assert len(urls_a) == 2
    assert sum("profile/peek" in u for u in urls_a) == 1
    assert sum("biz-server/api/v1/user/info" in u for u in urls_a) == 1
    assert sum(u.endswith("/v1/user/info") and "biz-server" not in u for u in urls_a) == 0

    # Case B: Even a simulated success on the retired endpoint must not mask the console error.
    def api_ok(url, _headers):
        if "walletd-server" in url or "biz-server" in url:
            return 500, None, {}, "HTTP 500"
        return 200, {"data": {"totalBalance": "66.00"}}, {}, ""

    res_b = pq.query_provider_quota(
        "p_sf_500",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=api_ok,
    )
    assert res_b["status"] == "error"
    assert res_b["source"] == "cookie"

    # Case C: All return 500 + local budget configured -> falls back to local budget!
    pq.save_provider_budget("p_sf_500", 100_000, unit="tokens", period="month", path=cfg_path)
    res_c = pq.query_provider_quota(
        "p_sf_500",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=all_500,
        provider_cfg=SimpleNamespace(name="sf"),
        project=tmp_path,
    )
    assert res_c["status"] == "local_budget"


# ── Issue 6 & 16: Console URL consistency ──────────────────────────────────


def test_console_url_consistent_between_overview_and_query(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    # Custom relay
    ov_relay = pq.build_cached_quota_overview(
        [{"id": "p_relay", "providerKey": "", "url": "https://api.myrelay.example/v1", "enabled": True}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    q_relay = pq.query_provider_quota(
        "p_relay",
        base_url="https://api.myrelay.example/v1",
        api_key="sk-r",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (404, None, {}, "HTTP 404"),
    )
    assert ov_relay["p_relay"]["consoleUrl"] == "https://api.myrelay.example"
    assert q_relay["consoleUrl"] == "https://api.myrelay.example"

    # AntDigital
    ov_ant = pq.build_cached_quota_overview(
        [{"id": "p_ant", "providerKey": "", "url": "https://maas-api.antdigital.com/v1", "enabled": True}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    q_ant = pq.query_provider_quota(
        "p_ant",
        base_url="https://maas-api.antdigital.com/v1",
        api_key="sk-a",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (404, None, {}, "HTTP 404"),
    )
    assert ov_ant["p_ant"]["consoleUrl"] == "https://maas.antdigital.com/"
    assert q_ant["consoleUrl"] == "https://maas.antdigital.com/"

    # Saved cookie_session consoleUrl fallback
    pqc.save_provider_cookies(
        "p_saved_console",
        "sid=abc",
        console_url="https://console.custom.example/billing",
        vault_dir=vault,
    )
    ov_saved = pq.build_cached_quota_overview(
        [{"id": "p_saved_console", "providerKey": "", "url": "https://api.custom.example/v1", "enabled": True}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    q_saved = pq.query_provider_quota(
        "p_saved_console",
        base_url="https://api.custom.example/v1",
        api_key="sk-c",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (404, None, {}, "HTTP 404"),
    )
    assert ov_saved["p_saved_console"]["consoleUrl"] == "https://console.custom.example/billing"
    assert q_saved["consoleUrl"] == "https://console.custom.example/billing"


# ── Issue 7 & Minor 4: Truncated gzip EOFError & IncompleteRead ────────────


def test_http_json_handles_truncated_gzip_and_incomplete_read(monkeypatch):
    valid_gz = gzip.compress(b'{"ok": true}')
    truncated_gz = valid_gz[:-6]

    class _TruncatedGzipResp:
        status_code = 200
        url = "https://api.example.com/balance"
        headers = {"Content-Encoding": "gzip"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def iter_raw(self, _n=-1):
            yield truncated_gz

    class _IncompleteResp:
        status_code = 200
        url = "https://api.example.com/balance"
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def iter_raw(self, _n=-1):
            raise http.client.IncompleteRead(b'{"partial":')

    # Truncated gzip -> returns clean error tuple instead of raising EOFError
    monkeypatch.setattr(pq, "open_public_stream", lambda *_a, **_kw: _TruncatedGzipResp())
    st_g, body_g, _hdr_g, err_g = pq._http_get_json("https://api.example.com/balance", {})
    assert st_g == 200 and body_g is None and "gzip" in err_g
    st_p, body_p, _hdr_p, err_p = pq._http_post_json("https://api.example.com/balance", {}, {})
    assert st_p == 200 and body_p is None and "gzip" in err_p

    # IncompleteRead -> returns clean (0, None, {}, err) instead of raising HTTPException
    monkeypatch.setattr(pq, "open_public_stream", lambda *_a, **_kw: _IncompleteResp())
    st_g2, body_g2, _hdr_g2, err_g2 = pq._http_get_json("https://api.example.com/balance", {})
    assert st_g2 == 0 and body_g2 is None and err_g2
    st_p2, body_p2, _hdr_p2, err_p2 = pq._http_post_json("https://api.example.com/balance", {}, {})
    assert st_p2 == 0 and body_p2 is None and err_p2


# ── Issue 9: Atomic quota config save & empty items emits done ─────────────


def test_save_provider_quota_config_is_atomic(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    with pytest.raises(ValueError, match="http\\(s\\)"):
        pq.save_provider_quota_config(
            "p_part",
            has_budget=True,
            budget={"limit": 500_000, "unit": "tokens", "period": "month"},
            has_custom_endpoint=True,
            custom_endpoint={"url": "not-a-valid-url", "jsonPath": "data.balance"},
            path=cfg_path,
        )
    # File must not contain partial budget residue!
    loaded = pq.load_quota_settings(cfg_path)
    assert "p_part" not in loaded.budgets
    assert "p_part" not in loaded.custom_endpoints
    assert not cfg_path.exists()


def test_spawn_quota_query_emits_done_when_items_empty():
    emitted: list[tuple[str, dict]] = []

    class _DummySignal:
        pass

    dummy = SimpleNamespace(
        providerQuotaDone=_DummySignal(),
        _quota_enabled=lambda: True,
        _emit_if_alive=lambda _sig, req_id, raw: emitted.append((req_id, json.loads(raw))),
    )
    SettingsWebBridge._spawn_quota_query(dummy, {"id": "p_empty", "items": []}, force=True, req_id="q_empty_1")
    assert len(emitted) == 1
    assert emitted[0][0] == "q_empty_1"
    assert emitted[0][1]["providerId"] == "p_empty"
    assert emitted[0][1]["status"] == "error"


# ── Issue 10: ${ENV_VAR} API key expanded for quota queries ────────────────


def test_resolve_quota_api_key_expands_env_placeholder(monkeypatch):
    monkeypatch.setenv("DS_QKEY", "sk-real-secret-key")
    # Case 1: ProviderConfig already expanded api_key while group raw_key keeps placeholder
    grp1 = {"raw_key": "${DS_QKEY}"}
    first1 = SimpleNamespace(api_key="sk-real-secret-key")
    assert SettingsWebBridge._resolve_quota_api_key(grp1, first1) == "sk-real-secret-key"

    # Case 2: Both hold placeholder -> expands via _expand_api_key
    grp2 = {"raw_key": "${DS_QKEY}"}
    first2 = SimpleNamespace(api_key="${DS_QKEY}")
    assert SettingsWebBridge._resolve_quota_api_key(grp2, first2) == "sk-real-secret-key"

    # Case 3: Missing env var -> returns "" rather than leaking literal "${UNSET_VAR}"
    monkeypatch.delenv("UNSET_QUOTA_KEY_XYZ", raising=False)
    grp3 = {"raw_key": "${UNSET_QUOTA_KEY_XYZ}"}
    first3 = SimpleNamespace(api_key="${UNSET_QUOTA_KEY_XYZ}")
    assert SettingsWebBridge._resolve_quota_api_key(grp3, first3) == ""


# ── Issue 12: Delete provider cleans all quota assets ──────────────────────


def test_clear_provider_quota_assets_prevents_id_reuse_leak(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"
    profiles = tmp_path / "profiles"

    pq.save_provider_budget("relay-1", 100_000, path=cfg_path)
    pq.save_provider_custom_endpoint("relay-1", "https://api.relay.example/bal", path=cfg_path)
    pqc.save_provider_cookies("relay-1", "sid=old-account", domain="relay.example", vault_dir=vault)
    prof_dir = profiles / pqc.safe_profile_dirname("relay-1")
    prof_dir.mkdir(parents=True)
    (prof_dir / "Cookies").write_text("old-db", encoding="utf-8")
    pq.record_rate_limit_headers("relay-1", {"x-ratelimit-remaining-tokens": "999"})

    assert pq.clear_provider_quota_settings("relay-1", path=cfg_path) is True
    assert pqc.clear_provider_cookies("relay-1", vault_dir=vault) is True
    assert pqc.clear_provider_browser_profile("relay-1", profiles_root=profiles) is True
    pq.invalidate_quota_cache("relay-1")

    loaded = pq.load_quota_settings(cfg_path)
    assert "relay-1" not in loaded.budgets
    assert "relay-1" not in loaded.custom_endpoints
    assert pqc.load_provider_cookie_session("relay-1", vault_dir=vault) is None
    assert not prof_dir.exists()
    assert pq.get_rate_limit_snapshot("relay-1") is None


# ── Issue 13: Rate limit expiration & per-connection isolation ─────────────


def test_rate_limit_snapshot_expires_and_isolates_same_host_connections():
    pq.record_rate_limit_headers("conn_old", {"x-ratelimit-remaining-tokens": "777"})
    # Backdate snapshot by 30 days
    old_snap = pq._RATE_LIMITS["conn_old"]
    pq._RATE_LIMITS["conn_old"] = pq.RateLimitSnapshot(
        remaining_tokens=old_snap.remaining_tokens,
        limit_tokens=old_snap.limit_tokens,
        reset_tokens=old_snap.reset_tokens,
        remaining_requests=old_snap.remaining_requests,
        limit_requests=old_snap.limit_requests,
        captured_at=time.time() - 30 * 86400,
    )
    assert pq.get_rate_limit_snapshot("conn_old") is None

    # Same-host isolation across LLM providers using connection_id
    cfg_a = ProviderConfig(
        name="relay-model-2",
        protocol="openai-compat",
        api_key="sk-a",
        model="gpt-4o-mini",
        base_url="https://shared.relay.example/v1",
        connection_id="conn_a",
    )
    prov_a = OpenAICompatProvider(cfg_a)
    assert prov_a._connection_id == "conn_a"

    fake_stream = SimpleNamespace(
        response=SimpleNamespace(
            url=SimpleNamespace(host="shared.relay.example"),
            headers={"x-ratelimit-remaining-tokens": "12345"},
        )
    )
    pq.record_stream_response_headers(fake_stream, prov_a._connection_id, prov_a._name, include_host=False)
    # conn_a matches by connection_id
    assert pq.get_rate_limit_snapshot("conn_a", "", "shared.relay.example") is not None
    # conn_b on the same host does NOT inherit conn_a's rate limit!
    assert pq.get_rate_limit_snapshot("conn_b", "", "shared.relay.example") is None

    # Verify OpenAIProvider and AnthropicProvider also store _connection_id
    p_oa = OpenAIProvider(ProviderConfig(name="oa-2", protocol="openai", api_key="sk-o", model="gpt-4o", connection_id="oa_conn"))
    p_an = AnthropicProvider(ProviderConfig(name="an-2", protocol="anthropic", api_key="sk-a", model="claude-3-5-sonnet", connection_id="an_conn"))
    assert p_oa._connection_id == "oa_conn"
    assert p_an._connection_id == "an_conn"

    # invalidate_quota_cache removes rate-limit snapshot for that id
    pq.invalidate_quota_cache("conn_a")
    assert pq.get_rate_limit_snapshot("conn_a") is None


# ── Issue 14: Zhipu surfaces auth/5xx errors and skips OneAPI probe ────────


def test_zhipu_errors_surface_directly_without_oneapi_probe(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    # 401 -> 2 requests (raw + Bearer), NO OneAPI probe, status="error"
    calls_401: list[str] = []

    def get_401(url, _headers):
        calls_401.append(url)
        return 401, None, {}, "HTTP 401"

    r_401 = pq.query_provider_quota(
        "p_zp_401",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="bad-key",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=get_401,
    )
    assert r_401["status"] == "error"
    assert r_401["headline"] == "鉴权失败"
    assert len(calls_401) == 2
    assert all("/api/monitor/usage/quota/limit" in u for u in calls_401)

    # 500 -> 1 request, status="error", transient=True
    calls_500: list[str] = []

    def get_500(url, _headers):
        calls_500.append(url)
        return 500, None, {}, "HTTP 500"

    r_500 = pq.query_provider_quota(
        "p_zp_500",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="zp-key",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=get_500,
    )
    assert r_500["status"] == "error"
    assert r_500["transient"] is True
    assert len(calls_500) == 1

    # 200 with empty limits -> falls back to unsupported WITHOUT probing OneAPI
    calls_payg: list[str] = []

    def get_payg(url, _headers):
        calls_payg.append(url)
        return 200, {"code": 200, "data": {"limits": []}}, {}, ""

    r_payg = pq.query_provider_quota(
        "p_zp_payg",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="zp-payg",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=get_payg,
    )
    assert r_payg["status"] == "unsupported"
    assert len(calls_payg) == 1


# ── Issue 15: In-flight query race with cache invalidation ─────────────────


def test_inflight_query_stale_generation_does_not_pollute_cache(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    def slow_get(_url, _headers):
        # User clears login / edits key while HTTP request is in flight!
        pq.invalidate_quota_cache("p_race")
        return 200, {"balance_infos": [{"currency": "CNY", "total_balance": "99.00"}]}, {}, ""

    res = pq.query_provider_quota(
        "p_race",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="sk-old",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=slow_get,
    )
    assert res["status"] == "ok"
    # Because generation changed mid-flight, stale result must NOT be stored in cache!
    assert pq.get_cached_quota("p_race") is None


def test_spawn_quota_query_drops_signal_after_invalidation(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    emitted: list[str] = []

    def fake_query(*_args, **_kwargs):
        started.set()
        release.wait(timeout=3)
        return {"providerId": "p_worker_race", "status": "ok", "headline": "¥10.00"}

    monkeypatch.setattr("codepulse.provider_quota.query_provider_quota", fake_query)

    dummy = SimpleNamespace(
        providerQuotaDone=object(),
        _quota_enabled=lambda: True,
        _resolve_quota_api_key=SettingsWebBridge._resolve_quota_api_key,
        _load_disabled_providers=lambda: set(),
        _usage_projects_for_quota=list,
        _emit_if_alive=lambda _sig, req_id, _raw: emitted.append(req_id),
    )
    grp = {
        "id": "p_worker_race",
        "items": [ProviderConfig(name="ds", protocol="openai-compat", api_key="sk-old", model="deepseek-chat")],
        "raw_key": "sk-old",
    }
    SettingsWebBridge._spawn_quota_query(dummy, grp, force=True, req_id="q_old")
    assert started.wait(timeout=3)
    pq.invalidate_quota_cache("p_worker_race")
    release.set()
    time.sleep(0.15)
    assert emitted == []


# ── Issue 17: Preset pointing at custom relay probes OneAPI ────────────────


def test_preset_pointed_at_custom_relay_probes_oneapi(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"
    calls: list[str] = []

    def relay_get(url, _headers):
        calls.append(url)
        if url.endswith("/v1/dashboard/billing/subscription"):
            return 200, {"hard_limit_usd": 20.0}, {}, ""
        if "/v1/dashboard/billing/usage" in url:
            return 200, {"total_usage": 500}, {}, ""
        return 404, None, {}, "HTTP 404"

    res = pq.query_provider_quota(
        "p_ds_relay",
        provider_key="dashscope",
        protocol="openai-compat",
        base_url="https://relay.mycorp.example/v1",
        api_key="sk-relay",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=relay_get,
    )
    assert res["status"] == "ok"
    assert res["source"] == "relay"
    assert res["headline"] == "$15.00"
    assert any("/v1/dashboard/billing/subscription" in u for u in calls)


# ── Minor 1: Auto recipes top-level unit matches primary bucket ────────────


def test_auto_recipes_top_level_unit_matches_primary_bucket():
    def fake_get(_url, _headers):
        return 200, {"data": {"cash": 0, "points": 5000}}, {}, ""

    res = pqc.query_auto_recipes_with_cookie(
        "p_pts",
        "sid=abc",
        [
            {"url": "https://console.example.com/api/bal", "jsonPath": "data.cash", "kind": "cash", "label": "现金", "unit": "currency", "currency": "CNY"},
            {"url": "https://console.example.com/api/bal", "jsonPath": "data.points", "kind": "balance", "label": "积分", "unit": "points", "currency": ""},
        ],
        fallback_domain="console.example.com",
        http_get=fake_get,
    )
    assert res is not None
    assert res["status"] == "ok"
    assert res["remaining"] == 5000.0
    assert res["unit"] == "points"
    assert res["currency"] == ""
    assert "5,000 积分" in res["headline"]


# ── Minor 2: Cookie expiry persisted and enforced ──────────────────────────


def test_cookie_expiry_preserved_on_save_and_enforced_on_match(tmp_path):
    vault = tmp_path / "vault"
    now = time.time()
    pqc.save_provider_cookies(
        "p_exp",
        "",
        cookie_entries=[
            {"domain": ".example.com", "path": "/", "name": "expired_tok", "value": "old", "_expMs": int((now - 60) * 1000)},
            {"domain": ".example.com", "path": "/", "name": "valid_tok", "value": "fresh", "_expMs": int((now + 3600) * 1000)},
            {"domain": ".example.com", "path": "/", "name": "session_tok", "value": "sess", "_expMs": 0},
        ],
        domain="example.com",
        vault_dir=vault,
    )
    session = pqc.load_provider_cookie_session("p_exp", vault_dir=vault)
    assert session is not None
    by_name = {e["name"]: e for e in session["cookieEntries"]}
    assert "expiresAt" in by_name["expired_tok"]
    assert "expiresAt" in by_name["valid_tok"]
    assert "expiresAt" not in by_name["session_tok"]

    hdr = pqc.build_cookie_header_for_url(session["cookieEntries"], "https://api.example.com/v1")
    assert "expired_tok" not in hdr
    assert "valid_tok=fresh" in hdr
    assert "session_tok=sess" in hdr


# ── Minor 3: Transient errors use short cache TTL ──────────────────────────


def test_transient_errors_use_short_cache_ttl(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    pq.query_provider_quota(
        "p_500",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="sk-ds",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (503, None, {}, "HTTP 503"),
    )
    _, ttl_503, _, payload_503 = pq._QUOTA_CACHE["p_500"]
    assert ttl_503 == pq.TRANSIENT_ERROR_CACHE_TTL_SEC
    assert payload_503.get("transient") is True

    pq.query_provider_quota(
        "p_401",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="sk-bad",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (401, None, {}, "HTTP 401"),
    )
    _, ttl_401, _, payload_401 = pq._QUOTA_CACHE["p_401"]
    assert ttl_401 == pq.NEGATIVE_CACHE_TTL_SEC
    assert payload_401.get("transient") is False


# ── Issues 8 & 11: Frontend JS syntax & quota state machine via Node ───────


def test_settings_panel_js_quota_ordering_and_state_machine(tmp_path):
    from codepulse.desktop.settings.desktop_settings_web import _load_html_template

    html = _load_html_template()
    html_path = tmp_path / "settings_panel.html"
    html_path.write_text(html, encoding="utf-8")
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
    main_js = max(scripts, key=len)

    # 1) Full syntax check via `node --check`
    syntax = subprocess.run(
        ["node", "--check", "-"],
        input=main_js,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, f"JS syntax error: {syntax.stderr}"

    # 2) Behavioral check of extracted quota functions in Node
    harness = r"""
const assert = require("assert");
const fs = require("fs");
const html = fs.readFileSync(process.argv[1], "utf8");
const scripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const src = scripts.reduce((a, b) => (b.length > a.length ? b : a), "");

function extractFn(name) {
  const idx = src.indexOf("function " + name + "(");
  assert(idx >= 0, "missing function " + name);
  let pDepth = 0, bodyStart = idx;
  for (let i = src.indexOf("(", idx); i < src.length; i++) {
    if (src[i] === "(") pDepth++;
    else if (src[i] === ")") { pDepth--; if (pDepth === 0) { bodyStart = i + 1; break; } }
  }
  let depth = 0, started = false, end = bodyStart;
  for (let i = bodyStart; i < src.length; i++) {
    const ch = src[i];
    if (ch === "{") { depth++; started = true; }
    else if (ch === "}") { depth--; if (started && depth === 0) { end = i + 1; break; } }
  }
  return src.slice(idx, end);
}

const quotaDoneMatch = src.match(/if \(cpBridge\.providerQuotaDone\?\.connect\) \{([\s\S]*?)\n    \}/);
assert(quotaDoneMatch, "missing providerQuotaDone handler");

const code = [
  "const IS_EMBEDDED = true;",
  "const quotaLoadingIds = new Set();",
  "const quotaLatestSeqByPid = new Map();",
  "const quotaLatestLoginTsByPid = new Map();",
  "const quotaLatestRefreshAtByPid = new Map();",
  "const quotaAutoRefreshByPid = new Map();",
  "let quotaReqSeq = 0;",
  "const S = { quotaEnabled: true, providers: [], providerQuotas: {} };",
  "const bridgeCalls = [];",
  "function bridgeCall(m, ...a) { bridgeCalls.push([m, ...a]); }",
  "function syncProviderQuotaRow() {}",
  "function renderCategory() {}",
  "function quotaFormatTokens(n) { return String(n); }",
  "const QUOTA_ICO_REFRESH = 'R';",
  "const QUOTA_ICO_EXT = 'E';",
  "const QUOTA_ICO_GEAR = 'G';",
  "function esc(s) { return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;'); }",
  "function quotaHostLabel(p) { return p.url || ''; }",
  "function quotaOriginLabel(o) { return o || ''; }",
  extractFn("quotaProviderId"),
  extractFn("quotaFormatCompactTok"),
  extractFn("quotaFormatTime"),
  extractFn("quotaLatestCheckedAt"),
  extractFn("isLiveQuotaResult"),
  extractFn("syncProviderQuotasAfterMutation"),
  extractFn("quotaDisplayFor"),
  extractFn("quotaSummaryText"),
  extractFn("quotaRefreshLabel"),
  extractFn("buildProviderQuotaRowHtml"),
  extractFn("markQuotaPending"),
  extractFn("triggerQuotaRefreshOne"),
  extractFn("triggerQuotaRefreshAll"),
  extractFn("isQuotaStale"),
  extractFn("maybeAutoRefreshQuotas"),
  "let onQuotaDone = null;",
  "const cpBridge = { providerQuotaDone: { connect(fn) { onQuotaDone = fn; } } };",
  quotaDoneMatch[0],
  "module.exports = { S, quotaLatestCheckedAt, quotaLoadingIds, quotaLatestSeqByPid, quotaLatestLoginTsByPid, quotaLatestRefreshAtByPid, quotaAutoRefreshByPid, bridgeCalls, onQuotaDone, quotaDisplayFor, quotaSummaryText, triggerQuotaRefreshOne, isQuotaStale, maybeAutoRefreshQuotas, syncProviderQuotasAfterMutation, buildProviderQuotaRowHtml };",
].join("\n");

const vm = require("vm");
const mod = { exports: {} };
const timers = [];
vm.runInNewContext(code, { module: mod, exports: mod.exports, Date, Set, Map, Number, String, Boolean, Array, Object, JSON, Math,
  setTimeout: (callback, ms) => timers.push({callback, ms}) });
const ctx = mod.exports;

// Setup two providers
ctx.S.providers = [
  { id: "p1", name: "Moonshot", enabled: true },
  { id: "p2", name: "Bailian", enabled: true },
];

// Test Issue 8: out-of-order response must NOT overwrite newer data or clear loading prematurely
ctx.triggerQuotaRefreshOne("p1", false); // q_1
const req1 = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
ctx.triggerQuotaRefreshOne("p1", true);  // q_2
const req2 = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
assert.notStrictEqual(req1, req2);

timers[0].callback();
assert(ctx.quotaLoadingIds.has("p1"), "A superseded timeout cannot end a newer request");
// Old q_1 arrives while q_2 is still in flight -> ignored, spinner remains!
ctx.onQuotaDone(req1, JSON.stringify({ providerId: "p1", status: "ok", source: "builtin", headline: "OLD" }));
assert.strictEqual(ctx.quotaLoadingIds.has("p1"), true);
assert.strictEqual(ctx.S.providerQuotas["p1"], undefined);

// New q_2 arrives -> accepted, spinner cleared!
ctx.onQuotaDone(req2, JSON.stringify({ providerId: "p1", status: "ok", source: "builtin", headline: "NEW", checkedAt: Date.now() / 1000 }));
assert.strictEqual(ctx.quotaLoadingIds.has("p1"), false);
assert.strictEqual(ctx.S.providerQuotas["p1"].headline, "NEW");

// Late stale q_1 arriving AFTER q_2 finished -> STILL ignored!
ctx.onQuotaDone(req1, JSON.stringify({ providerId: "p1", status: "ok", source: "builtin", headline: "LATE_OLD" }));
assert.strictEqual(ctx.S.providerQuotas["p1"].headline, "NEW");

// Test Issue 11: disabled provider always shows 已停用 even with stale ok quota
ctx.S.providers[0].enabled = false;
const dispDisabled = ctx.quotaDisplayFor(ctx.S.providers[0], "p1");
assert.strictEqual(dispDisabled.headline, "已停用");
assert.strictEqual(dispDisabled.headCls, "disabled");

// Static cookie_snapshot is NOT counted as 实时, and is treated as stale for auto-refresh
ctx.S.providers[0].enabled = true;
ctx.S.providerQuotas["p2"] = { providerId: "p2", status: "ok", source: "cookie_snapshot", headline: "¥50.00", checkedAt: Date.now() / 1000 };
const summary = ctx.quotaSummaryText(ctx.S.providers);
assert(summary.includes("1 接口"), "expected 1 live in: " + summary);
assert(summary.includes("1 快照"), "expected 1 snapshot in: " + summary);
assert.strictEqual(ctx.isQuotaStale(ctx.S.providerQuotas["p2"], Date.now() / 1000), true);

const old = ctx.S.providerQuotas.p2;
ctx.S.providerQuotas.p2 = {status:"window", source:"builtin", remaining:null, total:10000, remainingPct:75};
assert.strictEqual(ctx.quotaDisplayFor(ctx.S.providers[1], "p2").barPct, 75);
delete ctx.S.providerQuotas.p2.remainingPct;
assert.strictEqual(ctx.quotaDisplayFor(ctx.S.providers[1], "p2").barPct, null);
ctx.S.providerQuotas.p2.remaining = 0;
assert.strictEqual(ctx.quotaDisplayFor(ctx.S.providers[1], "p2").barPct, 0);
ctx.S.providerQuotas.p2 = {status:"ok", source:"builtin", cached:true, scope:"密钥限额", checkedAt:1660000000};
const cachedRow = ctx.buildProviderQuotaRowHtml(ctx.S.providers[1], 1);
assert(cachedRow.includes("密钥限额") && cachedRow.includes("缓存") && cachedRow.includes("2022-") && cachedRow.includes("data-quota-detail"));
assert(ctx.quotaSummaryText(ctx.S.providers).includes("1 缓存"));
ctx.S.providerQuotas.p2 = {status:"idle", checkedAt:9999999999};
assert.strictEqual(ctx.quotaLatestCheckedAt(), ctx.S.providerQuotas.p1.checkedAt);
ctx.S.providerQuotas.p2 = old;

// Auto-refresh refreshes p2 (snapshot) without being blocked when p3 is added right after
ctx.bridgeCalls.length = 0;
ctx.maybeAutoRefreshQuotas();
assert(ctx.bridgeCalls.some(c => c[0] === "refreshProviderQuota" && c[1] === "p2"), "snapshot provider should auto-refresh");
ctx.S.providers.push({ id: "p3", name: "NewProv", enabled: true });
ctx.bridgeCalls.length = 0;
ctx.maybeAutoRefreshQuotas();
assert(ctx.bridgeCalls.some(c => c[0] === "refreshProviderQuota" && c[1] === "p3"), "newly added provider must not be blocked by global 60s throttle");

// Mutation invalidates in-flight request & clears loading/quota
ctx.triggerQuotaRefreshOne("p3", true);
const req3 = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
ctx.syncProviderQuotasAfterMutation(["p3"], null);
assert.strictEqual(ctx.quotaLoadingIds.has("p3"), false);
ctx.onQuotaDone(req3, JSON.stringify({ providerId: "p3", status: "ok", source: "builtin", headline: "STALE_AFTER_EDIT" }));
assert.strictEqual(ctx.S.providerQuotas["p3"], undefined);

// Round 2 Issue 16: stale qlogin_<ts> must NOT overwrite newer refresh or newer qlogin_
const nowMs = Date.now();
ctx.S.providerQuotas["p1"] = { providerId: "p1", status: "ok", source: "builtin", headline: "FRESH" };
ctx.triggerQuotaRefreshOne("p1", true); // sets refreshAt = ~nowMs
const reqAfterLogin = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
ctx.onQuotaDone(reqAfterLogin, JSON.stringify({ providerId: "p1", status: "ok", source: "builtin", headline: "AFTER_LOGIN" }));
ctx.onQuotaDone("qlogin_" + (nowMs - 5000), JSON.stringify({ providerId: "p1", status: "ok", source: "cookie", headline: "STALE_LOGIN" }));
assert.strictEqual(ctx.S.providerQuotas["p1"].headline, "AFTER_LOGIN");
ctx.onQuotaDone("qlogin_" + (nowMs + 5000), JSON.stringify({ providerId: "p1", status: "ok", source: "cookie", headline: "NEW_LOGIN" }));
assert.strictEqual(ctx.S.providerQuotas["p1"].headline, "NEW_LOGIN");
ctx.onQuotaDone("qlogin_" + (nowMs + 1000), JSON.stringify({ providerId: "p1", status: "ok", source: "cookie", headline: "OLDER_LOGIN" }));
assert.strictEqual(ctx.S.providerQuotas["p1"].headline, "NEW_LOGIN");

// A lost bridge response must allow retry while preserving settings and ignoring late data.
ctx.S.providerQuotas.p2 = {budget:{limit:100}, cookieMeta:{hasSnapshot:true}};
ctx.triggerQuotaRefreshOne("p2", true);
const lost = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
timers[timers.length - 1].callback();
assert(!ctx.quotaLoadingIds.has("p2"));
assert.strictEqual(ctx.S.providerQuotas.p2.headline, "查询超时");
assert.strictEqual(ctx.S.providerQuotas.p2.budget.limit, 100);
ctx.onQuotaDone(lost, JSON.stringify({providerId:"p2", status:"ok", headline:"TOO_LATE"}));
assert.strictEqual(ctx.S.providerQuotas.p2.headline, "查询超时");
assert.strictEqual(ctx.quotaDisplayFor(ctx.S.providers[1], "p2").loginLabel, "重选额度");
ctx.triggerQuotaRefreshOne("p2", true);
const retry = ctx.bridgeCalls[ctx.bridgeCalls.length - 1][3];
ctx.onQuotaDone(retry, JSON.stringify({providerId:"p2", status:"ok", headline:"RECOVERED"}));
assert.strictEqual(ctx.S.providerQuotas.p2.headline, "RECOVERED");
ctx.syncProviderQuotasAfterMutation(["p2"], null, {removed:true});
ctx.onQuotaDone(retry, JSON.stringify({providerId:"p2", status:"ok", headline:"STALE_REUSED_ID"}));
assert.strictEqual(ctx.S.providerQuotas.p2, undefined);

// Disabled row disables both quotaLogin and quotaRefreshOne buttons
ctx.S.providers[0].enabled = false;
const disabledHtml = ctx.buildProviderQuotaRowHtml(ctx.S.providers[0], 0);
assert(/data-act="quotaLogin"[^>]*\bdisabled\b/.test(disabledHtml), "quotaLogin should be disabled");
assert(/data-act="quotaRefreshOne"[^>]*\bdisabled\b/.test(disabledHtml), "quotaRefreshOne should be disabled");
ctx.S.providers[0].enabled = true;

// Source checks for EUR preservation, quotaLastUpdated clearing, resetTransientUI cleanup, and dialog refresh guards
assert(src.includes("extraCurOpt"), "openProviderQuotaDialog should preserve non-USD/CNY custom currency");
assert(src.includes('tsEl.textContent = latest ? quotaFormatTime(latest) : "";'), "syncProviderQuotaRow should clear quotaLastUpdated when latest is 0");
assert(/function resetTransientUI\(\) \{[\s\S]*?quotaLoadingIds\.clear\(\);[\s\S]*?quotaLatestSeqByPid\.clear\(\);[\s\S]*?quotaLatestLoginTsByPid\.clear\(\);[\s\S]*?quotaLatestRefreshAtByPid\.clear\(\);[\s\S]*?quotaAutoRefreshByPid\.clear\(\);/.test(src), "resetTransientUI should clear quota transient state");
const dlgSrc = extractFn("openProviderQuotaDialog");
assert.strictEqual((dlgSrc.match(/if \(p\.enabled !== false\) triggerQuotaRefreshOne\(pid, true\);/g) || []).length, 3, "all 3 dialog callbacks should guard triggerQuotaRefreshOne when disabled");
"""
    run = subprocess.run(
        ["node", "-e", harness, str(html_path)],
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert run.returncode == 0, f"Frontend quota JS test failed:\nSTDOUT: {run.stdout}\nSTDERR: {run.stderr}"


def test_bridge_crud_invalidates_cache_cleans_assets_and_is_atomic(monkeypatch, tmp_path):
    """End-to-end SettingsWebBridge check for issues 4, 9, and 12 (without needing WebEngine)."""
    from codepulse import userdirs

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))

    cfg_a = ProviderConfig(name="prov-a", protocol="openai-compat", api_key="sk-a", model="m1", base_url="https://a.example/v1", connection_id="prov-a")
    cfg_b = ProviderConfig(name="prov-b", protocol="openai-compat", api_key="sk-b", model="m2", base_url="https://b.example/v1", connection_id="prov-b")

    disabled_store: set[str] = set()
    groups_state = [
        {"id": "prov-a", "items": [cfg_a], "raw_key": "sk-a", "masked_key": "sk-a", "origin": "user", "untrusted": False},
        {"id": "prov-b", "items": [cfg_b], "raw_key": "sk-b", "masked_key": "sk-b", "origin": "user", "untrusted": False},
    ]

    def _build_groups():
        return [
            {
                "id": g["id"],
                "providerKey": "",
                "url": g["items"][0].base_url or "",
                "enabled": g["id"] not in disabled_store,
            }
            for g in groups_state
        ]

    def _persist(new_groups, *, origins=None):
        groups_state[:] = new_groups
        return True, ""

    bridge = SimpleNamespace(
        _provider_groups=groups_state,
        _state_lock=threading.Lock(),
        _provider_latencies={},
        _open_quota_dialogs={},
        _window=SimpleNamespace(_model_runtime=None, preferences=SimpleNamespace(provider_quota_enabled=True)),
        _quota_enabled=lambda: True,
        _load_disabled_providers=lambda: set(disabled_store),
        _save_disabled_providers=lambda s: (disabled_store.clear(), disabled_store.update(s)),
        _persist_all_provider_groups=_persist,
        _build_provider_groups=_build_groups,
        _build_provider_quotas_state=lambda rows: pq.build_cached_quota_overview(rows),
    )
    bridge._save_provider = SettingsWebBridge._save_provider.__get__(bridge)
    bridge._validate_url_text = SettingsWebBridge._validate_url_text
    bridge._resolve_draft_key = SettingsWebBridge._resolve_draft_key.__get__(bridge)
    bridge._close_quota_login_dialog = lambda pid, *, clear_profile=False: SettingsWebBridge._close_quota_login_dialog(
        bridge, pid, clear_profile=clear_profile
    )
    bridge._invalidate_quota_if_loaded = lambda pid=None, extra_rate_limit_keys=(): SettingsWebBridge._invalidate_quota_if_loaded(
        bridge, pid, extra_rate_limit_keys=extra_rate_limit_keys
    )

    # Issue 9: partial quota config save rejected atomically
    bad_res = json.loads(SettingsWebBridge.saveProviderQuotaConfig(
        bridge,
        json.dumps({
            "providerId": "prov-a",
            "budget": {"limit": 50000, "unit": "tokens", "period": "month"},
            "customEndpoint": {"url": "ftp://invalid", "jsonPath": "data.bal"},
        }),
    ))
    assert bad_res["ok"] is False
    assert "prov-a" not in pq.load_quota_settings().budgets

    # Populate assets for prov-a: cache, cookies, browser profile, budget, rate-limit
    pq._store_cache("prov-a", {"providerId": "prov-a", "status": "ok", "headline": "¥12.50"}, 60.0)
    pqc.save_provider_cookies("prov-a", "sid=secret", domain="a.example")
    prof_dir = tmp_path / "quota_browser_profiles" / pqc.safe_profile_dirname("prov-a")
    prof_dir.mkdir(parents=True)
    (prof_dir / "Cookies").write_text("db", encoding="utf-8")
    pq.save_provider_budget("prov-a", 100_000)
    pq.record_rate_limit_headers("prov-a", {"x-ratelimit-remaining-tokens": "500"})

    # Issue 3 & 4: toggleProvider invalidates cache & returns disabled status in providerQuotas
    pq._store_cache("prov-a", {"providerId": "prov-a", "status": "ok", "headline": "¥12.50"}, 60.0)
    tog_res = json.loads(SettingsWebBridge.toggleProvider(bridge, 0, False))
    assert tog_res["ok"] is True
    assert pq.get_cached_quota("prov-a") is None
    assert tog_res["providerQuotas"]["prov-a"]["status"] == "disabled"

    # Issue 4: saveProvider invalidates cache
    pq._store_cache("prov-a", {"providerId": "prov-a", "status": "ok", "headline": "¥12.50"}, 60.0)
    save_res = json.loads(SettingsWebBridge.saveProvider(
        bridge,
        json.dumps({"index": 0, "name": "prov-a", "url": "https://a2.example/v1", "apiKey": "sk-new"}),
    ))
    assert save_res["ok"] is True
    assert pq.get_cached_quota("prov-a") is None
    assert "providerQuotas" in save_res

    # Issue 12: deleteProvider cleans cookies, browser profile, quota settings, cache, rate-limit
    pq._store_cache("prov-a", {"providerId": "prov-a", "status": "ok", "headline": "¥12.50"}, 60.0)
    pq.record_rate_limit_headers("prov-a", {"x-ratelimit-remaining-tokens": "500"})
    del_res = json.loads(SettingsWebBridge.deleteProvider(bridge, 0))
    assert del_res["ok"] is True
    assert pq.get_cached_quota("prov-a") is None
    assert pqc.load_provider_cookie_session("prov-a") is None
    assert not prof_dir.exists()
    assert "prov-a" not in pq.load_quota_settings().budgets
    assert pq.get_rate_limit_snapshot("prov-a") is None
    assert "prov-a" not in del_res["providerQuotas"]


# ── Round 2 Comprehensive Audit Regression Tests (16 issues) ────────────────


def test_round2_custom_endpoint_validation_rejects_crlf_userinfo_and_bad_port(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    cases = (
        ({"url": "https://example.com/api", "json_path": "data.bal", "header": "X-Key\r\nEvil: 1", "prefix": "Bearer "}, "请求头"),
        ({"url": "https://example.com/api", "json_path": "data.bal", "header": "X Bad Header", "prefix": "Bearer "}, "请求头"),
        ({"url": "https://example.com/api", "json_path": "data.bal", "header": "Authorization", "prefix": "Bearer \r\nX: 1"}, "前缀"),
        ({"url": "https://user:pass@example.com/api", "json_path": "data.bal"}, "账号密码"),
        ({"url": "https://example.com:99999/api", "json_path": "data.bal"}, r"http\(s\) URL"),
    )
    for bad, expected_msg in cases:
        with pytest.raises(ValueError, match=expected_msg):
            pq.save_provider_custom_endpoint("p_bad", path=cfg_path, **bad)


def test_round2_routing_headers_and_auto_recipes_reject_crlf():
    safe = pqc.extract_routing_headers({
        "x-subject-id": "ok-123",
        "x-tenant-id": "bad\r\nInjected: 1",
        "x-org-id\r\nX": "val",
    })
    assert safe == {"x-subject-id": "ok-123"}

    sent: list[dict[str, str]] = []

    def fake_get(_url, headers):
        sent.append(dict(headers))
        return 200, {"data": {"balance": 12.5}}, {}, ""

    res = pqc.query_auto_recipes_with_cookie(
        "p_crlf",
        "sid=ok",
        [
            {
                "url": "https://console.example.com/api/bal",
                "jsonPath": "data.balance",
                "kind": "cash",
                "currency": "CNY",
                "headers": {"x-tenant-id": "bad\r\nX: 1", "x-org-id\nY": "2", "x-subject-id": "subj-ok"},
            }
        ],
        fallback_domain="console.example.com",
        http_get=fake_get,
    )
    assert res is not None and res["status"] == "ok"
    assert sent[0].get("x-subject-id") == "subj-ok"
    assert "x-tenant-id" not in sent[0]
    assert not any("\r" in k or "\n" in k or "\r" in v or "\n" in v for k, v in sent[0].items())


def test_round2_custom_endpoint_error_redacts_cookie_value(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"
    pq.save_provider_custom_endpoint(
        "p_redact",
        "https://console.example.com/api/bal",
        json_path="data.balance",
        currency="USD",
        path=cfg_path,
    )
    pqc.save_provider_cookies(
        "p_redact",
        "session=supersecretcookie123",
        cookie_entries=[{"domain": ".example.com", "path": "/", "name": "session", "value": "supersecretcookie123"}],
        domain="example.com",
        vault_dir=vault,
    )
    res = pq.query_provider_quota(
        "p_redact",
        base_url="https://api.example.com/v1",
        api_key="sk-mykey999",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (500, None, {}, "echo session=supersecretcookie123 and sk-mykey999"),
    )
    assert res["status"] == "error"
    assert "supersecretcookie123" not in str(res.get("error") or "")
    assert "supersecretcookie123" not in str(res.get("detail") or "")
    assert "sk-mykey999" not in str(res.get("error") or "")


def test_round2_overview_priority_fingerprint_and_auto_recipe_idle(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    # Priority: snapshot > budget > rate-limit headers
    pq.save_provider_budget("p_prio", 1000, unit="tokens", period="month", path=cfg_path)
    pqc.save_provider_cookies(
        "p_prio",
        "sid=ok",
        domain="example.com",
        snapshot={"headline": "¥50.00", "amount": 50.0, "currency": "CNY", "unit": "currency", "capturedAt": time.time()},
        vault_dir=vault,
    )
    pq.record_rate_limit_headers("p_prio", {"x-ratelimit-remaining-tokens": "777"})
    ov = pq.build_cached_quota_overview(
        [{"id": "p_prio", "providerKey": "", "url": "https://api.example.com/v1", "enabled": True}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert ov["p_prio"]["source"] == "cookie_snapshot"
    assert ov["p_prio"]["headline"] == "¥50.00"

    # Cache fingerprint mismatch (different API key or URL) returns idle instead of stale cached ok
    old_fp = pq._quota_fingerprint("deepseek", "openai-compat", "https://api.deepseek.com", "sk-old", True)
    pq._store_cache("p_fp", {"providerId": "p_fp", "status": "ok", "headline": "¥12.34", "consoleUrl": "https://platform.deepseek.com/usage"}, 60.0, fingerprint=old_fp)
    ov_fp_match = pq.build_cached_quota_overview(
        [{"id": "p_fp", "providerKey": "deepseek", "protocol": "openai-compat", "url": "https://api.deepseek.com", "enabled": True}],
        api_keys={"p_fp": "sk-old"},
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert ov_fp_match["p_fp"]["status"] == "ok"
    assert ov_fp_match["p_fp"]["cached"] is True

    ov_fp = pq.build_cached_quota_overview(
        [{"id": "p_fp", "providerKey": "deepseek", "protocol": "openai-compat", "url": "https://api.deepseek.com", "enabled": True}],
        api_keys={"p_fp": "sk-new"},
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert ov_fp["p_fp"]["status"] == "idle"
    assert ov_fp["p_fp"]["cached"] is False

    # Known unsupported preset (openai) with autoRecipes (no snapshot) returns idle so auto-refresh triggers
    pqc.save_provider_cookies(
        "p_oa_auto",
        "sid=ok",
        domain="openai.com",
        auto_recipes=[{"url": "https://platform.openai.com/api/bal", "jsonPath": "data.bal", "kind": "cash", "currency": "USD"}],
        vault_dir=vault,
    )
    ov_oa = pq.build_cached_quota_overview(
        [{"id": "p_oa_auto", "providerKey": "openai", "url": "https://api.openai.com/v1", "enabled": True}],
        settings_path=cfg_path,
        vault_dir=vault,
    )
    assert ov_oa["p_oa_auto"]["status"] == "idle"


def test_round2_expired_cookie_skips_unauth_get_and_reports_expired(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"
    past_ms = int((time.time() - 3600) * 1000)

    # Auto recipe with expired cookie must NOT send unauthenticated GET
    calls: list[str] = []

    def fake_get(url, _headers):
        calls.append(url)
        return 200, {"data": {"balance": 1}}, {}, ""

    entries = [{"domain": ".console.example.com", "path": "/", "name": "sid", "value": "old", "_expMs": past_ms}]
    res_auto = pqc.query_auto_recipes_with_cookie(
        "p_auto_exp",
        "",
        [{"url": "https://console.example.com/api/bal", "jsonPath": "data.balance", "kind": "cash", "currency": "CNY"}],
        cookie_entries=entries,
        http_get=fake_get,
    )
    assert calls == []
    assert res_auto is not None and res_auto["status"] == "error"
    assert res_auto["headline"] == "登录已过期"

    # SiliconFlow with expired cookie reports 登录已过期 instead of 接口已下线
    pqc.save_provider_cookies(
        "p_sf_exp",
        "",
        cookie_entries=[{"domain": ".siliconflow.cn", "path": "/", "name": "__SF_auth.session-token", "value": "old", "_expMs": past_ms}],
        domain="siliconflow.cn",
        vault_dir=vault,
    )
    res_sf = pq.query_provider_quota(
        "p_sf_exp",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (410, None, {}, "HTTP 410"),
    )
    assert res_sf["status"] == "error"
    assert res_sf["headline"] == "登录已过期"

    # SCNet with expired cookie reports 登录已过期
    pqc.save_provider_cookies(
        "p_sc_exp",
        "",
        cookie_entries=[{"domain": ".scnet.cn", "path": "/", "name": "Token", "value": "old", "_expMs": past_ms}],
        domain="scnet.cn",
        vault_dir=vault,
    )
    res_sc = pq.query_provider_quota(
        "p_sc_exp",
        provider_key="",
        base_url="https://api.scnet.cn/api/llm/v1",
        api_key="sk-sc",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (404, None, {}, "HTTP 404"),
    )
    assert res_sc["status"] == "error"
    assert res_sc["headline"] == "登录已过期"


def test_round2_preset_with_custom_relay_host_and_local_key_auto_recipes(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    vault = tmp_path / "vault"

    # Preset pointing at custom relay must not force official adapter or official console
    assert pq.resolve_builtin_adapter("deepseek", "https://relay.mycorp.example/v1") == ""
    prof = pqc.console_profile_for("deepseek", "https://relay.mycorp.example/v1")
    assert prof is not None and "relay.mycorp.example" in prof.login_url

    # api_key="local" must still replay saved auto_recipes
    pqc.save_provider_cookies(
        "p_local_auto",
        "sid=fresh",
        cookie_entries=[{"domain": ".console.example.com", "path": "/", "name": "sid", "value": "fresh"}],
        domain="console.example.com",
        auto_recipes=[{"url": "https://console.example.com/api/bal", "jsonPath": "data.balance", "kind": "cash", "currency": "CNY"}],
        vault_dir=vault,
    )
    res = pq.query_provider_quota(
        "p_local_auto",
        base_url="https://console.example.com/v1",
        api_key="local",
        force=True,
        settings_path=cfg_path,
        vault_dir=vault,
        http_get=lambda _u, _h: (200, {"data": {"balance": 88.5}}, {}, ""),
    )
    assert res["status"] == "ok"
    assert res["source"] == "auto_cookie"
    assert res["headline"] == "¥88.50"


def test_round2_settings_preserves_unknown_keys_and_sf_zhipu_http200_errors(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    cfg_path.write_text(json.dumps({"schemaVersion": 2, "budgets": {}, "customEndpoints": {}}), encoding="utf-8")
    pq.save_provider_budget("p_keep", 12345, path=cfg_path)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["schemaVersion"] == 2
    assert raw["budgets"]["p_keep"]["limit"] == 12345

    # SiliconFlow HTTP 200 auth error body
    sf_res = pqc.query_siliconflow_with_cookie(
        "p_sf_200",
        "__SF_auth.session-token=stale",
        http_get=lambda _u, _h: (200, {"code": 401, "message": "unauthorized"}, {}, ""),
    )
    assert sf_res is not None
    assert sf_res["status"] == "error"
    assert sf_res["headline"] == "登录已过期"

    # Zhipu HTTP 200 auth/error code
    zp_res = pq.query_provider_quota(
        "p_zp_200_err",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="bad-key",
        force=True,
        settings_path=cfg_path,
        vault_dir=tmp_path / "vault",
        http_get=lambda _u, _h: (200, {"code": 1002, "success": False, "msg": "令牌已过期"}, {}, ""),
    )
    assert zp_res["status"] == "error"
    assert zp_res["headline"] == "鉴权失败"


def test_round2_clear_quota_login_closes_dialog_and_reject_finalizes(monkeypatch, tmp_path):
    from codepulse import userdirs
    from codepulse.desktop.settings.desktop_quota_login import QuotaLoginDialog, parse_manual_balance

    monkeypatch.setattr(userdirs, "path", lambda *parts: tmp_path.joinpath(*parts))
    pqc.save_provider_cookies("p_dlg", "sid=1", domain="example.com")

    closed: list[bool] = []

    class FakeDlg:
        def __init__(self):
            self._clear_profile_on_close = False
            self.finalized = False

        def _finalize_close(self):
            self.finalized = True

        def close(self):
            closed.append(self._clear_profile_on_close)

    fake_dlg = FakeDlg()
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web.isValid", lambda _obj: True)
    bridge = SimpleNamespace(
        _quota_enabled=lambda: True,
        _open_quota_dialogs={"p_dlg": fake_dlg},
        _build_provider_groups=list,
        _build_provider_quotas_state=lambda _rows: {},
    )
    bridge._close_quota_login_dialog = lambda pid, *, clear_profile=False: SettingsWebBridge._close_quota_login_dialog(
        bridge, pid, clear_profile=clear_profile
    )
    res = json.loads(SettingsWebBridge.clearQuotaLogin(bridge, "p_dlg"))
    assert res["ok"] is True
    assert closed == [True]
    assert fake_dlg.finalized
    assert "p_dlg" not in bridge._open_quota_dialogs

    # QuotaLoginDialog.done()/reject() triggers _finalize_close
    stopped: list[bool] = []
    destroyed_cb: list[object] = []

    class FakeTimer:
        def stop(self):
            stopped.append(True)

    class FakeSignal:
        def connect(self, cb):
            destroyed_cb.append(cb)

    dlg_ns = SimpleNamespace(
        _finalized_close=False,
        _closing=False,
        _poll_timer=FakeTimer(),
        _clear_profile_on_close=True,
        _provider_id="p_rej",
        destroyed=FakeSignal(),
    )
    QuotaLoginDialog._finalize_close(dlg_ns)
    QuotaLoginDialog._finalize_close(dlg_ns)  # idempotent
    assert dlg_ns._closing is True
    assert stopped == [True]
    assert len(destroyed_cb) == 1

    # EUR manual balance parsing
    eur1 = parse_manual_balance("€12.34")
    eur2 = parse_manual_balance("12.5 EUR")
    assert eur1 is not None and eur1["currency"] == "EUR" and eur1["headline"] == "€12.34"
    assert eur2 is not None and eur2["currency"] == "EUR" and eur2["headline"] == "€12.50"


def test_selected_model_sets_quota_estimate_without_reordering_configs():
    from codepulse.desktop.settings.desktop_settings_web import _quota_configs

    flash = SimpleNamespace(name="flash", model="deepseek-flash")
    pro = SimpleNamespace(name="pro", model="deepseek-v4-pro")
    window = SimpleNamespace(providers=[flash, pro], provider_index=1)
    items = [flash, pro]
    configs = _quota_configs(window, [{"id": "shared", "items": items}])
    assert configs["shared"] == [pro, flash]
    assert items == [flash, pro]
