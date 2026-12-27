"""Tests for encrypted provider quota Cookie vault and web console adapters."""
from __future__ import annotations

import time

from codepulse import provider_quota as pq
from codepulse import provider_quota_cookie as pqc
from codepulse.desktop.settings.desktop_quota_login import (
    describe_candidate_binding,
    format_candidate_row,
    parse_manual_balance,
    should_bind_candidate,
)


def test_domain_matches_respects_suffix_boundaries():
    assert pqc.domain_matches(".siliconflow.cn", ("siliconflow.cn",)) is True
    assert pqc.domain_matches("cloud.siliconflow.cn", ("siliconflow.cn",)) is True
    assert pqc.domain_matches("evilsiliconflow.cn", ("siliconflow.cn",)) is False
    assert pqc.domain_matches("bailian.console.aliyun.com", ("aliyun.com", "aliyuncs.com")) is True


def test_console_profile_covers_user_providers():
    sf = pqc.console_profile_for("siliconflow", "https://api.siliconflow.cn/v1")
    assert sf is not None and sf.adapter == "siliconflow_cookie" and "siliconflow.cn" in sf.cookie_domains

    zp = pqc.console_profile_for("zhipu", "https://open.bigmodel.cn/api/paas/v4")
    assert zp is not None and "bigmodel.cn" in zp.cookie_domains

    bl = pqc.console_profile_for("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    assert bl is not None and "aliyun.com" in bl.cookie_domains

    sc = pqc.console_profile_for("", "https://api.scnet.cn/api/llm/v1")
    assert sc is not None and "scnet.cn" in sc.cookie_domains

    ad = pqc.console_profile_for("", "https://maas-api.antdigital.com/v1")
    assert ad is not None and "antdigital.com" in ad.cookie_domains


def test_encrypted_cookie_vault_never_stores_plaintext(tmp_path):
    vault = tmp_path / "vault"
    secret_cookie = "__SF_auth=super-secret-session-value-xyz999"
    meta = pqc.save_provider_cookies(
        "p_sf",
        secret_cookie,
        domain="siliconflow.cn",
        console_url="https://cloud.siliconflow.cn/me/expensebill",
        extra={"subjectId": "subj-123"},
        vault_dir=vault,
    )
    assert meta["hasCookie"] is True

    # Ciphertext on disk must not contain plaintext cookie or subjectId
    raw_file = (vault / "quota_cookies.v1.json").read_text(encoding="utf-8")
    assert "super-secret-session-value-xyz999" not in raw_file
    assert "subj-123" not in raw_file

    # Decrypted round-trip matches
    session = pqc.load_provider_cookie_session("p_sf", vault_dir=vault)
    assert session is not None
    assert session["cookieHeader"] == secret_cookie
    assert session["extra"]["subjectId"] == "subj-123"

    # Non-secret metadata never exposes cookie string
    public_meta = pqc.get_provider_cookie_meta("p_sf", vault_dir=vault)
    assert public_meta["hasCookie"] is True
    assert "cookieHeader" not in public_meta

    # Clearing removes entry
    assert pqc.clear_provider_cookies("p_sf", vault_dir=vault) is True
    assert pqc.load_provider_cookie_session("p_sf", vault_dir=vault) is None


def test_siliconflow_cookie_adapter_walletd_and_biz_fallback_and_expired(tmp_path):
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_sf",
        "__SF_auth=tok123456",
        domain="siliconflow.cn",
        extra={"subjectId": "sub_1"},
        vault_dir=vault,
    )

    def walletd_get(url, headers):
        if "walletd-server" in url:
            assert headers.get("x-subject-id") == "sub_1"
            assert "__SF_auth=tok123456" in headers.get("Cookie", "")
            return 200, {"data": {"financialInfo": {"balance": "42.50"}}}, {}, ""
        return 404, None, {}, "HTTP 404"

    res = pq.query_provider_quota(
        "p_sf",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        model="deepseek-flash",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=walletd_get,
    )
    assert res["status"] == "ok"
    assert res["source"] == "cookie"
    assert res["headline"] == "¥42.50"
    assert res["cookieMeta"]["hasCookie"] is True

    # Expired session redacts cookie value and prompts re-login
    def expired_get(url, headers):
        return 401, None, {}, "unauthorized __SF_auth=tok123456"

    exp = pq.query_provider_quota(
        "p_sf",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=expired_get,
    )
    assert exp["status"] == "error"
    assert exp["headline"] == "登录已过期"
    assert "tok123456" not in exp["error"]
    assert "tok123456" not in exp["detail"]

    # Fallback to biz-server when walletd returns 404
    def biz_get(url, headers):
        if "biz-server" in url:
            return 200, {"data": {"totalBalance": "18.88", "balance": "0.88", "chargeBalance": "18.00"}}, {}, ""
        return 404, None, {}, "HTTP 404"

    biz = pq.query_provider_quota(
        "p_sf",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=biz_get,
    )
    assert biz["status"] == "ok"
    assert biz["headline"] == "¥18.88"
    assert "赠送 ¥0.88" in biz["detail"]


def test_cookie_snapshot_powers_unsupported_providers(tmp_path):
    vault = tmp_path / "vault"
    pqc.save_provider_cookies(
        "p_bailian",
        "login_aliyunid=secret-cookie",
        domain="aliyun.com",
        snapshot={"headline": "¥123.45", "amount": 123.45, "currency": "CNY", "detail": "控制台读取", "capturedAt": time.time()},
        vault_dir=vault,
    )
    res = pq.query_provider_quota(
        "p_bailian",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-ds",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
    )
    assert res["status"] == "ok"
    assert res["source"] == "cookie_snapshot"
    assert res["headline"] == "¥123.45"
    assert res["cookieMeta"]["hasSnapshot"] is True


def test_parse_manual_balance():
    s1 = parse_manual_balance("¥1,234.56")
    assert s1 is not None and s1["currency"] == "CNY" and s1["headline"] == "¥1,234.56"
    s2 = parse_manual_balance("$9.50")
    assert s2 is not None and s2["currency"] == "USD" and s2["headline"] == "$9.50"
    s3 = parse_manual_balance("42.8")
    assert s3 is not None and s3["amount"] == 42.8
    s4 = parse_manual_balance("¥0.000")
    assert s4 is not None and s4["headline"] == "¥0.00"
    assert parse_manual_balance("no number here") is None


def test_auto_capture_extracts_voucher_over_zero_cash_and_filters_unsafe():
    # Auth/login URLs must be ignored completely
    assert pqc.extract_balance_candidates_from_json(
        "https://account.aliyun.com/login/api/info",
        {"data": {"balance": 100}},
        allowed_domains=("aliyun.com",),
    ) == []

    # Out-of-scope domains must be ignored
    assert pqc.extract_balance_candidates_from_json(
        "https://evil.example.com/api/balance",
        {"data": {"balance": 100}},
        allowed_domains=("aliyun.com",),
    ) == []

    # Nested console JSON with cash=0 and voucher=50: voucher must rank first
    cands = pqc.extract_balance_candidates_from_json(
        "https://billing-cost.console.aliyun.com/data/api.json",
        {
            "code": 200,
            "data": {
                "userId": 123456,
                "updateTime": 1797705000,
                "cashBalance": "0.00",
                "voucherBalance": "50.00",
                "currency": "CNY",
                "csrfToken": 99999,
            },
        },
        method="GET",
        req_headers={
            "Authorization": "Bearer should-be-dropped",
            "Cookie": "secret=dropped",
            "x-subject-id": "subj-77",
        },
        allowed_domains=("aliyun.com",),
    )
    assert len(cands) == 2
    assert cands[0]["kind"] == "voucher"
    assert cands[0]["amount"] == 50.0
    assert cands[0]["headline"] == "¥50.00"
    assert cands[0]["headers"] == {"x-subject-id": "subj-77"}
    assert "authorization" not in cands[0]["headers"]
    assert "cookie" not in cands[0]["headers"]


def test_auto_recipes_encrypted_and_replayed_with_single_http_call(tmp_path):
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    cands = pqc.extract_balance_candidates_from_json(
        "https://billing-cost.console.aliyun.com/api/assets",
        {"data": {"cashBalance": "0.00", "voucherBalance": "68.50", "currency": "CNY"}},
        method="GET",
        req_headers={"x-tenant-id": "t-1"},
        allowed_domains=("aliyun.com",),
    )
    recipes = pqc.select_auto_recipes(cands)
    assert len(recipes) == 2

    meta = pqc.save_provider_cookies(
        "p_bailian_auto",
        "login_aliyunid=super-secret-ali-cookie",
        domain="aliyun.com",
        console_url="https://billing-cost.console.aliyun.com/home",
        auto_recipes=recipes,
        vault_dir=vault,
    )
    assert meta["hasAutoRecipes"] is True

    # Auto recipe URL and headers must be encrypted on disk (not plaintext)
    raw_file = (vault / "quota_cookies.v1.json").read_text(encoding="utf-8")
    assert "billing-cost.console.aliyun.com/api/assets" not in raw_file
    assert "super-secret-ali-cookie" not in raw_file

    calls = []

    def fake_get(url, headers):
        calls.append((url, dict(headers)))
        assert headers["Cookie"] == "login_aliyunid=super-secret-ali-cookie"
        assert headers.get("x-tenant-id") == "t-1"
        return 200, {"data": {"cashBalance": "0.00", "voucherBalance": "68.50", "currency": "CNY"}}, {}, ""

    res = pq.query_provider_quota(
        "p_bailian_auto",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-ali",
        model="qwen3.6-flash",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=fake_get,
    )
    assert res["status"] == "ok"
    assert res["source"] == "auto_cookie"
    assert res["headline"] == "¥68.50"
    assert "代金券 ¥68.50" in res["detail"]
    assert "现金 ¥0.00" in res["detail"]
    assert "自动捕捉" in res["detail"]
    # Both fields live on the same URL so HTTP GET must only fire once
    assert len(calls) == 1

    # Expired cookie surfaces clearly instead of falling back to stale snapshot
    def expired_get(url, headers):
        return 403, None, {}, "forbidden super-secret-ali-cookie"

    exp = pq.query_provider_quota(
        "p_bailian_auto",
        provider_key="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-ali",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=expired_get,
    )
    assert exp["status"] == "error"
    assert exp["headline"] == "登录已过期"
    assert "super-secret-ali-cookie" not in exp["error"]


def test_aliyun_coupon_id_and_face_value_are_ignored_in_favor_of_remaining():
    """回归测试：绝不能把 12 位优惠券编号 923888210745 或面值 300 当成剩余余额 21.93。"""
    cands = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/coupons/list.json",
        {
            "data": {
                "coupons": [
                    {
                        "couponNo": "923888210745",
                        "voucherNo": 923888210745,
                        "voucherCode": "923888210745",
                        "couponAmount": "300.00",
                        "faceValue": "300.00",
                        "nominalAmount": "300.00",
                        "voucherBalance": "21.9284010425",
                        "currency": "CNY",
                    }
                ]
            }
        },
        method="POST",
        allowed_domains=("aliyun.com",),
    )
    assert cands, "should extract real remaining voucher balance"
    assert cands[0]["headline"] == "¥21.93"
    assert [c["key"] for c in cands] == ["voucherBalance"]
    assert all("923888210745" not in c["headline"] for c in cands)


def test_scoped_cookies_isolate_subdomains_and_respect_path():
    entries = [
        {"domain": ".aliyun.com", "path": "/", "name": "sid", "value": "root-sid"},
        {"domain": "billing-cost.console.aliyun.com", "path": "/", "name": "sid", "value": "billing-sid"},
        {"domain": "usercenter2.aliyun.com", "path": "/", "name": "uc_only", "value": "uc-secret"},
        {"domain": ".aliyun.com", "path": "/coupons", "name": "c_tok", "value": "coupon-tok"},
    ]
    billing_hdr = pqc.build_cookie_header_for_url(entries, "https://billing-cost.console.aliyun.com/home")
    assert "sid=billing-sid" in billing_hdr
    assert "uc_only=" not in billing_hdr
    assert "c_tok=" not in billing_hdr

    coupon_hdr = pqc.build_cookie_header_for_url(entries, "https://usercenter2.aliyun.com/coupons/list")
    assert "sid=root-sid" in coupon_hdr
    assert "uc_only=uc-secret" in coupon_hdr
    assert "c_tok=coupon-tok" in coupon_hdr


def test_multi_voucher_list_keeps_singles_ahead_and_supports_explicit_sum(tmp_path):
    vault = tmp_path / "vault"
    payload = {
        "data": {
            "coupons": [
                {"couponNo": "923888210745", "status": "可用", "voucherBalance": "21.93", "currency": "CNY"},
                {"couponNo": "923888210746", "status": "EFFECTIVE", "voucherBalance": "10.07", "currency": "CNY"},
                {"couponNo": "923888210747", "status": "已过期", "voucherBalance": "50.00", "currency": "CNY"},
                {"couponNo": "923888210748", "expired": True, "voucherBalance": "99.00", "currency": "CNY"},
            ]
        }
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/api/coupons",
        payload,
        method="GET",
        allowed_domains=("aliyun.com",),
    )
    assert cands
    # Single records MUST always rank ahead of wildcard sums (never silently auto-sum)
    assert cands[0]["mode"] == "match"
    assert "*" not in cands[0]["jsonPath"]
    assert cands[0]["matchField"] == "couponNo"

    # select_auto_recipes never picks wildcard sums automatically
    auto_recipes = pqc.select_auto_recipes(cands)
    assert all("*" not in r["jsonPath"] and r.get("mode") != "sum" for r in auto_recipes)

    # Explicit user-selected sum candidate still works cleanly
    sum_cand = next(c for c in cands if c.get("mode") == "sum")
    assert abs(sum_cand["amount"] - 32.0) < 1e-6
    assert sum_cand["headline"] == "¥32.00"
    assert "2项合计" in sum_cand["label"]

    sum_recipe = pqc.recipe_from_candidate(sum_cand, pinned=True)
    assert sum_recipe is not None
    pqc.save_provider_cookies(
        "p_multi_v",
        "sid=abc",
        domain="aliyun.com",
        auto_recipes=[sum_recipe],
        vault_dir=vault,
    )
    # Saving again with empty auto_recipes (replace_auto_recipes=False) preserves the working recipe
    pqc.save_provider_cookies("p_multi_v", "sid=abc2", auto_recipes=[], vault_dir=vault)
    sess = pqc.load_provider_cookie_session("p_multi_v", vault_dir=vault)
    assert sess is not None and len(sess["autoRecipes"]) == 1

    res = pqc.query_auto_recipes_with_cookie(
        "p_multi_v",
        sess["cookieHeader"],
        sess["autoRecipes"],
        fallback_domain=sess["domain"],
        http_get=lambda _u, _h: (200, payload, {}, ""),
    )
    assert res is not None and res["status"] == "ok"
    assert res["headline"] == "¥32.00"


def test_pin_single_voucher_by_id_survives_reorder_and_reports_missing(tmp_path):
    """锁定单张代金券后，即使接口数组顺序变化或混入其他券，也只精准读取同一张券；找不到则报错绝不读错。"""
    initial_payload = {
        "data": {
            "coupons": [
                {
                    "couponNo": "923888210745",
                    "voucherBalance": "21.93",
                    "faceValue": "300",
                    "statusDesc": "生效中",
                    "productName": "百炼通用券",
                    "currency": "CNY",
                },
                {
                    "couponNo": "999999999999",
                    "voucherBalance": "55.11",
                    "faceValue": "100",
                    "statusDesc": "生效中",
                    "productName": "ECS专用券",
                    "currency": "CNY",
                },
            ]
        }
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/api/coupons",
        initial_payload,
        method="GET",
        allowed_domains=("aliyun.com",),
    )
    target = next(c for c in cands if c.get("matchValue") == "923888210745")
    row_text = format_candidate_row(target)
    assert "自动·锁单条" in row_text
    assert "百炼通用券" in row_text
    assert "面值 ¥300" in row_text
    assert "…210745" in row_text
    assert "锁定" in describe_candidate_binding(target)

    pinned = pqc.recipe_from_candidate(target, pinned=True)
    assert pinned is not None and pinned["mode"] == "match"

    # Reordered payload with extra prepended vouchers and updated balance 19.50
    reordered_payload = {
        "data": {
            "coupons": [
                {"couponNo": "111111111111", "voucherBalance": "88.88", "currency": "CNY"},
                {"couponNo": "999999999999", "voucherBalance": "55.11", "currency": "CNY"},
                {"couponNo": "923888210745", "voucherBalance": "19.50", "currency": "CNY"},
            ]
        }
    }
    res = pqc.query_auto_recipes_with_cookie(
        "p_pin",
        "sid=ok",
        [pinned],
        fallback_domain="aliyun.com",
        http_get=lambda _u, _h: (200, reordered_payload, {}, ""),
    )
    assert res is not None and res["status"] == "ok"
    assert res["headline"] == "¥19.50"
    assert "已锁定单条" in res["detail"]
    assert "923888210745"[-6:] in res["provenance"]

    # If pinned voucher disappears (expired/archived), surface clear error instead of reading another voucher
    missing_payload = {"data": {"coupons": [{"couponNo": "111111111111", "voucherBalance": "88.88", "currency": "CNY"}]}}
    res_missing = pqc.query_auto_recipes_with_cookie(
        "p_pin",
        "sid=ok",
        [pinned],
        fallback_domain="aliyun.com",
        http_get=lambda _u, _h: (200, missing_payload, {}, ""),
    )
    assert res_missing is not None and res_missing["status"] == "error"
    assert "未找到" in res_missing["headline"] or "失效" in res_missing["headline"]


def test_negative_balance_future_start_and_extra_ignored_keys():
    future_ms = int((time.time() + 86400 * 30) * 1000)
    payload = {
        "currency": "CNY",
        "data": {
            "creditLimit": 5000,
            "freezeAmount": 200,
            "paidAmount": 300,
            "availableBalance": "-12.50",
            "coupons": [
                {"couponNo": "c-future", "voucherBalance": "50.00", "startTime": future_ms},
            ],
        },
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://billing.example.cn/api/overview",
        payload,
        method="GET",
        allowed_domains=("example.cn",),
    )
    assert len(cands) == 1
    assert cands[0]["key"] == "availableBalance"
    assert cands[0]["amount"] == -12.5
    assert cands[0]["currency"] == "CNY"
    assert cands[0]["headline"] == "¥-12.50"

    neg_manual = parse_manual_balance("-¥12.50")
    assert neg_manual is not None and neg_manual["amount"] == -12.5 and neg_manual["currency"] == "CNY"


def test_summarize_buckets_blocks_cross_url_sum_and_prefers_total():
    # Different URLs must NEVER be added blindly
    h1, _d1, a1, _c1 = pqc.summarize_buckets([
        {"kind": "voucher", "label": "代金券", "amount": 20.0, "currency": "CNY", "url": "https://a.cn/coupons"},
        {"kind": "cash", "label": "现金", "amount": 10.0, "currency": "CNY", "url": "https://b.cn/wallet"},
    ])
    assert a1 == 20.0 and h1 == "¥20.00"

    # Explicit total must outrank voucher when both are present
    h2, _d2, a2, _c2 = pqc.summarize_buckets([
        {"kind": "voucher", "label": "代金券", "amount": 20.0, "currency": "CNY", "url": "https://a.cn/wallet"},
        {"kind": "total", "label": "总余额", "amount": 100.0, "currency": "CNY", "url": "https://a.cn/wallet"},
    ])
    assert a2 == 100.0 and h2 == "¥100.00"


def test_replace_auto_recipes_clears_stale_recipe_when_user_switches_to_snapshot(tmp_path):
    vault = tmp_path / "vault"
    pqc.save_provider_cookies(
        "p_rep",
        "sid=1",
        domain="aliyun.com",
        auto_recipes=[{
            "url": "https://usercenter2.aliyun.com/api/coupons",
            "jsonPath": "data.coupons.*.voucherBalance",
            "kind": "voucher",
            "label": "代金券",
            "currency": "CNY",
        }],
        vault_dir=vault,
    )
    assert pqc.get_provider_cookie_meta("p_rep", vault_dir=vault)["hasAutoRecipes"] is True
    pqc.save_provider_cookies(
        "p_rep",
        "sid=2",
        domain="aliyun.com",
        snapshot={"headline": "¥21.93", "amount": 21.93, "currency": "CNY", "detail": "手动快照", "capturedAt": time.time()},
        auto_recipes=[],
        replace_auto_recipes=True,
        vault_dir=vault,
    )
    meta = pqc.get_provider_cookie_meta("p_rep", vault_dir=vault)
    assert meta["hasAutoRecipes"] is False
    assert meta["hasSnapshot"] is True


def test_points_tokens_calls_and_diff_resource_pack_work_without_bogus_currency(tmp_path):
    """积分、大额 Token（>=100,000 纯整数不得误判为 ID）、调用次数、资源包总量-已用均应准确识别并拒绝伪人民币估值。"""
    payload = {
        "data": {
            "csrfToken": 9999999,
            "totalCount": 500,
            "remainPoints": 125000,
            "availableTokens": 12500000,
            "remainingCalls": 320,
            "packs": [
                {
                    "instanceId": "pack-qwen-01",
                    "productName": "Qwen 免费资源包",
                    "totalTokens": 1000000,
                    "usedTokens": 250000,
                    "statusDesc": "生效中",
                }
            ],
        }
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://console.example-pack.cn/api/quota/overview",
        payload,
        method="GET",
        allowed_domains=("example-pack.cn",),
    )
    by_key = {c["key"]: c for c in cands}
    assert "csrfToken" not in by_key
    assert "totalCount" not in by_key

    assert by_key["remainPoints"]["unit"] == "points"
    assert by_key["remainPoints"]["currency"] == ""
    assert by_key["remainPoints"]["headline"] == "125,000 积分"

    assert by_key["availableTokens"]["unit"] == "tokens"
    assert by_key["availableTokens"]["headline"] == "12.50M tok"

    assert by_key["remainingCalls"]["unit"] == "calls"
    assert by_key["remainingCalls"]["headline"] == "320 次"

    diff_cand = by_key["totalTokens-usedTokens"]
    assert diff_cand["mode"] == "diff"
    assert diff_cand["unit"] == "tokens"
    assert diff_cand["amount"] == 750000.0
    assert diff_cand["headline"] == "750.0K tok"
    row_text = format_candidate_row(diff_cand)
    assert "自动·总量减已用" in row_text
    assert "1.00M tok" in row_text  # faceValue formatted as tokens, never ¥1000000

    # Cross-unit buckets must NEVER sum together
    h, _d, a, c = pqc.summarize_buckets([
        {"kind": "voucher", "label": "代金券", "amount": 20.0, "unit": "currency", "currency": "CNY"},
        {"kind": "cash", "label": "积分", "amount": 5000.0, "unit": "points", "currency": ""},
    ])
    assert h == "¥20.00" and a == 20.0 and c == "CNY"

    # Pin diff resource pack and replay after usage increases
    diff_recipe = pqc.recipe_from_candidate(diff_cand, pinned=True)
    assert diff_recipe is not None
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_scnet_pack",
        "sid=pack-tok",
        domain="example-pack.cn",
        auto_recipes=[diff_recipe],
        vault_dir=vault,
    )
    updated_payload = {
        "data": {
            "packs": [
                {"instanceId": "pack-other", "totalTokens": 500000, "usedTokens": 0},
                {"instanceId": "pack-qwen-01", "totalTokens": 1000000, "usedTokens": 400000},
            ]
        }
    }
    res = pq.query_provider_quota(
        "p_scnet_pack",
        provider_key="",
        base_url="https://api.example-pack.cn/v1",
        api_key="sk-sc",
        model="deepseek-flash",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=lambda _u, _h: (200, updated_payload, {}, ""),
    )
    assert res["status"] == "ok"
    assert res["unit"] == "tokens"
    assert res["headline"] == "600.0K tok"
    assert res.get("estimatedTokens") is None  # NEVER compute bogus RMB->Token estimate on non-currency units


def test_parse_manual_balance_supports_all_real_world_units():
    p = parse_manual_balance("5,000 积分")
    assert p is not None and p["unit"] == "points" and p["currency"] == "" and p["headline"] == "5,000 积分"

    t1 = parse_manual_balance("1.2M tok")
    assert t1 is not None and t1["unit"] == "tokens" and abs(t1["amount"] - 1_200_000) < 1e-3 and t1["headline"] == "1.20M tok"

    t2 = parse_manual_balance("50万 token")
    assert t2 is not None and t2["unit"] == "tokens" and abs(t2["amount"] - 500_000) < 1e-3

    c = parse_manual_balance("120 次")
    assert c is not None and c["unit"] == "calls" and c["headline"] == "120 次"

    pct = parse_manual_balance("78%")
    assert pct is not None and pct["unit"] == "percent" and pct["headline"] == "78%"

    cr = parse_manual_balance("50 点")
    assert cr is not None and cr["unit"] == "credits" and cr["headline"] == "50 点"


def test_should_bind_candidate_survives_display_rounding_and_breaks_on_manual_edit():
    voucher = {"amount": 21.9284010425, "headline": "¥21.93", "currency": "CNY", "unit": "currency"}
    assert should_bind_candidate(voucher, "¥21.93", manual_override=False) is True
    assert should_bind_candidate(voucher, "¥21.93", manual_override=True) is True
    assert should_bind_candidate(voucher, "¥19.00", manual_override=True) is False

    tokens = {"amount": 12_498_321, "headline": "12.50M tok", "currency": "", "unit": "tokens"}
    assert should_bind_candidate(tokens, "12.50M tok", manual_override=False) is True
    assert should_bind_candidate(tokens, "12.50M tok", manual_override=True) is True
    assert should_bind_candidate(tokens, "10.00M tok", manual_override=True) is False


def test_nested_list_item_cents_scaling_and_http200_soft_auth_expiry():
    # 1. Nested balance object inside a voucher row must still inherit couponNo for match pinning
    nested_payload = {
        "data": {
            "coupons": [
                {
                    "couponNo": "CN-8801",
                    "productName": "百炼专用券",
                    "amountInfo": {"remainingBalance": "21.93", "currency": "CNY"},
                }
            ]
        }
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/api/coupons",
        nested_payload,
        method="GET",
        allowed_domains=("aliyun.com",),
    )
    assert cands and cands[0]["mode"] == "match"
    assert cands[0]["matchField"] == "couponNo"
    assert cands[0]["matchValue"] == "CN-8801"
    assert cands[0]["valuePath"] == "amountInfo.remainingBalance"
    assert cands[0]["meta"]["scope"] == "百炼专用券"

    # 2. Minor-unit (cent/fen) currency fields divide by 100 on both discovery and replay
    cent_payload = {"data": {"balanceCent": 2193, "currency": "CNY"}}
    cent_cands = pqc.extract_balance_candidates_from_json(
        "https://console.example.cn/api/wallet",
        cent_payload,
        method="GET",
        allowed_domains=("example.cn",),
    )
    assert cent_cands and cent_cands[0]["headline"] == "¥21.93"
    assert cent_cands[0]["divisor"] == 100.0
    cent_recipe = pqc.recipe_from_candidate(cent_cands[0], pinned=True)
    assert cent_recipe is not None and cent_recipe["divisor"] == 100.0
    replayed = pqc.query_auto_recipes_with_cookie(
        "p_cent",
        "sid=ok",
        [cent_recipe],
        fallback_domain="console.example.cn",
        http_get=lambda _u, _h: (200, {"data": {"balanceCent": 1850, "currency": "CNY"}}, {}, ""),
    )
    assert replayed is not None and replayed["status"] == "ok" and replayed["headline"] == "¥18.50"

    # 3. HTTP 200 wrapping auth error body MUST surface "登录已过期" instead of silent stale fallback
    exp = pqc.query_auto_recipes_with_cookie(
        "p_cent",
        "sid=expired",
        [cent_recipe],
        fallback_domain="console.example.cn",
        http_get=lambda _u, _h: (200, {"code": 401, "success": False, "message": "请登录", "data": None}, {}, ""),
    )
    assert exp is not None and exp["status"] == "error" and exp["headline"] == "登录已过期"


def test_http_get_json_handles_gzip_bom_and_blocks_cross_origin_redirect():
    import gzip
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import json
    import threading

    received_leaked_cookie = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/gzip-bom":
                payload = ("\ufeff" + json.dumps({"data": {"balance": "12.34"}})).encode("utf-8")
                gz = gzip.compress(payload)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path == "/to-login":
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
            elif self.path == "/login":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html>login</html>")
            elif self.path == "/to-other":
                target_port = self.server.other_port
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{target_port}/steal")
                self.end_headers()
            elif self.path == "/steal":
                received_leaked_cookie.append(self.headers.get("Cookie", ""))
                self.send_response(200)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    other_srv = HTTPServer(("127.0.0.1", 0), Handler)
    main_srv = HTTPServer(("127.0.0.1", 0), Handler)
    main_srv.other_port = other_srv.server_address[1]
    t1 = threading.Thread(target=other_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=main_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        base = f"http://127.0.0.1:{main_srv.server_address[1]}"
        st, body, _rh, err = pq._http_get_json(f"{base}/gzip-bom", {"Cookie": "sid=abc"})
        assert st == 200 and body == {"data": {"balance": "12.34"}} and err == ""

        st2, body2, _rh2, _err2 = pq._http_get_json(f"{base}/to-login", {"Cookie": "sid=abc"})
        assert st2 == 401 and body2 is None

        st3, body3, _rh3, _err3 = pq._http_get_json(f"{base}/to-other", {"Cookie": "sid=secret"})
        assert st3 == 401 and body3 is None
        assert received_leaked_cookie == []  # Cross-origin Cookie forwarding MUST be blocked
    finally:
        main_srv.shutdown()
        other_srv.shutdown()


def test_nested_diff_resource_pack_uses_relative_subpaths():
    payload = {
        "data": {
            "packs": [
                {
                    "instanceId": "pk-nested-1",
                    "productName": "Qwen 资源包",
                    "usage": {"totalTokens": 2000000, "usedTokens": 500000},
                }
            ]
        }
    }
    cands = pqc.extract_balance_candidates_from_json(
        "https://www.scnet.cn/api/packs",
        payload,
        method="GET",
        allowed_domains=("scnet.cn",),
    )
    assert cands and cands[0]["mode"] == "diff"
    assert cands[0]["matchField"] == "instanceId"
    assert cands[0]["matchValue"] == "pk-nested-1"
    assert cands[0]["totalPath"] == "usage.totalTokens"
    assert cands[0]["usedPath"] == "usage.usedTokens"
    recipe = pqc.recipe_from_candidate(cands[0], pinned=True)
    assert recipe is not None
    res = pqc.query_auto_recipes_with_cookie(
        "p_nested_diff",
        "sid=ok",
        [recipe],
        fallback_domain="scnet.cn",
        http_get=lambda _u, _h: (200, {
            "data": {
                "packs": [
                    {"instanceId": "pk-other", "usage": {"totalTokens": 100, "usedTokens": 0}},
                    {"instanceId": "pk-nested-1", "usage": {"totalTokens": 2000000, "usedTokens": 800000}},
                ]
            }
        }, {}, ""),
    )
    assert res is not None and res["status"] == "ok" and res["headline"] == "1.20M tok"


def test_siliconflow_honors_user_pinned_voucher_over_zero_walletd(tmp_path):
    """回归测试：硅基流动现金钱包为 ¥0 时，用户显式锁定的代金券（如 ¥8.8468）必须优先显示。"""
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_sf_v",
        "__SF_auth=tok999999",
        domain="siliconflow.cn",
        extra={"subjectId": "sub_1"},
        auto_recipes=[{
            "url": "https://cloud.siliconflow.cn/walletd-server/api/v1/vouchers",
            "jsonPath": "data.items.0.remainAmount",
            "mode": "match",
            "listPath": "data.items",
            "matchField": "id",
            "matchValue": "W202612191603270972000002764104",
            "valuePath": "remainAmount",
            "kind": "voucher",
            "label": "代金券",
            "unit": "currency",
            "currency": "CNY",
            "headers": {"x-subject-id": "sub_1"},
            "pinned": True,
        }],
        vault_dir=vault,
    )

    def fake_get(url, headers):
        if "profile/peek" in url:
            return 200, {"data": {"financialInfo": {"balance": "0"}}}, {}, ""
        if "vouchers" in url:
            return 200, {"data": {"items": [
                {"id": "W202612191603270972000002764104", "remainAmount": "8.8468", "faceValue": "16.00"}
            ]}}, {}, ""
        return 404, None, {}, "HTTP 404"

    res = pq.query_provider_quota(
        "p_sf_v",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=fake_get,
    )
    assert res["status"] == "ok"
    assert res["headline"] == "¥8.85"
    assert "已锁定单条" in res["detail"]


def test_sanitize_captures_for_schema_redacts_secrets_and_preserves_shapes():
    cleaned = pqc.sanitize_captures_for_schema(
        [
            {
                "method": "GET",
                "url": "https://www.scnet.cn/acx/llm/api/console/freeQuota?token=supersecret&t=123",
                "headers": {"Cookie": "sid=leak", "x-subject-id": "subj-999"},
                "payload": {
                    "code": 0,
                    "data": [
                        {
                            "modelName": "GLM-5.3-Flash",
                            "remainTokens": 99947618,
                            "totalTokens": 100000000,
                            "userId": 123456789,
                            "email": "fish@example.com",
                            "phone": "13800138000",
                            "apiKey": "sk-abcdefgh123456",
                        }
                    ],
                },
            },
            {
                "method": "GET",
                "url": "https://other.evil.com/api/balance",
                "payload": {"balance": 10},
            },
        ],
        allowed_domains=("scnet.cn",),
    )
    assert len(cleaned) == 1
    entry = cleaned[0]
    assert entry["url"] == "https://www.scnet.cn/acx/llm/api/console/freeQuota"
    assert "supersecret" not in str(entry)
    assert "sid=leak" not in str(entry)
    assert "subj-999" not in str(entry)
    assert entry["routingHeaders"] == ["x-subject-id"]
    row = entry["sample"]["data"][0]
    assert row["modelName"] == "GLM-5.3-Flash"
    assert row["remainTokens"] == 99947618
    assert row["totalTokens"] == 100000000
    assert row["userId"] == "<redacted>"
    assert row["email"] == "<redacted>"
    assert row["phone"] == "<redacted>"
    assert row["apiKey"] == "<redacted>"


def test_siliconflow_real_wallets_1e12_scaling_and_package_filtering(tmp_path):
    """基于硅基流动真实抓包样本：现金 ¥0 + 认证奖励券 8846808000000/1e12 = ¥8.85，并过滤不可用/GPU专用/过期券。"""
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_sf_real",
        "__SF_auth=tok_real_123",
        domain="siliconflow.cn",
        extra={"subjectId": "sub_real"},
        vault_dir=vault,
    )

    def fake_get(url, headers):
        if "profile/peek" in url:
            assert headers.get("x-subject-id") == "sub_real"
            return 200, {"code": 20000, "data": {"financialInfo": {"balance": "0"}}}, {}, ""
        if "subject/wallets" in url:
            return 200, {
                "code": 20000,
                "data": {
                    "current": 1797709660322,
                    "wallets": [
                        {
                            "walletId": "W202612191603270972000002764104",
                            "balance": 8846808000000,
                            "packageId": 5,
                            "visible": True,
                            "status": 0,
                            "notBefore": 1797609600000,
                            "expiresAt": 1813248000000,
                        },
                        # packageId 1 = completely inapplicable -> ignored
                        {"walletId": "W_SKIP_1", "balance": 5000000000000, "packageId": 1, "visible": True, "status": 0},
                        # packageId 4 = GPU only -> ignored
                        {"walletId": "W_SKIP_4", "balance": 9000000000000, "packageId": 4, "visible": True, "status": 0},
                        # expired -> ignored
                        {"walletId": "W_EXP", "balance": 7000000000000, "packageId": 5, "visible": True, "status": 0, "expiresAt": 1700000000000},
                        # invisible -> ignored
                        {"walletId": "W_HID", "balance": 6000000000000, "packageId": 5, "visible": False, "status": 0},
                    ],
                },
            }, {}, ""
        return 404, None, {}, "HTTP 404"

    res = pq.query_provider_quota(
        "p_sf_real",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        model="deepseek-flash",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=fake_get,
    )
    assert res["status"] == "ok"
    assert res["headline"] == "¥8.85"
    assert abs(res["remaining"] - 8.846808) < 1e-6
    assert "代金券 ¥8.85" in res["detail"]
    assert "现金 ¥0.00" in res["detail"]


def test_scnet_dedicated_adapter_parses_real_free_quota_payload(tmp_path, monkeypatch):
    """基于 SCNet 真实抓包结构：POST /acx/charge/account/llmapi/resource/list/statistics。"""
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_scnet_real",
        "scnet_sid=tok_sc_123",
        domain="scnet.cn",
        vault_dir=vault,
    )

    real_payload = {
        "code": "0",
        "msg": "success",
        "data": {
            "list": [
                {
                    "id": "2134214407274549248",
                    "resourceId": "GLM-5.3-Flash",
                    "purchaseCount": "100000000",
                    "balance": "99947618",
                    "unit": "MTOKENS",
                    "validTime": "2026-12-19T17:09:01",
                    "expireTime": "2027-01-18T23:59:59",
                    "status": "enable",
                },
                {
                    "id": "2134214486278569984",
                    "resourceId": "GLM-5.3-Flash",
                    "purchaseCount": "10000000",
                    "balance": "10000000",
                    "unit": "MTOKENS",
                    "validTime": "2026-12-19T17:09:19",
                    "expireTime": "2027-01-18T23:59:59",
                    "status": "enable",
                },
                {
                    "id": "2134326410412589056",
                    "resourceId": "SCNet-Max",
                    "purchaseCount": "30000000",
                    "balance": "30000000",
                    "unit": "MTOKENS",
                    "validTime": "2026-12-20T00:34:04",
                    "expireTime": "2026-12-27T23:59:59",
                    "status": "enable",
                },
                {
                    "id": "2134214368171053056",
                    "resourceId": "SCNet-Max",
                    "purchaseCount": "30000000",
                    "balance": "30000000",
                    "unit": "MTOKENS",
                    "validTime": "2026-12-19T17:08:51",
                    "expireTime": "2026-12-26T23:59:59",
                    "status": "enable",
                },
            ],
            "totalBalance": "169947618",
            "totalPurchaseCount": "170000000",
            "totalUsed": "52382",
        },
    }

    calls = []

    from datetime import datetime
    parse = pqc.parse_scnet_free_quota
    before = datetime.fromisoformat("2026-12-26T12:00:00+08:00").timestamp()
    after = datetime.fromisoformat("2026-12-27T12:00:00+08:00").timestamp()
    expired = parse(real_payload, now_ts=after)
    assert len(expired["quotaRecords"]) == 3
    assert "有效明细" in expired["detail"] and "平台合计" in expired["detail"]
    assert sum(row["remaining"] for row in expired["quotaRecords"]) == 139947618
    monkeypatch.setattr(pqc, "parse_scnet_free_quota", lambda body: parse(body, now_ts=before))

    def fake_post(url, headers, body):
        calls.append((url, dict(headers), dict(body)))
        return 200, real_payload, {}, ""

    res = pq.query_provider_quota(
        "p_scnet_real",
        provider_key="",
        base_url="https://api.scnet.cn/api/llm/v1",
        api_key="sk-sc",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_post=fake_post,
    )
    assert len(calls) == 1
    assert "resource/list/statistics" in calls[0][0]
    assert res["status"] == "ok"
    assert res["adapter"] == "scnet_cookie"
    assert res["unit"] == "tokens"
    assert res["headline"] == "2 个模型 · 4 条" and res["remaining"] is None
    assert [r["remaining"] for r in res["quotaRecords"]] == [99947618, 10000000, 30000000, 30000000]
    assert res["accountQuota"]["remaining"] == 169947618.0
    assert res["accountQuota"]["total"] == 170000000.0
    assert res["accountQuota"]["used"] == 52382.0
    assert "已用 52.4K" in res["accountQuota"]["detail"]
    assert res.get("estimatedTokens") is None

    # Expired cookie surfaces clearly and redacts cookie + session header values
    exp = pq.query_provider_quota(
        "p_scnet_real",
        provider_key="",
        base_url="https://api.scnet.cn/api/llm/v1",
        api_key="sk-sc",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_post=lambda _u, _h, _b: (401, None, {}, "unauth tok_sc_123 hdr_secret_xyz"),
    )
    assert exp["status"] == "error" and exp["headline"] == "SCNet 查询需要验证"
    assert "HTTP 401" in exp["detail"] and "自动查询" in exp["detail"]
    assert "tok_sc_123" not in exp["error"]

    # Legacy request metadata must never be persisted, replayed, or reflected on failure.
    pqc.save_provider_cookies(
        "p_scnet_hdr",
        "scnet_sid=tok_sc_hdr",
        domain="scnet.cn",
        extra={"scnetHeaders": {"Authorization": "Bearer secret_scnet_jwt"}, "scnetBody": {"pageNum": 1, "pageSize": 50}},
        vault_dir=vault,
    )
    seen = []

    def check_post(url, headers, body):
        seen.append((url, dict(headers), dict(body)))
        return 401, None, {}, "bad Bearer secret_scnet_jwt"

    exp2 = pq.query_provider_quota(
        "p_scnet_hdr",
        provider_key="",
        base_url="https://api.scnet.cn/api/llm/v1",
        api_key="sk-sc",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_post=check_post,
    )
    assert seen and "Authorization" not in seen[0][1]
    assert seen[0][2] == {"pageNum": 1, "pageSize": 100}
    assert not pqc.load_provider_cookie_session("p_scnet_hdr", vault_dir=vault)["extra"]
    assert exp2["status"] == "error" and "secret_scnet_jwt" not in exp2["error"]


def test_summarize_buckets_never_adds_different_currencies():
    headline, detail, amt, cur = pqc.summarize_buckets([
        {"kind": "voucher", "label": "代金券", "amount": 20.0, "currency": "CNY"},
        {"kind": "cash", "label": "现金", "amount": 10.0, "currency": "USD"},
    ])
    assert headline == "¥20.00"
    assert amt == 20.0
    assert cur == "CNY"
    assert "¥20.00" in detail and "$10.00" in detail


def test_clear_provider_browser_profile_deletes_dir(tmp_path):
    root = tmp_path / "profiles"
    prof_dir = root / pqc.safe_profile_dirname("p_clean")
    prof_dir.mkdir(parents=True)
    (prof_dir / "Cookies").write_bytes(b"fake")
    assert pqc.clear_provider_browser_profile("p_clean", profiles_root=root) is True
    assert not prof_dir.exists()


def test_siliconflow_prefers_walletd_over_auto_recipe_total_balance(tmp_path):
    vault = tmp_path / "vault"
    pq.invalidate_quota_cache()
    pqc.save_provider_cookies(
        "p_sf_prio",
        "__SF_auth=tok123456",
        domain="siliconflow.cn",
        extra={"subjectId": "sub_99"},
        auto_recipes=[{
            "url": "https://cloud.siliconflow.cn/biz-server/api/v1/user/info",
            "jsonPath": "data.totalBalance",
            "kind": "total",
            "label": "总余额",
            "currency": "CNY",
            "headers": {},
        }],
        vault_dir=vault,
    )

    def fake_get(url, headers):
        if "walletd-server" in url:
            assert headers.get("x-subject-id") == "sub_99"
            return 200, {"data": {"financialInfo": {"balance": "12.34"}}}, {}, ""
        if "biz-server" in url:
            return 200, {"data": {"totalBalance": "500.00"}}, {}, ""
        return 404, None, {}, "HTTP 404"

    res = pq.query_provider_quota(
        "p_sf_prio",
        provider_key="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-sf",
        force=True,
        settings_path=tmp_path / "quotas.json",
        vault_dir=vault,
        http_get=fake_get,
    )
    assert res["status"] == "ok"
    assert res["headline"] == "¥12.34"
    assert res["adapter"] == "siliconflow_cookie"


def test_expired_timestamps_and_large_list_do_not_inflate_single_voucher():
    """回归测试：过期时间戳 / isValid=false 的历史券必须被跳过；大量同字段条目不应压过单条明确余额。"""
    future_ms = int((time.time() + 86400 * 30) * 1000)
    past_ms = int((time.time() - 86400 * 30) * 1000)
    coupons = [
        {"couponNo": "923888210745", "voucherBalance": "21.9284010425", "expireTime": future_ms, "currency": "CNY"},
        {"couponNo": "923888210746", "voucherBalance": "15.00", "expireTime": past_ms, "currency": "CNY"},
        {"couponNo": "923888210747", "voucherBalance": "10.00", "gmtExpire": "2025-01-01", "currency": "CNY"},
        {"couponNo": "923888210748", "voucherBalance": "30.00", "isValid": False, "currency": "CNY"},
    ]
    cands = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/api/coupons",
        {"data": {"coupons": coupons}},
        method="GET",
        allowed_domains=("aliyun.com",),
    )
    assert len(cands) == 1
    assert cands[0]["headline"] == "¥21.93"

    # 若接口返回 13 条无状态/未过期子项，单条余额应排在 "13项合计" 之前供核对
    noisy = [
        {"voucherBalance": f"{5.0 + i * 0.1:.2f}", "currency": "CNY"}
        for i in range(13)
    ]
    noisy[0]["voucherBalance"] = "21.93"
    cands_noisy = pqc.extract_balance_candidates_from_json(
        "https://usercenter2.aliyun.com/api/coupons",
        {"data": {"coupons": noisy}},
        method="GET",
        allowed_domains=("aliyun.com",),
    )
    assert "*" not in cands_noisy[0]["jsonPath"]
    assert any("13项合计" in c["label"] for c in cands_noisy)


def test_parse_timestamp_sec_tolerates_out_of_range_windows_dates():
    for raw in ("0001-01-01 00:00:00", "1969-12-31 23:59:59", "9999-12-31 23:59:59"):
        assert pqc._parse_timestamp_sec(raw) is None
    cands = pqc.extract_balance_candidates_from_json(
        "https://www.scnet.cn/api/coupons",
        {"data": {"items": [{"id": "c1", "voucherBalance": "12.50", "expireTime": "0001-01-01 00:00:00"}]}},
        method="GET",
        allowed_domains=("scnet.cn",),
    )
    assert cands and cands[0]["headline"] == "¥12.50"


def test_wallet_cash_and_restricted_vouchers_stay_separate():
    def fake_get(url, _headers):
        if url.endswith("/peek"):
            return 200, {"data": {"financialInfo": {"balance": "5"}}}, {}, ""
        return 200, {"data": {"wallets": [{"balance": 10_000_000_000_000, "packageId": 2}]}}, {}, ""

    result = pqc.query_siliconflow_with_cookie(
        "wallet", "test", base_url="https://api.siliconflow.cn", extra={"subjectId": "test"},
        http_get=fake_get, console_url="",
    )
    assert result["remaining"] == result["cashBalance"] == 5
    assert result["voucherBalance"] == 10 and "代金券" in result["detail"]
    assert result["scope"] == "现金余额"
    headline, detail, amount, _ = pqc.summarize_buckets([
        {"kind": "voucher", "label": "代金券", "amount": 10, "currency": "CNY"},
        {"kind": "cash", "label": "现金", "amount": 5, "currency": "CNY"},
    ])
    assert headline == "¥10.00" and amount == 10 and "现金" in detail


def test_sum_preview_and_refresh_cover_the_same_active_rows():
    rows = [{"couponNo": str(10000 + i), "voucherBalance": 1, "currency": "CNY"} for i in range(101)]
    payload = {"coupons": rows}

    def candidates():
        return pqc.extract_balance_candidates_from_json("https://test.example.com/fees", payload)

    preview = next(c for c in candidates() if c["mode"] == "sum")
    assert preview["amount"] == 101
    recipe = pqc.recipe_from_candidate(preview)
    assert pqc.resolve_recipe_value(payload, recipe) == (101, "ok")
    rows[0]["expired"] = True
    rows[1]["voucherBalance"] = 0
    assert pqc.resolve_recipe_value(payload, recipe) == (99, "ok")
    rows[2]["voucherBalance"] = "unavailable"
    assert pqc.resolve_recipe_value(payload, recipe) == (None, "missing")
    assert not any(c["mode"] == "sum" for c in candidates())
    rows[2]["voucherBalance"] = 1
    rows[0].pop("expired")
    rows.extend({"couponNo": str(i), "voucherBalance": 1, "currency": "CNY"} for i in range(100))
    limited = candidates()
    assert len(limited) == 200 and all(c["partialResults"] for c in limited)
    assert not any(c["mode"] == "sum" for c in limited)
    assert pqc.resolve_recipe_value(payload, recipe) == (None, "missing")


def test_changed_currency_or_scale_never_reuses_the_old_amount_unit():
    rows = [{"couponNo": str(i), "voucherBalance": 120, "currency": "CNY"} for i in (1001, 1002)]
    data = {"coupons": rows}
    candidates = pqc.extract_balance_candidates_from_json("https://test.example.com/fees", data)
    single = pqc.recipe_from_candidate(next(c for c in candidates if c.get("matchValue") == "1001"))
    total = pqc.recipe_from_candidate(next(c for c in candidates if c["mode"] == "sum"))
    for change in ({"currency": "USD"}, {"currency": "JPY"}, {"unit": "FEN"}, {"unit": "points"}):
        rows[0] = {"couponNo": "1001", "voucherBalance": 120, "currency": "CNY", **change}
        for recipe in (single, total):
            assert pqc.resolve_recipe_value(data, recipe) == (None, "unit_changed")
        assert not any(c["mode"] == "sum" for c in pqc.extract_balance_candidates_from_json(
            "https://test.example.com/fees", data,
        ))
    result = pqc.query_auto_recipes_with_cookie(
        "unit-change", "fixture=1", [single], fallback_domain="test.example.com",
        http_get=lambda *_: (200, data, {}, ""),
    )
    assert result["status"] == "error" and result["headline"] == "额度单位已变化"
    assert result.get("remaining") is None


def test_amount_parsing_and_mixed_units_stay_consistent_on_refresh():
    url = "https://test.example.com/fees"
    fields = {
        "cashBalance": "$10.25", "giftBalance": "2,500.00 USD", "balance": "€7.50",
        "account": {"currency": "CNY", "availableTokens": 12, "cashBalance": "¥0.000002"},
    }
    candidates = pqc.extract_balance_candidates_from_json(url, fields)
    assert {c["jsonPath"]: c["headline"] for c in candidates} == {
        "cashBalance": "$10.25", "giftBalance": "$2,500.00", "balance": "€7.50",
        "account.availableTokens": "12 tok", "account.cashBalance": "¥0.000002",
    }
    for c in candidates:
        recipe = pqc.recipe_from_candidate(c)
        assert pqc.resolve_recipe_value(fields, recipe) == (c["amount"], "ok")
    recipe = pqc.recipe_from_candidate(next(c for c in candidates if c["jsonPath"] == "cashBalance"))
    assert pqc.resolve_recipe_value({"cashBalance": "¥10.25"}, recipe) == (None, "unit_changed")
    for raw in ("12,34", "1$2", "1_23", "$1 CNY", "¥- -1", "--1", "NaN", "Infinity"):
        assert not pqc.extract_balance_candidates_from_json(url, {"cashBalance": raw})
        assert pqc.resolve_recipe_value({"cashBalance": raw}, recipe)[0] is None
        assert parse_manual_balance(raw) is None
    assert not pqc.extract_balance_candidates_from_json(url, {"cashBalance": "$12", "currency": "CNY"})
    for raw in ("1.5 次", "1.2 tok", "-2 次", "102%"):
        assert parse_manual_balance(raw) is None


def test_date_only_validity_and_inactive_single_record():
    from datetime import datetime

    instant = datetime(2026, 3, 15, 10).timestamp()
    item = {"startTime": "2026-03-15", "expireTime": "2026-03-15"}
    assert not pqc._is_item_inactive(item, now_ts=instant)
    assert pqc._is_item_inactive(item, now_ts=datetime(2026, 3, 14, 23, 59).timestamp())
    assert pqc._is_item_inactive(item, now_ts=datetime(2026, 3, 16).timestamp())
    assert pqc._is_item_inactive({"expireTime": instant}, now_ts=instant)
    payload = {"voucher": {"voucherBalance": 8.5}}
    url = "https://test.example.com/fees"
    recipe = pqc.recipe_from_candidate(pqc.extract_balance_candidates_from_json(url, payload)[0])
    payload["voucher"]["expired"] = True
    assert not pqc.extract_balance_candidates_from_json(url, payload)
    assert pqc.resolve_recipe_value(payload, recipe) == (None, "not_found")


def test_common_wallet_and_key_fields_and_no_coupon_face_values():
    data = {
        "accountBalance": 12, "wallet_balance": 13, "apiKeyBalance": 1, "key_remaining": 2,
        "balanceUSD": 3, "couponAmount": 100, "voucher_amount": 250,
    }
    found = pqc.extract_balance_candidates_from_json("https://test.example.com/fees", data)
    assert {c["key"]: c["kind"] for c in found} == {
        "accountBalance": "balance", "wallet_balance": "balance", "apiKeyBalance": "key",
        "key_remaining": "key", "balanceUSD": "balance",
    }
    assert next(c["headline"] for c in found if c["key"] == "balanceUSD") == "$3.00"


def test_nested_expiry_and_invalid_total_usage_do_not_publish_balances():
    data = {"plan": {"quota": {"totalTokens": 100, "usedTokens": 30}}}
    found = pqc.extract_balance_candidates_from_json("https://test.example.com/fees", data)
    recipe = pqc.recipe_from_candidate(next(c for c in found if c["mode"] == "diff"))
    assert pqc.resolve_recipe_value(data, recipe) == (70, "ok")
    data["plan"]["expired"] = True
    assert pqc.resolve_recipe_value(data, recipe) == (None, "not_found")
    data["plan"].pop("expired")
    for used in (-1, 10000, 1.5):
        data["plan"]["quota"]["usedTokens"] = used
        assert pqc.resolve_recipe_value(data, recipe) == (None, "missing")


def test_unreported_currency_does_not_default_to_yuan_or_dollars():
    for domain in ("test.example.com", "example.ai", "example.cn", "notaliyun.com"):
        data = {"accountBalance": 0}
        candidate = pqc.extract_balance_candidates_from_json(f"https://{domain}/fees", data)[0]
        assert candidate["currency"] == "" and candidate["headline"] == "0 额度"
        recipe = pqc.recipe_from_candidate(candidate)
        assert pqc.resolve_recipe_value(data, recipe) == (0, "ok")
        data["currency"] = "USD"
        assert pqc.resolve_recipe_value(data, recipe) == (None, "unit_changed")


def test_scnet_selected_record_does_not_refresh_with_an_unrelated_session(tmp_path, monkeypatch):
    page = {"selection": "snapshot", "headline": "30 tok", "unit": "tokens", "amount": 30,
            "selectedRecord": 0, "quotaRecords": [{"model": "example", "remaining": 30}]}
    monkeypatch.setattr(pq, "get_provider_cookie_meta", lambda *a, **kw: {"hasSnapshot": True})
    monkeypatch.setattr(pq, "load_provider_cookie_session", lambda *a, **kw: {
        "snapshot": page, "cookieHeader": "fixture=1", "domain": "other.example",
        "extra": {"scnetHeaders": {"X-Example": "test"}},
    })

    def no_network(*args):
        raise AssertionError("unrelated login must never trigger a refresh")

    result = pq.query_provider_quota(
        "scnet-wrong-session", base_url="https://api.scnet.cn/api/llm/v1", api_key="fixture",
        force=True, settings_path=tmp_path / "config.json", vault_dir=tmp_path,
        http_get=no_network, http_post=no_network,
    )
    assert result["source"] == "cookie_snapshot" and result["remaining"] == 30
    assert "重新登录" in result["refreshWarning"]


def test_scnet_denied_refresh_preserves_dated_page_snapshot(tmp_path, monkeypatch):
    captured = time.time() - 120
    page = {"selection": "scnet_page", "unit": "tokens", "amount": 169947618,
            "headline": "169.95M tok", "capturedAt": captured,
            "byModel": {"GLM-5.3-Flash": 109947618, "SCNet-Max": 60000000}}
    monkeypatch.setattr(pq, "get_provider_cookie_meta", lambda *a, **kw: {"hasSnapshot": True})
    monkeypatch.setattr(pq, "load_provider_cookie_session", lambda *a, **kw: {
        "snapshot": page, "cookieHeader": "fixture=1", "domain": "scnet.cn",
    })
    for model, expected in [("GLM-5.3-Flash", 109947618), ("SCNet-Max", 60000000), ("", 169947618)]:
        result = pq.query_provider_quota(
            "scnet-page", base_url="https://api.scnet.cn/api/llm/v1", model=model,
            api_key="fixture", force=True, settings_path=tmp_path / "config.json", vault_dir=tmp_path,
            http_post=lambda *_: (403, None, {}, "denied"),
            http_get=lambda *_: (404, None, {}, ""),
        )
        assert result["source"] == "cookie_snapshot" and result["checkedAt"] == captured
        assert result["remaining"] == expected
        assert "HTTP 403" in result["refreshWarning"] and "登录已过期" not in result["refreshWarning"]


def test_unlabelled_minor_units_and_parent_invalidating_a_whole_list():
    url = "https://test.example.com/fees"
    items = [{"id": "a", "balanceCent": 1250}, {"id": "b", "balanceCent": 625}]
    data = {"plan": {"coupons": items}}
    candidates = pqc.extract_balance_candidates_from_json(url, data)
    assert sorted(c["amount"] for c in candidates) == [6.25, 12.5, 18.75]
    recipes = [pqc.recipe_from_candidate(c) for c in candidates]
    for c, recipe in zip(candidates, recipes):
        assert not c["currency"]
        assert pqc.resolve_recipe_value(data, recipe) == (c["amount"], "ok")
    data["plan"]["disabled"] = True
    for recipe in recipes:
        assert pqc.resolve_recipe_value(data, recipe)[0] is None
