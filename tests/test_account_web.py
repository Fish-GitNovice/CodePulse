"""Reference browser API: username/email/password, persistence, and login security."""
import hashlib
import json
import re
import secrets
import sqlite3
import time

import httpx
import pytest

from codepulse.account.server import AuthServer, DEMO_GUEST, DEMO_PERSONAL
from codepulse.account.web_accounts import AccountDirectory, WebAuthError

EMAIL = "person@example.com"
PASSWORD = "Example_password_2026"


def bootstrap(html):
    return json.loads(re.search(r'<script id="auth-config" type="application/json">(.*?)</script>', html, re.S)[1])


class Browser:
    def __init__(self, server):
        self.server = server
        self.client = httpx.Client(base_url=server.base_url, trust_env=False)
        # 服务端已强制 PKCE 证明（与生产对齐）：申请票据带上 challenge，轮询
        # 令牌带上 verifier——不带或算错都会被拒。
        self.verifier = secrets.token_urlsafe(48)
        body = self.client.post("/v2/plugin/auth/state",
                                json={"client_challenge": hashlib.sha256(self.verifier.encode()).hexdigest()}).json()
        self.state = body["data"]["state"]
        self.config = bootstrap(self.client.get("/sso/authorize", params={"state": self.state}).text)

    def poll_token(self):
        return self.client.get("/v2/plugin/auth/token", params={"state": self.state},
                               headers={"X-Login-Verifier": self.verifier}).json()["data"]

    def post(self, action, data=None, *, headers=None):
        response = self.client.post(f"/sso/api/{action}", json={"state": self.state, **(data or {})},
                                   headers={"X-CSRF-Token": self.config["csrf"], **(headers or {})})
        if response.status_code == 200 and response.json()["data"].get("csrf"):
            self.config["csrf"] = response.json()["data"]["csrf"]
        return response

    def register(self, email=EMAIL, password=PASSWORD, username="testuser"):
        return self.post("register", {"username": username, "email": email, "password": password})

    def login(self, username="testuser", password=PASSWORD):
        return self.post("login", {"username": username, "password": password})


@pytest.fixture
def browser(tmp_path):
    with AuthServer(users_path=tmp_path / "users.sqlite3", demo_accounts=True) as server:
        current = Browser(server)
        try:
            yield current
        finally:
            current.client.close()


def test_register_login_account_and_browser_logout(browser):
    assert browser.register().status_code == 200
    assert browser.server.state.state_of(browser.state).identity is None
    assert browser.login(EMAIL.upper()).json()["data"]["approved"]
    token = browser.poll_token()
    account = browser.client.get("/v2/plugin/login/account", params={"state": browser.state},
                                headers={"Authorization": f"Bearer {token['access_token']}"}).json()["data"]
    assert account["email"] == EMAIL and account["nickname"] == "testuser"
    assert browser.post("logout").status_code == 200
    assert browser.server.state.grant_for(token["access_token"]) is not None


def test_password_hash_persists_and_email_login_is_case_insensitive(tmp_path):
    path = tmp_path / "users.sqlite3"
    directory = AccountDirectory(path)
    user = directory.create(EMAIL, PASSWORD, username="saveduser")
    with pytest.raises(WebAuthError):
        directory.authenticate(EMAIL, "incorrect")
    with pytest.raises(WebAuthError):
        directory.authenticate("unknown", PASSWORD)
    directory.close()
    assert PASSWORD.encode() not in path.read_bytes()
    directory = AccountDirectory(path)
    assert directory.authenticate(EMAIL.upper(), PASSWORD)["uid"] == user["uid"]
    directory.close()


def test_legacy_sqlite_migration_preserves_account_without_phone_login(tmp_path):
    path = tmp_path / "users.sqlite3"
    salt = b"a" * 16
    hashed = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE users(uid TEXT PRIMARY KEY,username TEXT UNIQUE,phone TEXT UNIQUE,nickname TEXT,salt BLOB,password_hash BLOB,created_at REAL)")
        db.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?)", ("old", "olduser", "13700112233", "Old", salt, hashed, time.time()))
    directory = AccountDirectory(path)
    assert directory.authenticate("olduser", PASSWORD)["uid"] == "old"
    with pytest.raises(WebAuthError):
        directory.authenticate("13700112233", PASSWORD)
    directory.create(EMAIL, PASSWORD, username="newuser")
    directory.close()


@pytest.mark.parametrize("email", ["", "bad", "x@", "x@@example.com", "x y@example.com"])
def test_invalid_email_rejected(browser, email):
    response = browser.register(email=email)
    assert response.status_code == 400
    assert response.json()["data"]["field"] == "reg-email"


@pytest.mark.parametrize("username", ["a", "space name", "<script>", "x" * 21])
def test_invalid_username_rejected(browser, username):
    assert browser.register(username=username).status_code == 400


def test_duplicate_username_email_and_weak_password_rejected(browser):
    assert browser.register(password="short").status_code == 400
    assert browser.register().status_code == 200
    assert browser.register(email="other@example.com", username="TESTUSER").status_code == 409
    assert browser.register(email=EMAIL.upper(), username="otheruser").status_code == 409


def test_removed_verification_routes_and_controls(browser):
    for action in ("send-code", "login-sms", "reset-password"):
        assert browser.post(action, {"phone": "13700112233", "code": "123456"}).status_code == 404
    page = browser.client.get("/sso/authorize", params={"state": browser.state}).text
    assert 'id="reg-email"' in page
    for removed in ("验证码", "reg-phone", "login-sms", "reg-otp", "reset-phone"):
        assert removed not in page


def test_csrf_origin_host_and_approval_bypasses_rejected(browser):
    assert browser.post("login", headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert browser.post("login", headers={"Origin": "https://evil.example"}).status_code == 403
    assert browser.client.post("/v2/plugin/auth/state", headers={"Host": "evil.example"}).status_code == 403
    assert browser.client.post("/sso/authorize", data={"state": browser.state, "identity": "personal"}).status_code == 403


def test_wrong_password_and_login_rate_limit(browser):
    for _ in range(5):
        assert browser.login("admin", "wrong").status_code == 401
    assert browser.login("admin", browser.server.demo_passwords["admin"]).status_code == 429


def test_enterprise_choice_requires_authenticated_owner(browser):
    assert browser.post("authorize", {"identity_key": "ent-42"}).status_code == 401
    assert len(browser.login("admin", browser.server.demo_passwords["admin"]).json()["data"]["identities"]) == 2
    assert browser.post("authorize", {"identity_key": "ent-42"}).status_code == 200
    assert browser.server.state.state_of(browser.state).identity.enterprise_id == "ent-42"


def test_another_user_cannot_choose_enterprise(browser):
    assert browser.login("王小明", browser.server.demo_passwords["王小明"]).status_code == 200
    assert browser.server.state.state_of(browser.state).identity.uid == DEMO_GUEST.uid
    assert not browser.server.state.approve(browser.state, DEMO_PERSONAL)
    browser.state = browser.client.post("/v2/plugin/auth/state").json()["data"]["state"]
    assert browser.post("authorize", {"identity_key": "ent-42"}).status_code == 403


def test_expired_ticket_cannot_register(browser):
    browser.state = "expired"
    assert browser.register().status_code == 410


@pytest.mark.parametrize("remember", [True, False])
def test_remember_controls_cookie_lifetime(browser, remember):
    assert browser.register().status_code == 200
    response = browser.post("login", {"username": EMAIL, "password": PASSWORD, "remember": remember})
    assert ("Max-Age=" in response.headers["set-cookie"]) == remember


def test_registration_survives_server_restart(tmp_path):
    path = tmp_path / "users.sqlite3"
    with AuthServer(users_path=path) as server:
        browser = Browser(server)
        assert browser.register().status_code == 200
        browser.client.close()
    with AuthServer(users_path=path) as server:
        browser = Browser(server)
        assert browser.login().json()["data"]["approved"]
        browser.client.close()
