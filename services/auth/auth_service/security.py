import base64
import hashlib
import hmac
import ipaddress
import json
import math
import secrets
from datetime import timedelta

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .errors import AuthError
from .models import RateBucket


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def keyed_digest(value):
    return hmac.new(settings.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


def encrypt_payload(payload):
    key = base64.urlsafe_b64encode(hashlib.sha256((settings.SECRET_KEY + ":poll-response:v1").encode()).digest())
    return Fernet(key).encrypt(json.dumps(payload).encode()).decode()


def decrypt_payload(payload):
    key = base64.urlsafe_b64encode(hashlib.sha256((settings.SECRET_KEY + ":poll-response:v1").encode()).digest())
    return json.loads(Fernet(key).decrypt(payload.encode(), ttl=settings.TICKET_TTL))


def rate_limit(namespace, value, limit, seconds):
    """Reservation is committed even if the following authentication fails."""
    now = timezone.now()
    with transaction.atomic():
        key = keyed_digest(f"rate:{namespace}:{value}")
        RateBucket.objects.get_or_create(digest=key, defaults={"resets": now + timedelta(seconds=seconds)})
        bucket = RateBucket.objects.select_for_update().get(pk=key)
        if bucket.resets <= now:
            bucket.count, bucket.resets = 0, now + timedelta(seconds=seconds)
        if bucket.count >= limit:
            error = AuthError("请求过于频繁，请稍后再试。", status=429,
                              retry_after=max(1, math.ceil((bucket.resets - now).total_seconds())))
        else:
            bucket.count += 1
            bucket.save(update_fields=["count", "resets"])
            error = None
    if error:
        raise error


def nonce(request):
    if not request.session.get("nonce"):
        request.session["nonce"] = secrets.token_urlsafe(32)
    return request.session["nonce"]


def client_address(request):
    # The bundled proxy overwrites this header and the app has no public port.
    if settings.SECURE_PROXY_SSL_HEADER:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return request.META.get("REMOTE_ADDR", "")
