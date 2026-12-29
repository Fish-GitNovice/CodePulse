"""Field-level AES-256-GCM encryption backed by a platform-protected data key.

Three-layer envelope:
1. ``protector.v2.bin``: 32-byte master key wrapped with Windows DPAPI
   or an opaque reference to a system keyring entry on macOS/Linux.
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
import secrets
import sys
import threading
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..mutations import atomic_write_bytes, file_lock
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
    _crypt32.CryptProtectData.argtypes = (
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    )
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = (
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    )
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    _kernel32.LocalFree.restype = ctypes.c_void_p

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
        return _store_system_key(data)

    def _dpapi_unprotect(blob: bytes) -> bytes:
        return _read_system_key(blob)


_SYSTEM_REF = b"codepulse-keyring-v1:"


def _system_backend() -> Any:
    # Never use an arbitrary keyring plugin or plaintext fallback.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
        return Keyring()
    if sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring as SecretService
        return SecretService()
    raise KeyMismatchError("此平台没有可用的安全账号密钥库")


def _store_system_key(key: bytes) -> bytes:
    name = secrets.token_hex(24)
    try:
        backend = _system_backend()
        value = base64.b64encode(key).decode("ascii")
        backend.set_password(PROTECTOR_PURPOSE, name, value)
        if backend.get_password(PROTECTOR_PURPOSE, name) != value:
            raise KeyMismatchError("系统密钥库写入校验失败")
    except Exception as exc:
        raise KeyMismatchError("无法写入系统密钥库，请先解锁 Keychain 或 Secret Service") from exc
    return _SYSTEM_REF + name.encode("ascii")


def _read_system_key(ref: bytes) -> bytes:
    if not ref.startswith(_SYSTEM_REF) or len(ref) != len(_SYSTEM_REF) + 48:
        raise KeyMismatchError("无效的系统密钥引用")
    try:
        name = ref[len(_SYSTEM_REF):].decode("ascii")
        value = _system_backend().get_password(PROTECTOR_PURPOSE, name)
        key = base64.b64decode(value or "", validate=True)
        if len(key) != KEY_BYTES:
            raise KeyMismatchError("系统密钥库缺少账号密钥")
        return key
    except Exception as exc:
        raise KeyMismatchError("无法读取系统密钥库，请检查账号密钥并解锁密钥库") from exc


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    atomic_write_bytes(path, data, mode=0o600)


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
        return "DPAPI + AES-256-GCM" if _dpapi_available() else "系统密钥库 + AES-256-GCM"

    def _load_or_create_protector(self, *, create: bool) -> bytes:
        path = self.protector_path
        if path.is_file():
            raw = path.read_bytes()
            if not _dpapi_available() and len(raw) == KEY_BYTES:
                # Migrate only after successfully opening the corresponding keyblob.
                if create and not self.keyblob_path.exists():
                    key = secrets.token_bytes(KEY_BYTES)
                    _atomic_write_bytes(path, _store_system_key(key))
                    return key
                return raw
            key = _dpapi_unprotect(raw) if _dpapi_available() else _read_system_key(raw)
            if len(key) != KEY_BYTES:
                raise KeyMismatchError("Account protector key is corrupted")
            return key
        if not create:
            raise KeyMismatchError("Account protector key is missing")
        key = secrets.token_bytes(KEY_BYTES)
        _atomic_write_bytes(path, _dpapi_protect(key) if _dpapi_available() else _store_system_key(key))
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
            original = legacy_protector_path.read_bytes()
            legacy_plain = not _dpapi_available() and len(original) == KEY_BYTES
            if _dpapi_available():
                protector = _dpapi_unprotect(original)
            elif legacy_plain:
                protector = original
            elif original.startswith(_SYSTEM_REF):
                protector = _read_system_key(original)
            else:
                return None
            if len(protector) != KEY_BYTES:
                return None
            nonce = base64.b64decode(blob["nonce"])
            ct = base64.b64decode(blob["wrapped_key"])
            expected_id = str(blob["key_id"])
            aad = _make_aad("wrap", LEGACY_KEYBLOB_NAME, "data_key")
            data_key = AESGCM(protector).decrypt(nonce, ct, aad)
        except KeyMismatchError:
            if not _dpapi_available():
                raise
            return None
        except (KeyError, ValueError, TypeError, OSError, InvalidTag):
            return None
        if len(data_key) != KEY_BYTES or derive_key_id(data_key) != expected_id:
            return None
        # Protect the legacy copy before committing v2. If interrupted, the next
        # attempt can reopen that verified keyring reference and finish migration.
        try:
            if legacy_plain:
                _atomic_write_bytes(legacy_protector_path, _store_system_key(protector))
            v2_protector = self._load_or_create_protector(create=True)
            self._write_keyblob(v2_protector, data_key, expected_id)
        except OSError as exc:
            raise KeyMismatchError("无法安全迁移旧账号密钥") from exc
        return data_key, expected_id

    def _load_or_create_data_key(self, *, create: bool) -> tuple[bytes, str]:
        with self._lock, file_lock(self.keyblob_path):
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
                if not _dpapi_available() and self.protector_path.read_bytes() == protector:
                    _atomic_write_bytes(self.protector_path, _store_system_key(protector))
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
