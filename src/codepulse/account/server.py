"""Lightweight single-file SQLite SSO authentication server (stdlib only).

Features:
- PKCE (S256) browser authorization ticket flow
- scrypt password hashing (OWASP-grade parameters)
- Rotating refresh tokens with grant-family replay revocation
- auth_version bump on password change (invalidates old tokens & tickets)
- Browser session cookies (HttpOnly, SameSite=Lax) + CSRF token checks
- Per-IP/account rate limiting
- Zero external dependencies and zero bundled font bloat

Run manually::

    python -m codepulse.account.server --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..http_redirects import same_http_origin
from .auth_page import render_authorize_page

SERVICE_NAME = "codepulse-auth-sqlite"
COOKIE_NAME = "cp_sso_session"

ACCESS_TTL_SECONDS = 7 * 86_400       # 7 days
REFRESH_TTL_SECONDS = 30 * 86_400     # 30 days
TICKET_TTL_SECONDS = 300              # 5 minutes
BROWSER_SESSION_TTL_SECONDS = 30 * 86_400
TICKET_DELIVERY_TTL_SECONDS = 60      # In-memory idempotent poll window
MAX_AVATAR_BYTES = 256 * 1024

SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{2,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
AVATAR_DATA_RE = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def hash_password(password: str, *, n: int = SCRYPT_N) -> str:
    salt = secrets.token_bytes(16)
    maxmem = max(SCRYPT_MAXMEM, n * SCRYPT_R * 256)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P, dklen=32, maxmem=maxmem)
    return f"s3:{n}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        prefix, n_s, r_s, p_s, salt_hex, hash_hex = encoded.split(":")
        if prefix != "s3":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        maxmem = max(SCRYPT_MAXMEM, n * r * 256)
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=maxmem)
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError):
        return False


def validate_avatar_url(value: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("data:"):
        if not AVATAR_DATA_RE.match(cleaned):
            raise ValueError("头像仅支持 PNG / JPEG / WebP 图片")
        if len(cleaned) > int(MAX_AVATAR_BYTES * 1.4) + 128:
            raise ValueError("头像图片过大（请控制在 256 KB 以内）")
        return cleaned
    parsed = urlsplit(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc and len(cleaned) <= 2048:
        return cleaned
    raise ValueError("头像地址格式不正确")


def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "uid": row["id"],
        "username": row["username"],
        "nickname": row["nickname"] or row["username"],
        "email": row["email"] or "",
        "avatar_url": row["avatar_url"] or "",
    }


@dataclass
class _TicketDelivery:
    payload: dict[str, Any]
    expires_at: float


class AuthDatabase:
    """Thread-safe SQLite backend for users, sessions, grants, tickets, and rate limits."""

    def __init__(self, db_path: Path | str, *, scrypt_n: int = SCRYPT_N):
        self.db_path = str(db_path)
        self._scrypt_n = scrypt_n
        self._lock = threading.RLock()
        self._deliveries: dict[str, _TicketDelivery] = {}
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:" and os.name != "nt":
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    username_lower TEXT NOT NULL UNIQUE,
                    email TEXT NOT NULL DEFAULT '',
                    email_lower TEXT,
                    nickname TEXT NOT NULL DEFAULT '',
                    avatar_url TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    auth_version INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower
                    ON users(email_lower) WHERE email_lower IS NOT NULL AND email_lower != '';

                CREATE TABLE IF NOT EXISTS browser_sessions (
                    id_digest TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    auth_version INTEGER NOT NULL,
                    csrf_token TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grants (
                    id TEXT PRIMARY KEY,
                    family TEXT NOT NULL,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    auth_version INTEGER NOT NULL,
                    access_digest TEXT NOT NULL UNIQUE,
                    refresh_digest TEXT NOT NULL UNIQUE,
                    access_expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_grants_family ON grants(family);

                CREATE TABLE IF NOT EXISTS tickets (
                    id TEXT PRIMARY KEY,
                    code_challenge TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
                    auth_version INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rate_limits (
                    key_digest TEXT PRIMARY KEY,
                    count INTEGER NOT NULL,
                    resets_at REAL NOT NULL
                );
                """
            )

    def _prune_locked(self, now: float) -> None:
        self._conn.execute("DELETE FROM browser_sessions WHERE expires_at <= ?", (now,))
        self._conn.execute("DELETE FROM tickets WHERE expires_at <= ?", (now,))
        self._conn.execute("DELETE FROM grants WHERE refresh_expires_at <= ?", (now,))
        self._conn.execute("DELETE FROM rate_limits WHERE resets_at <= ?", (now,))
        expired = [tid for tid, item in self._deliveries.items() if item.expires_at <= now]
        for tid in expired:
            self._deliveries.pop(tid, None)

    def check_rate_limit(self, key: str, *, limit: int = 20, window_seconds: float = 60.0) -> bool:
        now = time.time()
        digest = _sha256_hex(key)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT count, resets_at FROM rate_limits WHERE key_digest = ?",
                (digest,),
            ).fetchone()
            if row is None or row["resets_at"] <= now:
                self._conn.execute(
                    "INSERT OR REPLACE INTO rate_limits (key_digest, count, resets_at) VALUES (?, 1, ?)",
                    (digest, now + window_seconds),
                )
                return True
            if row["count"] >= limit:
                return False
            self._conn.execute(
                "UPDATE rate_limits SET count = count + 1 WHERE key_digest = ?",
                (digest,),
            )
            return True

    # ── Users ───────────────────────────────────────────────────────────
    def register_user(self, username: str, password: str, *, nickname: str = "", email: str = "") -> dict[str, Any]:
        uname = str(username or "").strip()
        if not USERNAME_RE.match(uname):
            raise ValueError("用户名需为 2-32 位字母、数字、下划线或连字符")
        if len(password or "") < 6:
            raise ValueError("密码至少需要 6 位")
        mail = str(email or "").strip()
        if mail and not EMAIL_RE.match(mail):
            raise ValueError("邮箱格式不正确")
        nick = str(nickname or "").strip()[:40] or uname
        uid = "u-" + secrets.token_hex(12)
        pw_hash = hash_password(password, n=self._scrypt_n)
        now = time.time()
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM users WHERE username_lower = ?", (uname.lower(),)).fetchone():
                raise ValueError("用户名已被占用")
            if mail and self._conn.execute("SELECT 1 FROM users WHERE email_lower = ?", (mail.lower(),)).fetchone():
                raise ValueError("邮箱已被注册")
            self._conn.execute(
                """
                INSERT INTO users (id, username, username_lower, email, email_lower, nickname, avatar_url, password_hash, auth_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, '', ?, 1, ?)
                """,
                (uid, uname, uname.lower(), mail, mail.lower() if mail else None, nick, pw_hash, now),
            )
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return _row_to_account(row)

    def authenticate_user(self, identifier: str, password: str) -> dict[str, Any] | None:
        ident = str(identifier or "").strip().lower()
        if not ident or not password:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username_lower = ? OR email_lower = ?",
                (ident, ident),
            ).fetchone()
        if row is None or not verify_password(password, row["password_hash"]):
            return None
        return _row_to_account(row)

    def change_password(self, uid: str, new_password: str) -> None:
        if len(new_password or "") < 6:
            raise ValueError("密码至少需要 6 位")
        pw_hash = hash_password(new_password, n=self._scrypt_n)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET password_hash = ?, auth_version = auth_version + 1 WHERE id = ?",
                (pw_hash, uid),
            )
            self._conn.execute("UPDATE grants SET revoked = 1 WHERE user_id = ?", (uid,))
            self._conn.execute("DELETE FROM browser_sessions WHERE user_id = ?", (uid,))
            self._conn.execute("UPDATE tickets SET status = 'denied' WHERE user_id = ? AND status = 'pending'", (uid,))

    def get_user(self, uid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return _row_to_account(row) if row is not None else None

    def update_profile(self, uid: str, *, nickname: str | None = None, avatar_url: str | None = None) -> dict[str, Any]:
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise LookupError("用户不存在")
            new_nick = row["nickname"] if nickname is None else (str(nickname).strip()[:40] or row["username"])
            new_avatar = row["avatar_url"] if avatar_url is None else validate_avatar_url(avatar_url)
            self._conn.execute(
                "UPDATE users SET nickname = ?, avatar_url = ? WHERE id = ?",
                (new_nick, new_avatar, uid),
            )
            updated = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return _row_to_account(updated)

    # ── Browser Sessions ────────────────────────────────────────────────
    def create_browser_session(self, uid: str) -> tuple[str, str]:
        now = time.time()
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self._lock, self._conn:
            row = self._conn.execute("SELECT auth_version FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise LookupError("用户不存在")
            self._conn.execute(
                "INSERT INTO browser_sessions (id_digest, user_id, auth_version, csrf_token, expires_at) VALUES (?, ?, ?, ?, ?)",
                (_sha256_hex(sid), uid, row["auth_version"], csrf, now + BROWSER_SESSION_TTL_SECONDS),
            )
        return sid, csrf

    def resolve_browser_session(self, sid: str) -> tuple[dict[str, Any] | None, str]:
        if not sid:
            return None, ""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT u.*, s.csrf_token, s.auth_version AS sess_ver, s.expires_at
                FROM browser_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.id_digest = ?
                """,
                (_sha256_hex(sid),),
            ).fetchone()
            if row is None or row["expires_at"] <= now or row["sess_ver"] != row["auth_version"]:
                return None, ""
            return _row_to_account(row), row["csrf_token"]

    def delete_browser_session(self, sid: str) -> None:
        if not sid:
            return
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM browser_sessions WHERE id_digest = ?", (_sha256_hex(sid),))

    # ── Grants / Tokens ─────────────────────────────────────────────────
    def _issue_grant_locked(self, uid: str, *, family: str | None = None) -> dict[str, Any]:
        now = time.time()
        user_row = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if user_row is None:
            raise LookupError("用户不存在")
        access_token = "cpa_" + secrets.token_urlsafe(32)
        refresh_token = "cpr_" + secrets.token_urlsafe(32)
        grant_id = str(uuid.uuid4())
        fam = family or str(uuid.uuid4())
        self._conn.execute(
            """
            INSERT INTO grants (id, family, user_id, auth_version, access_digest, refresh_digest, access_expires_at, refresh_expires_at, revoked)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                grant_id,
                fam,
                uid,
                user_row["auth_version"],
                _sha256_hex(access_token),
                _sha256_hex(refresh_token),
                now + ACCESS_TTL_SECONDS,
                now + REFRESH_TTL_SECONDS,
            ),
        )
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": ACCESS_TTL_SECONDS,
            "account": _row_to_account(user_row),
        }

    def resolve_access_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT u.*, g.auth_version AS grant_ver, g.access_expires_at, g.revoked
                FROM grants g
                JOIN users u ON u.id = g.user_id
                WHERE g.access_digest = ?
                """,
                (_sha256_hex(token),),
            ).fetchone()
            if (
                row is None
                or row["revoked"]
                or row["access_expires_at"] <= now
                or row["grant_ver"] != row["auth_version"]
            ):
                return None
            return _row_to_account(row)

    def rotate_refresh_token(self, refresh_token: str) -> dict[str, Any] | None:
        if not refresh_token:
            return None
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT g.*, u.auth_version AS current_ver
                FROM grants g
                JOIN users u ON u.id = g.user_id
                WHERE g.refresh_digest = ?
                """,
                (_sha256_hex(refresh_token),),
            ).fetchone()
            if row is None:
                return None
            if row["revoked"] or row["refresh_expires_at"] <= now or row["auth_version"] != row["current_ver"]:
                # Replay or invalidated grant: revoke the entire family.
                self._conn.execute("UPDATE grants SET revoked = 1 WHERE family = ?", (row["family"],))
                return None
            self._conn.execute("UPDATE grants SET revoked = 1 WHERE id = ?", (row["id"],))
            return self._issue_grant_locked(row["user_id"], family=row["family"])

    def revoke_tokens(self, *, access_token: str = "", refresh_token: str = "") -> None:
        with self._lock, self._conn:
            for token, col in ((access_token, "access_digest"), (refresh_token, "refresh_digest")):
                if not token:
                    continue
                row = self._conn.execute(f"SELECT family FROM grants WHERE {col} = ?", (_sha256_hex(token),)).fetchone()
                if row is not None:
                    self._conn.execute("UPDATE grants SET revoked = 1 WHERE family = ?", (row["family"],))

    # ── Tickets (PKCE) ──────────────────────────────────────────────────
    def create_ticket(self, code_challenge: str) -> str:
        challenge = str(code_challenge or "").strip()
        if not challenge.isascii() or not 32 <= len(challenge) <= 128:
            raise ValueError("无效的 code_challenge")
        now = time.time()
        tid = secrets.token_urlsafe(24)
        with self._lock, self._conn:
            self._prune_locked(now)
            self._conn.execute(
                "INSERT INTO tickets (id, code_challenge, status, expires_at) VALUES (?, ?, 'pending', ?)",
                (tid, challenge, now + TICKET_TTL_SECONDS),
            )
        return tid

    def get_ticket(self, ticket_id: str) -> sqlite3.Row | None:
        if not ticket_id:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None or row["expires_at"] <= now:
                return None
            return row

    def approve_ticket(self, ticket_id: str, uid: str) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None or row["expires_at"] <= now or row["status"] != "pending":
                raise ValueError("登录票据已失效，请重新发起登录")
            user = self._conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if user is None:
                raise LookupError("用户不存在")
            issued = self._issue_grant_locked(uid)
            self._conn.execute(
                "UPDATE tickets SET status = 'approved', user_id = ?, auth_version = ?, expires_at = ? WHERE id = ?",
                (uid, user["auth_version"], now + TICKET_DELIVERY_TTL_SECONDS, ticket_id),
            )
            self._deliveries[ticket_id] = _TicketDelivery(
                payload={"status": "approved", **issued},
                expires_at=now + TICKET_DELIVERY_TTL_SECONDS,
            )
            return issued["account"]

    def deny_ticket(self, ticket_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE tickets SET status = 'denied' WHERE id = ? AND status = 'pending'",
                (ticket_id,),
            )

    def poll_ticket(self, ticket_id: str, code_verifier: str) -> tuple[int, dict[str, Any]]:
        if not code_verifier or not code_verifier.isascii():
            return 403, {"error": "缺少或无效的 PKCE 校验码"}
        now = time.time()
        with self._lock, self._conn:
            self._prune_locked(now)
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None or row["expires_at"] <= now:
                return 404, {"status": "expired", "message": "登录票据已过期"}
            if not hmac.compare_digest(_pkce_s256(code_verifier), row["code_challenge"]):
                return 403, {"error": "PKCE 校验失败"}
            status = row["status"]
            if status == "pending":
                return 200, {"status": "pending"}
            if status == "denied":
                return 200, {"status": "denied", "message": "已在浏览器中取消授权"}
            if status == "approved":
                delivery = self._deliveries.get(ticket_id)
                if delivery is None or delivery.expires_at <= now:
                    return 404, {"status": "expired", "message": "登录票据已过期"}
                return 200, delivery.payload
            return 404, {"status": "expired"}


class _AuthHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second process silently bind an already
    # listening port instead of failing with EADDRINUSE.
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler_cls, *, db: AuthDatabase, public_base_url: str):
        self.db = db
        self.public_base_url = public_base_url.rstrip("/")
        super().__init__(address, handler_cls)
        if not self.public_base_url:
            self.public_base_url = f"http://{address[0]}:{self.server_port}"


def make_handler(db: AuthDatabase, *, public_base_url: str = "") -> type[BaseHTTPRequestHandler]:
    class AuthHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _base_url(self) -> str:
            return (public_base_url or getattr(self.server, "public_base_url", "")
                    or f"http://127.0.0.1:{self.server.server_port}").rstrip("/")

        def _check_request(self, *, write: bool = False) -> bool:
            base = self._base_url()
            hosts = self.headers.get_all("Host", [])
            origins = self.headers.get_all("Origin", [])
            browser_write = write and self.path.startswith("/sso/api/")
            if (len(hosts) != 1 or any(c in hosts[0] for c in "/?#")
                    or not same_http_origin(f"{urlsplit(base).scheme}://{hosts[0]}", base)):
                self._send_json(403, {"error": "非法服务地址"})
                return False
            if (browser_write and not origins) or (origins and (
                    len(origins) != 1 or not same_http_origin(origins[0], base)
                    or origins[0].count("/") != 2 or "?" in origins[0] or "#" in origins[0])):
                self._send_json(403, {"error": "非法请求来源"})
                return False
            if write and (len(self.headers.get_all("Content-Type", [])) != 1
                          or self.headers.get_content_type() != "application/json"):
                self._send_json(415, {"error": "请求必须使用 application/json"})
                return False
            if write and not db.check_rate_limit(f"write:{self.client_address[0]}", limit=60):
                self._send_json(429, {"error": "操作过于频繁，请稍后再试"})
                return False
            return True

        def _cookie_header(self, header: str) -> str:
            return header + ("; Secure" if urlsplit(self._base_url()).scheme == "https" else "")

        def _send_json(self, code: int, payload: dict[str, Any], *, cookies: list[str] | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            for header in cookies or []:
                self.send_header("Set-Cookie", self._cookie_header(header))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, code: int, html: str, *, cookies: list[str] | None = None) -> None:
            raw = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for header in cookies or []:
                self.send_header("Set-Cookie", self._cookie_header(header))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if length <= 0 or length > 1024 * 1024:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def _cookie_value(self, name: str) -> str:
            raw = self.headers.get("Cookie") or ""
            if not raw:
                return ""
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw)
            except http.cookies.CookieError:
                return ""
            morsel = jar.get(name)
            return morsel.value if morsel is not None else ""

        def _bearer_token(self) -> str:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return ""

        def _set_session_cookie(self, sid: str) -> str:
            return f"{COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age={BROWSER_SESSION_TTL_SECONDS}"

        def _clear_session_cookie(self) -> str:
            return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

        # ── Routes ──────────────────────────────────────────────────────
        def do_GET(self) -> None:  # noqa: N802
            if not self._check_request():
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/health":
                self._send_json(200, {"ok": True, "service": SERVICE_NAME})
                return

            if path == "/sso/authorize":
                ticket_id = (query.get("ticket") or [""])[0].strip()
                force_switch = (query.get("switch") or ["0"])[0] in {"1", "true", "yes"}
                ticket = db.get_ticket(ticket_id)
                sid = self._cookie_value(COOKIE_NAME)
                account, csrf = db.resolve_browser_session(sid)
                if not csrf:
                    csrf = secrets.token_urlsafe(24)
                context = {
                    "valid": ticket is not None and ticket["status"] == "pending",
                    "ticket": ticket_id,
                    "force_switch": force_switch,
                    "account": account,
                    "csrf": csrf,
                    "error": "登录票据已过期或无效，请回到桌面端重试。" if (ticket is None or ticket["status"] != "pending") else "",
                }
                cookies = [f"cp_csrf={csrf}; Path=/; HttpOnly; SameSite=Lax"]
                self._send_html(200, render_authorize_page(context), cookies=cookies)
                return

            if path.startswith("/api/auth/tickets/"):
                ticket_id = path[len("/api/auth/tickets/"):].strip()
                verifier = (self.headers.get("X-Code-Verifier") or "").strip()
                status_code, payload = db.poll_ticket(ticket_id, verifier)
                self._send_json(status_code, payload)
                return

            if path == "/api/auth/me":
                account = db.resolve_access_token(self._bearer_token())
                if account is None:
                    self._send_json(401, {"error": "未登录或令牌已过期"})
                    return
                self._send_json(200, {"account": account})
                return

            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_request(write=True):
                return
            parsed = urlsplit(self.path)
            path = parsed.path

            if path == "/api/auth/tickets":
                data = self._read_json()
                try:
                    tid = db.create_ticket(str(data.get("code_challenge") or ""))
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                switch_flag = "1" if data.get("switch") else "0"
                authorize_url = f"{self._base_url()}/sso/authorize?ticket={quote(tid)}&switch={switch_flag}"
                self._send_json(200, {
                    "ticket_id": tid,
                    "authorize_url": authorize_url,
                    "expires_in": TICKET_TTL_SECONDS,
                })
                return

            if path == "/api/auth/token/refresh":
                data = self._read_json()
                token = str(data.get("refresh_token") or "").strip()
                rotated = db.rotate_refresh_token(token)
                if rotated is None:
                    self._send_json(401, {"error": "刷新令牌已失效"})
                    return
                self._send_json(200, rotated)
                return

            if path == "/api/auth/logout":
                data = self._read_json()
                db.revoke_tokens(
                    access_token=self._bearer_token(),
                    refresh_token=str(data.get("refresh_token") or "").strip(),
                )
                self._send_json(200, {"ok": True})
                return

            if path.startswith("/sso/api/"):
                # Verify CSRF token against session cookie or cp_csrf cookie.
                sent_csrf = (self.headers.get("X-CSRF-Token") or "").strip()
                sid = self._cookie_value(COOKIE_NAME)
                sess_account, sess_csrf = db.resolve_browser_session(sid)
                expected_csrf = sess_csrf or self._cookie_value("cp_csrf")
                if (not expected_csrf or not sent_csrf or not expected_csrf.isascii()
                        or not sent_csrf.isascii() or not hmac.compare_digest(sent_csrf, expected_csrf)):
                    self._send_json(403, {"error": "CSRF 校验失败，请刷新页面重试"})
                    return

                action = path[len("/sso/api/"):]
                data = self._read_json()
                ticket_id = str(data.get("ticket") or "").strip()
                ip = self.client_address[0] if self.client_address else "local"

                if action == "register":
                    if not db.check_rate_limit(f"reg:{ip}", limit=15, window_seconds=60):
                        self._send_json(429, {"error": "操作过于频繁，请稍后再试"})
                        return
                    try:
                        account = db.register_user(
                            str(data.get("username") or ""),
                            str(data.get("password") or ""),
                            nickname=str(data.get("nickname") or ""),
                            email=str(data.get("email") or ""),
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    try:
                        approved = db.approve_ticket(ticket_id, account["uid"])
                    except (ValueError, LookupError) as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    if sid:
                        db.delete_browser_session(sid)
                    new_sid, new_csrf = db.create_browser_session(account["uid"])
                    self._send_json(
                        200,
                        {"approved": True, "account": approved, "csrf": new_csrf},
                        cookies=[self._set_session_cookie(new_sid)],
                    )
                    return

                if action == "login":
                    uname_raw = str(data.get("username") or "").strip().lower()
                    if not db.check_rate_limit(f"login:{ip}", limit=25, window_seconds=60) or (
                        uname_raw and not db.check_rate_limit(f"login_user:{uname_raw}", limit=25, window_seconds=60)
                    ):
                        self._send_json(429, {"error": "登录尝试过于频繁，请稍后再试"})
                        return
                    account = db.authenticate_user(
                        str(data.get("username") or ""),
                        str(data.get("password") or ""),
                    )
                    if account is None:
                        self._send_json(401, {"error": "用户名或密码不正确"})
                        return
                    try:
                        approved = db.approve_ticket(ticket_id, account["uid"])
                    except (ValueError, LookupError) as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    if sid:
                        db.delete_browser_session(sid)
                    new_sid, new_csrf = db.create_browser_session(account["uid"])
                    self._send_json(
                        200,
                        {"approved": True, "account": approved, "csrf": new_csrf},
                        cookies=[self._set_session_cookie(new_sid)],
                    )
                    return

                if action == "approve":
                    if sess_account is None:
                        self._send_json(401, {"error": "登录状态已失效，请重新登录"})
                        return
                    try:
                        approved = db.approve_ticket(ticket_id, sess_account["uid"])
                    except (ValueError, LookupError) as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    self._send_json(200, {"approved": True, "account": approved, "csrf": sess_csrf})
                    return

                if action == "deny":
                    if ticket_id:
                        db.deny_ticket(ticket_id)
                    self._send_json(200, {"denied": True})
                    return

                if action == "logout":
                    db.delete_browser_session(sid)
                    fresh_csrf = secrets.token_urlsafe(24)
                    self._send_json(
                        200,
                        {"ok": True, "csrf": fresh_csrf},
                        cookies=[
                            self._clear_session_cookie(),
                            f"cp_csrf={fresh_csrf}; Path=/; HttpOnly; SameSite=Lax",
                        ],
                    )
                    return

            self._send_json(404, {"error": "not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            if not self._check_request(write=True):
                return
            parsed = urlsplit(self.path)
            if parsed.path == "/api/auth/me":
                account = db.resolve_access_token(self._bearer_token())
                if account is None:
                    self._send_json(401, {"error": "未登录或令牌已过期"})
                    return
                data = self._read_json()
                nickname = data.get("nickname") if "nickname" in data else None
                avatar_url = data.get("avatar_url") if "avatar_url" in data else None
                try:
                    updated = db.update_profile(
                        account["uid"],
                        nickname=str(nickname) if nickname is not None else None,
                        avatar_url=str(avatar_url) if avatar_url is not None else None,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"account": updated})
                return
            self._send_json(404, {"error": "not found"})

    return AuthHandler


def create_server(host: str = "127.0.0.1", port: int = 8765, db_path: Path | str | None = None) -> _AuthHTTPServer:
    from .. import userdirs

    resolved_db = db_path if db_path is not None else (userdirs.path("account") / "auth.db")
    db = AuthDatabase(resolved_db)
    public_url = f"http://{host}:{port}" if port else ""
    handler = make_handler(db, public_base_url=public_url)
    return _AuthHTTPServer((host, port), handler, db=db, public_base_url=public_url)


def main(argv: list[str] | None = None) -> int:
    from .. import userdirs

    parser = argparse.ArgumentParser(description="CodePulse local SQLite SSO auth server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default=str(userdirs.path("account") / "auth.db"))
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port, db_path=args.db)
    print(f"CodePulse Auth Server listening on http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
