"""SSO 协议：对着**真的**参考服务端跑完整链路。

不打桩的原因见 ``codepulse/account/server.py``：未完成业务码、轮询幂等、刷新轮换、
登出吊销这些东西，只有对端参与才验证得了。
"""

import threading
import hashlib
import json
import urllib.request

import httpx
import pytest

from codepulse.account.protocol import (
    AuthConfig, ExternalLinkAuthProvider, ServiceError, align_auth_url, classify_failed_step,
    load_device_nonce,
)
from codepulse.account.server import AuthServer
from codepulse.account.session import (
    BrowserOpenError, SignCanceled, SignIpLimitError, SignTimeout, UnauthorizedError,
    UnreachableError, LocalServiceUnavailableError, SignError,
)


@pytest.fixture
def server():
    instance = AuthServer(allow_test_auth=True).start()
    yield instance
    instance.stop()


def config(server, **kwargs):
    base = dict(endpoint=server.base_url, interval=0.02, timeout=3.0)
    base.update(kwargs)
    return AuthConfig(**base)


class Browser:
    """接管 ``opener``：记录链接，并按需立刻在「浏览器里」完成授权。"""

    def __init__(self, auto=True):
        self.auto = auto
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if self.auto:
            urllib.request.urlopen(url + "&auto=1").read()      # 就是授权页的「授权」按钮
        return True


def provider_for(server, *, auto=True, **kwargs):
    browser = Browser(auto=auto)
    prov = ExternalLinkAuthProvider(config(server, **kwargs), opener=browser)
    return prov, browser


def test_client_proof_is_private_and_bound_to_the_login_ticket():
    requests = []

    def transport(request):
        requests.append(request)
        data = ({"state": "ticket", "auth_url": "https://auth.example/sso/authorize?state=ticket"}
                if request.url.path.endswith("/auth/state") else
                {"access_token": "access", "refresh_token": "refresh", "expires_in": 900})
        return httpx.Response(200, json={"code": 0, "msg": "ok", "data": data})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        provider = ExternalLinkAuthProvider(AuthConfig(endpoint="https://auth.example"), client=client)
        state, url = provider.create_session()
        provider.wait_for_token(state)
        verifier = requests[1].headers["X-Login-Verifier"]
        body = json.loads(requests[0].content)
        assert body["client_challenge"] == hashlib.sha256(verifier.encode()).hexdigest()
        assert len(verifier) >= 43
        assert verifier not in url and verifier not in requests[0].content.decode()
        provider.create_session()
        provider.wait_for_token(state)
        assert requests[3].headers["X-Login-Verifier"] != verifier


# ── 配置 ──────────────────────────────────────────────────────────────
def test_config_falls_back_to_the_local_reference_endpoint(tmp_path):
    config = AuthConfig.load(tmp_path)
    assert config.endpoint == "http://127.0.0.1:8765"
    assert config.url("auth/state") == "http://127.0.0.1:8765/v2/plugin/auth/state"


def test_config_file_and_environment_override(tmp_path, monkeypatch):
    AuthConfig(endpoint="http://example.test:9", prefix="/v9", platform="p").save(tmp_path)
    loaded = AuthConfig.load(tmp_path)
    assert loaded.endpoint == "http://example.test:9" and loaded.prefix == "/v9"
    monkeypatch.setenv("CODEPULSE_AUTH_ENDPOINT", "http://127.0.0.1:1")
    assert AuthConfig.load(tmp_path).endpoint == "http://127.0.0.1:1"


def test_auth_url_is_realigned_to_the_configured_endpoint():
    """端点换了但服务端下发的网页仍指向旧域名时，必须按当前端点重写主机名。"""
    aligned = align_auth_url("https://prod.example.com/sso?state=abc",
                             "http://127.0.0.1:8765")
    assert aligned == "http://127.0.0.1:8765/sso?state=abc"
    assert align_auth_url("https://same.example.com/x", "https://same.example.com") \
        == "https://same.example.com/x"


def test_device_nonce_is_stable_per_config_dir(tmp_path):
    assert load_device_nonce(tmp_path) == load_device_nonce(tmp_path)
    assert len(load_device_nonce(tmp_path)) >= 16


def test_config_loads_polling_settings_and_rejects_invalid_values(tmp_path):
    AuthConfig(interval=0.5, timeout=120).save(tmp_path)
    loaded = AuthConfig.load(tmp_path)
    assert (loaded.interval, loaded.timeout) == (0.5, 120)
    for settings in ({"endpoint": "file:///tmp/login"}, {"endpoint": "https://user:pass@auth.test"},
                     {"prefix": "https://auth.test/api"}, {"timeout": -1}, {"interval": float("nan")}):
        with pytest.raises(SignError, match="登录"):
            AuthConfig(**settings).validate()


def test_corrupt_configuration_is_reported_instead_of_silently_using_localhost(tmp_path):
    (tmp_path / "auth.json").write_text("not json", encoding="utf-8")
    loaded = AuthConfig.load(tmp_path)
    with pytest.raises(SignError, match="登录配置"):
        loaded.validate()


def test_auth_url_aligns_port_and_scheme_when_hostname_is_unchanged():
    assert align_auth_url("http://localhost:9999/sso?state=x", "http://localhost:8765") == \
        "http://localhost:8765/sso?state=x"


def test_account_request_preserves_explicit_bearer_while_suppressing_old_identity():
    provider = ExternalLinkAuthProvider(AuthConfig())
    anonymous = provider._headers(suppress_identity=True)
    account = provider._headers(suppress_identity=True, bearer="new-token")
    assert anonymous["X-No-Authorization"] == "true"
    assert "Authorization" not in anonymous
    assert account["Authorization"] == "Bearer new-token"
    assert "X-No-Authorization" not in account
    assert account["X-No-User-Id"] == "true"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///tmp/login", "https://user:pass@auth.test/sso"])
def test_non_web_or_credential_bearing_authorization_urls_are_rejected(url):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "code": 0, "data": {"state": "state", "authUrl": url}}))
    with httpx.Client(transport=transport) as client:
        prov = ExternalLinkAuthProvider(AuthConfig(endpoint="https://auth.test"), client=client)
        with pytest.raises(ServiceError, match="授权地址"):
            prov.create_session()


def test_polling_recovers_from_transient_network_and_http_errors_without_new_ticket():
    calls, retries, sleeps = [], [], []

    def transport(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ConnectError("temporary disconnect", request=request)
        if len(calls) == 2:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, json={"code": 0, "data": {"accessToken": "A", "expiresIn": 3600}})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        prov = ExternalLinkAuthProvider(AuthConfig(endpoint="https://auth.test"), client=client)
        prov._sleep = lambda seconds, cancel: sleeps.append(seconds)
        assert prov.wait_for_token("state", on_retry=retries.append).access_token == "A"
    assert retries == [1, 2]
    assert sleeps == [0.5, 1.0]
    assert calls == ["/v2/plugin/auth/token"] * 3


def test_polling_retries_are_bounded_and_authorization_denials_are_not_retried():
    for status, count in ((503, 4), (401, 1)):
        calls = []

        def transport(request):
            calls.append(request)
            return httpx.Response(status, json={"code": status, "msg": "unavailable", "data": {}})

        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            prov = ExternalLinkAuthProvider(AuthConfig(endpoint="https://auth.test"), client=client)
            prov._sleep = lambda seconds, cancel: None
            with pytest.raises(ServiceError):
                prov.wait_for_token("state")
        assert len(calls) == count


def test_cancellation_interrupts_a_network_retry():
    cancel = threading.Event()
    calls = []

    def transport(request):
        calls.append(request)
        cancel.set()
        raise httpx.ConnectError("disconnect", request=request)

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        prov = ExternalLinkAuthProvider(AuthConfig(endpoint="https://auth.test"), client=client)
        with pytest.raises(SignCanceled):
            prov.wait_for_token("state", cancel=cancel)
    assert len(calls) == 1


# ── 完整登录 ──────────────────────────────────────────────────────────
def test_login_runs_the_whole_chain_and_emits_every_step():
    # 服务端故意拖两次轮询：两个「未完成」业务码都要被正确消化，否则这条用例
    # 会在 pending 阶段直接抛错。
    server = AuthServer(allow_test_auth=True, pending_polls=2, account_pending_polls=2).start()
    try:
        prov, browser = provider_for(server)
        steps = []
        session = prov.login(on_step=lambda name, detail=None: steps.append(name))
    finally:
        server.stop()

    assert steps == ["state_request", "state_received", "browser_open", "polling_start",
                     "token_received", "account_received", "completed"]
    assert browser.urls and "state=" in browser.urls[0]
    assert session.account.uid == "u-1001"
    assert session.auth.access_token and session.auth.refresh_token
    assert session.auth.expires_in > 0 and session.auth.expires_at > 0
    assert session.auth.domain == "127.0.0.1"
    # 可用账号 = pluginEnabled；两台都启用，所以两个列表长度一致。
    assert [item.account_type for item in session.accounts] == ["personal", "enterprise"]
    assert [item.account_type for item in session.all_accounts] == ["personal", "enterprise"]


def test_login_times_out_when_the_browser_never_finishes(server):
    prov, _browser = provider_for(server, auto=False, timeout=0.25)
    steps = []
    with pytest.raises(SignTimeout):
        prov.login(on_step=lambda name, detail=None: steps.append(name))
    assert "failed" in steps
    assert "polling_start" in steps and "token_received" not in steps


def test_failed_browser_open_is_reported_as_such_not_as_a_timeout(server):
    """浏览器没打开 + 超时 = 「浏览器没打开」，不是「登录超时」：用户要做的事不同。"""
    prov = ExternalLinkAuthProvider(config(server, timeout=0.2), opener=lambda _url: False)
    with pytest.raises(BrowserOpenError):
        prov.login()


def test_cancel_stops_polling_immediately(server):
    prov, _browser = provider_for(server, auto=False, timeout=30)
    cancel = threading.Event()
    threading.Timer(0.15, cancel.set).start()
    with pytest.raises(SignCanceled):
        prov.login(cancel=cancel)


def test_unknown_state_is_rejected(server):
    prov, _browser = provider_for(server)
    with pytest.raises(ServiceError):
        prov.wait_for_token("not-a-real-state")


def test_unreachable_endpoint_is_reported_as_network_error():
    prov = ExternalLinkAuthProvider(AuthConfig(endpoint="http://127.0.0.1:1", timeout=1.0))
    with pytest.raises(UnreachableError):
        prov.create_session()


@pytest.mark.parametrize("scheme,host,expected", [
    ("http", "127.0.0.1", LocalServiceUnavailableError),
    ("http", "localhost", LocalServiceUnavailableError),
    ("http", "[::1]", LocalServiceUnavailableError),
    ("https", "auth.example.test", UnreachableError),
])
def test_connection_failure_identifies_local_service_and_ticket_stage(scheme, host, expected):
    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(refused)) as client:
        prov = ExternalLinkAuthProvider(AuthConfig(endpoint=f"{scheme}://{host}:8765"), client=client)
        events = []
        with pytest.raises(expected) as error:
            prov.login(on_step=lambda name, detail: events.append((name, detail)))
    assert type(error.value) is expected
    assert events[-1] == ("failed", {"error_kind": error.value.kind, "failed_step": "state_request"})
    if expected is LocalServiceUnavailableError:
        assert "8765" in str(error.value)
        assert "启动服务" in str(error.value)


def test_cancel_during_ticket_request_does_not_open_browser(server):
    cancel = threading.Event()
    opened = []
    prov = ExternalLinkAuthProvider(config(server), opener=lambda url: opened.append(url))
    original = prov.create_session

    def finish_after_cancel(**kwargs):
        result = original(**kwargs)
        cancel.set()
        return result

    prov.create_session = finish_after_cancel
    with pytest.raises(SignCanceled):
        prov.login(cancel=cancel)
    assert not opened
    assert prov.auth_url == ""


# ── 续期 / 登出 / 切号 ────────────────────────────────────────────────
def test_refresh_rotates_the_token_pair(server):
    prov, _browser = provider_for(server)
    session = prov.login()
    refreshed = prov.refresh_session(session)
    assert refreshed.access_token != session.auth.access_token
    assert refreshed.refresh_token != session.auth.refresh_token
    assert refreshed.expires_at > 0


def test_refresh_after_revocation_is_unauthorized(server):
    prov, _browser = provider_for(server)
    session = prov.login()
    server.state.grants.clear()
    with pytest.raises(UnauthorizedError):
        prov.refresh_session(session)


def test_logout_revokes_the_token_on_the_server(server):
    prov, _browser = provider_for(server)
    session = prov.login()
    assert prov.remove_session(session) is True
    with pytest.raises(ServiceError):
        prov.fetch_accounts(session.auth)


def test_switching_to_an_enterprise_issues_a_new_identity(server):
    prov, _browser = provider_for(server)
    session = prov.login()
    enterprise = next(item for item in session.all_accounts if item.is_enterprise)
    tokens = prov.switch_account(session, enterprise)
    assert tokens.access_token != session.auth.access_token
    switched = session.switching_to(enterprise, tokens)
    assert switched.account.enterprise_id == "ent-42"
    accounts, _every = prov.fetch_accounts(tokens)
    assert accounts


# ── 错误分类 ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("exc,opened,expected", [
    (SignTimeout("x"), True, ("timeout", "polling")),
    (SignTimeout("x"), False, ("open_failed", "browser_open")),
    (BrowserOpenError("x"), False, ("open_failed", "browser_open")),
    (SignCanceled("x"), True, ("canceled", "polling")),
    (UnreachableError("x"), True, ("network", "polling")),
    (SignIpLimitError("x"), True, ("ip_limit", "polling")),
    (UnauthorizedError("x"), True, ("unauthorized", "polling")),
    (ValueError("x"), True, ("unknown/ValueError", "unknown")),
])
def test_failed_step_classification(exc, opened, expected):
    assert classify_failed_step(exc, browser_opened=opened) == expected
