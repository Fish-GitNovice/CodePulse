"""参考认证服务端：把 §4 的端点在本机实现出来，让整条链路能真的跑。

为什么要自带一个服务端：这套方案的客户端有一半行为（未完成业务码、轮询幂等、
刷新轮换、登出吊销、切企业）**只有对着真实对端才能验证**。只写客户端再拿 mock
打桩，测到的是桩的假设，不是协议。

实现约束：

* 只用标准库（``http.server``），不引入 Web 框架——这是开发/自测用的服务端，
  不该让产品的依赖表为它变重。
* 默认只绑 ``127.0.0.1``。注册账号以 scrypt 哈希保存在 SQLite，令牌存在内存里，
  重启后账号保留、令牌失效。注册只需用户名、邮箱和密码。
* 演示账号须显式启用；跳过密码的授权入口只供进程内测试，CLI 不开放。
* 授权页刻意做成一个**真的网页**：登录的本质是「浏览器里完成、服务端置位、桌面端
  轮询取回」，中间这步不能省成客户端直接调接口，否则整套设计就没有意义了。

启动::

    python -m codepulse.account.server --port 8765 --write-config

``--write-config`` 会把 ``<CODEPULSE_HOME>/account/auth.json`` 指向这个端点，
桌面端下次启动就用它。
"""

from __future__ import annotations

from contextlib import contextmanager
import argparse
import ipaddress
import json
import hashlib
import hmac
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie, CookieError
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .web_accounts import AccountDirectory, BrowserAuth, WebAuthError

CODE_OK = 0
CODE_TOKEN_PENDING = 11217
CODE_ACCOUNT_PENDING = 12151
CODE_IP_LIMIT = 10081
STATE_TTL_SECONDS = 300.0
SESSION_SCOPE = "openid profile offline_access email"
# 客户端在 auth/state 里提交的 PKCE challenge 形态：sha256 的 64 位小写十六进制。
_CHALLENGE_PATTERN = re.compile(r"[0-9a-f]{64}")


# ── 演示身份 ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Identity:
    uid: str
    nickname: str
    phone: str = ""
    account_type: str = "personal"
    enterprise_id: str = ""
    enterprise_name: str = ""
    department: str = ""
    email: str = ""

    def payload(self, *, plugin_enabled: bool = True) -> dict:
        return {"uid": self.uid, "nickname": self.nickname, "phone": self.phone, "email": self.email,
                "account_type": self.account_type, "enterprise_id": self.enterprise_id,
                "enterprise_name": self.enterprise_name,
                "department_full_name": self.department,
                "plugin_enabled": plugin_enabled, "idp": "local-sso"}


DEMO_PERSONAL = Identity(uid="u-1001", nickname="演示账号", phone="13800001234")
DEMO_ENTERPRISE = Identity(uid="u-1001", nickname="演示账号（示例科技）", phone="13800001234",
                           account_type="enterprise", enterprise_id="ent-42",
                           enterprise_name="示例科技", department="研发 / 平台组")
DEMO_GUEST = Identity(uid="u-2002", nickname="王小明", phone="13900004321")


# ── 服务端状态 ──────────────────────────────────────────────────────────
@dataclass
class _State:
    created: float
    # PKCE 证明摘要：申请票据时客户端提交的 sha256(verifier)。轮询令牌时
    # 必须带着原 verifier 重算出同一个摘要才放行——只看得到 state 的第三方
    # （浏览器历史里的授权页 URL、能读屏幕的本地进程）换不走令牌。与生产
    # Django 版 tokens.poll 的 proof_digest 校验同一语义。
    challenge: str = ""
    identity: Identity | None = None
    auth: dict | None = None
    polls: int = 0
    account_polls: int = 0


@dataclass
class _Grant:
    identity: Identity
    access_token: str
    refresh_token: str
    expires_at: float
    refresh_expires_at: float
    domain: str
    family: str = ""


@dataclass
class AuthServerState:
    """内存状态。``pending_polls`` 让测试能稳定地观察到「轮询到一半」的阶段。"""

    expires_in: int = 31_525_357
    refresh_expires_in: int = 31_525_357
    # 让测试能稳定地观察到两个「未完成」阶段：票据已兑现但还没发令牌、令牌已有
    # 但账号上下文还没就绪。生产对端不会因为这个参数而变成另一种实现。
    pending_polls: int = 0
    account_pending_polls: int = 0
    states: dict[str, _State] = field(default_factory=dict)
    grants: dict[str, _Grant] = field(default_factory=dict)
    retired_refresh: dict[str, str] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)

    # ── 票据 ────────────────────────────────────────────────────────────
    def new_state(self, challenge: str = "") -> str:
        state = secrets.token_urlsafe(18)
        with self.lock:
            self._expire()
            self.states[state] = _State(created=time.time(), challenge=challenge)
        return state

    def _expire(self) -> None:
        now = time.time()
        for key, item in list(self.states.items()):
            if now - item.created > STATE_TTL_SECONDS:
                self.states.pop(key, None)

    def approve(self, state: str, identity: Identity) -> bool:
        with self.lock:
            entry = self.states.get(state)
            if entry is None or time.time() - entry.created > STATE_TTL_SECONDS:
                return False
            if entry.identity is not None:
                return entry.identity == identity
            entry.identity = identity
            return True

    def state_of(self, state: str) -> _State | None:
        with self.lock:
            self._expire()
            return self.states.get(state)

    # ── 令牌 ────────────────────────────────────────────────────────────
    def issue(self, identity: Identity, domain: str, *, family: str = "") -> dict:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        family_id = family or secrets.token_urlsafe(16)
        now = time.time()
        grant = _Grant(identity=identity, access_token=access, refresh_token=refresh,
                       expires_at=now + self.expires_in,
                       refresh_expires_at=now + self.refresh_expires_in, domain=domain,
                       family=family_id)
        with self.lock:
            expired = [k for k, g in self.grants.items() if now >= g.refresh_expires_at]
            for k in expired:
                self.grants.pop(k, None)
            self.grants[access] = grant
            self.grants[refresh] = grant
        return {
            "access_token": access, "refresh_token": refresh,
            "expires_in": self.expires_in, "refresh_expires_in": self.refresh_expires_in,
            "token_type": "Bearer", "session_state": secrets.token_hex(8),
            "scope": SESSION_SCOPE, "domain": domain,
        }

    def grant_for(self, token: str) -> _Grant | None:
        with self.lock:
            grant = self.grants.get(token)
            if grant is None:
                return None
            if time.time() >= grant.expires_at:
                return None
            return grant

    def revoke(self, token: str) -> bool:
        with self.lock:
            grant = self.grants.pop(token, None)
            if grant is None:
                return False
            self.grants.pop(grant.access_token, None)
            self.grants.pop(grant.refresh_token, None)
        return True

    def rotate(self, refresh_token: str) -> dict | None:
        """刷新即轮换：旧的一对立即失效；重放已轮换的旧刷新令牌时吊销整族。"""
        with self.lock:
            replayed_family = self.retired_refresh.get(refresh_token)
            if replayed_family:
                for k, g in list(self.grants.items()):
                    if g.family == replayed_family:
                        self.grants.pop(k, None)
                return None
            grant = self.grants.get(refresh_token)
            if grant is None or time.time() >= grant.refresh_expires_at:
                return None
            if refresh_token != grant.refresh_token:
                return None
            self.grants.pop(grant.access_token, None)
            self.grants.pop(grant.refresh_token, None)
            if len(self.retired_refresh) >= 2048:
                self.retired_refresh.clear()
            self.retired_refresh[refresh_token] = grant.family
        return self.issue(grant.identity, grant.domain, family=grant.family)


# ── 授权页 ──────────────────────────────────────────────────────────────
WEB_ROOT = Path(__file__).with_name("web")
FONT_ROOT = Path(__file__).parent.parent / "assets" / "fonts"
WEB_ASSETS = {
    "auth.css": (WEB_ROOT / "auth.css", "text/css; charset=utf-8"),
    "auth.js": (WEB_ROOT / "auth.js", "text/javascript; charset=utf-8"),
    "auth-effects.js": (WEB_ROOT / "auth-effects.js", "text/javascript; charset=utf-8"),
    "auth-integration.css": (WEB_ROOT / "auth-integration.css", "text/css; charset=utf-8"),
    "utilities.css": (WEB_ROOT / "utilities.css", "text/css; charset=utf-8"),
    "fonts.css": (WEB_ROOT / "fonts.css", "text/css; charset=utf-8"),
    "font-medium.ttf": (FONT_ROOT / "ResourceHanRoundedCN-Medium.ttf", "font/ttf"),
    "font-bold.ttf": (FONT_ROOT / "ResourceHanRoundedCN-Bold.ttf", "font/ttf"),
    "google-sans-code.ttf": (FONT_ROOT / "GoogleSansCode-Variable.ttf", "font/ttf"),
}
WEB_ASSETS.update({f"fonts/{path.name}": (path, "font/woff2" if path.suffix == ".woff2" else "font/ttf")
                   for path in (WEB_ROOT / "fonts").glob("*") if path.suffix in {".woff2", ".ttf"}})


def _authorize_page(config: dict) -> bytes:
    bootstrap = json.dumps(config, ensure_ascii=False).replace("<", "\\u003c").replace(
        ">", "\\u003e").replace("&", "\\u0026")
    return (WEB_ROOT / "authorize.html").read_text(encoding="utf-8").replace(
        "__AUTH_CONFIG__", bootstrap).encode("utf-8")


DEMO_IDENTITIES = {"personal": DEMO_PERSONAL, "enterprise": DEMO_ENTERPRISE, "guest": DEMO_GUEST}


# ── HTTP 层 ─────────────────────────────────────────────────────────────
class _Handler(BaseHTTPRequestHandler):
    server_version = "CodePulseAuth/2.0"
    protocol_version = "HTTP/1.1"

    def handle(self):
        self.connection.settimeout(30)
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            # 关页、刷新或中断字体下载是正常断开，不输出整段服务异常。
            self.close_connection = True

    # ── 工具 ────────────────────────────────────────────────────────────
    @property
    def state(self) -> AuthServerState:
        return self.server.auth_state          # type: ignore[attr-defined]

    @property
    def prefix(self) -> str:
        return self.server.prefix              # type: ignore[attr-defined]

    def log_message(self, fmt, *args):         # 安静：这是本地开发服务
        if self.server.verbose:                # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def _send(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                         "style-src 'self'; font-src 'self'; img-src 'self' data:; "
                         "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if getattr(self, "_cookie", ""):
            self.send_header("Set-Cookie", self._cookie)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, status: int = 200) -> None:
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def _html(self, body: bytes, status: int = 200) -> None:
        self._send(body, "text/html; charset=utf-8", status)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            self.close_connection = True
            raise WebAuthError("请求格式不正确。") from exc
        if length < 0 or length > 16_384:
            self.close_connection = True
            raise WebAuthError("请求内容过大。", status=413)
        if not length:
            return {}
        raw = self.rfile.read(length)
        content_type = (self.headers.get("Content-Type") or "").lower()
        try:
            if "application/json" in content_type:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            parsed = parse_qs(raw.decode("utf-8"))
            return {key: values[0] for key, values in parsed.items() if values}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _bearer(self) -> str:
        header = self.headers.get("Authorization") or ""
        return header[7:].strip() if header.lower().startswith("bearer ") else ""

    def _domain(self) -> str:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host or "127.0.0.1"

    def _check_host(self):
        # 本机服务不能被任意域名当作同源后端（包括 DNS 重绑定）。
        if (self.headers.get("Host") or "").lower() in self.server.allowed_hosts:
            return True
        self.close_connection = True
        self._json({"code": 403, "msg": "登录服务地址无效。", "data": {}}, status=403)
        return False

    @contextmanager
    def _track_request(self):
        lock = getattr(self.server, "_request_lock", None)
        if lock is None:
            yield True
            return
        with lock:
            if getattr(self.server, "_stopping", False):
                self.close_connection = True
                yield False
                return
            self.server._active_requests += 1
        try:
            yield True
        finally:
            with lock:
                self.server._active_requests -= 1
                if self.server._active_requests <= 0:
                    lock.notify_all()

    # ── 路由 ────────────────────────────────────────────────────────────
    def do_GET(self):                       # noqa: N802 (http.server 的约定)
        self._cookie = ""
        if not self._check_host():
            return
        with self._track_request() as active:
            if not active:
                return self._json({"code": 503, "msg": "服务正在关闭。", "data": {}}, status=503)
            url = urlsplit(self.path)
            path, query = url.path, parse_qs(url.query)
            if path in {"/", "/health"}:
                return self._json({"code": CODE_OK, "msg": "ok",
                                   "data": {"service": "codepulse-auth",
                                            "prefix": self.prefix,
                                            "states": len(self.state.states)}})
            if path == "/sso/authorize":
                return self._authorize(query)
            if path.startswith("/sso/assets/"):
                asset = WEB_ASSETS.get(path.removeprefix("/sso/assets/"))
                if asset:
                    return self._send(asset[0].read_bytes(), asset[1])
            if path == f"{self.prefix}/auth/token":
                return self._token(query)
            if path == f"{self.prefix}/login/account":
                return self._account(query)
            if path == f"{self.prefix}/accounts":
                return self._accounts()
            return self._json({"code": 404, "msg": f"没有这个接口：{path}", "data": {}}, status=404)

    def do_POST(self):                      # noqa: N802
        self._cookie = ""
        if not self._check_host():
            return
        with self._track_request() as active:
            if not active:
                return self._json({"code": 503, "msg": "服务正在关闭。", "data": {}}, status=503)
            try:
                return self._route_post()
            except WebAuthError as exc:
                return self._json({"code": exc.status, "msg": str(exc), "data": {
                    "field": exc.field, "retry_after": exc.retry_after,
                    "expired": getattr(exc, "expired", False)}}, status=exc.status)

    def _route_post(self):
        url = urlsplit(self.path)
        path, query = url.path, parse_qs(url.query)
        if path.startswith("/sso/api/"):
            return self._browser_api(path.removeprefix("/sso/api/"))
        if path == "/sso/authorize":
            return self._approve()
        if path == f"{self.prefix}/auth/state":
            # HTTP/1.1 复用连接：即使只用追踪元数据，也必须消费 JSON 请求体。
            # body 只在这里读一次并传下去——read 之后 rfile 已到 EOF，再读就
            # 会阻塞到超时。
            return self._new_state(query, self._body())
        if path == f"{self.prefix}/auth/token/refresh":
            return self._refresh()
        if path == f"{self.prefix}/auth/logout":
            return self._logout()
        if path == f"{self.prefix}/login/enterprise" or path.startswith(f"{self.prefix}/login/enterprise/"):
            enterprise_id = path[len(f"{self.prefix}/login/enterprise"):].strip("/")
            return self._switch(enterprise_id)
        self._body()
        return self._json({"code": 404, "msg": f"没有这个接口：{path}", "data": {}}, status=404)

    # ── 端点实现 ────────────────────────────────────────────────────────
    def _new_state(self, query: dict, body: dict | None = None) -> None:
        platform = (query.get("platform") or [""])[0]
        raw_challenge = str((body or {}).get("client_challenge") or "")
        # 只收客户端声明的形态（sha256 的 64 位小写十六进制）；缺了或形态不对
        # 都存空值——令牌阶段 fail-closed，让这台参考服务端与生产对齐。
        challenge = raw_challenge if _CHALLENGE_PATTERN.fullmatch(raw_challenge) else ""
        state = self.state.new_state(challenge)
        base = f"http://{self.headers.get('Host') or '127.0.0.1'}"
        auth_url = f"{base}/sso/authorize?state={state}"
        self._json({"code": CODE_OK, "msg": "ok",
                    "data": {"state": state, "auth_url": auth_url, "platform": platform,
                             "expires_in": int(STATE_TTL_SECONDS)}})

    def _authorize(self, query: dict) -> None:
        state = (query.get("state") or [""])[0]
        entry = self.state.state_of(state)
        if entry is not None and self.server.allow_test_auth and (query.get("auto") or [""])[0] == "1":
            self.state.approve(state, DEMO_PERSONAL)
        token, session = self.server.browser_auth.open_session(self._browser_cookie())
        self._cookie = self._session_cookie(token, session)
        identities = self._browser_identities(session.uid)
        desktop_pending = bool(entry and entry.identity and session.uid and session.uid != entry.identity.uid)
        can_continue = bool(identities and entry is not None and entry.identity is None
                            and session.desktop_handoff_until > time.time())
        config = {"state": state, "csrf": session.csrf,
                  "remember": session.remember,
                  "status": "expired" if entry is None else "approved" if entry.identity else "waiting",
                  "expires_in": max(0, math.ceil(STATE_TTL_SECONDS - (time.time() - entry.created))) if entry else 0,
                  "identities": [self._web_identity(item) for item in identities],
                  "account": self._web_identity(identities[0] if desktop_pending and identities else entry.identity) if entry and entry.identity else None,
                  "desktop_pending": desktop_pending,
                  "can_continue": can_continue}
        return self._html(_authorize_page(config), status=200 if entry else 400)

    def _approve(self) -> None:
        form = self._body()
        if not self.server.allow_test_auth:
            raise WebAuthError("请在登录页面完成账号验证。", status=403)
        state = str(form.get("state") or "")
        key = str(form.get("identity") or "personal")
        identity = DEMO_IDENTITIES.get(key)
        if identity is None:
            raise WebAuthError("登录身份无效。")
        if not self.state.approve(state, identity):
            raise WebAuthError("登录链接已失效，请重新登录。", status=410)
        self._html(_authorize_page({"state": state, "status": "approved", "account": self._web_identity(identity)}))

    def _browser_cookie(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
            return cookie["codepulse_sso"].value if "codepulse_sso" in cookie else ""
        except CookieError:
            return ""

    @staticmethod
    def _session_cookie(token, session):
        return f"codepulse_sso={token}; Path=/sso; HttpOnly; SameSite=Lax" + ("; Max-Age=3600" if session.remember else "")

    @staticmethod
    def _web_identity(identity):
        return {"key": identity.enterprise_id or "personal", "nickname": identity.nickname,
                "enterprise_name": identity.enterprise_name, "uid": identity.uid, "email": identity.email}

    def _browser_identities(self, uid):
        user = self.server.account_directory.by_uid(uid) if uid else None
        if user is None:
            return []
        if uid == DEMO_PERSONAL.uid:
            return [DEMO_PERSONAL, DEMO_ENTERPRISE]
        return [Identity(uid=user["uid"], nickname=user["nickname"], email=user["email"])]

    def _browser_api(self, action):
        if action not in {"register", "login", "browser-login", "authorize", "logout"}:
            self._body()
            raise WebAuthError("没有这个接口。", status=404)
        if "application/json" not in (self.headers.get("Content-Type") or "").lower():
            self._body()
            raise WebAuthError("请求格式不正确。", status=415)
        form = self._body()
        origin = self.headers.get("Origin")
        if ((origin and origin != f"http://{self.headers.get('Host')}")
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            raise WebAuthError("请求来源无效，请从登录页面重试。", status=403)
        token = self._browser_cookie()
        auth = self.server.browser_auth
        session = auth.require_session(token, self.headers.get("X-CSRF-Token") or "")
        if action == "logout":
            auth.logout(token)
            self._cookie = "codepulse_sso=; Path=/sso; HttpOnly; SameSite=Lax; Max-Age=0"
            return self._json({"code": 0, "msg": "ok", "data": {}})
        state = str(form.get("state") or "")
        if action == "browser-login":
            user = auth.login(session, str(form.get("username") or "").strip(),
                              str(form.get("password") or ""), self.client_address[0])
            token = auth.rotate_session(token, session)
            session.remember = form.get("remember", True) is True
            session.desktop_handoff_until = time.time() + 120
            self._cookie = self._session_cookie(token, session)
            identity = self._browser_identities(user["uid"])[0]
            return self._json({"code": 0, "msg": "ok", "data": {
                "approved": True, "desktop_pending": True,
                "account": self._web_identity(identity), "csrf": session.csrf}})
        entry = self.state.state_of(state)
        if entry is None:
            error = WebAuthError("登录链接已失效，请回到 CodePulse 重新登录。", status=410)
            error.expired = True
            raise error
        if entry.identity is not None and action != "register":
            if action in {"login", "authorize"} and entry.identity.uid == session.uid:
                return self._json({"code": 0, "msg": "ok", "data": {
                    "approved": True, "account": self._web_identity(entry.identity), "csrf": session.csrf}})
            raise WebAuthError("此登录链接已完成授权，请在客户端重新发起登录。", status=409)
        if action == "register":
            user = auth.register(token, str(form.get("email") or "").strip(),
                                 str(form.get("password") or ""), username=str(form.get("username") or ""),
                                 address=self.client_address[0])
            result = {"username": user["username"]}
        else:
            if action == "login":
                auth.login(session, str(form.get("username") or "").strip(),
                           str(form.get("password") or ""), self.client_address[0])
                token = auth.rotate_session(token, session)
                session.desktop_handoff_until = 0.0
            if action in {"login"}:
                session.remember = form.get("remember", True) is True
                self._cookie = self._session_cookie(token, session)
            identities = self._browser_identities(session.uid)
            if not identities:
                raise WebAuthError("请先登录账号。", status=401)
            if action in {"login"} and len(identities) > 1:
                result = {"approved": False, "identities": [self._web_identity(item) for item in identities]}
            else:
                selected = (str(form.get("identity_key") or "") if action == "authorize"
                            else self._web_identity(identities[0])["key"])
                identity = next((item for item in identities if self._web_identity(item)["key"] == selected), None)
                if identity is None:
                    raise WebAuthError("无法使用这个登录身份。", status=403)
                if not self.state.approve(state, identity):
                    raise WebAuthError("登录链接已失效或已被使用，请重新登录。", status=410)
                session.desktop_handoff_until = 0.0
                result = {"approved": True, "account": self._web_identity(identity)}
            result["csrf"] = session.csrf
        self._json({"code": 0, "msg": "ok", "data": result})

    def _token(self, query: dict) -> None:
        state = (query.get("state") or [""])[0]
        verifier = (self.headers.get("X-Login-Verifier") or "").strip()
        with self.state.lock:
            entry = self.state.state_of(state)
            if entry is None:
                return self._json({"code": 41001, "msg": "登录票据无效或已过期", "data": {}})
            # PKCE 证明校验（与生产对齐）：票据申请时记录的 challenge 必须能被
            # 本次轮询携带的 verifier 重算出来。缺头、超长或摘要不一致都拒绝——
            # 否则任何读得到 state 的本机组件（浏览器历史、同用户进程）都能在
            # 授权页等待期间把令牌换走。
            if (not verifier or len(verifier) > 128 or not entry.challenge
                    or not hmac.compare_digest(entry.challenge,
                                               hashlib.sha256(verifier.encode()).hexdigest())):
                return self._json({"code": 403, "msg": "登录客户端证明无效，请重新登录。", "data": {}}, status=403)
            if entry.identity is None:
                return self._json({"code": CODE_TOKEN_PENDING, "msg": "等待浏览器授权", "data": {}})
            entry.polls += 1
            if entry.polls <= self.state.pending_polls:
                return self._json({"code": CODE_TOKEN_PENDING, "msg": "正在签发令牌", "data": {}})
            if entry.auth is None:
                entry.auth = self.state.issue(entry.identity, self._domain())
            # 幂等：重复轮询拿到同一份令牌，不重复签发。
            self._json({"code": CODE_OK, "msg": "ok", "data": dict(entry.auth)})

    def _account(self, query: dict) -> None:
        grant = self.state.grant_for(self._bearer())
        if grant is None:
            return self._json({"code": 401, "msg": "令牌无效或已过期", "data": {}}, status=401)
        if not query.get("state"):
            return self._json({"code": CODE_ACCOUNT_PENDING, "msg": "缺少登录票据", "data": {}})
        state = (query.get("state") or [""])[0]
        entry = self.state.state_of(state)
        if (entry is None or entry.identity is None or entry.auth is None
                or entry.auth.get("access_token") != grant.access_token):
            return self._json({"code": CODE_ACCOUNT_PENDING, "msg": "账号上下文未就绪", "data": {}})
        entry.account_polls += 1
        if entry.account_polls <= self.state.account_pending_polls:
            return self._json({"code": CODE_ACCOUNT_PENDING, "msg": "正在准备账号上下文", "data": {}})
        self._json({"code": CODE_OK, "msg": "ok", "data": entry.identity.payload()})

    def _accounts(self) -> None:
        grant = self.state.grant_for(self._bearer())
        if grant is None:
            return self._json({"code": 401, "msg": "令牌无效或已过期", "data": {}}, status=401)
        identities = ([DEMO_PERSONAL, DEMO_ENTERPRISE] if grant.identity.uid == DEMO_PERSONAL.uid
                      else [grant.identity])
        payload = [item.payload(plugin_enabled=True) for item in identities]
        self._json({"code": CODE_OK, "msg": "ok", "data": {"accounts": payload}})

    def _refresh(self) -> None:
        self._body()
        token = self.headers.get("X-Refresh-Token") or ""
        rotated = self.state.rotate(token)
        if rotated is None:
            return self._json({"code": 401, "msg": "刷新令牌无效或已过期", "data": {}}, status=401)
        self._json({"code": CODE_OK, "msg": "ok", "data": rotated})

    def _logout(self) -> None:
        self._body()
        token = self.headers.get("X-Refresh-Token") or ""
        self.state.revoke(token)
        self._json({"code": CODE_OK, "msg": "ok", "data": {}})

    def _switch(self, enterprise_id: str) -> None:
        self._body()
        grant = self.state.grant_for(self._bearer())
        if grant is None:
            return self._json({"code": 401, "msg": "令牌无效或已过期", "data": {}}, status=401)
        if enterprise_id:
            target = next((item for item in (DEMO_PERSONAL, DEMO_ENTERPRISE)
                           if item.uid == grant.identity.uid and item.enterprise_id == enterprise_id), None)
            if target is None:
                return self._json({"code": 40404, "msg": "没有这个企业", "data": {}})
        else:
            target = DEMO_PERSONAL if grant.identity.uid == DEMO_PERSONAL.uid else grant.identity
        rotated = self.state.issue(target, grant.domain)
        self.state.revoke(grant.refresh_token)
        self._json({"code": CODE_OK, "msg": "ok", "data": rotated})


# ── 可嵌入的服务端 ──────────────────────────────────────────────────────
class AuthServer:
    """可在进程内启动的参考服务端（测试直接用它拿 ``base_url``）。"""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 0, prefix: str = "/v2/plugin",
                 verbose: bool = False, users_path=None,
                 allow_test_auth=False, demo_accounts=False, allow_remote: bool = False, **state_kwargs):
        bare_host = host.strip()
        if bare_host.startswith("[") and bare_host.endswith("]"):
            bare_host = bare_host[1:-1]
        try:
            ip_obj = ipaddress.ip_address(bare_host)
        except ValueError:
            ip_obj = None
        local = bare_host.lower() == "localhost" or (ip_obj is not None and ip_obj.is_loopback)
        if not local and (allow_test_auth or demo_accounts):
            raise ValueError("测试授权和演示账号只能绑定本机地址")
        if not local and not allow_remote:
            raise ValueError("参考认证服务端默认仅允许绑定本机回环地址；如确需监听非本机地址，请显式传入 allow_remote=True / --allow-remote")
        self.prefix = prefix.rstrip("/")
        self.state = AuthServerState(**state_kwargs)
        if ip_obj is not None and ip_obj.version == 6:
            import socket

            class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
                address_family = socket.AF_INET6

            self._httpd = _IPv6ThreadingHTTPServer((bare_host, port), _Handler)
        else:
            self._httpd = ThreadingHTTPServer((bare_host, port), _Handler)
        names = {f"[{bare_host.lower()}]" if (ip_obj is not None and ip_obj.version == 6) else bare_host.lower()}
        if local:
            names.update({"127.0.0.1", "localhost", "[::1]"})
        self._httpd.allowed_hosts = {f"{name}:{self.port}" for name in names}
        self._httpd.daemon_threads = True
        self._httpd.auth_state = self.state          # type: ignore[attr-defined]
        self._httpd.prefix = self.prefix             # type: ignore[attr-defined]
        self._httpd.verbose = verbose                # type: ignore[attr-defined]
        self._httpd.allow_test_auth = allow_test_auth
        self.directory = AccountDirectory(users_path)
        self.demo_passwords: dict[str, str] = {}
        if demo_accounts:
            # 演示账号密码随机生成并只打印一次：固定弱密码（曾用 123456）会让
            # 长期运行的本地服务端变成同机进程可枚举的入口。需要程序化登录
            # 演示账号（如测试）时从 server.demo_passwords 取，不走 stdout。
            for username, identity in (("admin", DEMO_PERSONAL), ("王小明", DEMO_GUEST)):
                if not self.directory.find(username):
                    password = secrets.token_urlsafe(16)
                    self.directory.create(username+"@example.test", password, username=username,
                                          nickname=identity.nickname, uid=identity.uid)
                    self.demo_passwords[username] = password
                    print(f"[demo] 演示账号 {username}（{username}@example.test）密码：{password}")
        self._httpd.account_directory = self.directory
        self._httpd.browser_auth = BrowserAuth(self.directory)
        self._httpd._request_lock = threading.Condition()  # type: ignore[attr-defined]
        self._httpd._active_requests = 0                   # type: ignore[attr-defined]
        self._httpd._stopping = False                      # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None
        self._stopped = False

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        host = self._httpd.server_address[0]
        return f"http://{host}:{self.port}"

    def start(self) -> "AuthServer":
        if self._stopped:
            raise RuntimeError("服务已关闭，请创建新的 AuthServer")
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="codepulse-auth-server", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        lock = getattr(self._httpd, "_request_lock", None)
        if lock is not None:
            with lock:
                self._httpd._stopping = True               # type: ignore[attr-defined]
        if self._thread is not None:
            self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if lock is not None:
            deadline = time.monotonic() + 5.0
            with lock:
                while self._httpd._active_requests > 0:    # type: ignore[attr-defined]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    lock.wait(timeout=remaining)
        self.directory.close()

    def __enter__(self) -> "AuthServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()


def write_client_config(base_url: str, *, config_dir=None, prefix: str = "/v2/plugin") -> Path:
    """把客户端配置指到这个服务端。"""
    from .. import userdirs

    directory = Path(config_dir) if config_dir is not None else userdirs.home() / "account"
    payload = {"id": "codepulse-desktop", "endpoint": base_url, "prefix": prefix,
               "platform": "codepulse-desktop", "auth_type": "cli-external-link"}
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "auth.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="CodePulse 参考认证服务端（本地开发用）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--prefix", default="/v2/plugin")
    parser.add_argument("--write-config", action="store_true",
                        help="把客户端 auth.json 指向本次启动的端点")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--users-db", type=Path, help="账号数据库路径，默认位于本机账号配置目录")
    parser.add_argument("--demo-accounts", action="store_true", help="仅供本机测试：创建 HTML 稿中的演示账号")
    parser.add_argument("--allow-remote", action="store_true", help="显式允许绑定非本机回环地址（不建议在不可信网络中使用）")
    args = parser.parse_args(argv)

    from .. import userdirs
    users_path = args.users_db or userdirs.home() / "account" / "server" / "users.sqlite3"
    server = AuthServer(host=args.host, port=args.port, prefix=args.prefix, verbose=args.verbose,
                        users_path=users_path, demo_accounts=args.demo_accounts, allow_remote=args.allow_remote)
    server.start()
    print(f"认证服务端已启动：{server.base_url}{server.prefix}")
    print(f"授权页示例：{server.base_url}/sso/authorize?state=<票据>")
    print(f"账号数据库：{users_path}")
    if args.write_config:
        print(f"已写入客户端配置：{write_client_config(server.base_url, prefix=server.prefix)}")
    print("Ctrl+C 退出（令牌只存在内存里，退出后需要重新登录）")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
