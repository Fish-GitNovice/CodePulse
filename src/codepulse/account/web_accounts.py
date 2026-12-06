"""Local reference server: password accounts and browser sessions, without verification codes."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


class WebAuthError(Exception):
    def __init__(self, message, *, status=400, field="", retry_after=0):
        super().__init__(message)
        self.status, self.field, self.retry_after = status, field, retry_after


# scrypt 参数：2026-11-18 审计 L-7 之前用 n=16384（约 16 MiB），低于 OWASP
# 2024 的最低建议（n=2^17, r=8, p=1，约 128 MiB 内存代价）。本机参考服务端
# 登录频率极低，峰值内存可以接受。新哈希一律带 b"s2:" 前缀落库；旧格式（无
# 前缀）仍可验证，验证成功后立即用新参数重写——存量账号登录一次即完成迁移，
# 不需要单独的迁移脚本。
# CODEPULSE_SCRYPT_N 只用于测试套件降档提速（conftest 显式设置）；不设置时
# 生产默认就是 2^17，安全下限不因环境变量存在而松动。
_SCRYPT_DEFAULT_N = 131072
_SCRYPT_LEGACY_N = 16384
_HASH_PREFIX = b"s2:"
_SCRYPT_N: int | None = None


def _scrypt_n() -> int:
    if _SCRYPT_N is not None:
        return _SCRYPT_N
    raw = os.environ.get("CODEPULSE_SCRYPT_N")
    if not raw:
        return _SCRYPT_DEFAULT_N
    try:
        value = int(raw)
    except ValueError:
        return _SCRYPT_DEFAULT_N
    # Allow test speedup down to legacy floor (16384) when power of two; ignore weak/invalid values.
    if value < _SCRYPT_LEGACY_N or (value & (value - 1)) != 0:
        return _SCRYPT_DEFAULT_N
    return value


def password_hash(password, salt, *, n=None):
    # n=2^17, r=8 需要 ~134 MiB 工作内存，超过 OpenSSL 的默认 maxmem 上限，
    # 不显式放宽会直接 ValueError（memory limit exceeded）。
    cost = _scrypt_n() if n is None else n
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=cost, r=8, p=1,
                          maxmem=256 * 1024 * 1024, dklen=32)


class AccountDirectory:
    def __init__(self, path=None):
        if path is not None:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path) if path is not None else ":memory:", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(users)")}
        with self._db:
            if "phone" in columns:
                # Preserve the old directory as a migration snapshot, including password hashes.
                self._db.execute("ALTER TABLE users RENAME TO users_legacy_phone_backup")
            self._db.execute("""CREATE TABLE IF NOT EXISTS users (
                uid TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT NOT NULL DEFAULT '' COLLATE NOCASE, legacy_phone TEXT,
                nickname TEXT NOT NULL, salt BLOB NOT NULL, password_hash BLOB NOT NULL, created_at REAL NOT NULL)""")
            self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique ON users(email COLLATE NOCASE) WHERE email != ''")
            if "phone" in columns:
                self._db.execute("""INSERT INTO users(uid,username,email,legacy_phone,nickname,salt,password_hash,created_at)
                    SELECT uid,username,'',phone,nickname,salt,password_hash,created_at FROM users_legacy_phone_backup""")
        self._dummy_salt = secrets.token_bytes(16)
        # 防枚举的等时假哈希也按新格式存（带前缀），让未知用户与已知用户走
        # 同一条验证路径、耗时接近。
        self._dummy_hash = _HASH_PREFIX + password_hash(secrets.token_urlsafe(24), self._dummy_salt)

    @staticmethod
    def _public(row):
        return {key: row[key] for key in ("uid", "username", "email", "nickname")} if row else None

    def find(self, identifier):
        with self._lock:
            return self._public(self._db.execute("SELECT * FROM users WHERE username = ? OR email = ?",
                                                (identifier, identifier)).fetchone())

    def by_uid(self, uid):
        with self._lock:
            return self._public(self._db.execute("SELECT * FROM users WHERE uid = ?", (uid,)).fetchone())

    def create(self, email, password, *, username, nickname=None, uid=None):
        salt = secrets.token_bytes(16)
        digest = _HASH_PREFIX + password_hash(password, salt)
        user = {"uid": uid or f"u-{secrets.token_hex(12)}", "username": username,
                "email": email.strip().lower(), "nickname": nickname or username}
        with self._lock:
            taken = "该用户名或邮箱已被使用；如果这是你自己的账号，请直接登录。"
            if self.find(username) or self.find(user["email"]):
                raise WebAuthError(taken, status=409, field="reg-username")
            try:
                with self._db:
                    self._db.execute("INSERT INTO users(uid,username,email,nickname,salt,password_hash,created_at) VALUES (?,?,?,?,?,?,?)",
                        (user["uid"], username, user["email"], user["nickname"], salt, digest, time.time()))
            except sqlite3.IntegrityError as exc:
                raise WebAuthError(taken, status=409, field="reg-username") from exc
        return user

    def authenticate(self, username, password):
        with self._lock:
            row = self._db.execute("SELECT * FROM users WHERE username = ? OR email = ?", (username, username)).fetchone()
        salt = row["salt"] if row else self._dummy_salt
        stored = row["password_hash"] if row else self._dummy_hash
        if stored.startswith(_HASH_PREFIX):
            matched = hmac.compare_digest(password_hash(password, salt), stored[len(_HASH_PREFIX):])
            legacy = False
        else:
            # 旧参数（无前缀）的存量哈希：验证命中后用新参数重写。
            matched = hmac.compare_digest(password_hash(password, salt, n=_SCRYPT_LEGACY_N), stored)
            legacy = matched
        if not matched or row is None:
            raise WebAuthError("账号或密码错误。", status=401, field="login-password")
        if legacy:
            upgraded = _HASH_PREFIX + password_hash(password, salt)
            with self._lock, self._db:
                self._db.execute("UPDATE users SET password_hash = ? WHERE uid = ?", (upgraded, row["uid"]))
        return self._public(row)

    def close(self):
        with self._lock:
            self._db.close()


@dataclass
class BrowserSession:
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    uid: str = ""
    remember: bool = True
    expires: float = field(default_factory=lambda: time.time() + 3600)
    desktop_handoff_until: float = 0.0


class BrowserAuth:
    def __init__(self, directory):
        self.directory = directory
        self._lock = threading.RLock()
        self._sessions, self._failures, self._ip_failures, self._registrations = {}, {}, {}, {}

    def open_session(self, token=""):
        with self._lock:
            self._sessions = {key: value for key, value in self._sessions.items() if value.expires > time.time()}
            if token in self._sessions:
                return token, self._sessions[token]
            token, session = secrets.token_urlsafe(32), BrowserSession()
            self._sessions[token] = session
            return token, session

    def require_session(self, token, csrf):
        with self._lock:
            session = self._sessions.get(token)
            if session is None or session.expires <= time.time() or not csrf or not hmac.compare_digest(session.csrf, csrf):
                raise WebAuthError("页面已失效，请刷新后重试。", status=403)
            return session

    def rotate_session(self, old_token, session):
        """Rotate session cookie token on authentication to prevent session fixation."""
        with self._lock:
            self._sessions.pop(old_token, None)
            new_token = secrets.token_urlsafe(32)
            self._sessions[new_token] = session
            return new_token

    def register(self, token, email, password, *, username, address=""):
        if address:
            now = time.time()
            with self._lock:
                self._registrations = {k: [t for t in v if now - t < 3600]
                                       for k, v in self._registrations.items()}
                self._registrations = {k: v for k, v in self._registrations.items() if v}
                reg_attempts = self._registrations.get(address, [])
                if len(reg_attempts) >= 10:
                    raise WebAuthError("注册请求过于频繁，请稍后再试。", status=429,
                                       retry_after=max(1, 3600 - int(now - reg_attempts[0])))
                self._registrations.setdefault(address, []).append(now)
        username = username.strip()
        if not re.fullmatch(r"[\u4e00-\u9fa5a-zA-Z0-9_]{2,20}", username):
            raise WebAuthError("请输入 2–20 位中文、字母、数字或下划线用户名。", field="reg-username")
        if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise WebAuthError("请输入有效的邮箱地址。", field="reg-email")
        if not 8 <= len(password) <= 128:
            raise WebAuthError("密码需为 8–128 个字符。", field="reg-password")
        return self.directory.create(email, password, username=username)

    def login(self, session, username, password, address):
        if not username or len(username) > 254:
            raise WebAuthError("请输入用户名或邮箱。", field="login-username")
        if not password or len(password) > 128:
            raise WebAuthError("请输入正确的密码。", field="login-password")
        now, key = time.time(), (address, username.casefold())
        with self._lock:
            self._failures = {k: [t for t in v if now - t < 60] for k, v in self._failures.items()}
            self._failures = {k: v for k, v in self._failures.items() if v}
            self._ip_failures = {k: [t for t in v if now - t < 60] for k, v in self._ip_failures.items()}
            self._ip_failures = {k: v for k, v in self._ip_failures.items() if v}
            attempts = self._failures.get(key, [])
            ip_attempts = self._ip_failures.get(address, []) if address else []
            if len(attempts) >= 5 or len(ip_attempts) >= 30:
                recent = attempts[-1] if len(attempts) >= 5 else ip_attempts[-1]
                raise WebAuthError("尝试次数过多，请稍后再登录。", status=429,
                                   retry_after=max(1, 60 - int(now - recent)))
        try:
            user = self.directory.authenticate(username, password)
        except WebAuthError:
            with self._lock:
                self._failures.setdefault(key, []).append(now)
                if address:
                    self._ip_failures.setdefault(address, []).append(now)
            raise
        with self._lock:
            self._failures.pop(key, None)
            session.uid, session.csrf = user["uid"], secrets.token_urlsafe(32)
            session.expires = time.time() + 3600
        return user

    def logout(self, token):
        with self._lock:
            self._sessions.pop(token, None)
