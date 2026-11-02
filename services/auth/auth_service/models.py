import secrets
import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models, router, transaction
from django.db.models.functions import Lower


def new_uid():
    return "u-" + secrets.token_hex(12)


class User(AbstractUser):
    id = models.CharField(primary_key=True, max_length=64, default=new_uid, editable=False)
    # Retain imported historical data; never used for registration or authentication.
    legacy_phone = models.CharField(max_length=11, unique=True, null=True, blank=True)
    nickname = models.CharField(max_length=150)
    avatar_url = models.TextField(blank=True, default="")
    auth_version = models.PositiveIntegerField(default=1)

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        using = using or router.db_for_write(type(self), instance=self)
        options = dict(force_insert=force_insert, force_update=force_update,
                       using=using, update_fields=update_fields)
        if self._state.adding or (update_fields is not None and "password" not in update_fields):
            return super().save(**options)
        # 管理命令重设密码也必须废弃桌面令牌与已授权票据。
        # 与批准/换令牌锁同一条用户记录，避免重设和授权交错后留下有效旧凭证。
        with transaction.atomic(using=using):
            previous = type(self).objects.using(using).select_for_update().filter(pk=self.pk).values(
                "password", "auth_version").first()
            if previous:
                self.auth_version = max(self.auth_version, previous["auth_version"])
                if previous["password"] != self.password:
                    self.auth_version += 1
                    if update_fields is not None:
                        options["update_fields"] = set(update_fields) | {"auth_version"}
            return super().save(**options)

    class Meta:
        constraints = [models.UniqueConstraint(Lower("username"), name="auth_username_lower_unique"),
                       models.UniqueConstraint(Lower("email"), condition=~models.Q(email=""), name="auth_email_lower_unique")]


class Grant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    family = models.UUIDField(default=uuid.uuid4, db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    version = models.PositiveIntegerField()
    access_digest = models.CharField(max_length=64, unique=True)
    refresh_digest = models.CharField(max_length=64, unique=True)
    access_expires = models.DateTimeField(db_index=True)
    refresh_expires = models.DateTimeField(db_index=True)
    revoked = models.BooleanField(default=False)


class Ticket(models.Model):
    digest = models.CharField(primary_key=True, max_length=64)
    proof_digest = models.CharField(max_length=64)
    expires = models.DateTimeField(db_index=True)
    user = models.ForeignKey(User, null=True, on_delete=models.CASCADE)
    version = models.PositiveIntegerField(default=0)
    grant = models.ForeignKey(Grant, null=True, on_delete=models.SET_NULL)
    # Short-lived, encrypted response for idempotent desktop polling.
    token_response = models.TextField(blank=True)


class RateBucket(models.Model):
    digest = models.CharField(primary_key=True, max_length=64)
    count = models.PositiveIntegerField(default=0)
    resets = models.DateTimeField(db_index=True)
