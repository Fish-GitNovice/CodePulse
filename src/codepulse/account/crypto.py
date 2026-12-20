"""Field-level AES-256-GCM encryption backed by a DPAPI-protected data key.

Three-layer envelope:
1. ``protector.v2.bin``: 32-byte master key wrapped with Windows DPAPI
   (or owner-only file permissions on non-Windows platforms).
2. ``keyblob.v2``: JSON containing the 32-byte data key wrapped with the protector.
3. Individual sensitive fields sealed with AES-256-GCM + AAD bound to
   ``purpose | resource | field_path`` so ciphertext cannot be transplanted
   across fields or session files.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .session import KeyMismatchError

SUITE = 1
KEY_BYTES = 32
NONCE_BYTES = 12
SEALED_MARK = "$sealed"
# Use versioned filenames so legacy v1 ``keyblob`` / ``protector.bin`` files in
# ``~/.codepulse/account`` never collide with the v2 DPAPI entropy and format.
KEYBLOB_NAME = "keyblob.v2"
PROTECTOR_NAME = "protector.v2.bin"
LEGACY_KEYBLOB_NAME = "keyblob"
LEGACY_PROTECTOR_NAME = "protector.bin"
PROTECTOR_PURPOSE = "codepulse-account-protector-v2"


def derive_key_id(key: bytes) -> str:
    """Short non-secret fingerprint for fast key-mismatch detection."""
    return hashlib.sha256(key).hexdigest()[:16]


def _make_aad(purpose: str, resource: str, field_path: str) -> bytes:
    payload = f"v{SUITE}|{purpose}|{resource}|{field_path}"
    return payload.encode("utf-8")


# ── Platform protector (DPAPI on Windows) ───────────────────────────────
def _dpapi_available() -> bool:
    return sys.platform == "win32"


if _dpapi_available():
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    def _dpapi_protect(data: bytes) -> bytes:
        in_buf = ctypes.create_string_buffer(data, len(data))
        in_blob = _DATA_BLOB(len(data), in_buf)
        entropy_bytes = PROTECTOR_PURPOSE.encode("utf-8")
        ent_buf = ctypes.create_string_buffer(entropy_bytes, len(entropy_bytes))
        ent_blob = _DATA_BLOB(len(entropy_bytes), ent_buf)
        out_blob = _DATA_BLOB()
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "CodePulse Account Protector",
            ctypes.byref(ent_blob),
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError("CryptProtectData failed")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)

    def _dpapi_unprotect(blob: bytes) -> bytes:
        in_buf = ctypes.create_string_buffer(blob, len(blob))
        in_blob = _DATA_BLOB(len(blob), in_buf)
        entropy_bytes = PROTECTOR_PURPOSE.encode("utf-8")
        ent_buf = ctypes.create_string_buffer(entropy_bytes, len(entropy_bytes))
        ent_blob = _DATA_BLOB(len(entropy_bytes), ent_buf)
        out_blob = _DATA_BLOB()
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            0x01,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise KeyMismatchError("Windows DPAPI failed to unprotect account key")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            _kernel32.LocalFree(out_blob.pbData)
else:
    def _dpapi_protect(data: bytes) -> bytes:
        return data

    def _dpapi_unprotect(blob: bytes) -> bytes:
        if len(blob) != KEY_BYTES:
            raise KeyMismatchError("Invalid protector key length")
        return blob


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)


# ── Keyring ─────────────────────────────────────────────────────────────
class AccountKeyring:
    """Manages the per-installation master protector and AES-256-GCM data key."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self._lock = threading.RLock()
        self._data_key: bytes | None = None
        self._key_id: str | None = None

    @property
    def protector_path(self) -> Path:
        return self.directory / PROTECTOR_NAME

    @property
    def keyblob_path(self) -> Path:
        return self.directory / KEYBLOB_NAME

    @property
    def encryption_label(self) -> str:
        return "DPAPI + AES-256-GCM" if _dpapi_available() else "AES-256-GCM (本机密钥)"

    def _load_or_create_protector(self, *, create: bool) -> bytes:
        path = self.protector_path
        if path.is_file():
            raw = path.read_bytes()
            key = _dpapi_unprotect(raw)
            if len(key) != KEY_BYTES:
                raise KeyMismatchError("Account protector key is corrupted")
            return key
        if not create:
            raise KeyMismatchError("Account protector key is missing")
        key = secrets.token_bytes(KEY_BYTES)
        _atomic_write_bytes(path, _dpapi_protect(key))
        return key

    def _write_keyblob(self, protector: bytes, data_key: bytes, key_id: str) -> None:
        nonce = secrets.token_bytes(NONCE_BYTES)
        aad = _make_aad("wrap", KEYBLOB_NAME, "data_key")
        ct = AESGCM(protector).encrypt(nonce, data_key, aad)
        payload = {
            "suite": SUITE,
            "key_id": key_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "wrapped_key": base64.b64encode(ct).decode("ascii"),
        }
        _atomic_write_bytes(self.keyblob_path, json.dumps(payload, indent=2).encode("utf-8"))

    def _try_migrate_legacy_keyblob(self) -> tuple[bytes, str] | None:
        """Migrate pre-rename ``keyblob`` + ``protector.bin`` to v2 filenames without rotating the data key.

        Incompatible older v1 files (e.g. ``slots`` format or different DPAPI entropy)
        return ``None`` untouched so callers cleanly fall back to creating fresh v2 keys
        or raising ``KeyMismatchError``.
        """
        legacy_blob = self.directory / LEGACY_KEYBLOB_NAME
        legacy_protector_path = self.directory / LEGACY_PROTECTOR_NAME
        if not legacy_blob.is_file() or not legacy_protector_path.is_file():
            return None
        try:
            blob = json.loads(legacy_blob.read_text(encoding="utf-8"))
            if not isinstance(blob, dict) or "wrapped_key" not in blob:
                return None
            protector = _dpapi_unprotect(legacy_protector_path.read_bytes())
            if len(protector) != KEY_BYTES:
                return None
            nonce = base64.b64decode(blob["nonce"])
            ct = base64.b64decode(blob["wrapped_key"])
            expected_id = str(blob["key_id"])
            aad = _make_aad("wrap", LEGACY_KEYBLOB_NAME, "data_key")
            data_key = AESGCM(protector).decrypt(nonce, ct, aad)
        except (KeyError, ValueError, TypeError, OSError, InvalidTag, KeyMismatchError):
            return None
        if len(data_key) != KEY_BYTES or derive_key_id(data_key) != expected_id:
            return None
        # Persist v2 files using the same data_key so existing sealed tokens stay valid,
        # leaving legacy files intact on disk.
        try:
            v2_protector = self._load_or_create_protector(create=True)
            self._write_keyblob(v2_protector, data_key, expected_id)
        except OSError:
            pass
        return data_key, expected_id

    def _load_or_create_data_key(self, *, create: bool) -> tuple[bytes, str]:
        with self._lock:
            if self._data_key is not None and self._key_id is not None:
                return self._data_key, self._key_id

            blob_path = self.keyblob_path
            if blob_path.is_file():
                protector = self._load_or_create_protector(create=False)
                try:
                    blob = json.loads(blob_path.read_text(encoding="utf-8"))
                    nonce = base64.b64decode(blob["nonce"])
                    ct = base64.b64decode(blob["wrapped_key"])
                    expected_id = str(blob["key_id"])
                    aad = _make_aad("wrap", KEYBLOB_NAME, "data_key")
                    data_key = AESGCM(protector).decrypt(nonce, ct, aad)
                except (KeyError, ValueError, OSError, InvalidTag) as exc:
                    raise KeyMismatchError("Account keyblob cannot be unwrapped") from exc
                if len(data_key) != KEY_BYTES or derive_key_id(data_key) != expected_id:
                    raise KeyMismatchError("Account data key ID mismatch")
                self._data_key = data_key
                self._key_id = expected_id
                return data_key, expected_id

            migrated = self._try_migrate_legacy_keyblob()
            if migrated is not None:
                self._data_key, self._key_id = migrated
                return migrated

            if not create:
                raise KeyMismatchError("Account keyblob is missing")

            protector = self._load_or_create_protector(create=True)
            data_key = secrets.token_bytes(KEY_BYTES)
            key_id = derive_key_id(data_key)
            self._write_keyblob(protector, data_key, key_id)
            self._data_key = data_key
            self._key_id = key_id
            return data_key, key_id

    def seal_text(self, value: str, *, purpose: str, resource: str, field_path: str) -> dict[str, Any]:
        """Encrypt a string field into a self-describing sealed JSON object."""
        data_key, key_id = self._load_or_create_data_key(create=True)
        nonce = secrets.token_bytes(NONCE_BYTES)
        aad = _make_aad(purpose, resource, field_path)
        ct = AESGCM(data_key).encrypt(nonce, value.encode("utf-8"), aad)
        return {
            SEALED_MARK: SUITE,
            "key_id": key_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        }

    def unseal_text(self, value: Any, *, purpose: str, resource: str, field_path: str) -> str:
        """Decrypt a sealed field, or pass through a plain string."""
        if not isinstance(value, dict) or SEALED_MARK not in value:
            return str(value or "")
        data_key, key_id = self._load_or_create_data_key(create=False)
        blob_key_id = str(value.get("key_id") or "")
        if blob_key_id != key_id:
            raise KeyMismatchError(f"Key mismatch for {field_path}: expected {key_id}, got {blob_key_id}")
        try:
            nonce = base64.b64decode(value["nonce"])
            ct = base64.b64decode(value["ct"])
            aad = _make_aad(purpose, resource, field_path)
            plain = AESGCM(data_key).decrypt(nonce, ct, aad)
            return plain.decode("utf-8")
        except (KeyError, ValueError, InvalidTag) as exc:
            raise KeyMismatchError(f"Failed to decrypt field {field_path}") from exc
