"""会话管理器：内存里的唯一真源、刷新调度、401 兜底。

协议层（:mod:`protocol`）只回答「怎么换到凭证」，存储层（:mod:`storage`）只回答
「怎么把凭证放到磁盘上」，这一层回答的是**剩下的所有问题**：谁说了算、什么时候
续、续失败怎么办、旧请求回来了算谁的。

三组机制，各自防一类事故：

* **版本号（revision）**。登录、登出、切号、落盘各有一条递增计数。每个异步阶段
  结束后都比对：手里的版本号不是最新的，就把这次结果丢掉。防的是「登出之后，
  一个更早发出的登录请求才返回，把会话又写回去了」——用户会看到自己刚退出登录
  又变成已登录。
* **刷新调度**。到期前 1 天 + 抖动，剩余不足 1 天改 5 分钟；最短 15 秒、成功失败
  都有 30 秒冷却、并发刷新只跑一次（单飞）。防的是令牌过期与刷新风暴两头。
* **401 分支**。不是所有 401 都该触发刷新，更不是都该登出：旧令牌的迟到响应、
  跨端点的请求、内存类接口的 401 都要放过。防的是「一个后台请求把用户踢下线」。

这一层不 import Qt：它需要能在测试、CLI 和桌面端三种宿主里跑。界面通过
``add_listener`` / ``on_expired`` 订阅变化。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from urllib.parse import urlsplit
from typing import Callable

from .protocol import (
    AuthConfig, ExternalLinkAuthProvider, ServiceError, STEP_COMPLETED, build_client, error_text,
)
from .session import (
    AuthError, AuthSession, AuthTokens, SignCanceled, UnauthorizedError, UnreachableError,
    merge_accounts,
)
from .storage import FileSessionStorage, StaleRevision, StorageError

# 最早 15 秒后才允许定时刷新：令牌已经过期时不要立刻触发（会造成刷新风暴）。
MIN_REFRESH_DELAY_MS = 15_000
# 一次刷新（无论成败）后的冷却窗口：同一个 401 风暴里只允许一次真正的刷新。
REFRESH_ATTEMPT_COOLDOWN_SECONDS = 30.0
# 单次定时器的最长睡眠。``threading.Timer`` 在 Windows 上会走到
# ``Semaphore.acquire(timeout)``，超过约 49 天直接抛 OverflowError；而本产品的
# 令牌有效期是一年，第一次调度必然超过这个上限。所以长延迟切成多段睡。
MAX_TIMER_SECONDS = 21_600.0
# 单飞等待上限：别人正在刷新时，最多等这么久。
REFRESH_WAIT_SECONDS = 30.0
# 这些路径的 401 不参与「会话失效」判定：它们本来就可能在未登录时被调用。
LOGOUT_BYPASS_PATHS = ("/api/memory",)
# 刷新请求自己不能参与「等待刷新」的排队，否则会自锁。
TOKEN_REFRESH_PATH_PATTERN = re.compile(r"^/v2(/[^/]+)?/auth/token/refresh$")
# 身份上下文发生变化时给出的说明。
AUTHORITY_CHANGED = "刷新后的身份与原来不一致，会话已废弃"


class AuthManager:
    """会话的内存真源。一个进程一个，由 :class:`codepulse.account.AccountStore` 持有。"""

    def __init__(self, storage: FileSessionStorage, provider: ExternalLinkAuthProvider, *,
                 clock: Callable[[], float] = time.time, auto_refresh: bool = True,
                 client: httpx.Client | None = None):
        self.storage = storage
        self.provider = provider
        self.config: AuthConfig = provider.config
        self._clock = clock
        self._auto_refresh = auto_refresh
        self._session: AuthSession | None = None
        self._listeners: list[Callable[[AuthSession | None], None]] = []
        self._expired_listeners: list[Callable[[], None]] = []
        self._revisions = {"login_attempt": 0, "auth_operation": 0,
                           "storage_session": 0, "committed_login": 0}
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._refresh_in_flight: Future | None = None
        self._last_refresh_attempt = 0.0
        self._timer: threading.Timer | None = None
        self._rejected_token = ""
        self._cancel = threading.Event()
        self._refreshing_thread = 0
        self._client = client
        self._session_marker = storage.marker_token()
        self.restored = False
        self.persistence_error = ""

    # ── 订阅 ────────────────────────────────────────────────────────────
    def add_listener(self, callback: Callable[[AuthSession | None], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def on_expired(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._expired_listeners.append(callback)
        return lambda: self._expired_listeners.remove(callback) if callback in self._expired_listeners else None

    def _broadcast(self) -> None:
        for callback in list(self._listeners):
            try:
                callback(self._session)
            except Exception:
                continue

    def _notify_expired(self) -> None:
        for callback in list(self._expired_listeners):
            try:
                callback()
            except Exception:
                continue

    # ── 读 ──────────────────────────────────────────────────────────────
    def session(self) -> AuthSession | None:
        if not self.restored:
            self.restore()
        return self._session

    def account(self):
        session = self.session()
        return session.account if session is not None else None

    def token(self) -> str:
        session = self.session()
        return session.auth.access_token if session is not None else ""

    def revision(self, kind: str) -> int:
        return self._revisions[kind]

    def restore(self) -> AuthSession | None:
        """启动时读盘。登出标记优先于文件内容，见 :mod:`storage` 的约定。"""
        with self._lock:
            self.restored = True
            session = self.storage.load()
            self._session = session if session is not None and session.usable() else None
            self._revisions["storage_session"] = self.storage.revision()
            self._session_marker = self.storage.marker_token()
            if self._session is not None:
                self.schedule_refresh()
            return self._session

    # ── 登录 ────────────────────────────────────────────────────────────
    def login(self, *, open_browser: bool = True, on_step=None,
              cancel: threading.Event | None = None, login_session_id: str = "",
              device_nonce: str = "") -> AuthSession:
        """跑一次完整登录并提交。

        阻塞调用：宿主必须放在后台线程里（桌面端见 ``desktop_login``）。``cancel``
        由调用方提供，用 :meth:`cancel_login` 也能打断在途轮询。
        """
        with self._lock:
            # 调用方已取消的请求不能被 clear() 重新激活；每次登录用独立事件。
            cancel = cancel if cancel is not None else threading.Event()
            if cancel.is_set():
                raise SignCanceled("登录已取消")
            self._cancel = cancel
            attempt = self._bump("login_attempt")
            operation = self._bump("auth_operation")
            marker = self.storage.marker_token()
            disk_revision = self.storage.revision()
        attribution = {}
        if login_session_id:
            attribution["login_session_id"] = login_session_id
        if device_nonce:
            attribution["device_nonce"] = device_nonce
        session = self.provider.login(cancel=cancel, open_browser=open_browser, on_step=on_step, **attribution)
        if not session.usable():
            raise AuthError("登录返回的会话没有访问令牌")
        with self._lock:
            if (cancel.is_set() or self._revisions["login_attempt"] != attempt
                    or self._revisions["auth_operation"] != operation):
                raise SignCanceled("登录已被新的操作取代")
            self._commit(session, expected_marker=marker, expected_revision=disk_revision)
            self._revisions["committed_login"] = attempt
        self._broadcast()
        self.schedule_refresh()
        return session

    def cancel_login(self) -> None:
        """打断在途登录：递增计数（结果会被丢弃）并置取消位（轮询立即退出）。"""
        with self._lock:
            self._bump("login_attempt")
            self._cancel.set()

    def _bump(self, kind: str) -> int:
        with self._lock:
            self._revisions[kind] += 1
            return self._revisions[kind]

    def _commit(self, session: AuthSession, *, expected_marker: str | None = None,
                expected_revision: int | None = None) -> None:
        """写内存 + 落盘。落盘失败不撤销登录，只是登录态活不过这次进程。"""
        self._session = session
        self.restored = True
        self.persistence_error = ""
        marker = self._session_marker if expected_marker is None else expected_marker
        try:
            self._revisions["storage_session"] = self.storage.save(
                session, expected_revision=(self._revisions["storage_session"]
                                            if expected_revision is None else expected_revision),
                expected_marker=marker)
            self._session_marker = ""
        except StaleRevision as exc:
            # 磁盘上有一份更新的（另一个进程刚写过）：以磁盘为准，别覆盖。
            self._session = self.storage.load()
            self._revisions["storage_session"] = self.storage.revision()
            self._session_marker = self.storage.marker_token()
            self._broadcast()
            raise SignCanceled("登录状态已被其他操作更新，请重新操作。") from exc
        except StorageError:
            # 加密不可用/写失败：会话留在内存里，界面会提示「登录态不会保存」。
            self.persistence_error = "登录成功，但登录状态未能安全保存；重启后需要重新登录。"

    # ── 刷新 ────────────────────────────────────────────────────────────
    def schedule_refresh(self) -> float:
        """安排下一次刷新，返回**本次实际排的**延迟秒数（测试直接断言这个数）。

        真实的到期提前量可能远大于 :data:`MAX_TIMER_SECONDS`（一年期令牌），
        这时只睡一段：醒来发现还没到点，就再睡一段。
        """
        self._cancel_timer()
        session = self._session
        if session is None or not self._auto_refresh:
            return 0.0
        delay = max(MIN_REFRESH_DELAY_MS / 1000.0, session.auth.refresh_delay(self._clock()))
        self._due_at = self._clock() + delay
        slot = min(delay, MAX_TIMER_SECONDS)
        timer = threading.Timer(slot, self._timer_fired)
        timer.daemon = True
        timer.name = "codepulse-auth-refresh"
        self._timer = timer
        timer.start()
        return slot

    def _cancel_timer(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()

    def _timer_fired(self) -> None:
        if self._clock() < getattr(self, "_due_at", 0.0) - 0.5:
            self.schedule_refresh()          # 这一段只是「分段睡眠」中的一段
            return
        try:
            self.refresh_session()
        except AuthError:
            pass
        finally:
            self.schedule_refresh()

    def refresh_session(self, *, force: bool = False) -> AuthSession:
        """续期。并发调用只有一个真的去刷，其余等它的结果（单飞）。"""
        with self._lock:
            current = self._session
            if current is None:
                raise UnauthorizedError("尚未登录")
            if self._rejected_token and current.auth.access_token == self._rejected_token:
                raise UnauthorizedError("登录状态已失效，请重新登录。")
            flight = self._refresh_in_flight
            owner = flight is None
            if owner:
                if not force and self._clock() - self._last_refresh_attempt < REFRESH_ATTEMPT_COOLDOWN_SECONDS:
                    return current
                flight = Future()
                self._refresh_in_flight = flight
                self._last_refresh_attempt = self._clock()
                operation = self._revisions["auth_operation"]
        if not owner:
            try:
                return flight.result(timeout=REFRESH_WAIT_SECONDS)
            except FutureTimeout as exc:
                raise UnreachableError("登录状态仍在续期，请稍后重试。") from exc
        try:
            with self._refresh_lock, self.storage.refresh_lock(timeout=REFRESH_WAIT_SECONDS):
                self._refreshing_thread = threading.get_ident()
                with self._lock:
                    if self._revisions["auth_operation"] != operation or self._session is None:
                        raise SignCanceled("会话已被新的操作取代")
                    if (self.storage.marker_token() != self._session_marker
                            or self.storage.revision() != self._revisions["storage_session"]):
                        self.restore()
                        if self._session is None or self._session.authority_key() != current.authority_key():
                            raise SignCanceled("登录状态已被其他进程更新")
                        # 另一个进程刚完成轮换，直接使用它落盘的结果，禁止重放旧令牌。
                        if self._session.auth.access_token != current.auth.access_token:
                            result = self._session
                            self._broadcast()
                            flight.set_result(result)
                            return result
                        current = self._session
                tokens = self.provider.refresh_session(current)
                with self._lock:
                    if self._revisions["auth_operation"] != operation or self._session is None:
                        raise SignCanceled("会话已被新的操作取代")
                    refreshed = self._validate_refresh(self._session, tokens)
                    self._commit(refreshed)
                    self._rejected_token = ""
                self._refresh_accounts()
            self._broadcast()
            self.schedule_refresh()
            with self._lock:
                result = self._session or refreshed
            flight.set_result(result)
            return result
        except BaseException as exc:
            if isinstance(exc, UnauthorizedError):
                with self._lock:
                    relevant = (self._revisions["auth_operation"] == operation
                                and self._session is not None
                                and self._session.auth.access_token == current.auth.access_token)
                    if relevant:
                        self._rejected_token = current.auth.access_token
                        self._notify_expired()
            flight.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._refreshing_thread = 0
                self._refresh_in_flight = None

    def _validate_refresh(self, before: AuthSession, tokens: AuthTokens) -> AuthSession:
        """刷新后必须仍然「是同一个人、是另一张令牌」。"""
        after = before.with_tokens(tokens)
        if after.authority_key() != before.authority_key():
            raise UnauthorizedError(AUTHORITY_CHANGED)
        if tokens.access_token == before.auth.access_token:
            raise UnauthorizedError("刷新没有换到新令牌")
        if after.account.uid != before.account.uid:
            raise UnauthorizedError("刷新换了账号")
        return after

    def _refresh_accounts(self) -> None:
        """刷新后顺手把账号列表拉新（走拦截器：这里的 401 同样能触发兜底）。

        这条请求**不参与** 401 重试：它本身就在刷新流程里，再触发一次刷新会
        变成「刷新等自己」的自锁。
        """
        session = self._session
        if session is None:
            return
        try:
            payload = self.request("GET", "accounts", retry_on_401=False)
        except AuthError:
            return
        raw = (payload or {}).get("accounts")
        if not isinstance(raw, list):
            return
        from .session import AuthAccount

        every = [AuthAccount.from_payload(item) for item in raw if isinstance(item, dict)]
        with self._lock:
            if (self._session is not None and self._session.account.identity == session.account.identity
                    and self._session.auth.access_token == session.auth.access_token):
                self._session = merge_accounts(self._session,
                                               [item for item in every if item.plugin_enabled], every)

    def profile(self, changes: dict | None = None):
        """Read/update the server profile and persist it without changing identity."""
        from .session import AuthAccount

        with self._lock:
            before = self.session()
            operation = self._revisions["auth_operation"]
        if before is None:
            raise UnauthorizedError("请先登录账号。")
        payload = self.request("GET" if changes is None else "POST",
                               "profile" if changes is None else "profile/update",
                               json_body=changes)
        account = AuthAccount.from_payload(payload)
        if account.identity != before.account.identity:
            raise UnauthorizedError("资料与当前账号不匹配，请重新登录。")
        with self._lock:
            if self._revisions["auth_operation"] != operation or self._session is None:
                raise SignCanceled("账号状态已变化，请重新打开资料。")
            if (self.storage.logged_out() or
                    self.storage.revision() != self._revisions["storage_session"]):
                self.restore()
            if self._session is None or self._session.account.identity != before.account.identity:
                raise SignCanceled("账号状态已变化，请重新打开资料。")
            current = self._session
            every = [account] + [item for item in current.all_accounts if item.identity != account.identity]
            available = ([account] if account.plugin_enabled else []) + [
                item for item in current.accounts if item.identity != account.identity]
            self._commit(merge_accounts(current, available, every))
            if self._session.account.identity != before.account.identity:
                raise SignCanceled("账号状态已变化，请重新打开资料。")
            if self.persistence_error:
                raise StorageError("资料已保存到服务端，但本机缓存保存失败，请重新打开资料同步。")
        self._broadcast()
        return self._session.account

    # ── 切号与登出 ──────────────────────────────────────────────────────
    def switch_account(self, target) -> AuthSession:
        """切换到另一家企业/个人身份，并以**它的目录**为准提交。"""
        session = self.session()
        if session is None:
            raise UnauthorizedError("尚未登录")
        target = next((item for item in session.all_accounts if item.identity == target.identity),
                      target)
        operation = self._bump("auth_operation")
        tokens = self.provider.switch_account(session, target)
        switched = session.switching_to(target, tokens)
        with self._lock:
            if self._revisions["auth_operation"] != operation:
                raise SignCanceled("切换账号已被新的操作取代")
            self._commit(switched)
        self._broadcast()
        self.schedule_refresh()
        return switched

    def logout(self) -> None:
        """登出：标记先行 → 通知服务端 → 清理本地 → 广播。

        顺序不能反。标记最后写的话，进程在「服务端登出成功、本地还没清」之间被杀，
        重启就会把一个已经被服务端吊销的会话当成登录态加载进来。
        """
        with self._lock:
            operation = self._bump("auth_operation")
            self._cancel.set()
            # 读盘后取消定时器，避免 restore() 在退出途中重新安排刷新。
            session = self.session()
            self._cancel_timer()
            marker = self.storage.begin_logout()
            self._session = None
            self._session_marker = marker
        if session is not None:
            self.provider.remove_session(session)      # 失败只算「没通知到」
        self.storage.finish_logout(marker)
        with self._lock:
            if self._revisions["auth_operation"] != operation:
                return
            self._revisions["storage_session"] = 0
            self._last_refresh_attempt = 0.0
        self._broadcast()

    # ── 401 兜底与拦截器 ────────────────────────────────────────────────
    def handle_unauthorized(self, *, token: str, path: str, endpoint: str = "") -> bool:
        """收到 401 时该不该刷新。返回是否刷新成功（调用方可据此重试一次）。"""
        if self._refreshing_thread == threading.get_ident():
            return False                              # 刷新流程内部发起的请求：不能自等
        session = self._session
        if session is None:
            return False
        if not token or token != session.auth.access_token:
            return False                              # 旧令牌的迟到响应
        if endpoint:
            def origin_key(url):
                try:
                    parts = urlsplit(url)
                    return (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
                except ValueError:
                    return None

            if origin_key(endpoint) != origin_key(self.config.origin):
                return False                          # 按 origin 比较，不能用域名前缀匹配
        if path and any(path.startswith(prefix) for prefix in LOGOUT_BYPASS_PATHS):
            return False
        if path and TOKEN_REFRESH_PATH_PATTERN.match(path):
            return False
        try:
            self.refresh_session(force=True)
            return True
        except AuthError:
            return False

    def headers(self, *, path: str = "", extra: dict | None = None) -> dict:
        """注入身份头。

        ``X-No-*`` 是调用方的显式抑制开关：置位后连 ``Authorization`` 都不注入，
        用于「即使已登录也要以匿名身份发」的请求。
        """
        headers = dict(extra or {})
        suppress_auth = str(headers.get("X-No-Authorization", "")).lower() == "true"
        suppress_user = str(headers.get("X-No-User-Id", "")).lower() == "true"
        suppress_ent = str(headers.get("X-No-Enterprise-Id", "")).lower() == "true"
        suppress_dept = str(headers.get("X-No-Department-Info", "")).lower() == "true"
        session = self._session
        if session is None:
            return headers
        if not suppress_auth and session.auth.access_token:
            headers["Authorization"] = f"Bearer {session.auth.access_token}"
        if not suppress_user and session.account.uid:
            headers["X-User-Id"] = session.account.uid
        if not suppress_ent and session.account.enterprise_id:
            headers["X-Enterprise-Id"] = session.account.enterprise_id
            headers["X-Tenant-Id"] = session.account.enterprise_id
        if not suppress_dept and session.account.department_full_name:
            headers["X-Department-Info"] = session.account.department_full_name
        if session.auth.domain:
            headers["X-Domain"] = session.auth.domain
        return headers

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = build_client(self.config)
        return self._client

    def request(self, method: str, path: str, *, params: dict | None = None,
                json_body: dict | None = None, headers: dict | None = None,
                retry_on_401: bool = True) -> dict:
        """带身份头的一次业务请求：401 → 刷新 → 重试一次。

        这是「完整链路」里最后一段：令牌拿到手之后，所有业务调用都从这里走，
        才不会出现「登录态明明有效，某个页面却一直 401」这种各写各的注入逻辑。
        """
        import httpx
        url = self.config.url(path)
        token = self.token()
        merged = self.headers(path=path, extra=headers)
        try:
            response = self.client.request(method, url, params=params, json=json_body,
                                           headers=merged)
        except httpx.HTTPError as exc:
            raise UnreachableError(f"连不上服务（{self.config.origin}）：{exc}") from exc
        if (retry_on_401 and response.status_code == 401
                and self.handle_unauthorized(token=token, path=self._relative(path),
                                             endpoint=str(response.url))):
            merged = self.headers(path=path, extra=headers)
            try:
                response = self.client.request(method, url, params=params, json=json_body,
                                               headers=merged)
            except httpx.HTTPError as exc:
                raise UnreachableError(f"连不上服务（{self.config.origin}）：{exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise ServiceError(f"服务返回了无法解析的响应（HTTP {response.status_code}）",
                               status=response.status_code) from exc
        if not isinstance(payload, dict):
            raise ServiceError("服务返回了非对象响应", status=response.status_code)
        try:
            code = int(payload.get("code", 0) or 0)
        except (TypeError, ValueError):
            code = response.status_code if response.status_code >= 400 else 1
        if response.status_code >= 400 or code != 0:
            raise ServiceError(str(payload.get("msg") or f"HTTP {response.status_code}"),
                               code=code or response.status_code, status=response.status_code)
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _relative(self, path: str) -> str:
        """把相对路径还原成带前缀的路径，供 401 分支做白名单匹配。"""
        if path.startswith("/"):
            return path
        return f"{self.config.prefix.rstrip('/')}/{path.lstrip('/')}"

    # ── 收尾 ────────────────────────────────────────────────────────────
    def close(self) -> None:
        self._cancel_timer()
        self._cancel.set()
        self.provider.close()
        if self._client is not None:
            self._client.close()
            self._client = None


def describe_error(exc: BaseException) -> str:
    """异常 → 界面上的一句话。分类逻辑与协议层共用。"""
    from .protocol import classify_failed_step

    if isinstance(exc, UnauthorizedError):
        return error_text("unauthorized", exc)
    if isinstance(exc, SignCanceled):
        return error_text("canceled", exc)
    kind, _step = classify_failed_step(exc, browser_opened=True)
    return error_text(kind, exc)


__all__ = ["AuthManager", "STEP_COMPLETED", "describe_error"]
