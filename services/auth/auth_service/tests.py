import base64
import hashlib
import io
import json
import re
import secrets
import sqlite3
import tempfile
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.db import close_old_connections, connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from . import tokens
from .errors import AuthError
from .models import Grant, RateBucket, Ticket, User
from .security import digest, rate_limit

EMAIL = "pulse@example.com"
PASSWORD = "Glass!Pulse27"


def bootstrap(response):
    return json.loads(re.search(r'<script id="auth-config"[^>]*>(.*?)</script>', response.content.decode(), re.S)[1])


class Browser:
    def __init__(self, *, client=None):
        self.client = client or Client(enforce_csrf_checks=True)
        self.verifier = secrets.token_urlsafe(48)
        response = self.client.post("/v2/plugin/auth/state", {"client_challenge": digest(self.verifier)},
                                    content_type="application/json")
        assert response.status_code == 200, response.content
        self.state = response.json()["data"]["state"]
        self.config = bootstrap(self.client.get("/sso/authorize", {"state": self.state}))

    def post(self, action, data=None, **headers):
        response = self.client.post("/sso/api/" + action, {"state": self.state, **(data or {})},
            content_type="application/json", HTTP_X_CSRF_TOKEN=self.config["csrf"],
            HTTP_ORIGIN="http://testserver", **headers)
        if response.status_code == 200 and response.json()["data"].get("csrf"):
            self.config["csrf"] = response.json()["data"]["csrf"]
        return response

    def login(self, username="pulseuser", password=PASSWORD):
        return self.post("login", {"username": username, "password": password})


    def poll(self):
        return self.client.get("/v2/plugin/auth/token", {"state": self.state}, HTTP_X_LOGIN_VERIFIER=self.verifier)


TEST_SETTINGS = {"ALLOWED_HOSTS": ["testserver"], "PUBLIC_ORIGIN": "http://testserver",
                 "CSRF_TRUSTED_ORIGINS": ["http://testserver"]}


@override_settings(**TEST_SETTINGS)
class AuthTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="pulseuser", email=EMAIL, nickname="Pulse", password=PASSWORD)

    def signed_in(self):
        browser = Browser()
        response = browser.login()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["data"]["approved"])
        return browser, browser.poll().json()["data"]

    def test_proof_is_required_and_never_in_browser_url(self):
        browser = Browser()
        self.assertNotIn(browser.verifier, browser.config.values())
        self.assertEqual(browser.client.post("/v2/plugin/auth/state", {}, content_type="application/json").status_code, 400)
        self.assertEqual(browser.client.get("/v2/plugin/auth/token", {"state": browser.state}).status_code, 403)
        self.assertEqual(browser.poll().json()["code"], 11217)

    def test_registration_password_login_and_account_context(self):
        browser = Browser()
        email = "new@example.com"
        response = browser.post("register", {"username": "新用户", "email": email, "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.content)
        created = User.objects.get(email=email)
        self.assertTrue(created.password.startswith("scrypt$"))
        self.assertTrue(created.check_password(PASSWORD))
        self.assertIsNone(Ticket.objects.get(pk=digest(browser.state)).user)
        self.assertEqual(browser.login("新用户").status_code, 200)
        payload = browser.poll().json()["data"]
        self.assertEqual(browser.poll().json()["data"], payload)
        response = browser.client.get("/v2/plugin/login/account", {"state": browser.state},
                                       HTTP_AUTHORIZATION="Bearer " + payload["access_token"])
        self.assertEqual(response.json()["data"]["uid"], created.pk)
        self.assertEqual(payload["expires_in"], 900)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + payload["refresh_token"]).status_code, 401)
        stored = Ticket.objects.get(pk=digest(browser.state))
        self.assertNotIn(payload["access_token"], stored.token_response)
        self.assertNotIn(payload["refresh_token"], stored.token_response)

    def test_database_session_restores_in_another_worker(self):
        browser, payload = self.signed_in()
        other = Client(enforce_csrf_checks=True)
        other.cookies = browser.client.cookies.copy()
        next_browser = Browser(client=other)
        self.assertEqual(next_browser.config["identities"][0]["uid"], self.user.pk)
        self.assertEqual(next_browser.post("authorize", {"identity_key": "personal"}).status_code, 200)
        self.assertEqual(len(next_browser.poll().json()["data"]["access_token"]), 43)

    def test_refresh_rotation_replay_revokes_successor_and_old_poll(self):
        browser, payload = self.signed_in()
        rotated = browser.client.post("/v2/plugin/auth/token/refresh", HTTP_X_REFRESH_TOKEN=payload["refresh_token"])
        self.assertEqual(rotated.status_code, 200, rotated.content)
        successor = rotated.json()["data"]
        self.assertNotEqual(payload["access_token"], successor["access_token"])
        self.assertEqual(browser.poll().status_code, 410)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + payload["access_token"]).status_code, 401)
        self.assertEqual(browser.client.post("/v2/plugin/auth/token/refresh",
            HTTP_X_REFRESH_TOKEN=payload["refresh_token"]).status_code, 401)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + successor["access_token"]).status_code, 401)

    def test_client_logout_revokes_tokens_without_logging_out_browser(self):
        browser, payload = self.signed_in()
        self.assertEqual(browser.client.post("/v2/plugin/auth/logout",
            HTTP_X_REFRESH_TOKEN=payload["refresh_token"]).status_code, 200)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + payload["access_token"]).status_code, 401)
        self.assertEqual(browser.poll().status_code, 410)
        next_browser = Browser(client=browser.client)
        self.assertEqual(next_browser.config["identities"][0]["uid"], self.user.pk)

    def test_browser_logout_leaves_client_grant_usable(self):
        browser, payload = self.signed_in()
        self.assertEqual(browser.post("logout").status_code, 200)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + payload["access_token"]).status_code, 200)
        self.assertEqual(Browser(client=browser.client).config["identities"], [])

    def test_browser_account_selection_requires_password_and_fresh_desktop_ticket(self):
        browser, original_tokens = self.signed_in()
        second = User.objects.create_user(username="seconduser", email="second@example.com", nickname="Second", password=PASSWORD)
        wrong = browser.post("browser-login", {"username": second.email, "password": "wrong"})
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(browser.client.session["_auth_user_id"], self.user.pk)
        switched = browser.post("browser-login", {"username": second.email, "password": PASSWORD})
        self.assertEqual(switched.status_code, 200, switched.content)
        self.assertTrue(switched.json()["data"]["desktop_pending"])
        self.assertEqual(switched.json()["data"]["account"]["uid"], second.pk)
        self.assertEqual(Ticket.objects.get(pk=digest(browser.state)).user_id, self.user.pk)
        self.assertEqual(browser.poll().json()["data"], original_tokens)
        context = bootstrap(browser.client.get("/sso/authorize", {"state": browser.state}))
        self.assertTrue(context["desktop_pending"])
        self.assertEqual(context["account"]["uid"], second.pk)
        next_browser = Browser(client=browser.client)
        self.assertEqual(next_browser.config["identities"][0]["uid"], second.pk)
        self.assertEqual(next_browser.post("authorize", {"identity_key": "personal"}).status_code, 200)
        new_token = next_browser.poll().json()["data"]["access_token"]
        self.assertEqual(tokens.access_grant(new_token).user_id, second.pk)
        self.assertEqual(tokens.access_grant(original_tokens["access_token"]).user_id, self.user.pk)




    def test_csrf_origin_host_body_and_paths_are_checked(self):
        browser = Browser()
        self.assertEqual(browser.client.post("/sso/api/login", {}, content_type="application/json").status_code, 403)
        self.assertEqual(browser.client.post("/sso/api/login", {}, content_type="application/json",
            HTTP_X_CSRF_TOKEN=browser.config["csrf"], HTTP_ORIGIN="https://evil.example").status_code, 403)
        self.assertEqual(browser.client.get("/sso/authorize", HTTP_HOST="evil.example").status_code, 400)
        self.assertEqual(browser.client.get("/sso/assets/../settings.py").status_code, 404)
        self.assertEqual(browser.client.post("/v2/plugin/auth/state", "[1]", content_type="application/json").status_code, 400)
        self.assertEqual(browser.client.post("/v2/plugin/auth/state", "x" * 17000,
            content_type="application/json").status_code, 413)
        self.assertEqual(browser.client.post("/sso/authorize", {}).status_code, 403)

    def test_missing_browser_session_can_be_recovered_without_disabling_csrf(self):
        browser = Browser()
        browser.client.cookies.clear()
        failed = browser.post("register", {"username": "csrfuser", "email": "csrf@example.com", "password": PASSWORD})
        self.assertEqual(failed.status_code, 403)
        self.assertTrue(failed.json()["data"]["csrf_refresh_required"])
        self.assertFalse(User.objects.filter(username="csrfuser").exists())
        refreshed = browser.client.get("/sso/session", {"state": browser.state})
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(refreshed.cookies["codepulse_sso"]["path"], "/sso/")
        browser.config["csrf"] = refreshed.json()["data"]["csrf"]
        self.assertEqual(browser.post("register", {"username": "csrfuser", "email": "csrf@example.com", "password": PASSWORD}).status_code, 200)
        forbidden = browser.client.post("/sso/api/register", {"state": browser.state}, content_type="application/json",
            HTTP_X_CSRF_TOKEN=browser.config["csrf"], HTTP_ORIGIN="https://evil.example")
        self.assertEqual(forbidden.status_code, 403)
        self.assertFalse(forbidden.json()["data"]["csrf_refresh_required"])

    def test_another_tab_login_rotation_can_refresh_old_form(self):
        old = Browser()
        other = Browser(client=old.client)
        self.assertEqual(other.login().status_code, 200)
        failed = old.post("register", {"username": "csrfuser", "email": "csrf@example.com", "password": PASSWORD})
        self.assertEqual(failed.status_code, 403)
        response = old.client.get("/sso/session", {"state": old.state})
        old.config["csrf"] = response.json()["data"]["csrf"]
        self.assertEqual(old.post("register", {"username": "csrfuser", "email": "csrf@example.com", "password": PASSWORD}).status_code, 200)



    def test_email_login_is_case_insensitive_and_does_not_require_a_code(self):
        browser = Browser()
        self.assertEqual(browser.login(EMAIL.upper()).status_code, 200)

    def test_email_duplicates_and_bad_addresses_are_rejected(self):
        browser = Browser()
        for email in ("", "bad-address", "x@", "a" * 255 + "@example.com"):
            response = browser.post("register", {"username": "candidate", "email": email, "password": PASSWORD})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["data"]["field"], "reg-email")
        response = browser.post("register", {"username": "candidate", "email": EMAIL.upper(), "password": PASSWORD})
        self.assertEqual(response.status_code, 409)
        # 邮箱已注册与用户名已占用必须给出同一个 field：区分它们就等于提供
        # 一个"这个邮箱有没有账号"的查询接口。
        self.assertEqual(response.json()["data"]["field"], "reg-username")
        self.assertIn("用户名或邮箱", response.json()["msg"])

    def test_username_and_email_conflicts_are_indistinguishable(self):
        browser = Browser()
        by_email = browser.post("register", {"username": "another", "email": EMAIL.upper(), "password": PASSWORD})
        by_name = browser.post("register", {"username": "pulseuser", "email": "fresh@example.com", "password": PASSWORD})
        self.assertEqual(by_email.status_code, by_name.status_code)
        self.assertEqual(by_email.json()["msg"], by_name.json()["msg"])
        self.assertEqual(by_email.json()["data"]["field"], by_name.json()["data"]["field"])

    def test_email_uniqueness_is_enforced_by_database(self):
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username="second", email=EMAIL.upper(), nickname="Second", password=PASSWORD)

    def test_removed_verification_routes_cannot_be_used(self):
        browser = Browser()
        for route in ("send-code", "login-sms", "reset-password"):
            self.assertEqual(browser.post(route, {"phone": "13912345678", "code": "123456"}).status_code, 404)
        self.assertNotIn("development_sms", browser.config)
        self.assertNotIn("验证码", browser.client.get("/sso/authorize", {"state": browser.state}).content.decode())

    def test_login_limit_survives_failed_requests(self):
        browser = Browser()
        for _ in range(5):
            self.assertEqual(browser.login(password="wrong").status_code, 401)
        response = browser.login()
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_remember_sets_persistent_cookie_and_unchecked_uses_browser_cookie(self):
        for remember in (True, False):
            with self.subTest(remember=remember):
                browser = Browser()
                response = browser.post("login", {"username": "pulseuser", "password": PASSWORD, "remember": remember})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(bool(response.cookies["codepulse_sso"]["max-age"]), remember)
                self.assertTrue(response.cookies["codepulse_sso"]["httponly"])
                self.assertEqual(response.cookies["codepulse_sso"]["samesite"], "Lax")

    def test_expiry_and_password_change_cannot_reissue_grant(self):
        browser = Browser()
        Ticket.objects.filter(pk=digest(browser.state)).update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(browser.poll().status_code, 410)
        self.assertEqual(browser.login().status_code, 410)
        self.assertEqual(bootstrap(browser.client.get("/sso/authorize", {"state": browser.state}))["status"], "expired")

    def test_password_reset_revokes_existing_grants_and_pending_tickets(self):
        browser, payload = self.signed_in()
        pending = Browser(client=browser.client)
        self.assertEqual(pending.post("authorize", {"identity_key": "personal"}).status_code, 200)
        user = User.objects.get(pk=self.user.pk)
        old_version = user.auth_version
        new_password = "New!GlassPulse28"
        user.set_password(new_password)
        user.save(update_fields=["password"])
        user.refresh_from_db()
        self.assertGreater(user.auth_version, old_version)
        self.assertEqual(browser.client.get("/v2/plugin/accounts",
            HTTP_AUTHORIZATION="Bearer " + payload["access_token"]).status_code, 401)
        self.assertEqual(browser.client.post("/v2/plugin/auth/token/refresh",
            HTTP_X_REFRESH_TOKEN=payload["refresh_token"]).status_code, 401)
        self.assertEqual(pending.poll().status_code, 410)
        fresh = Browser(client=browser.client)
        self.assertEqual(fresh.config["identities"], [])
        self.assertEqual(fresh.login().status_code, 401)
        self.assertEqual(fresh.login(password=new_password).status_code, 200)


    def test_legacy_import_preview_apply_and_password_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "users.sqlite3"
            salt = secrets.token_bytes(16)
            hashed = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE users(uid,username,phone,nickname,salt,password_hash,created_at)")
                db.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?)",
                           ("u-old", "olduser", "13912345678", "Old", salt, hashed, timezone.now().timestamp()))
                db.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?)",
                           ("u-1001", "admin", "13800001234", "Demo", salt, hashed, timezone.now().timestamp()))
            call_command("import_local_accounts", str(source), stdout=io.StringIO())
            self.assertFalse(User.objects.filter(pk="u-old").exists())
            call_command("import_local_accounts", str(source), apply=True, stdout=io.StringIO())
            self.assertFalse(User.objects.filter(pk="u-1001").exists())
            self.assertTrue(User.objects.get(pk="u-old").password.startswith("codepulse_scrypt$"))
            browser = Browser()
            self.assertEqual(browser.login("olduser").status_code, 200)
            self.assertTrue(User.objects.get(pk="u-old").password.startswith("scrypt$"))
            call_command("import_local_accounts", str(source), apply=True, stdout=io.StringIO())
            self.assertEqual(User.objects.filter(pk="u-old").count(), 1)


@override_settings(**TEST_SETTINGS)
class HealthAndLimitKeyTests(TestCase):
    """2026-11-18 审计 L-4 / L-5：/health 指纹减信息与限流键的代理信任链。"""

    def test_health_hides_fingerprints_without_instance_id(self):
        from django.conf import settings
        with override_settings(INSTANCE_ID="probe-id"):
            anonymous = self.client.get("/health")
            data = anonymous.json()["data"]
            self.assertEqual(data["service"], "codepulse-auth")
            self.assertNotIn("storage", data)
            self.assertNotIn("mode", data)
            confirmed = self.client.get("/health", {"instance": "probe-id"})
            full = confirmed.json()["data"]
            self.assertEqual(full["instance"], "probe-id")
            self.assertIn("storage", full)
            wrong = self.client.get("/health", {"instance": "other"})
            self.assertNotIn("mode", wrong.json()["data"])
        with override_settings(INSTANCE_ID=""):
            # 未配置实例 ID（手动部署）时任何请求都只拿基础响应。
            bare = self.client.get("/health", {"instance": "anything"})
            self.assertNotIn("mode", bare.json()["data"])

    def test_limit_key_ignores_forwarded_for_from_untrusted_client(self):
        from .security import client_address
        request = SimpleNamespace(META={
            # 不能用 RFC 5737 文档段：ipaddress.is_private 把它们也算私有。
            "REMOTE_ADDR": "8.8.8.8",
            "HTTP_X_FORWARDED_FOR": "10.0.0.1",
        })
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            # 绕过 Caddy 直连：REMOTE_ADDR 是公网客户端，自带 XFF 不可信。
            self.assertEqual(client_address(request), "8.8.8.8")
            loopback = SimpleNamespace(META={
                "REMOTE_ADDR": "127.0.0.1",
                "HTTP_X_FORWARDED_FOR": "198.51.100.7, 10.0.0.1",
            })
            # 经受信代理：取最右一个值（Caddy 整头覆写后的语义）。
            self.assertEqual(client_address(loopback), "10.0.0.1")
            garbage = SimpleNamespace(META={
                "REMOTE_ADDR": "127.0.0.1",
                "HTTP_X_FORWARDED_FOR": "not-an-ip",
            })
            self.assertEqual(client_address(garbage), "127.0.0.1")


class ProfileTests(TestCase):
    setUp = AuthTests.setUp
    signed_in = AuthTests.signed_in

    def test_authenticated_profile_update_survives_reauthentication(self):
        from PIL import Image
        browser, credentials = self.signed_in()
        headers = {"HTTP_AUTHORIZATION": "Bearer " + credentials["access_token"]}
        upload = io.BytesIO()
        Image.effect_noise((400, 400), 100).convert("RGB").save(upload, "PNG")
        value = "data:image/png;base64," + base64.b64encode(upload.getvalue()).decode()
        self.assertGreater(len(value), 16384)
        response = browser.client.post("/v2/plugin/profile/update", {"username": "new_name", "avatar_url": value},
                                       content_type="application/json", **headers)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.assertEqual(data["uid"], self.user.pk)
        self.assertEqual(data["username"], "new_name")
        self.assertEqual(data["nickname"], "new_name")
        with Image.open(io.BytesIO(base64.b64decode(data["avatar_url"].split(",")[1]))) as image:
            self.assertEqual(image.size, (512, 512))
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar_url, data["avatar_url"])
        self.assertEqual(self.user.auth_version, 1)
        context = bootstrap(browser.client.get("/sso/authorize", {"state": browser.state}))
        self.assertEqual(context["account"]["nickname"], "new_name")
        for identifier in ["new_name", EMAIL]:
            fresh = Browser()
            self.assertEqual(fresh.login(identifier).status_code, 200)
            self.assertEqual(fresh.poll().status_code, 200)
        self.assertEqual(browser.client.get("/v2/plugin/profile", **headers).json()["data"], data)
        self.assertEqual(browser.client.post("/v2/plugin/profile/update", {"avatar_url": ""},
            content_type="application/json", **headers).json()["data"]["avatar_url"], "")

    def test_profile_rejects_unauthorized_invalid_images_and_cross_user_updates(self):
        browser, credentials = self.signed_in()
        headers = {"HTTP_AUTHORIZATION": "Bearer " + credentials["access_token"]}
        self.assertEqual(browser.client.get("/v2/plugin/profile").status_code, 401)
        original = tokens.account(self.user)
        for data in [{"uid": "another", "username": "new"}, {"username": "a"},
                     {"avatar_url": "https://example.com/avatar.png"},
                     {"avatar_url": "data:image/png;base64,ZmFrZQ=="},
                     {"avatar_url": None}, {"email": "new@example.com"}]:
            response = browser.client.post("/v2/plugin/profile/update", data, content_type="application/json", **headers)
            self.assertEqual(response.status_code, 400, response.content)
        self.user.refresh_from_db()
        self.assertEqual(tokens.account(self.user), original)
        tokens.revoke(credentials["refresh_token"])
        self.assertEqual(browser.client.post("/v2/plugin/profile/update", {"username": "renamed"},
            content_type="application/json", **headers).status_code, 401)

    def test_duplicate_username_does_not_partially_change_avatar(self):
        browser, credentials = self.signed_in()
        User.objects.create_user(username="Existing", email="other@example.com", password=PASSWORD)
        response = browser.client.post("/v2/plugin/profile/update", {"username": "existing", "avatar_url": ""},
            content_type="application/json", HTTP_AUTHORIZATION="Bearer " + credentials["access_token"])
        self.assertEqual(response.status_code, 409)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "pulseuser")
        self.assertEqual(self.user.avatar_url, "")


@override_settings(**TEST_SETTINGS)
class PostgreSQLConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row locks require a real PostgreSQL database")
        self.user = User.objects.create_user(username="pulseuser", email=EMAIL, nickname="Pulse", password=PASSWORD)

    def parallel(self, function):
        barrier = Barrier(2)

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return function()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(lambda _: worker(), range(2)))

    def test_concurrent_refresh_is_single_use_and_replay_invalidates_family(self):
        from django.db import transaction
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=self.user.pk)
            _, payload = tokens._issue(user)

        def refresh():
            try:
                tokens.rotate(payload["refresh_token"])
                return 200
            except AuthError as exc:
                return exc.status
        self.assertEqual(sorted(self.parallel(refresh)), [200, 401])
        self.assertFalse(Grant.objects.filter(revoked=False).exists())

    def test_concurrent_rate_reservations_do_not_exceed_limit(self):
        def reserve():
            try:
                rate_limit("test", "same", 1, 60)
                return 200
            except AuthError as exc:
                return exc.status
        self.assertEqual(sorted(self.parallel(reserve)), [200, 429])
        self.assertEqual(RateBucket.objects.get().count, 1)

    def test_concurrent_poll_returns_same_grant(self):
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        Ticket.objects.create(digest=digest(state), proof_digest=digest(verifier), user=self.user,
            version=self.user.auth_version, expires=timezone.now() + timedelta(seconds=300))
        responses = self.parallel(lambda: tokens.poll(state, verifier))
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(Grant.objects.count(), 1)
