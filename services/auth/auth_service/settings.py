"""Fail closed outside explicitly selected local development / test mode."""
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.utils.crypto import get_random_string

BASE_DIR = Path(__file__).resolve().parent.parent
ENVIRONMENT = os.environ.get("AUTH_ENV", "production")
if ENVIRONMENT not in {"production", "local", "development", "test"}:
    raise ImproperlyConfigured("AUTH_ENV must be production, local, development, or test")
PRODUCTION = ENVIRONMENT == "production"
DEBUG = False
SECRET_KEY = os.environ.get("AUTH_SECRET_KEY", "")
if not SECRET_KEY:
    if PRODUCTION or ENVIRONMENT == "local":
        raise ImproperlyConfigured("AUTH_SECRET_KEY is required")
    # development/test 不再回退到源码里的固定串（它随仓库公开，等于任何拿到
    # 代码的人都能伪造 session 与 Fernet 轮询密文）：首次启动生成随机密钥并
    # 持久化到服务端目录，重启后 session 与加密轮询响应不失效。这两个环境
    # 已被上面的 loopback 限制兜住，密钥文件又只落在本目录，不随仓库分发。
    key_file = BASE_DIR / ".dev_secret_key"
    try:
        SECRET_KEY = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        SECRET_KEY = ""
    if len(SECRET_KEY) < 50:
        SECRET_KEY = get_random_string(64)
        try:
            key_file.write_text(SECRET_KEY, encoding="utf-8")
            key_file.chmod(0o600)
        except OSError:
            pass  # 只读目录里放弃持久化：每次重启换密钥，session 失效但不放行
if PRODUCTION and len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("AUTH_SECRET_KEY must contain at least 50 random characters")

PUBLIC_ORIGIN = os.environ.get("AUTH_PUBLIC_ORIGIN", "http://127.0.0.1:8766").rstrip("/")
origin = urlsplit(PUBLIC_ORIGIN)
if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username or origin.password
        or origin.path or origin.query or origin.fragment):
    raise ImproperlyConfigured("AUTH_PUBLIC_ORIGIN must be an HTTP(S) origin")
if PRODUCTION and origin.scheme != "https":
    raise ImproperlyConfigured("Production requires an HTTPS AUTH_PUBLIC_ORIGIN")
if not PRODUCTION and origin.hostname not in {"localhost", "127.0.0.1", "::1", "testserver"}:
    raise ImproperlyConfigured("Development and test mode are restricted to loopback hosts")
ALLOWED_HOSTS = [origin.hostname]
CSRF_TRUSTED_ORIGINS = [PUBLIC_ORIGIN]

database_url = os.environ.get("AUTH_DATABASE_URL", "")
if database_url:
    db = urlsplit(database_url)
    if db.scheme not in {"postgres", "postgresql"} or not db.hostname or not db.path.strip("/"):
        raise ImproperlyConfigured("AUTH_DATABASE_URL must be a PostgreSQL URL")
    from urllib.parse import parse_qs

    options = parse_qs(db.query)
    if set(options) - {"sslmode"}:
        raise ImproperlyConfigured("Only sslmode is supported in AUTH_DATABASE_URL query")
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql", "NAME": unquote(db.path.lstrip("/")),
        "USER": unquote(db.username or ""), "PASSWORD": unquote(db.password or ""),
        "HOST": db.hostname, "PORT": db.port or 5432, "CONN_MAX_AGE": 60, "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"connect_timeout": 5, "sslmode": options.get("sslmode", ["prefer"])[0]},
    }}
elif PRODUCTION or ENVIRONMENT == "local":
    raise ImproperlyConfigured("Production/local service requires AUTH_DATABASE_URL (PostgreSQL)")
else:
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "local.sqlite3"}}

INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
                  "auth_service.apps.AuthServiceConfig"]
MIDDLEWARE = [
    "auth_service.middleware.ResponsePolicy",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "auth_service.urls"
WSGI_APPLICATION = "auth_service.wsgi.application"
AUTH_USER_MODEL = "auth_service.User"
AUTHENTICATION_BACKENDS = ["auth_service.backends.UsernameOrPhoneBackend"]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.ScryptPasswordHasher",
                    "django.contrib.auth.hashers.PBKDF2PasswordHasher", "auth_service.hashers.LegacyScryptHasher"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
     "OPTIONS": {"user_attributes": ["username", "email"]}},
]
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_NAME = "codepulse_sso"
SESSION_COOKIE_PATH = "/sso/"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = PRODUCTION
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 30 * 24 * 3600
SESSION_SAVE_EVERY_REQUEST = False
CSRF_USE_SESSIONS = True
CSRF_HEADER_NAME = "HTTP_X_CSRF_TOKEN"
CSRF_FAILURE_VIEW = "auth_service.views.csrf_failure"
SECURE_SSL_REDIRECT = PRODUCTION
SECURE_HSTS_SECONDS = 31536000 if PRODUCTION else 0
# This service cannot opt all of the operator's subdomains into HSTS or enroll
# their domain in a browser preload list. Per-host HSTS is enabled above.
SILENCED_SYSTEM_CHECKS = ["security.W005", "security.W021"]
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "no-referrer"
X_FRAME_OPTIONS = "DENY"
# Enable only for the bundled Caddy deployment, where app port is private.
SECURE_PROXY_SSL_HEADER = (("HTTP_X_FORWARDED_PROTO", "https")
                           if os.environ.get("AUTH_TRUST_PROXY") == "1" else None)
# 需 ≥ profiles.MAX_PROFILE_BODY（4 MB），否则 512 头像的 base64 会在 Django 解析阶段被拒。
DATA_UPLOAD_MAX_MEMORY_SIZE = 4 * 1024 * 1024
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
LANGUAGE_CODE = "zh-hans"
ACCESS_TTL = 15 * 60
REFRESH_TTL = 30 * 24 * 3600
TICKET_TTL = 300
WEB_ROOT = Path(os.environ.get("AUTH_WEB_ROOT", str(BASE_DIR.parent.parent / "src/codepulse/account/web")))
INSTANCE_ID = os.environ.get("AUTH_INSTANCE_ID", "")
LOGGING = {"version": 1, "disable_existing_loggers": False,
           "handlers": {"console": {"class": "logging.StreamHandler"}},
           "root": {"handlers": ["console"], "level": "INFO"}}
