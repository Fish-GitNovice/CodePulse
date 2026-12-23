"""End-to-end tests for the lightweight SQLite SSO server and REST PKCE client."""

from __future__ import annotations

import threading

import httpx
import pytest

from codepulse.account import (
    AccountStore,
    AuthConfig,
    BrowserAuthClient,
    SignCanceled,
    SignError,
    UnauthorizedError,
    generate_pkce,
)
from codepulse.account.server import AuthDatabase, create_server


@pytest.fixture()
def auth_server(tmp_path):
    server = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "auth.db")
    port = server.server_port
    base_url = f"http://127.0.0.1:{port}"
    assert server.public_base_url == base_url
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, base_url
    finally:
        server.shutdown()
        server.server_close()
        server.db.close()


def test_db_register_auth_rotate_and_password_revocation(tmp_path):
    db = AuthDatabase(tmp_path / "test.db", scrypt_n=1024)
    try:
        user = db.register_user("alice", "secret123", nickname="Alice", email="alice@example.com")
        with pytest.raises(ValueError):
            db.register_user("ALICE", "another123")
        assert db.authenticate_user("alice@example.com", "secret123")["uid"] == user["uid"]
        assert db.authenticate_user("alice", "wrong") is None

        # Ticket + approval + PKCE check
        verifier, challenge = generate_pkce()
        tid = db.create_ticket(challenge)
        code, payload = db.poll_ticket(tid, verifier)
        assert code == 200 and payload["status"] == "pending"

        db.approve_ticket(tid, user["uid"])
        bad_code, _ = db.poll_ticket(tid, "wrong-verifier-value-that-does-not-match")
        assert bad_code == 403

        ok_code, issued = db.poll_ticket(tid, verifier)
        assert ok_code == 200 and issued["status"] == "approved"
        access1 = issued["access_token"]
        refresh1 = issued["refresh_token"]
        assert db.resolve_access_token(access1)["uid"] == user["uid"]

        # Refresh rotates token; replaying old refresh revokes entire family.
        rotated = db.rotate_refresh_token(refresh1)
        assert rotated is not None
        assert db.resolve_access_token(access1) is None
        assert db.resolve_access_token(rotated["access_token"])["uid"] == user["uid"]

        # Replay of refresh1 invalidates rotated token too!
        assert db.rotate_refresh_token(refresh1) is None
        assert db.resolve_access_token(rotated["access_token"]) is None

        # Password change bumps auth_version and revokes active tokens.
        tid2 = db.create_ticket(generate_pkce()[1])
        db.approve_ticket(tid2, user["uid"])
        assert db.authenticate_user("alice", "secret123") is not None
        db.change_password(user["uid"], "newsecret456")
        assert db.authenticate_user("alice", "secret123") is None
        assert db.authenticate_user("alice", "newsecret456")["uid"] == user["uid"]
    finally:
        db.close()


def test_http_pkce_browser_sso_and_profile_update(auth_server, tmp_path):
    server, base_url = auth_server
    cfg = AuthConfig(server_url=base_url, poll_interval=0.05, poll_timeout=10.0, auto_start_local=False)
    client = BrowserAuthClient(cfg)
    assert client.health() is True

    def fake_browser(authorize_url: str) -> bool:
        # Simulate user visiting /sso/authorize and registering a new account with CSRF cookie.
        with httpx.Client(follow_redirects=False, trust_env=False) as browser:
            page = browser.get(authorize_url)
            assert page.status_code == 200
            csrf = browser.cookies.get("cp_csrf")
            ticket_id = authorize_url.split("ticket=")[1].split("&")[0]
            resp = browser.post(
                f"{base_url}/sso/api/register",
                headers={"X-CSRF-Token": csrf, "Origin": base_url},
                json={
                    "ticket": ticket_id,
                    "username": "bob_dev",
                    "password": "password123",
                    "nickname": "Bob",
                    "email": "bob@example.com",
                },
            )
            assert resp.status_code == 200 and resp.json()["approved"] is True
        return True

    session = client.sign_in(open_browser=fake_browser)
    assert session.account.username == "bob_dev"
    assert session.account.nickname == "Bob"

    store = AccountStore(account_dir=tmp_path / "client_account", client=client, auto_refresh=False)
    store.auth.set_session(session)
    assert store.current().display_name == "Bob"

    updated = store.auth.update_profile(nickname="Bobby", avatar_url="data:image/png;base64,iVBORw0KGgo=")
    assert updated.nickname == "Bobby"
    assert store.current().nickname == "Bobby"

    # Bad avatar format rejected cleanly
    with pytest.raises(SignError):
        store.auth.update_profile(avatar_url="javascript:alert(1)")

    # Logout revokes grant on server and clears local encrypted session
    old_access = store.session().tokens.access_token
    store.auth.logout()
    assert store.current() is None
    with pytest.raises(UnauthorizedError):
        client.fetch_me(old_access)

    # Denied ticket raises SignCanceled
    def deny_browser(authorize_url: str) -> bool:
        with httpx.Client(trust_env=False) as browser:
            browser.get(authorize_url)
            csrf = browser.cookies.get("cp_csrf")
            ticket_id = authorize_url.split("ticket=")[1].split("&")[0]
            browser.post(
                f"{base_url}/sso/api/deny",
                headers={"X-CSRF-Token": csrf, "Origin": base_url},
                json={"ticket": ticket_id},
            )
        return True

    with pytest.raises(SignCanceled):
        client.sign_in(open_browser=deny_browser)
    store.close()


def test_auth_server_origin_json_and_browser_token(auth_server):
    server, base = auth_server
    with httpx.Client(base_url=base, trust_env=False) as client:
        assert client.get("/health", headers={"Host": "other.example"}).status_code == 403
        assert client.post("/api/auth/tickets", content="{}").status_code == 415
        assert client.post("/api/auth/tickets", json={}, headers={"Origin": "https://other.example"}).status_code == 403
        assert client.patch("/api/auth/me", content="{}").status_code == 415
        headers = {"Origin": base}
        assert client.post("/sso/api/logout", json={}, headers=headers).status_code == 403
        response = client.post("/api/auth/tickets", json={"code_challenge": generate_pkce()[1]})
        url = response.json()["authorize_url"]
        assert url.startswith(server.public_base_url + "/sso/authorize?")
        client.get(url)
        client.get(url)
        token = client.cookies["cp_csrf"]
        headers["X-CSRF-Token"] = token
        assert client.post("/sso/api/logout", json={}, headers={"X-CSRF-Token": token}).status_code == 403
        assert client.post("/sso/api/logout", json={}, headers=headers).status_code == 200


def test_login_rejects_mismatched_origin_before_opening_browser():
    from codepulse.account.session import normalize_server_url

    for url in ("http://accounts.example", "https://user@accounts.example"):
        with pytest.raises(ValueError):
            normalize_server_url(url)

    def issue_ticket(_request):
        return httpx.Response(200, json={"ticket_id": "ticket", "authorize_url": "https://other.example/login"})

    client = BrowserAuthClient(AuthConfig(server_url="https://accounts.example"),
                               transport=httpx.MockTransport(issue_ticket))
    with pytest.raises(SignError, match="授权地址"):
        client.create_ticket(generate_pkce()[1])
