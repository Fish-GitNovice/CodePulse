"""Opaque credentials, transactional rotation and cross-worker revocation."""
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .errors import AuthError
from .models import Grant, Ticket, User
from .security import decrypt_payload, digest, encrypt_payload


def account(user):
    return {"uid": user.pk, "nickname": user.nickname, "username": user.username,
            "avatar_url": user.avatar_url, "email": user.email,
            "account_type": "personal", "enterprise_id": "", "enterprise_name": "",
            "department_full_name": "", "plugin_enabled": True, "idp": "codepulse"}


def web_account(user):
    return {"key": "personal", "uid": user.pk, "username": user.username, "nickname": user.nickname, "email": user.email,
            "enterprise_name": "", "avatar_url": user.avatar_url}


def ticket_for(state):
    return Ticket.objects.select_related("user", "grant").filter(pk=digest(state), expires__gt=timezone.now()).first()


def _issue(user, *, family=None, refresh_deadline=None):
    """Caller holds User row lock. Never store plaintext bearer credentials."""
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = timezone.now()
    deadline = refresh_deadline or now + timedelta(seconds=settings.REFRESH_TTL)
    access_deadline = min(now + timedelta(seconds=settings.ACCESS_TTL), deadline)
    values = {"user": user, "version": user.auth_version, "access_digest": digest(access),
              "refresh_digest": digest(refresh), "access_expires": access_deadline,
              "refresh_expires": deadline}
    if family:
        values["family"] = family
    grant = Grant.objects.create(**values)
    return grant, {"access_token": access, "refresh_token": refresh,
                   "expires_in": max(0, int((access_deadline - now).total_seconds())),
                   "refresh_expires_in": max(0, int((deadline - now).total_seconds())), "token_type": "Bearer",
                   "session_state": str(grant.family), "scope": "profile offline_access",
                   "domain": urlsplit(settings.PUBLIC_ORIGIN).hostname}


def _revoke_family(family):
    grants = Grant.objects.filter(family=family)
    Ticket.objects.filter(grant__in=grants).update(token_response="")
    grants.update(revoked=True)


def poll(state, verifier):
    ticket = ticket_for(state)
    if ticket is None:
        raise AuthError("登录票据无效或已过期。", status=410, code=41001, expired=True)
    if not verifier or len(verifier) > 128 or not hmac.compare_digest(ticket.proof_digest, digest(verifier)):
        raise AuthError("登录客户端证明无效，请重新登录。", status=403)
    if ticket.user_id is None:
        return None
    if ticket.grant_id:
        if (ticket.expires <= timezone.now() or ticket.version != ticket.user.auth_version
                or not ticket.user.is_active or not ticket.token_response
                or ticket.grant.revoked or ticket.grant.access_expires <= timezone.now()):
            raise AuthError("本次登录凭证已更新，请重新登录。", status=410, expired=True)
        return decrypt_payload(ticket.token_response)
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=ticket.user_id)
        ticket = Ticket.objects.select_related("grant").select_for_update().get(pk=ticket.pk)
        if ticket.expires <= timezone.now() or ticket.version != user.auth_version or not user.is_active:
            raise AuthError("登录票据已失效。", status=410, expired=True)
        if ticket.grant_id:
            if not ticket.token_response or ticket.grant.revoked or ticket.grant.access_expires <= timezone.now():
                raise AuthError("本次登录凭证已更新，请重新登录。", status=410, expired=True)
            return decrypt_payload(ticket.token_response)
        grant, payload = _issue(user)
        ticket.grant, ticket.token_response = grant, encrypt_payload(payload)
        ticket.save(update_fields=["grant", "token_response"])
        return payload


def approve(state, user, version):
    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        if not current.is_active or current.auth_version != version:
            raise AuthError("登录状态已失效，请重新登录。", status=401)
        ticket = Ticket.objects.select_for_update().filter(pk=digest(state), expires__gt=timezone.now()).first()
        if ticket is None:
            raise AuthError("登录链接已失效，请重新登录。", status=410, expired=True)
        if ticket.user_id and ticket.user_id != user.pk:
            raise AuthError("此链接已完成授权，请在客户端重新发起登录。", status=409)
        ticket.user, ticket.version = current, current.auth_version
        ticket.save(update_fields=["user", "version"])


def access_grant(token):
    grant = Grant.objects.select_related("user").filter(access_digest=digest(token), revoked=False,
                                                          access_expires__gt=timezone.now()).first() if token else None
    if not grant or not grant.user.is_active or grant.version != grant.user.auth_version:
        raise AuthError("令牌无效或已过期。", status=401)
    return grant


def rotate(refresh):
    candidate = Grant.objects.filter(refresh_digest=digest(refresh)).first() if refresh else None
    if candidate is None:
        raise AuthError("刷新令牌无效或已过期。", status=401)
    payload = None
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=candidate.user_id)
        grant = Grant.objects.select_for_update().get(pk=candidate.pk)
        if (grant.revoked or grant.refresh_expires <= timezone.now() or not user.is_active
                or grant.version != user.auth_version):
            # A reused refresh token invalidates its whole family, including its successor.
            _revoke_family(grant.family)
        else:
            _revoke_family(grant.family)
            _, payload = _issue(user, family=grant.family, refresh_deadline=grant.refresh_expires)
    if payload is None:
        raise AuthError("刷新令牌无效或已过期，请重新登录。", status=401)
    return payload


def revoke(refresh):
    grant = Grant.objects.filter(refresh_digest=digest(refresh)).first() if refresh else None
    if grant:
        with transaction.atomic():
            User.objects.select_for_update().get(pk=grant.user_id)
            _revoke_family(grant.family)
