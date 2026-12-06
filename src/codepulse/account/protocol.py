"""外部浏览器 SSO 协议：申请票据 → 开浏览器 → 轮询换令牌 → 拉账号。

桌面端**不接触密码**。它做的只有四件事：向服务端要一张一次性票据（``state``）、
把服务端给的授权页交给系统浏览器、按秒轮询票据是否被兑现、拿到令牌后拉账号档案。
密码、验证码、扫码、企业 SSO 全在浏览器里完成——这也是这套方案最值得抄的地方：
客户端永远不持有长期密钥，被逆出来的价值只有「一个会过期的令牌」。

协议要点（与 ``docs/account-sso.md`` 逐条对应）：

| 步骤 | 请求 | 未完成时的业务码 |
|---|---|---|
| 申请票据 | ``POST {prefix}/auth/state?platform=…`` | — |
| 等令牌 | ``GET {prefix}/auth/token?state=…`` | ``11217`` |
| 等账号 | ``GET {prefix}/login/account?state=…`` | ``12151`` |
| 拉账号 | ``GET {prefix}/accounts`` | — |
| 续期 | ``POST {prefix}/auth/token/refresh`` | — |
| 登出 | ``POST {prefix}/auth/logout`` | — |
| 切号 | ``POST {prefix}/login/enterprise[/{id}]`` | — |

「未完成」必须用**专用业务码**而不是 404/204：轮询期里 HTTP 层是成功的，只是
业务上还没兑现。用 HTTP 状态表达会让「令牌还没好」和「服务挂了」混成同一类错误，
界面就只能给一句含糊的「登录失败」。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

import json
import hashlib
import math
import os
import secrets
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from .session import (
    AuthAccount, AuthSession, AuthTokens, BrowserOpenError, SignCanceled, SignError,
    SignIpLimitError, SignLicenseError, SignTimeout, UnauthorizedError, UnreachableError,
    LocalServiceUnavailableError, merge_accounts,
)

# ── 协议常量 ────────────────────────────────────────────────────────────
CODE_OK = 0
CODE_TOKEN_PENDING = 11217          # 票据还没被浏览器兑现
CODE_ACCOUNT_PENDING = 12151        # 令牌有了，账号上下文还没就绪
CODE_IP_LIMIT = 10081
LICENSE_CODES = frozenset({12005, 11212, 11216})

SIGN_IN_PENDING_TIMEOUT = 300.0     # 超过 5 分钟就放弃轮询
SIGN_IN_FETCH_INTERVAL = 1.0
MAX_ACCOUNT_AUTH_RETRIES = 1        # /login/account 的 401 重试次数
SWITCH_ACCOUNT_RETRY_TIMES = 1      # 切号遇 403 先刷新再重试的次数
HTTP_TIMEOUT = 20.0

# 登录步骤事件名。界面按这些名字点亮步骤，日志按这些名字检索，两边共用一套。
STEP_STATE_REQUEST = "state_request"
STEP_STATE_RECEIVED = "state_received"
STEP_BROWSER_OPEN = "browser_open"
STEP_POLLING_START = "polling_start"
STEP_TOKEN_RECEIVED = "token_received"
STEP_ACCOUNT_RECEIVED = "account_received"
STEP_COMPLETED = "completed"
STEP_FAILED = "failed"
STEP_POLL_RETRY = "poll_retry"
MAX_POLL_RETRIES = 3

CONFIG_NAME = "auth.json"
DEVICE_NAME = "device.json"


# ── 配置 ────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AuthConfig:
    """认证端点配置。

    端点、前缀、platform 全部**配置驱动**，代码里不写死域名：换环境（本地参考
    服务端 → 测试 → 生产）只改配置。硬编码域名的后果不是「连不上」而是「拿着
    A 环境的令牌打 B 环境」，那是排查起来最费时的一类故障。
    """

    id: str = "codepulse-desktop"
    endpoint: str = "http://127.0.0.1:8765"
    prefix: str = "/v2/plugin"
    platform: str = "codepulse-desktop"
    auth_type: str = "cli-external-link"
    interval: float = SIGN_IN_FETCH_INTERVAL
    timeout: float = SIGN_IN_PENDING_TIMEOUT
    _load_error: str = ""

    def validate(self) -> None:
        if self._load_error:
            raise SignError(self._load_error)
        try:
            parts = urlsplit(self.endpoint)
            valid_endpoint = (parts.scheme in {"http", "https"} and bool(parts.hostname)
                              and parts.username is None and parts.password is None
                              and not parts.query and not parts.fragment
                              and parts.path in {"", "/"})
            _ = parts.port
        except (TypeError, ValueError, AttributeError):
            valid_endpoint = False
        if not valid_endpoint:
            raise SignError("登录服务地址无效，请将 auth.json 的 endpoint 配置为 HTTP(S) 服务地址。")
        if parts.scheme != "https" and not is_loopback(parts.hostname or ""):
            raise SignError("非本机登录服务地址必须使用 HTTPS，避免明文传输认证凭据。")
        if not isinstance(self.prefix, str) or not self.prefix.startswith("/") or any(c in self.prefix for c in "?#"):
            raise SignError("登录接口前缀无效，请检查 auth.json 的 prefix。")
        for name in ("interval", "timeout"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise SignError(f"登录配置 {name} 必须是大于零的秒数。")

    @property
    def host(self) -> str:
        return urlsplit(self.endpoint).hostname or ""

    @property
    def origin(self) -> str:
        parts = urlsplit(self.endpoint)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    def url(self, path: str) -> str:
        return f"{self.origin}{self.prefix.rstrip('/')}/{path.lstrip('/')}"

    def to_dict(self) -> dict:
        return {"id": self.id, "endpoint": self.endpoint, "prefix": self.prefix,
                "platform": self.platform, "auth_type": self.auth_type,
                "interval": self.interval, "timeout": self.timeout}

    @classmethod
    def load(cls, config_dir=None, *, environ=None) -> "AuthConfig":
        """``<config>/account/auth.json`` 覆盖默认值；``CODEPULSE_AUTH_ENDPOINT``
        再覆盖端点。环境变量排最后是有意的：临时指向另一个服务端时不必改文件。"""
        environ = os.environ if environ is None else environ
        data: dict = {}
        load_error = ""
        if config_dir is not None:
            config_path = Path(config_dir) / CONFIG_NAME
            try:
                raw = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
                else:
                    load_error = f"登录配置必须是 JSON 对象：{config_path}"
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                load_error = f"无法读取登录配置，请检查文件内容和权限：{config_path}"
        allowed = {field: data[field] for field in
                   ("id", "endpoint", "prefix", "platform", "auth_type", "interval", "timeout") if field in data}
        config = replace(cls(), _load_error=load_error, **allowed)
        endpoint = str(environ.get("CODEPULSE_AUTH_ENDPOINT", "")).strip()
        if endpoint:
            config = replace(config, endpoint=endpoint)
        return config

    def save(self, config_dir) -> Path:
        path = Path(config_dir) / CONFIG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def load_device_nonce(config_dir) -> str:
    """稳定的设备标识。

    上游用的是浏览器指纹（visitorId），本项目只需要「同一台机器每次报同一个值」
    来让服务端做设备归因；用持久化的随机串即可，且不采集任何真实设备特征。
    """
    path = Path(config_dir) / DEVICE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        value = str(data.get("device_nonce", ""))
        if value:
            return value
    except (OSError, ValueError, AttributeError):
        pass
    value = uuid.uuid4().hex
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"device_nonce": value}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return value


def align_auth_url(auth_url: str, endpoint: str) -> str:
    """把授权页的主机名对齐到当前端点。

    场景是「端点切到测试环境，但服务端下发的 authUrl 仍指向生产域名」——不改会
    出现「在 A 站点授权、往 B 站点换令牌」的错配，表现为永远等不到令牌。只换
    主机名，路径与 query（含 state）原样保留。
    """
    try:
        target = urlsplit(auth_url)
        current = urlsplit(endpoint)
        if not target.hostname or not current.hostname or target.scheme not in {"http", "https"}:
            return auth_url
        if (target.scheme, target.netloc) == (current.scheme, current.netloc):
            return auth_url
        return urlunsplit((current.scheme, current.netloc, target.path, target.query, target.fragment))
    except ValueError:
        return auth_url


# ── 服务端错误 ──────────────────────────────────────────────────────────
class ServiceError(SignError):
    """一次调用拿到了非 0 业务码或非 2xx 状态。"""

    def __init__(self, message: str, *, code: int | None = None, status: int = 0):
        super().__init__(message, code=code)
        self.status = status


def _license_guard(code: int, message: str) -> None:
    if code == CODE_IP_LIMIT:
        raise SignIpLimitError(message or "当前网络登录过于频繁，请稍后再试", code=code)
    if code in LICENSE_CODES:
        raise SignLicenseError(message or "账号许可不可用", code=code)


def classify_failed_step(exc: BaseException, *, browser_opened: bool) -> tuple[str, str]:
    """异常 → (error_kind, failed_step)。

    超时且浏览器从未打开时重新归类为「浏览器没打开」：这两种情况用户要做的事情
    完全不同（一个去检查浏览器，一个去检查网络/账号），报成同一句「登录超时」
    等于把排查成本丢给用户。
    """
    if isinstance(exc, SignCanceled):
        return "canceled", "polling"
    if isinstance(exc, SignTimeout):
        return ("open_failed", "browser_open") if not browser_opened else ("timeout", "polling")
    if isinstance(exc, BrowserOpenError):
        return "open_failed", "browser_open"
    if isinstance(exc, LocalServiceUnavailableError):
        return "local_service", "polling"
    if isinstance(exc, UnreachableError):
        return "network", "polling"
    if isinstance(exc, SignIpLimitError):
        return "ip_limit", "polling"
    if isinstance(exc, SignLicenseError):
        return "license", "polling"
    if isinstance(exc, UnauthorizedError):
        return "unauthorized", "polling"
    return f"unknown/{type(exc).__name__}", "unknown"


ERROR_TEXT = {
    "local_service": "无法连接本地登录服务，请启动服务或检查登录服务地址。",
    "network": "连不上登录服务，请检查网络或稍后再试。",
    "timeout": "等待授权超时，请重新登录。",
    "open_failed": "没能打开浏览器，可以复制登录链接手动打开。",
    "canceled": "登录已取消。",
    "ip_limit": "当前网络登录过于频繁，请稍后再试。",
    "license": "该账号当前不可用。",
    "unauthorized": "授权已失效，请重新登录。",
}


def error_text(kind: str, exc: BaseException | None = None) -> str:
    """错误分类 → 给用户看的一句话。服务端给了 msg 就用它的。"""
    if kind in {"server", "local_service"} and exc is not None and str(exc):
        return str(exc)
    return ERROR_TEXT.get(kind) or (str(exc) if exc is not None and str(exc) else "登录失败，请重试。")


# ── Provider ────────────────────────────────────────────────────────────
def is_loopback(host: str) -> bool:
    """端点是不是本机。本机请求必须**绕开**系统代理。

    这不是洁癖：装了公司代理的机器上，``127.0.0.1`` 也会被塞进代理，表现出来是
    「本地参考服务端明明起着，客户端却收到 502」。所以回环地址一律
    ``trust_env=False``。
    """
    host = (host or "").strip().lower()
    if host in {"localhost", "::1"} or host.endswith(".localhost"):
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def build_client(config: AuthConfig) -> httpx.Client:
    import httpx
    # 不跟随重定向：httpx 跨源重定向只剥 Authorization/Cookie，X-Refresh-Token、
    # X-Login-Verifier 这类自定义认证头会原样转发到重定向目标（2026-11-18 审计
    # M-4）。协议全程是 JSON API——收到 3xx 无法解析成 JSON，本来就当失败处理，
    # 关闭跟随只是把这条基线与仓库其余外呼（public_http / http_redirects）对齐。
    return httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=False,
                        trust_env=not is_loopback(config.host))


class ExternalLinkAuthProvider:
    """协议客户端。同步实现 —— 由调用方放进后台线程，绝不跑在 UI 线程上。"""

    def __init__(self, config: AuthConfig | None = None, *, client: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time,
                 opener: Callable[[str], bool] | None = None):
        self.config = config or AuthConfig.load()
        self._client = client
        self._clock = clock
        self._opener = opener
        self.auth_url = ""
        self.browser_opened = False
        self.device_nonce = ""
        self._login_verifier = ""

    # ── 基础设施 ────────────────────────────────────────────────────────
    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = build_client(self.config)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _headers(self, *, bearer: str = "", refresh_token: str = "",
                 suppress_identity: bool = False, **extra) -> dict:
        """登录阶段的身份头：全部显式关闭。

        带着旧会话的 Bearer 去申请新票据，会让服务端把新票据绑到旧身份上——用户
        看到的是「换个号登录，结果还是原来那个人」。
        """
        headers = {"Accept": "application/json"}
        if suppress_identity:
            for name in ("X-No-User-Id", "X-No-Enterprise-Id",
                         "X-No-Department-Info"):
                headers[name] = "true"
            if not bearer:
                headers["X-No-Authorization"] = "true"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if refresh_token:
            headers["X-Refresh-Token"] = refresh_token
            headers["X-Auth-Refresh-Source"] = "plugin"
        if self.config.host:
            headers["X-Domain"] = self.config.host
        headers["X-Custom-Channel-Id"] = "unknown"
        if self.device_nonce:
            headers["X-Device-Nonce"] = self.device_nonce
        headers.update({key: value for key, value in extra.items() if value})
        return headers

    def _call(self, method: str, path: str, *, params: dict | None = None,
              json_body: dict | None = None, headers: dict | None = None) -> tuple[int, str, dict]:
        """发一次请求，返回 ``(code, msg, data)``。HTTP 层错误统一翻译成异常。"""
        import httpx
        self.config.validate()
        try:
            response = self.client.request(method, self.config.url(path), params=params,
                                           json=json_body, headers=headers)
        except httpx.TimeoutException as exc:
            raise UnreachableError(f"登录服务响应超时：{exc}") from exc
        except httpx.ConnectError as exc:
            if is_loopback(self.config.host):
                raise LocalServiceUnavailableError(
                    f"无法连接本地登录服务（{self.config.origin}），请启动服务或检查登录服务地址。"
                ) from exc
            raise UnreachableError(f"连不上登录服务（{self.config.origin}）：{exc}") from exc
        except httpx.HTTPError as exc:
            raise UnreachableError(f"连不上登录服务（{self.config.origin}）：{exc}") from exc
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise ServiceError(f"登录服务返回了无法解析的响应（HTTP {response.status_code}）",
                               status=response.status_code)
        try:
            code = int(payload.get("code", CODE_OK) or 0)
        except (TypeError, ValueError) as exc:
            raise ServiceError("登录服务返回了无效的状态码", status=response.status_code) from exc
        message = str(payload.get("msg") or payload.get("message") or "")
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        if response.status_code >= 400:
            _license_guard(code, message)
            raise ServiceError(message or f"登录服务返回 HTTP {response.status_code}",
                               code=code or response.status_code, status=response.status_code)
        return code, message, data

    def _sleep(self, seconds: float, cancel: threading.Event | None) -> None:
        if cancel is not None:
            if cancel.wait(seconds):
                raise SignCanceled("登录已取消")
        else:
            time.sleep(seconds)

    def _poll_call(self, path: str, *, deadline: float, cancel=None, on_retry=None, **kwargs):
        """只重试幂等轮询；申请票据、刷新、切号等写请求不自动重放。"""
        for attempt in range(MAX_POLL_RETRIES + 1):
            if cancel is not None and cancel.is_set():
                raise SignCanceled("登录已取消")
            if time.monotonic() >= deadline:
                raise SignTimeout("等待登录授权超时，请重新登录")
            try:
                return self._call("GET", path, **kwargs)
            except (UnreachableError, ServiceError) as exc:
                retryable = isinstance(exc, UnreachableError) or exc.status in {429, 500, 502, 503, 504}
                if not retryable or attempt == MAX_POLL_RETRIES:
                    raise
                if on_retry is not None:
                    on_retry(attempt + 1)
                self._sleep(min(0.5 * 2 ** attempt, max(0, deadline - time.monotonic())), cancel)

    # ── 协议步骤 ────────────────────────────────────────────────────────
    def create_session(self, *, login_session_id: str = "") -> tuple[str, str]:
        """申请一次性票据，返回 ``(state, auth_url)``。"""
        self._login_verifier = secrets.token_urlsafe(48)
        code, message, data = self._call(
            "POST", "auth/state", params={"platform": self.config.platform},
            json_body={"login_session_id": login_session_id,
                       "client_challenge": hashlib.sha256(self._login_verifier.encode()).hexdigest()},
            headers=self._headers(suppress_identity=True))
        _license_guard(code, message)
        if code != CODE_OK:
            raise ServiceError(message or "申请登录票据失败", code=code)
        state = str(data.get("state") or "")
        auth_url = str(data.get("auth_url") or data.get("authUrl") or "")
        if not state or not auth_url:
            raise ServiceError("登录服务没有返回票据", code=code)
        try:
            parts = urlsplit(auth_url)
            valid = (parts.scheme in {"http", "https"} and bool(parts.hostname)
                     and parts.username is None and parts.password is None)
            _ = parts.port
        except ValueError:
            valid = False
        if not valid:
            raise ServiceError("登录服务返回了无效的浏览器授权地址")
        return state, align_auth_url(auth_url, self.config.endpoint)

    def open_auth_url(self, auth_url: str) -> bool:
        """交给系统浏览器。失败**不中断**流程：用户还可以复制链接。"""
        opener = self._opener or webbrowser.open
        try:
            ok = bool(opener(auth_url))
        except Exception:
            ok = False
        self.browser_opened = ok
        return ok

    def wait_for_token(self, state: str, *, cancel: threading.Event | None = None,
                       on_pending: Callable[[float], None] | None = None,
                       on_retry=None) -> AuthTokens:
        """轮询票据，直到被兑现或超时。"""
        deadline = time.monotonic() + self.config.timeout
        while True:
            if cancel is not None and cancel.is_set():
                raise SignCanceled("登录已取消")
            code, message, data = self._poll_call(
                "auth/token", deadline=deadline, cancel=cancel, on_retry=on_retry, params={"state": state},
                headers=self._headers(suppress_identity=True, **{"X-Login-Verifier": self._login_verifier}))
            if code == CODE_OK and data:
                return AuthTokens.from_payload(data, now=self._clock())
            if code == CODE_TOKEN_PENDING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SignTimeout("等待浏览器授权超时")
                if on_pending is not None:
                    on_pending(remaining)
                self._sleep(min(self.config.interval, remaining), cancel)
                continue
            _license_guard(code, message)
            raise ServiceError(message or "登录失败", code=code)

    def wait_for_account(self, state: str, tokens: AuthTokens, *,
                         cancel: threading.Event | None = None, on_retry=None) -> AuthAccount:
        """令牌到手后等账号上下文；401/403 允许重试一次（令牌刚落地的抖动）。"""
        deadline = time.monotonic() + self.config.timeout
        retries = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise SignCanceled("登录已取消")
            try:
                code, message, data = self._poll_call(
                    "login/account", deadline=deadline, cancel=cancel, on_retry=on_retry, params={"state": state},
                    headers=self._headers(suppress_identity=True, bearer=tokens.access_token))
            except ServiceError as exc:
                if exc.status in {401, 403} and retries < MAX_ACCOUNT_AUTH_RETRIES:
                    retries += 1
                    self._sleep(self.config.interval, cancel)
                    continue
                raise
            if code == CODE_OK and data:
                return AuthAccount.from_payload(data)
            if code == CODE_ACCOUNT_PENDING:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SignTimeout("等待账号信息超时")
                self._sleep(min(self.config.interval, remaining), cancel)
                continue
            _license_guard(code, message)
            raise ServiceError(message or "读取账号失败", code=code)

    def fetch_accounts(self, tokens: AuthTokens) -> tuple[list[AuthAccount], list[AuthAccount]]:
        """返回 ``(可用账号, 全部账号)``。可用 = ``plugin_enabled``。"""
        code, message, data = self._call(
            "GET", "accounts",
            headers=self._headers(bearer=tokens.access_token))
        if code != CODE_OK:
            _license_guard(code, message)
            raise ServiceError(message or "读取账号列表失败", code=code)
        raw = data.get("accounts")
        every = [AuthAccount.from_payload(item) for item in raw if isinstance(item, dict)] \
            if isinstance(raw, list) else []
        return [item for item in every if item.plugin_enabled], every

    def refresh_session(self, session: AuthSession) -> AuthTokens:
        """用 refresh token 续期。服务端可能不轮换 refresh token。"""
        if not session.usable():
            raise UnauthorizedError("会话没有可用的访问令牌")
        if session.auth.refresh_expired(self._clock()):
            raise UnauthorizedError("刷新令牌已过期，请重新登录")
        try:
            code, message, data = self._call(
                "POST", "auth/token/refresh",
                headers=self._headers(refresh_token=session.auth.refresh_token,
                                      suppress_identity=True))
        except ServiceError as exc:
            if exc.status in {401, 403}:
                raise UnauthorizedError("刷新令牌已失效，请重新登录") from exc
            raise
        if code != CODE_OK:
            # 401/403 在业务码里同样表达「凭证已不可用」。这里必须翻译成
            # ``UnauthorizedError``：管理器靠这个类型决定是否广播「会话过期」，
            # 混成普通 ``ServiceError`` 会让界面以为只是「刚才那个请求失败了」。
            if code in (401, 403):
                raise UnauthorizedError("刷新令牌已失效，请重新登录")
            _license_guard(code, message)
            raise ServiceError(message or "续期失败", code=code)
        nested = data.get("data")
        payload = nested if isinstance(nested, dict) else data
        if not str(payload.get("access_token") or payload.get("accessToken") or ""):
            raise UnauthorizedError("续期响应里没有访问令牌")
        return session.auth.renewed(payload, now=self._clock())

    def remove_session(self, session: AuthSession) -> bool:
        """通知服务端吊销。失败只记录，不阻塞本地登出。"""
        try:
            self._call("POST", "auth/logout",
                       headers=self._headers(refresh_token=session.auth.refresh_token,
                                             suppress_identity=True))
            return True
        except (SignError, UnreachableError):
            return False

    def switch_account(self, session: AuthSession, target: AuthAccount) -> AuthTokens:
        """切换企业/个人身份。403 时先刷新再重试一次。"""
        path = "login/enterprise"
        if target.enterprise_id:
            path = f"login/enterprise/{target.enterprise_id}"
        attempt = 0
        current = session
        while True:
            headers = self._headers(bearer=current.auth.access_token,
                                    refresh_token=current.auth.refresh_token,
                                    suppress_identity=True)
            if target.enterprise_id:
                headers["X-Enterprise-Id"] = target.enterprise_id
                headers["X-Tenant-Id"] = target.enterprise_id
            try:
                code, message, data = self._call("POST", path, headers=headers)
            except ServiceError as exc:
                if exc.status == 403 and attempt < SWITCH_ACCOUNT_RETRY_TIMES:
                    attempt += 1
                    current = current.with_tokens(self.refresh_session(current))
                    continue
                raise
            if code != CODE_OK:
                _license_guard(code, message)
                raise ServiceError(message or "切换账号失败", code=code)
            nested = data.get("data")
            payload = nested if isinstance(nested, dict) else data
            return current.auth.renewed(payload, now=self._clock())

    # ── 一次完整登录 ────────────────────────────────────────────────────
    def login(self, *, login_session_id: str = "", device_nonce: str = "",
              cancel: threading.Event | None = None, open_browser: bool = True,
              on_step: Callable[..., None] | None = None) -> AuthSession:
        """跑完整条链路，返回可直接落盘的会话。

        ``on_step(name, detail)`` 在每个阶段被调用，失败时额外发 ``failed``（带
        ``error_kind`` / ``failed_step``）。界面只认这些事件，不自己猜时间点。
        """
        self.device_nonce = device_nonce or self.device_nonce
        browser_opened = False
        current_step = "state_request"
        self.auth_url = ""
        self.browser_opened = False

        def emit(step: str, **detail):
            if on_step is not None:
                on_step(step, detail)

        try:
            if cancel is not None and cancel.is_set():
                raise SignCanceled("登录已取消")
            emit(STEP_STATE_REQUEST)
            state, auth_url = self.create_session(login_session_id=login_session_id)
            if cancel is not None and cancel.is_set():
                raise SignCanceled("登录已取消")
            self.auth_url = auth_url
            emit(STEP_STATE_RECEIVED, state=state, auth_url=auth_url)

            current_step = "browser_open"
            browser_opened = self.open_auth_url(auth_url) if open_browser else False
            emit(STEP_BROWSER_OPEN, opened=browser_opened)

            current_step = "polling"
            emit(STEP_POLLING_START, timeout=self.config.timeout)
            tokens = self.wait_for_token(state, cancel=cancel,
                                         on_retry=lambda attempt: emit(STEP_POLL_RETRY, attempt=attempt))
            emit(STEP_TOKEN_RECEIVED)

            current_step = "account"
            account = self.wait_for_account(state, tokens, cancel=cancel,
                                            on_retry=lambda attempt: emit(STEP_POLL_RETRY, attempt=attempt))
            emit(STEP_ACCOUNT_RECEIVED)

            if not tokens.domain:
                tokens = replace(tokens, domain=self.config.host)
            accounts, all_accounts = self.fetch_accounts(tokens)
            session = AuthSession(account=account, auth=tokens, accounts=accounts,
                                  all_accounts=all_accounts)
            session = merge_accounts(session, accounts, all_accounts)
            emit(STEP_COMPLETED)
            return session
        except BaseException as exc:
            browser_opened = browser_opened or self.browser_opened
            kind, step = classify_failed_step(exc, browser_opened=browser_opened)
            emit(STEP_FAILED, error_kind=kind,
                 failed_step=step if kind == "open_failed" else current_step)
            if isinstance(exc, SignTimeout) and not browser_opened:
                raise BrowserOpenError("浏览器没有打开，也没等到授权") from exc
            raise
