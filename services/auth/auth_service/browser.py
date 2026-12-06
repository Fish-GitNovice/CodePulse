"""Password registration and login; email is stored without ownership verification."""
import re

from django.contrib.auth import authenticate, login, password_validation
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower

from .errors import AuthError
from .models import User
from .security import client_address, rate_limit


def validate_password(password, user, field):
    if not 8 <= len(password) <= 128:
        raise AuthError("密码需为 8–128 个字符。", field=field)
    try:
        password_validation.validate_password(password, user)
    except ValidationError as exc:
        raise AuthError("；".join(exc.messages), field=field) from exc


def register(request, form):
    rate_limit("register-ip", client_address(request), 10, 3600)
    username = str(form.get("username", "")).strip()
    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", ""))
    if not re.fullmatch(r"[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}", username):
        raise AuthError("请输入 2–20 位中文、字母、数字或下划线用户名。", field="reg-username")
    try:
        validate_email(email)
        if len(email) > 254:
            raise ValidationError("length")
    except ValidationError as exc:
        raise AuthError("请输入有效的邮箱地址。", field="reg-email") from exc
    # 冲突文案与 field 都对"用户名"和"邮箱"保持一致：分开提示等于给出一个
    # 账号枚举接口（"这个邮箱注册过吗"→ 409 或继续）。限流是注册 10 次/小时/IP，
    # 挡不住换 IP 的批量探测，所以这里从可观测输出上直接抹平差异。
    taken = "该用户名或邮箱已被使用；如果这是你自己的账号，请直接登录。"
    if User.objects.alias(_u_lower=Lower("username")).filter(_u_lower=username.lower()).exists():
        raise AuthError(taken, status=409, field="reg-username")
    if User.objects.alias(_e_lower=Lower("email")).filter(_e_lower=email.lower()).exists():
        raise AuthError(taken, status=409, field="reg-username")
    user = User(username=username, email=email, nickname=username)
    validate_password(password, user, "reg-password")
    user.set_password(password)
    try:
        with transaction.atomic():
            user.save()
    except IntegrityError as exc:
        # 并发注册撞唯一约束时也不能分辨是哪个字段冲突。
        raise AuthError(taken, status=409, field="reg-username") from exc
    return user


def sign_in(request, form):
    identifier = str(form.get("username", "")).strip()
    if not identifier or len(identifier) > 254:
        raise AuthError("请输入用户名或邮箱。", field="login-username")
    rate_limit("login-ip", client_address(request), 30, 60)
    rate_limit("login-account", identifier.casefold(), 5, 60)
    password = str(form.get("password", ""))
    if not password or len(password) > 128:
        raise AuthError("请输入正确的密码。", field="login-password")
    user = authenticate(request, username=identifier, password=password)
    if not user:
        raise AuthError("账号或密码不正确。", status=401, field="login-password")
    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        if not current.is_active or current.auth_version != user.auth_version or current.password != user.password:
            raise AuthError("账号状态已更新，请重新登录。", status=401)
        login(request, current, backend="auth_service.backends.UsernameOrPhoneBackend")
        request.session["version"] = current.auth_version
        request.session["remember"] = form.get("remember", True) is True
        request.session.set_expiry(30 * 24 * 3600 if request.session["remember"] else 0)
    return current
