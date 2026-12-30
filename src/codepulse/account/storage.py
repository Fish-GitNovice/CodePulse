"""Encrypted session persistence rooted at ``<account_dir>/session.json``.

Also keeps a small encrypted account book (``accounts.json``) so several
signed-in accounts can be remembered and switched back and forth without
going through the browser again.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..mutations import atomic_write, file_lock
from .crypto import AccountKeyring
from .session import AuthSession, KeyMismatchError

SESSION_FILENAME = "session.json"
ACCOUNTS_FILENAME = "accounts.json"
PURPOSE = "session"
ACCOUNT_PURPOSE = "account"
ACCOUNTS_VERSION = 1


class SessionWatcher:
    """Lightweight mtime poller for detecting sign-in/out from another process."""

    def __init__(self, path: Path, callback: Callable[[], None], interval: float = 1.5):
        self._path = Path(path)
        self._callback = callback
        self._interval = max(0.3, interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sig = self._stat_sig()

    def _stat_sig(self) -> tuple[bool, int, int]:
        try:
            st = self._path.stat()
            return (True, st.st_mtime_ns, st.st_size)
        except OSError:
            return (False, 0, 0)

    def start(self) -> "SessionWatcher":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, name="codepulse-session-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            sig = self._stat_sig()
            if sig != self._last_sig:
                self._last_sig = sig
                try:
                    self._callback()
                except Exception:
                    pass


class FileSessionStorage:
    """Persists the active AuthSession with field-level encrypted tokens."""

    def __init__(self, account_dir: Path, keyring: AccountKeyring | None = None):
        self.directory = Path(account_dir)
        self.keyring = keyring or AccountKeyring(self.directory)
        self._lock = threading.RLock()
        self.last_error: KeyMismatchError | None = None

    @property
    def session_path(self) -> Path:
        return self.directory / SESSION_FILENAME

    @property
    def accounts_path(self) -> Path:
        return self.directory / ACCOUNTS_FILENAME

    def encryption_label(self) -> str:
        return self.keyring.encryption_label

    def load(self) -> AuthSession | None:
        with self._lock, file_lock(self.session_path):
            self.last_error = None
            path = self.session_path
            if not path.is_file():
                return None
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            if not isinstance(raw, dict):
                return None
            try:
                return self._unseal_session(raw, resource=SESSION_FILENAME)
            except KeyMismatchError as exc:
                self.last_error = exc
                return None

    def save(self, session: AuthSession, *, remember: bool = True) -> Path:
        with self._lock, file_lock(self.session_path):
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = self._seal_session(session, resource=SESSION_FILENAME)
            path = self.session_path
            self._atomic_write(path, payload)
            self.last_error = None
            if remember:
                try:
                    self._upsert_account_locked(session)
                except OSError:
                    pass
            return path

    def replace_if_current(
        self, expected: AuthSession, replacement: AuthSession | None, *, forget: bool = False,
    ) -> tuple[bool, AuthSession | None]:
        """Only commit a network result if no other window changed the session."""
        with self._lock, file_lock(self.session_path):
            actual = self.load()
            if actual != expected:
                return False, actual
            if replacement is None:
                self.clear()
                if forget:
                    self.remove_account(expected.account.uid)
            else:
                self.save(replacement)
            return True, replacement

    def clear(self) -> None:
        with self._lock, file_lock(self.session_path):
            self.last_error = None
            try:
                self.session_path.unlink()
            except FileNotFoundError:
                pass

    # ── multi-account book ─────────────────────────────────────────────
    def load_accounts(self) -> list[AuthSession]:
        """Return every remembered account in the order they were saved."""
        with self._lock, file_lock(self.session_path):
            try:
                rows = self._read_accounts_locked()
            except OSError:
                return []
            sessions: list[AuthSession] = []
            for row in rows:
                try:
                    session = self._unseal_session(row, resource=ACCOUNTS_FILENAME, purpose=ACCOUNT_PURPOSE)
                except KeyMismatchError as exc:
                    self.last_error = exc
                    continue
                if session is not None:
                    sessions.append(session)
            return sessions

    def switch_to(self, uid: str) -> AuthSession | None:
        """Make the remembered account *uid* the active session."""
        with self._lock, file_lock(self.session_path):
            for session in self.load_accounts():
                if session.account.uid == uid:
                    self.save(session, remember=True)
                    return session
            return None

    def remove_account(self, uid: str) -> None:
        with self._lock, file_lock(self.session_path):
            rows = self._read_accounts_locked()
            kept = [
                row for row in rows
                if not (
                    isinstance(row, dict)
                    and isinstance(row.get("account"), dict)
                    and str(row["account"].get("uid") or "") == uid
                )
            ]
            if len(kept) != len(rows):
                self._write_accounts_locked(kept)

    def _upsert_account_locked(self, session: AuthSession) -> None:
        rows = self._read_accounts_locked()
        uid = session.account.uid
        rows = [
            row for row in rows
            if not (
                isinstance(row, dict)
                and isinstance(row.get("account"), dict)
                and str(row["account"].get("uid") or "") == uid
            )
        ]
        rows.append(self._seal_session(session, resource=ACCOUNTS_FILENAME, purpose=ACCOUNT_PURPOSE))
        self._write_accounts_locked(rows)

    def _read_accounts_locked(self) -> list[Any]:
        path = self.accounts_path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as exc:
            raise OSError("账号列表无法解析，已保留原文件") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
            raise OSError("账号列表格式无效，已保留原文件")
        return list(raw["accounts"])

    def _write_accounts_locked(self, rows: list[Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = {"version": ACCOUNTS_VERSION, "accounts": rows}
        self._atomic_write(self.accounts_path, payload)

    @staticmethod
    def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
        atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2), mode=0o600)

    def _seal_session(
        self,
        session: AuthSession,
        *,
        resource: str,
        purpose: str = PURPOSE,
    ) -> dict[str, Any]:
        data = session.to_dict()
        tokens = dict(data["tokens"])
        tokens["access_token"] = self.keyring.seal_text(
            tokens["access_token"],
            purpose=purpose,
            resource=resource,
            field_path="tokens.access_token",
        )
        if tokens.get("refresh_token"):
            tokens["refresh_token"] = self.keyring.seal_text(
                tokens["refresh_token"],
                purpose=purpose,
                resource=resource,
                field_path="tokens.refresh_token",
            )
        return {
            "version": 2,
            "server_url": data["server_url"],
            "updated_at": data["updated_at"] or time.time(),
            "account": data["account"],
            "tokens": tokens,
        }

    def _unseal_session(
        self,
        raw: dict[str, Any],
        *,
        resource: str,
        purpose: str = PURPOSE,
    ) -> AuthSession | None:
        tokens_raw = raw.get("tokens")
        if not isinstance(tokens_raw, dict):
            return None
        try:
            access = self.keyring.unseal_text(
                tokens_raw.get("access_token"),
                purpose=purpose,
                resource=resource,
                field_path="tokens.access_token",
            )
            refresh = self.keyring.unseal_text(
                tokens_raw.get("refresh_token"),
                purpose=purpose,
                resource=resource,
                field_path="tokens.refresh_token",
            )
            rebuilt = dict(raw)
            rebuilt["tokens"] = {
                **tokens_raw,
                "access_token": access,
                "refresh_token": refresh,
            }
            return AuthSession.from_dict(rebuilt)
        except ValueError:
            return None

    def watcher(self, callback: Callable[[], None]) -> SessionWatcher:
        return SessionWatcher(self.session_path, callback)
