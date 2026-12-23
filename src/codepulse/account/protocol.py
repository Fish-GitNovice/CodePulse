"""Clean REST + PKCE browser SSO client.

The desktop client never touches passwords. It generates a one-time PKCE
``code_verifier`` / ``code_challenge``, requests a ticket, opens the browser
to the returned ``authorize_url``, and polls until the ticket is approved.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from ..http_redirects import same_http_origin
from .session import (
    normalize_server_url,
    AuthAccount,
    AuthConfig,
    AuthSession,
    AuthTokens,
    BrowserOpenError,
    SignCanceled,
    SignError,
    SignTimeout,
    UnauthorizedError,
    UnreachableError,
)

STEP_STARTING_SERVICE = "starting_service"
STEP_TICKET_CREATED = "ticket_created"
STEP_BROWSER_OPENED = "browser_opened"
STEP_WAITING = "waiting"
STEP_COMPLETED = "completed"
STEP_FAILED = "failed"


def generate_pkce() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge_s256)``."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass(frozen=True)
class TicketInfo:
    ticket_id: str
    authorize_url: str
    expires_in: float = 300.0


@dataclass(frozen=True)
class TicketPollResult:
    status: str  # pending | approved | denied | expired
    session: AuthSession | None = None
    message: str = ""


def _parse_session(data: dict[str, Any], server_url: str) -> AuthSession:
    expires_in = float(data.get("expires_in") or 0.0)
    now = time.time()
    tokens = AuthTokens(
        access_token=str(data.get("access_token") or "").strip(),
        refresh_token=str(data.get("refresh_token") or "").strip(),
        expires_at=(now + expires_in) if expires_in > 0 else float(data.get("expires_at") or 0.0),
        issued_at=now,
    )
    if not tokens.access_token:
        raise SignError("服务端未返回访问令牌")
    account = AuthAccount.from_dict(dict(data.get("account") or {}))
    return AuthSession(account=account, tokens=tokens, server_url=server_url, updated_at=now)


def _error_message(response: httpx.Response, fallback: str) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            msg = str(payload.get("error") or payload.get("message") or "").strip()
            if msg:
                return msg
    except ValueError:
        pass
    return fallback


class BrowserAuthClient:
    """Stateless HTTP client talking to the CodePulse SSO REST API."""

    def __init__(self, config: AuthConfig, *, transport: httpx.BaseTransport | None = None):
        normalize_server_url(config.server_url)
        self.config = config
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.config.server_url,
            timeout=self.config.http_timeout,
            transport=self._transport,
            trust_env=not self.config.is_local,
        )

    def health(self) -> bool:
        try:
            with self._client() as client:
                resp = client.get("/health", timeout=min(2.0, self.config.http_timeout))
                return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def create_ticket(self, code_challenge: str, *, switch: bool = False) -> TicketInfo:
        try:
            with self._client() as client:
                resp = client.post(
                    "/api/auth/tickets",
                    json={
                        "code_challenge": code_challenge,
                        "switch": bool(switch),
                        "client": "desktop",
                    },
                )
        except httpx.HTTPError as exc:
            raise UnreachableError(str(exc)) from exc
        if resp.status_code >= 400:
            raise SignError(_error_message(resp, "创建登录票据失败"), status=resp.status_code)
        data = resp.json()
        ticket_id = str(data.get("ticket_id") or "").strip()
        authorize_url = str(data.get("authorize_url") or "").strip()
        if not ticket_id or not authorize_url:
            raise SignError("服务端返回的登录票据不完整")
        if not same_http_origin(authorize_url, self.config.server_url):
            raise SignError("登录授权地址与账号服务不同源或格式无效")
        return TicketInfo(
            ticket_id=ticket_id,
            authorize_url=authorize_url,
            expires_in=float(data.get("expires_in") or self.config.poll_timeout),
        )

    def poll_ticket(self, ticket_id: str, code_verifier: str) -> TicketPollResult:
        try:
            with self._client() as client:
                resp = client.get(
                    f"/api/auth/tickets/{ticket_id}",
                    headers={"X-Code-Verifier": code_verifier},
                )
        except httpx.HTTPError as exc:
            raise UnreachableError(str(exc)) from exc
        if resp.status_code == 404:
            return TicketPollResult(status="expired", message="登录票据已过期")
        if resp.status_code == 403:
            raise SignError(_error_message(resp, "票据校验失败"), status=403)
        if resp.status_code >= 400:
            raise SignError(_error_message(resp, "查询登录状态失败"), status=resp.status_code)
        data = resp.json()
        status = str(data.get("status") or "pending").lower()
        if status == "approved":
            return TicketPollResult(status="approved", session=_parse_session(data, self.config.server_url))
        if status in {"denied", "expired"}:
            return TicketPollResult(status=status, message=str(data.get("message") or ""))
        return TicketPollResult(status="pending")

    def refresh(self, refresh_token: str) -> AuthSession:
        try:
            with self._client() as client:
                resp = client.post("/api/auth/token/refresh", json={"refresh_token": refresh_token})
        except httpx.HTTPError as exc:
            raise UnreachableError(str(exc)) from exc
        if resp.status_code == 401:
            raise UnauthorizedError(_error_message(resp, "刷新令牌已失效"), status=401)
        if resp.status_code >= 400:
            raise SignError(_error_message(resp, "刷新登录状态失败"), status=resp.status_code)
        return _parse_session(resp.json(), self.config.server_url)

    def logout(self, access_token: str = "", refresh_token: str = "") -> None:
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
        try:
            with self._client() as client:
                client.post(
                    "/api/auth/logout",
                    headers=headers,
                    json={"refresh_token": refresh_token},
                    timeout=min(5.0, self.config.http_timeout),
                )
        except httpx.HTTPError:
            # Local logout must succeed even if server is offline.
            pass

    def fetch_me(self, access_token: str) -> AuthAccount:
        try:
            with self._client() as client:
                resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        except httpx.HTTPError as exc:
            raise UnreachableError(str(exc)) from exc
        if resp.status_code == 401:
            raise UnauthorizedError(_error_message(resp, "登录已过期"), status=401)
        if resp.status_code >= 400:
            raise SignError(_error_message(resp, "获取用户资料失败"), status=resp.status_code)
        data = resp.json()
        return AuthAccount.from_dict(dict(data.get("account") or data))

    def update_profile(
        self,
        access_token: str,
        *,
        nickname: str | None = None,
        avatar_url: str | None = None,
    ) -> AuthAccount:
        payload: dict[str, Any] = {}
        if nickname is not None:
            payload["nickname"] = nickname
        if avatar_url is not None:
            payload["avatar_url"] = avatar_url
        try:
            with self._client() as client:
                resp = client.patch(
                    "/api/auth/me",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise UnreachableError(str(exc)) from exc
        if resp.status_code == 401:
            raise UnauthorizedError(_error_message(resp, "登录已过期"), status=401)
        if resp.status_code >= 400:
            raise SignError(_error_message(resp, "更新资料失败"), status=resp.status_code)
        data = resp.json()
        return AuthAccount.from_dict(dict(data.get("account") or data))

    def sign_in(
        self,
        *,
        switch: bool = False,
        open_browser: Callable[[str], Any] | None = None,
        on_step: Callable[[str, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        ensure_service: Callable[[], None] | None = None,
    ) -> AuthSession:
        def emit(step: str, detail: str = "") -> None:
            if on_step is not None:
                try:
                    on_step(step, detail)
                except Exception:
                    pass

        def check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise SignCanceled()

        check_cancel()
        if ensure_service is not None:
            emit(STEP_STARTING_SERVICE, "正在连接本地登录服务…")
            ensure_service()
            check_cancel()

        verifier, challenge = generate_pkce()
        ticket = self.create_ticket(challenge, switch=switch)
        emit(STEP_TICKET_CREATED, ticket.authorize_url)
        check_cancel()

        opener = open_browser or (lambda url: webbrowser.open(url, new=1, autoraise=True))
        try:
            opened = opener(ticket.authorize_url)
            if opened is False:
                raise BrowserOpenError("系统浏览器未能打开授权页")
        except BrowserOpenError:
            raise
        except Exception as exc:
            raise BrowserOpenError(str(exc)) from exc
        emit(STEP_BROWSER_OPENED, ticket.authorize_url)

        deadline = time.monotonic() + min(ticket.expires_in, self.config.poll_timeout)
        transient_errors = 0
        while time.monotonic() < deadline:
            check_cancel()
            emit(STEP_WAITING, ticket.authorize_url)
            try:
                result = self.poll_ticket(ticket.ticket_id, verifier)
                transient_errors = 0
            except UnreachableError:
                transient_errors += 1
                if transient_errors >= 5:
                    raise
                if cancel_event is not None:
                    cancel_event.wait(self.config.poll_interval)
                else:
                    time.sleep(self.config.poll_interval)
                continue
            if result.status == "approved" and result.session is not None:
                emit(STEP_COMPLETED, result.session.account.display_name)
                return result.session
            if result.status == "denied":
                emit(STEP_FAILED, result.message or "已拒绝授权")
                raise SignCanceled(result.message or "已在浏览器中取消授权")
            if result.status == "expired":
                emit(STEP_FAILED, "票据已过期")
                raise SignTimeout("浏览器授权票据已过期")

            if cancel_event is not None:
                if cancel_event.wait(self.config.poll_interval):
                    raise SignCanceled()
            else:
                time.sleep(self.config.poll_interval)

        emit(STEP_FAILED, "授权超时")
        raise SignTimeout("等待浏览器授权超时")
