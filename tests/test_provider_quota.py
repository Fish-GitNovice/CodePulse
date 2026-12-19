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
        "https://api.siliconflow.cn/v1/user/info": (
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
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert sf["status"] == "ok"
    assert sf["currency"] == "CNY"
    assert sf["headline"] == "¥88.88"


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
        project=None,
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


def test_siliconflow_410_gracefully_reports_deprecated(tmp_path):
    getter, _ = _fake_http({
        "https://api.siliconflow.cn/v1/user/info": (410, None, {}, "HTTP 410"),
    })
    res = pq.query_provider_quota(
        "p_sf_410",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        settings_path=tmp_path / "quotas.json",
        http_get=getter,
    )
    assert res["status"] == "unsupported"
    assert res["headline"] == "接口已下线"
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
