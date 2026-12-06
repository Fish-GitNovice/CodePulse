import hmac
import json
import math
import re
import secrets
import time
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import logout
from django.db import connection
from django.http import FileResponse, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import browser, tokens
from .errors import AuthError
from .models import Ticket
from .security import client_address, digest, nonce, rate_limit


def result(data=None, *, code=0, message="ok", status=200):
    return JsonResponse({"code": code, "msg": message, "data": data if data is not None else {}}, status=status)


def endpoint(method):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            try:
                if request.method != method:
                    raise AuthError("请求方法无效。", status=405)
                return view(request, *args, **kwargs)
            except AuthError as exc:
                response = result(exc.data, code=exc.code, message=str(exc), status=exc.status)
                if exc.data["retry_after"]:
                    response["Retry-After"] = str(exc.data["retry_after"])
                return response
        return wrapped
    return decorate


def body(request):
    if request.content_type != "application/json":
        raise AuthError("请求格式不正确。", status=415)
    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuthError("请求格式不正确。") from exc


def current_user(request):
    user = request.user
    if not user.is_authenticated or request.session.get("version") != user.auth_version:
        return None
    return user


def csrf_failure(request, reason=""):
    origin_failed = reason.startswith(("Origin checking failed", "Referer checking failed"))
    return result({"csrf_refresh_required": not origin_failed}, code=403,
                  message="登录状态校验未通过，请刷新页面后重试。" if not origin_failed else "请求来源无效，请从 CodePulse 重新打开登录页面。",
                  status=403)


@endpoint("GET")
def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    data = {"service": "codepulse-auth"}
    # 环境名与数据库类型是部署指纹：只回显给持有本实例 ID 的探活方
    # （本地启动器拿 DPAPI 里的随机 instance ID 换完整确认字段，2026-11-18
    # 审计 L-4）。匿名探活拿到 200 即可满足负载均衡。
    if (settings.INSTANCE_ID
            and hmac.compare_digest(request.GET.get("instance") or "", settings.INSTANCE_ID)):
        data.update({"storage": connection.vendor, "mode": settings.ENVIRONMENT,
                     "instance": settings.INSTANCE_ID})
    return result(data)


@csrf_exempt
@endpoint("POST")
def new_ticket(request):
    data = body(request)
    challenge = str(data.get("client_challenge", ""))
    if not re.fullmatch(r"[a-f0-9]{64}", challenge):
        raise AuthError("客户端版本不支持安全登录，请更新 CodePulse。")
    rate_limit("tickets", client_address(request), 30, 60)
    state = secrets.token_urlsafe(32)
    Ticket.objects.create(digest=digest(state), proof_digest=challenge,
                          expires=timezone.now() + timedelta(seconds=settings.TICKET_TTL))
    return result({"state": state, "auth_url": f"{settings.PUBLIC_ORIGIN}/sso/authorize?state={state}",
                   "expires_in": settings.TICKET_TTL})


@endpoint("GET")
def authorize_page(request):
    state = request.GET.get("state", "")
    config, ticket = authorization_context(request, state)
    bootstrap = json.dumps(config, ensure_ascii=False).replace("<", "\\u003c").replace(
        ">", "\\u003e").replace("&", "\\u0026")
    html = (settings.WEB_ROOT / "authorize.html").read_text(encoding="utf-8").replace("__AUTH_CONFIG__", bootstrap)
    return HttpResponse(html, content_type="text/html; charset=utf-8", status=200 if ticket else 400)


def authorization_context(request, state):
    ticket = tokens.ticket_for(state)
    nonce(request)
    user = current_user(request)
    approved = ticket and ticket.user_id and ticket.version == ticket.user.auth_version
    desktop_pending = bool(approved and user and (user.pk != ticket.user_id or
                           request.session.get("desktop_pending_state") == digest(state)))
    can_continue = bool(user and not approved and ticket
                        and float(request.session.get("desktop_handoff_until") or 0) > time.time())
    config = {"state": state, "csrf": get_token(request), "remember": request.session.get("remember", True),
              "status": "expired" if not ticket else "approved" if approved else "waiting",
              "expires_in": max(0, math.ceil((ticket.expires - timezone.now()).total_seconds())) if ticket else 0,
              "identities": [tokens.web_account(user)] if user else [],
              "account": tokens.web_account(user if desktop_pending else ticket.user) if approved else None,
              "desktop_pending": desktop_pending,
              "can_continue": can_continue}
    return config, ticket


@endpoint("GET")
def browser_context(request):
    config, ticket = authorization_context(request, request.GET.get("state", ""))
    if ticket is None:
        raise AuthError("登录链接已失效，请回到 CodePulse 重新登录。", status=410, expired=True)
    return result(config)


_PERMITTED_ASSETS: set[str] | None = None


def _permitted_assets():
    global _PERMITTED_ASSETS
    if _PERMITTED_ASSETS is None:
        permitted = {"auth.css", "auth.js", "auth-effects.js", "auth-integration.css", "utilities.css", "fonts.css"}
        permitted.update(f"fonts/{p.name}" for p in (settings.WEB_ROOT / "fonts").glob("*.woff2"))
        _PERMITTED_ASSETS = permitted
    return _PERMITTED_ASSETS


@endpoint("GET")
def asset(request, name):
    # Flat allowlist for styles/scripts and packaged font files only.
    if name not in _permitted_assets():
        raise AuthError("文件不存在。", status=404)
    path = settings.WEB_ROOT / name
    content_type = {".css": "text/css", ".js": "text/javascript", ".woff2": "font/woff2"}[path.suffix]
    return FileResponse(path.open("rb"), content_type=content_type)


@endpoint("POST")
def browser_api(request, action):
    if action not in {"register", "login", "browser-login", "authorize", "logout"}:
        raise AuthError("没有这个接口。", status=404)
    form = body(request)
    if action == "logout":
        logout(request)
        return result()
    state = str(form.get("state", ""))
    if action == "browser-login":
        # Reauthentication changes the browser only. Never rebind an approved
        # desktop ticket to another user; the app obtains a fresh PKCE ticket.
        user = browser.sign_in(request, form)
        request.session["desktop_pending_state"] = digest(state)
        request.session["desktop_handoff_until"] = time.time() + 120
        return result({"approved": True, "desktop_pending": True,
                       "account": tokens.web_account(user), "csrf": get_token(request)})
    ticket = tokens.ticket_for(state)
    if ticket is None:
        raise AuthError("登录链接已失效，请回到 CodePulse 重新登录。", status=410, expired=True)
    user = current_user(request)
    if action == "register":
        user = browser.register(request, form)
        return result({"username": user.username, "csrf": get_token(request)})
    if ticket.user_id:
        if user and ticket.user_id == user.pk and ticket.version == user.auth_version:
            return result({"approved": True, "account": tokens.web_account(user), "csrf": get_token(request)})
        raise AuthError("此链接已完成授权，请在客户端重新发起登录。", status=409)
    if action == "login":
        user = browser.sign_in(request, form)
    if user is None:
        raise AuthError("请先登录账号。", status=401)
    if action == "authorize" and form.get("identity_key") != "personal":
        raise AuthError("无法使用这个登录身份。", status=403)
    tokens.approve(state, user, request.session.get("version"))
    request.session.pop("desktop_pending_state", None)
    request.session.pop("desktop_handoff_until", None)
    payload = {"approved": True, "account": tokens.web_account(user), "csrf": get_token(request)}
    return result(payload)


@endpoint("GET")
def poll_ticket(request):
    payload = tokens.poll(request.GET.get("state", ""), request.headers.get("X-Login-Verifier", ""))
    return result(payload) if payload else result(code=11217, message="等待浏览器授权")


def bearer(request):
    value = request.headers.get("Authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


@endpoint("GET")
def account(request):
    grant = tokens.access_grant(bearer(request))
    ticket = tokens.ticket_for(request.GET.get("state", ""))
    if not ticket or ticket.grant_id != grant.pk:
        return result(code=12151, message="账号上下文未就绪")
    return result(tokens.account(grant.user))


@endpoint("GET")
def accounts(request):
    grant = tokens.access_grant(bearer(request))
    return result({"accounts": [tokens.account(grant.user)]})


@endpoint("GET")
def profile(request):
    return result(tokens.account(tokens.access_grant(bearer(request)).user))


@csrf_exempt
@endpoint("POST")
def update_profile(request):
    from . import profiles

    token = bearer(request)
    grant = tokens.access_grant(token)
    rate_limit("profile", grant.user_id, 20, 60)
    return result(tokens.account(profiles.update(token, body(request), grant=grant)))


@csrf_exempt
@endpoint("POST")
def refresh(request):
    return result(tokens.rotate(request.headers.get("X-Refresh-Token", "")))


@csrf_exempt
@endpoint("POST")
def sign_out(request):
    tokens.revoke(request.headers.get("X-Refresh-Token", ""))
    return result()


@csrf_exempt
@endpoint("POST")
def switch_personal(request, enterprise_id=""):
    grant = tokens.access_grant(bearer(request))
    if enterprise_id:
        raise AuthError("账号没有该企业成员权限。", status=403)
    candidate = request.headers.get("X-Refresh-Token", "")
    if not hmac.compare_digest(digest(candidate), grant.refresh_digest):
        raise AuthError("账号凭证不匹配。", status=403)
    return result(tokens.rotate(candidate))
