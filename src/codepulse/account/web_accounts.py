"""Local reference server: password accounts and browser sessions, without verification codes."""
from __future__ import annotations

import hashlib
import hmac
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


def password_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)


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
        self._dummy_hash = password_hash(secrets.token_urlsafe(24), self._dummy_salt)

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
        digest = password_hash(password, salt)
        user = {"uid": uid or f"u-{secrets.token_hex(12)}", "username": username,
                "email": email.strip().lower(), "nickname": nickname or username}
        with self._lock:
            if self.find(username):
                raise WebAuthError("该用户名已被使用，请换一个。", status=409, field="reg-username")
            if self.find(user["email"]):
                raise WebAuthError("该邮箱已注册，请直接登录。", status=409, field="reg-email")
            try:
                with self._db:
                    self._db.execute("INSERT INTO users(uid,username,email,nickname,salt,password_hash,created_at) VALUES (?,?,?,?,?,?,?)",
                        (user["uid"], username, user["email"], user["nickname"], salt, digest, time.time()))
            except sqlite3.IntegrityError as exc:
                raise WebAuthError("用户名或邮箱已注册。", status=409, field="reg-email") from exc
        return user

    def authenticate(self, username, password):
        with self._lock:
            row = self._db.execute("SELECT * FROM users WHERE username = ? OR email = ?", (username, username)).fetchone()
        expected = row["password_hash"] if row else self._dummy_hash
        matched = hmac.compare_digest(password_hash(password, row["salt"] if row else self._dummy_salt), expected)
        if not matched or row is None:
            raise WebAuthError("账号或密码错误。", status=401, field="login-password")
        return self._public(row)

    def close(self):
        self._db.close()


@dataclass
class BrowserSession:
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    uid: str = ""
    remember: bool = True
    expires: float = field(default_factory=lambda: time.time() + 3600)


class BrowserAuth:
    def __init__(self, directory):
        self.directory = directory
        self._lock = threading.RLock()
        self._sessions, self._failures = {}, {}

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

    def register(self, token, email, password, *, username):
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
            self._failures = {key: value for key, value in self._failures.items() if now - value[-1] < 60}
            attempts = self._failures.get(key, [])
            if len(attempts) >= 5:
                raise WebAuthError("尝试次数过多，请稍后再登录。", status=429,
                                   retry_after=max(1, 60 - int(now - attempts[-1])))
        try:
            user = self.directory.authenticate(username, password)
        except WebAuthError:
            with self._lock:
                self._failures.setdefault(key, []).append(now)
            raise
        with self._lock:
            self._failures.pop(key, None)
            session.uid, session.csrf = user["uid"], secrets.token_urlsafe(32)
            session.expires = time.time() + 3600
        return user

    def logout(self, token):
        with self._lock:
            self._sessions.pop(token, None)
