"""Tests for unified provider quota, balance adapters, headers, and local budgets."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from codepulse import provider_quota as pq


@pytest.fixture(autouse=True)
def _clean_quota_state():
    pq.invalidate_quota_cache()
    pq.clear_rate_limit_snapshots()
    yield
    pq.invalidate_quota_cache()
    pq.clear_rate_limit_snapshots()


def _fake_http(routes: dict[str, tuple[int, dict | list | None, dict[str, str], str]]):
    calls: list[tuple[str, dict[str, str]]] = []

    def getter(url: str, headers: dict[str, str]):
        calls.append((url, dict(headers)))
        for prefix, resp in routes.items():
            if url.startswith(prefix):
                return resp
        return 404, None, {}, "HTTP 404"

    return getter, calls


def test_deepseek_adapter_parses_cny_balance(tmp_path):
    getter, calls = _fake_http({
        "https://api.deepseek.com/user/balance": (
            200,
            {
                "is_available": True,
                "balance_infos": [
                    {
                        "currency": "CNY",
                        "total_balance": "100.00",
                        "granted_balance": "20.00",
                        "topped_up_balance": "80.00",
                    }
                ],
            },
            {},
            "",
        ),
    })
    res = pq.query_provider_quota(
        "p_ds",
        provider_key="deepseek",
        base_url="https://api.deepseek.com",
        api_key="sk-ds-secret",
        model="deepseek-flash",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "ok"
    assert res["source"] == "builtin"
    assert res["adapter"] == "deepseek"
    assert res["headline"] == "¥100.00"
    assert "赠送 ¥20.00" in res["detail"]
    assert "充值 ¥80.00" in res["detail"]
    assert res["estimatedTokens"] and res["estimatedTokens"] > 0
    assert res["consoleUrl"] == "https://platform.deepseek.com/usage"
    assert calls[0][1]["Authorization"] == "Bearer sk-ds-secret"


def test_moonshot_and_siliconflow_region_currency(tmp_path):
    getter, _ = _fake_http({
        "https://api.moonshot.ai/v1/users/me/balance": (
            200,
            {"code": 0, "data": {"available_balance": 12.5, "voucher_balance": 2.5, "cash_balance": 10.0}},
            {},
            "",
        ),
        "https://api.siliconflow.com/v1/user/info": (
            200,
            {"code": 20000, "data": {"totalBalance": "88.88", "balance": "0.88", "chargeBalance": "88.00"}},
            {},
            "",
        ),
    })
    ms = pq.query_provider_quota(
        "p_ms",
        provider_key="moonshot",
        base_url="https://api.moonshot.ai/v1",
        api_key="sk-ms",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert ms["status"] == "ok"
    assert ms["currency"] == "USD"
    assert ms["headline"] == "$12.50"

    sf = pq.query_provider_quota(
        "p_sf",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.com/v1",
        api_key="sk-sf",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert sf["status"] == "ok"
    assert sf["currency"] == "USD"
    assert sf["headline"] == "$88.88"


def test_openrouter_credits_and_standard_key_fallback(tmp_path):
    # Management key succeeds on /credits
    getter_mgmt, _ = _fake_http({
        "https://openrouter.ai/api/v1/credits": (
            200,
            {"data": {"total_credits": 25.0, "total_usage": 7.5}},
            {},
            "",
        ),
    })
    res_mgmt = pq.query_provider_quota(
        "p_or_mgmt",
        provider_key="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-mgmt",
        settings_path=tmp_path / "quotas.json",
        http_get=getter_mgmt,
    )
    assert res_mgmt["status"] == "ok"
    assert res_mgmt["headline"] == "$17.50"
    assert res_mgmt["total"] == 25.0

    # Standard key gets 403 on /credits, falls back to /key
    getter_std, calls_std = _fake_http({
        "https://openrouter.ai/api/v1/credits": (403, None, {}, "HTTP 403"),
        "https://openrouter.ai/api/v1/key": (
            200,
            {"data": {"limit": 10.0, "limit_remaining": 4.2, "usage": 5.8}},
            {},
            "",
        ),
    })
    res_std = pq.query_provider_quota(
        "p_or_std",
        provider_key="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-std",
        settings_path=tmp_path / "quotas.json",
        http_get=getter_std,
    )
    assert res_std["status"] == "ok"
    assert res_std["headline"] == "$4.20"
    assert len(calls_std) == 2

    # Standard key with no cap set shows usage cleanly
    getter_uncapped, _ = _fake_http({
        "https://openrouter.ai/api/v1/credits": (403, None, {}, "HTTP 403"),
        "https://openrouter.ai/api/v1/key": (
            200,
            {"data": {"limit": None, "limit_remaining": None, "usage": 1.25}},
            {},
            "",
        ),
    })
    res_uncapped = pq.query_provider_quota(
        "p_or_uncapped",
        provider_key="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-uncapped",
        settings_path=tmp_path / "quotas.json",
        http_get=getter_uncapped,
    )
    assert res_uncapped["status"] == "ok"
    assert "已用 $1.25" in res_uncapped["headline"]


def test_oneapi_relay_probe_and_unlimited(tmp_path):
    getter, _ = _fake_http({
        "https://relay.example.com/v1/dashboard/billing/subscription": (
            200,
            {"hard_limit_usd": 50.0},
            {},
            "",
        ),
        "https://relay.example.com/v1/dashboard/billing/usage": (
            200,
            {"total_usage": 1250},  # cents -> $12.50
            {},
            "",
        ),
    })
    res = pq.query_provider_quota(
        "p_relay",
        protocol="openai-compat",
        base_url="https://relay.example.com/v1",
        api_key="sk-relay",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "ok"
    assert res["source"] == "relay"
    assert res["headline"] == "$37.50"

    getter_unlim, _ = _fake_http({
        "https://unlimited.example.com/v1/dashboard/billing/subscription": (
            200,
            {"hard_limit_usd": 100000000.0},
            {},
            "",
        ),
        "https://unlimited.example.com/v1/dashboard/billing/usage": (
            200,
            {"total_usage": 300},
            {},
            "",
        ),
    })
    res_unlim = pq.query_provider_quota(
        "p_relay_unlim",
        protocol="openai-compat",
        base_url="https://unlimited.example.com/v1",
        api_key="sk-relay",
        settings_path=tmp_path / "quotas.json",
        http_get=getter_unlim,
    )
    assert res_unlim["status"] == "ok"
    assert res_unlim["headline"] == "不限额"


def test_known_unsupported_skips_http_and_returns_console_url(tmp_path):
    getter, calls = _fake_http({})
    res = pq.query_provider_quota(
        "p_gemini",
        provider_key="gemini",
        protocol="openai-compat",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key="sk-gem",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "unsupported"
    assert calls == []
    assert res["consoleUrl"].startswith("https://")


def test_rate_limit_headers_passive_capture_and_fallback(tmp_path):
    fake_stream = SimpleNamespace(
        response=SimpleNamespace(
            url=SimpleNamespace(host="api.openai.com"),
            headers={
                "x-ratelimit-remaining-tokens": "34200",
                "x-ratelimit-limit-tokens": "90000",
                "x-ratelimit-reset-tokens": "6s",
            },
        )
    )
    pq.record_stream_response_headers(fake_stream, "my-openai")
    getter, calls = _fake_http({})
    res = pq.query_provider_quota(
        "p_oa",
        provider_key="openai",
        protocol="openai",
        base_url="https://api.openai.com/v1",
        api_key="sk-oa",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert calls == []
    assert res["status"] == "window"
    assert res["source"] == "headers"
    assert "34.2K" in res["headline"]
    assert "非总余额" in res["detail"]


def test_custom_endpoint_and_secret_redaction(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    pq.save_provider_custom_endpoint(
        "p_custom",
        "https://billing.mycorp.local/api/quota",
        json_path="data.credits.0.remaining",
        currency="USD",
        header="X-Api-Key",
        prefix="",
        path=cfg_path,
    )
    getter, calls = _fake_http({
        "https://billing.mycorp.local/api/quota": (
            200,
            {"data": {"credits": [{"remaining": "19.95"}]}},
            {},
            "",
        ),
    })
    res = pq.query_provider_quota(
        "p_custom",
        base_url="https://llm.mycorp.local/v1",
        api_key="super-secret-token",
        settings_path=cfg_path,
        http_get=getter,
    )
    assert res["status"] == "ok"
    assert res["source"] == "custom"
    assert res["headline"] == "$19.95"
    assert calls[0][1]["X-Api-Key"] == "super-secret-token"

    # Error string must redact api_key
    pq.invalidate_quota_cache("p_custom")
    bad_getter = lambda _u, _h: (500, None, {}, "bad key super-secret-token rejected")
    err_res = pq.query_provider_quota(
        "p_custom",
        api_key="super-secret-token",
        force=True,
        settings_path=cfg_path,
        http_get=bad_getter,
    )
    assert err_res["status"] == "error"
    assert "super-secret-token" not in err_res["error"]
    assert "super-secret-token" not in err_res["detail"]


def test_local_budget_persistence_and_fallback(tmp_path):
    cfg_path = tmp_path / "quotas.json"
    pq.save_provider_budget("p_local", 1_000_000, unit="tokens", period="month", path=cfg_path)
    loaded = pq.load_quota_settings(cfg_path)
    assert loaded.budgets["p_local"]["limit"] == 1_000_000.0

    res = pq.query_provider_quota(
        "p_local",
        provider_key="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key="local",
        provider_cfg=SimpleNamespace(name="Gemini", model="gemini-2.5-flash", provider="gemini", protocol="openai-compat"),
        project=tmp_path,
        settings_path=cfg_path,
    )
    assert res["status"] == "local_budget"
    assert res["source"] == "local_budget"
    assert "100%" in res["headline"]

    # Clearing removes entry
    pq.save_provider_budget("p_local", None, path=cfg_path)
    assert "p_local" not in pq.load_quota_settings(cfg_path).budgets


def test_extract_json_path_edge_cases():
    data = {"a": {"b": [{"c": 42}]}}
    assert pq.extract_json_path(data, "a.b.0.c") == 42
    assert pq.extract_json_path(data, "a.b.5.c") is None
    assert pq.extract_json_path(data, "a.missing") is None
    assert pq.extract_json_path(data, "a.b.notindex") is None


@pytest.mark.parametrize("region", ["cn", "com"])
def test_siliconflow_410_gracefully_reports_deprecated(tmp_path, region):
    origin = f"https://api.siliconflow.{region}"
    getter, calls = _fake_http({f"{origin}/v1/user/info": (410, None, {}, "HTTP 410")})
    res = pq.query_provider_quota(
        "p_sf_410",
        provider_key="siliconflow",
        base_url=f"{origin}/v1",
        api_key="sk-sf",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "unsupported"
    assert res["headline"] == "接口已下线"
    assert len(calls) == (0 if region == "cn" else 1)
    assert res["consoleUrl"].startswith("https://")


def test_zhipu_coding_plan_quota_and_fallback(tmp_path):
    getter, _ = _fake_http({
        "https://open.bigmodel.cn/api/monitor/usage/quota/limit": (
            200,
            {
                "code": 200,
                "data": {
                    "level": "pro",
                    "limits": [
                        {
                            "type": "TOKENS_LIMIT",
                            "usage": 40_000_000,
                            "currentValue": 10_000_000,
                            "remaining": 30_000_000,
                            "percentage": 25,
                            "nextResetTime": 1797705600000,
                        }
                    ],
                },
            },
            {},
            "",
        ),
    })
    res = pq.query_provider_quota(
        "p_zp",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="zp-key",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "window"
    assert res["adapter"] == "zhipu"
    assert "30.0M" in res["headline"]
    assert "PRO" in res["detail"]

    # Pay-as-you-go key with no limits falls back cleanly to unsupported
    getter_empty, _ = _fake_http({
        "https://open.bigmodel.cn/api/monitor/usage/quota/limit": (200, {"code": 200, "data": {"limits": []}}, {}, ""),
    })
    res_fb = pq.query_provider_quota(
        "p_zp_fb",
        provider_key="zhipu",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="zp-payg",
        settings_path=tmp_path / "quotas.json",
        http_get=getter_empty,
    )
    assert res_fb["status"] == "unsupported"
    assert res_fb["headline"] == "未开放余额接口"


def test_local_budget_subtracts_real_usage_from_session_dir(tmp_path):
    """回归测试：本地预算必须正确扫描真实项目会话目录并扣减（不能因参数形状错误永远显示 100%）。"""
    import json
    from datetime import datetime

    proj = tmp_path / "proj"
    sess_dir = proj / ".codepulse" / "sessions" / "s1"
    sess_dir.mkdir(parents=True)
    today_ts = datetime.now().timestamp()
    (sess_dir / "requests.jsonl").write_text(
        json.dumps({
            "event": "response",
            "time": today_ts,
            "model": "qwen3.6-flash",
            "provider": "dashscope",
            "input_tokens": 200_000,
            "output_tokens": 50_000,
            "cache_read": 0,
            "cache_write": 0,
        }) + "\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "quotas.json"
    pq.save_provider_budget("p_bailian", 1_000_000, unit="tokens", period="month", path=cfg_path)
    cfg = SimpleNamespace(name="百炼", model="qwen3.6-flash", provider="dashscope", protocol="openai-compat")

    res = pq.query_provider_quota(
        "p_bailian",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-fake",
        provider_cfg=[cfg],
        project=proj,  # 单个 Path 也必须能正常工作
        force=True,
        settings_path=cfg_path,
    )
    assert res["status"] == "local_budget"
    assert res["used"] == 250_000.0
    assert res["remaining"] == 750_000.0
    assert "75%" in res["headline"]
    assert "250K" in res["detail"]

    # 超大预算下有小额消耗也应显示 99.x% 而不是四舍五入成 100%
    pq.save_provider_budget("p_bailian", 100_000_000, unit="tokens", period="month", path=cfg_path)
    res_big = pq.query_provider_quota(
        "p_bailian",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-fake",
        provider_cfg=[cfg],
        project=[(proj, "proj")],
        force=True,
        settings_path=cfg_path,
    )
    assert "99.8%" in res_big["headline"]

    # 金额预算也应能估算已用费用（不再永远 100%）
    pq.save_provider_budget("p_bailian", 1.0, unit="usd", period="month", path=cfg_path)
    res_usd = pq.query_provider_quota(
        "p_bailian",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-fake",
        provider_cfg=[cfg],
        project=[(proj, "proj")],
        force=True,
        settings_path=cfg_path,
    )
    assert res_usd["used"] > 0
    assert res_usd["remaining"] < 1.0


def _balance(value):
    body = {"balance_infos": [{"currency": "CNY", "total_balance": str(value)}]}
    return 200, body, {"x-ratelimit-remaining-tokens": str(value)}, ""


def _query(fetch, model="deepseek-chat", force=True):
    return pq.query_provider_quota(
        "test", provider_key="deepseek", base_url="https://api.deepseek.com",
        api_key="test", model=model, force=force, http_get=fetch,
    )


def test_latest_refresh_wins():
    def older_response(*_):
        # 用嵌套调用固定顺序，第二次刷新先完成。
        assert _query(lambda *_: _balance(12))["remaining"] == 12
        return _balance(20)

    _query(older_response)
    assert pq.get_cached_quota("test")["remaining"] == 12
    assert pq.get_rate_limit_snapshot("test").remaining_tokens == 12


def test_invalidated_request_cannot_restore_rate_limit():
    def response(*_):
        pq.invalidate_quota_cache(None)
        return _balance(20)

    _query(response)
    assert pq.get_cached_quota("test") is None
    assert pq.get_rate_limit_snapshot("test") is None


def test_token_estimate_matches_current_model():
    def fetch(*_):
        return _balance(20)

    _query(fetch)
    cached = _query(fetch, model="deepseek-reasoner", force=False)
    fresh = _query(fetch, model="deepseek-reasoner")
    assert cached["cached"] is True
    assert cached["estimatedTokens"] == fresh["estimatedTokens"]
    overview = pq.build_cached_quota_overview([{
        "id": "test", "providerKey": "deepseek", "url": "https://api.deepseek.com",
        "models": ["deepseek-chat"],
    }], api_keys={"test": "test"})
    assert overview["test"]["estimatedTokens"] == pq.estimate_remaining_tokens(20, "CNY", "deepseek-chat")


@pytest.mark.parametrize("missing", [None, True, "NaN", "-Infinity", "invalid"])
def test_unknown_amount_is_never_zero(tmp_path, missing):
    def ask(provider, url, body):
        return pq.query_provider_quota(
            provider, provider_key=provider, base_url=url, api_key="test", force=True,
            settings_path=tmp_path / "quota.json", vault_dir=tmp_path / "vault",
            http_get=lambda *_: (200, body, {}, ""),
        )

    for result in (
        ask("deepseek", "https://api.deepseek.com", {"balance_infos": [{"currency": "CNY", "total_balance": missing}]}),
        ask("moonshot", "https://api.moonshot.cn", {"data": {"available_balance": missing}}),
        ask("openrouter", "https://openrouter.ai", {"data": {"total_credits": 100, "total_usage": missing}}),
    ):
        assert result["status"] == "error"
        assert result["remaining"] is None
        assert result["estimatedTokens"] is None


def test_deepseek_wallets_are_not_merged():
    def wallets(*_):
        return 200, {"balance_infos": [
            {"currency": "CNY", "total_balance": "0"},
            {"currency": "USD", "total_balance": "8"},
        ]}, {}, ""

    result = _query(wallets)
    assert result["balances"] == {"CNY": 0, "USD": 8}
    assert "$8.00" in result["headline"] and "¥0" in result["headline"]
    assert result["remaining"] is None
    assert _query(wallets, force=False)["estimatedTokens"] is None


def test_openrouter_key_period_and_incomplete_usage(tmp_path):
    data = {"limit": 10, "limit_remaining": 7, "usage": 45, "limit_reset": "weekly"}
    getter, _ = _fake_http({
        "https://openrouter.ai/api/v1/credits": (403, None, {}, ""),
        "https://openrouter.ai/api/v1/key": (200, {"data": data}, {}, ""),
    })

    def ask():
        return pq.query_provider_quota(
            "key", provider_key="openrouter", base_url="https://openrouter.ai", api_key="test",
            settings_path=tmp_path / "quota.json", http_get=getter, force=True,
        )

    result = ask()
    assert result["used"] == 3 and result["remaining"] == 7
    assert "密钥" in result["scope"] and "本周已用 $3.00" in result["detail"]
    assert "45" not in result["detail"]
    del data["limit_remaining"]
    assert ask()["status"] == "error"


@pytest.mark.parametrize("status,body", [(503, None), (200, {}), (200, {"total_usage": -1})])
def test_relay_usage_failure_does_not_show_full_balance(tmp_path, status, body):
    getter, _ = _fake_http({
        "https://relay.example/v1/dashboard/billing/subscription": (200, {"hard_limit_usd": 100}, {}, ""),
        "https://relay.example/v1/dashboard/billing/usage": (status, body, {}, ""),
    })
    result = pq.query_provider_quota(
        "relay", base_url="https://relay.example/v1", api_key="test", http_get=getter,
        settings_path=tmp_path / "quota.json",
    )
    assert result["status"] == "error" and result["total"] == 100
    assert result["remaining"] is None and result["used"] is None
    assert result["transient"] is True


def test_price_by_model_currency_and_beijing_time():
    from datetime import datetime, timezone

    from codepulse.usage_stats import estimate_event_cost_usd

    def ts(day, hour):
        return datetime(2026, 10, day, hour, tzinfo=timezone.utc).timestamp()

    for hour, peak in [(0, False), (1, True), (4, False), (6, True), (10, False)]:
        stamp = ts(12, hour)
        assert pq.estimate_remaining_tokens(100, "CNY", "deepseek-flash", timestamp=stamp) == (
            31_250_000 if peak else 62_500_000
        )
    for day in (1, 11):  # National Day and Sunday
        assert pq.estimate_remaining_tokens(100, "CNY", "deepseek-v4-flash", timestamp=ts(day, 1)) == 62_500_000
    assert pq.estimate_remaining_tokens(100, "CNY", "deepseek-v4-pro", timestamp=ts(12, 1)) == 7_936_507
    assert estimate_event_cost_usd("deepseek-v4-pro", 0, 0, 1_000_000, timestamp=ts(12, 1)) == pytest.approx(0.044)
    assert pq.estimate_remaining_tokens(100, "CNY", "deepseek-future") is None
    result = _query(lambda *_: _balance(100), "deepseek-flash")
    assert "80%" in result["estimateBasis"]
    cached = _query(lambda *_: pytest.fail("unexpected GET"), "deepseek-v4-pro", force=False)
    assert "deepseek-v4-pro" in cached["estimateBasis"]
    assert result["checkedAt"] == cached["checkedAt"] and result["estimatedTokens"] > cached["estimatedTokens"]


def test_local_usage_ownership_and_absent_prices(tmp_path):
    import json
    import time

    folder = tmp_path / ".codepulse" / "sessions" / "s"
    folder.mkdir(parents=True)
    (folder / "requests.jsonl").write_text(json.dumps({
        "event": "response", "time": time.time(), "model": "unknown", "provider": "deepseek",
        "input_tokens": 1000, "output_tokens": 500,
    }) + "\n", encoding="utf-8")
    groups = {pid: [SimpleNamespace(name=name, provider="deepseek")] for pid, name in [
        ("work", "work-deepseek"), ("personal", "deepseek"),
    ]}

    def query(pid, unit="tokens"):
        return pq._apply_local_budget_fallback(
            pid, groups[pid], {"limit": 2000, "unit": unit}, tmp_path, "", groups,
        )

    assert query("personal")["remaining"] == 500
    assert query("work")["used"] == 0
    assert query("personal", "cny")["remaining"] is None
    groups["personal"][0].name = "other"
    for pid in groups:
        result = query(pid)
        assert result["remaining"] is None and "归属" in result["detail"]


def test_local_scan_failure_vs_empty(tmp_path, monkeypatch):
    cfg = SimpleNamespace(name="account")
    budget = {"limit": 100}
    for project in (None, tmp_path / "missing"):
        result = pq._apply_local_budget_fallback("id", cfg, budget, project, "")
        assert result["remaining"] is None and "100%" not in result["headline"]

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(pq, "collect_usage_dataset", fail)
    result = pq._apply_local_budget_fallback("id", cfg, budget, tmp_path, "")
    assert result["status"] == "error" and result["used"] is None


def test_observation_time_and_units():
    snapshot = pq._format_cookie_snapshot("id", {"headline": "¥20", "capturedAt": 1234}, "")
    assert snapshot["checkedAt"] == 1234
    assert pq._format_cookie_snapshot("id", {"headline": "¥20"}, "")["checkedAt"] == 0
    window = pq.RateLimitSnapshot(remaining_requests=7, limit_requests=10, captured_at=1250)
    result = pq._format_rate_limit_fallback("id", window, "")
    assert (result["checkedAt"], result["unit"], result["remaining"], result["total"]) == (1250, "calls", 7, 10)
    data = {"limits": [{"type": "TOKENS_LIMIT", "percentage": 25, "usage": 10_000}]}
    result = pq._adapter_zhipu("id", "key", "", lambda *_: (200, {"data": data}, {}, ""), "")
    assert result["remainingPct"] == 75 and result["remaining"] is None and "75%" in result["headline"]


def test_local_budget_cache_tracks_project_and_account_assignments(tmp_path):
    cfg = SimpleNamespace(name="my-account", provider="test")
    config_path = tmp_path / "quota.json"
    pq.save_provider_budget("id", 1000, path=config_path)
    groups = {"id": [cfg]}

    def query(project):
        return pq.query_provider_quota(
            "id", provider_cfg=cfg, project=project, groups=groups, settings_path=config_path,
            vault_dir=tmp_path / "vault",
        )

    assert query(tmp_path)["remaining"] == 1000
    assert query(tmp_path)["cached"] is True
    groups["other"] = [SimpleNamespace(name="other", provider="test")]
    assert query(tmp_path)["cached"] is False
    bad = tmp_path / "broken"
    session = bad / ".codepulse" / "sessions" / "s"
    session.mkdir(parents=True)
    (session / "usage.json").write_text("{", encoding="utf-8")
    result = query(bad)
    assert result["remaining"] is None and result["status"] == "error"
    assert "_localContext" not in result


def test_cny_budget_uses_historical_deepseek_tariff(tmp_path):
    import json
    from datetime import datetime, timezone

    session = tmp_path / ".codepulse" / "sessions" / "s"
    session.mkdir(parents=True)
    events = [
        json.dumps({
            "event": "response", "time": datetime(2026, 10, 12, hour, tzinfo=timezone.utc).timestamp(),
            "provider": "account", "model": "deepseek-flash", "input_tokens": 1_000_000,
        }) for hour in (1, 4)
    ]
    (session / "requests.jsonl").write_text("\n".join(events), encoding="utf-8")
    result = pq._apply_local_budget_fallback(
        "id", SimpleNamespace(name="account"), {"limit": 100, "unit": "cny", "period": "all"}, tmp_path, "",
    )
    assert result["used"] == 3 and result["remaining"] == 97


def test_openrouter_account_and_key_share_card_without_merging(tmp_path):
    getter, _ = _fake_http({
        "https://openrouter.ai/api/v1/credits": (200, {"data": {"total_credits": 25, "total_usage": 2}}, {}, ""),
        "https://openrouter.ai/api/v1/key": (200, {"data": {"limit": 8, "limit_remaining": 3}}, {}, ""),
    })
    result = pq.query_provider_quota(
        "both", provider_key="openrouter", base_url="https://openrouter.ai", api_key="fixture",
        settings_path=tmp_path / "config.json", vault_dir=tmp_path, http_get=getter, model="deepseek-flash",
    )
    assert result["remaining"] == 23 and result["keyRemaining"] == 3
    assert "当前密钥剩 $3.00" in result["detail"]
    assert result["estimatedTokens"] == pq.estimate_remaining_tokens(3, "USD", "deepseek-flash")


def test_selected_snapshot_takes_precedence_over_builtin(tmp_path, monkeypatch):
    monkeypatch.setattr(pq, "get_provider_cookie_meta", lambda *args, **kwargs: {"hasSnapshot": True})
    monkeypatch.setattr(pq, "load_provider_cookie_session", lambda *args, **kwargs: {
        "snapshot": {"selection": "snapshot", "headline": "500 次", "amount": 500, "unit": "calls"},
    })
    result = pq.query_provider_quota(
        "selection", provider_key="deepseek", base_url="https://api.deepseek.com", api_key="fixture",
        settings_path=tmp_path / "config.json", vault_dir=tmp_path,
        http_get=lambda *_: pytest.fail("must retain the chosen snapshot"),
    )
    assert result["source"] == "cookie_snapshot" and result["remaining"] == 500


def test_scnet_current_model_uses_own_balance_and_cache_can_switch():
    result = {"adapter": "scnet_cookie", "byModel": {"A": 150, "B": 50},
              "remaining": 200, "headline": "200 tok", "total": 300, "used": 100, "detail": "合计"}
    pq._apply_model_quota(result, "provider/a")
    assert result["remaining"] == 150 and result["total"] is None
    pq._apply_model_quota(result, "B")
    assert result["remaining"] == 50
    pq._apply_model_quota(result, "C")
    assert result["remaining"] == 200 and result["scope"] == "全部模型合计"


def test_scnet_qualified_models_do_not_cross_providers():
    result = {"adapter": "scnet_cookie", "byModel": {"v1/model": 150, "v2/model": 50},
              "remaining": 200, "headline": "200 tok", "scope": "全部模型合计"}
    for model, expected in [("v1/model", 150), ("v2/model", 50), ("v3/model", 200), ("model", 200)]:
        pq._apply_model_quota(result, model)
        assert result["remaining"] == expected
        assert result["scope"] == ("当前模型" if expected < 200 else "全部模型合计")
