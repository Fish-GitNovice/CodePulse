"""Authenticated profile edits; uploaded images are decoded and re-encoded."""
import base64
import binascii
import io
import re

from PIL import Image, ImageOps, UnidentifiedImageError
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower

from .errors import AuthError
from .models import User
from . import tokens

MAX_AVATAR_BYTES = 2 * 1024 * 1024
# 头像 base64 最大约 2.7 MB（MAX_AVATAR_BYTES*4/3），加上 JSON 包装，请求体上限留到 4 MB。
MAX_PROFILE_BODY = 4 * 1024 * 1024


def avatar(value):
    if value == "":
        return ""
    if not isinstance(value, str) or len(value) > MAX_AVATAR_BYTES * 4 // 3 + 100:
        raise AuthError("头像文件过大，请选择其他图片。")
    match = re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", value)
    if not match:
        raise AuthError("头像仅支持 PNG、JPG 或 WebP 图片。")
    try:
        data = base64.b64decode(match[1], validate=True)
        if len(data) > MAX_AVATAR_BYTES:
            raise ValueError()
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
            if image.width * image.height > 16_000_000 or max(image.size) > 8192:
                raise ValueError()
            image = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGBA"),
                                 (512, 512), method=Image.Resampling.LANCZOS)
            image.info.clear()
            output = io.BytesIO()
            image.save(output, format="PNG")
        return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except (ValueError, OSError, binascii.Error, UnidentifiedImageError,
            Image.DecompressionBombError) as exc:
        raise AuthError("头像图片无效或尺寸过大，请换一张图片。") from exc


def update(token, form, *, grant=None):
    grant = grant if grant is not None else tokens.access_grant(token)
    if not form or set(form) - {"username", "avatar_url"}:
        raise AuthError("只能修改用户名和头像。")
    values = {}
    if "username" in form:
        username = form["username"]
        if not isinstance(username, str) or not re.fullmatch(r"[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}", username.strip()):
            raise AuthError("请输入 2–20 位中文、字母、数字或下划线用户名。", field="username")
        values.update(username=username.strip(), nickname=username.strip())
    if "avatar_url" in form:
        values["avatar_url"] = avatar(form["avatar_url"])
    try:
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=grant.user_id)
            if "username" in values and User.objects.exclude(pk=user.pk).alias(
                    _u_lower=Lower("username")).filter(_u_lower=values["username"].lower()).exists():
                raise AuthError("该用户名已被使用，请换一个。", status=409, field="username")
            for key, value in values.items():
                setattr(user, key, value)
            user.save(update_fields=list(values))
    except IntegrityError as exc:
        raise AuthError("该用户名已被使用，请换一个。", status=409, field="username") from exc
    return user
