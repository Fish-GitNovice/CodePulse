"""Tests for field-level AES-256-GCM encryption and encrypted session storage."""

from __future__ import annotations

import json
import time

import pytest

from codepulse.account import AuthAccount, AuthSession, AuthTokens, FileSessionStorage, KeyMismatchError
from codepulse.account.crypto import AccountKeyring, SEALED_MARK


def test_keyring_seal_unseal_roundtrip_and_aad_binding(tmp_path):
    ring = AccountKeyring(tmp_path)
    sealed = ring.seal_text("secret-token-123", purpose="session", resource="session.json", field_path="tokens.access_token")
    assert isinstance(sealed, dict) and SEALED_MARK in sealed
    assert "secret-token-123" not in json.dumps(sealed)

    plain = ring.unseal_text(sealed, purpose="session", resource="session.json", field_path="tokens.access_token")
    assert plain == "secret-token-123"

    # Transplanting ciphertext to another field path must fail AAD verification.
    with pytest.raises(KeyMismatchError):
        ring.unseal_text(sealed, purpose="session", resource="session.json", field_path="tokens.refresh_token")


def test_keyring_detects_key_mismatch(tmp_path):
    ring1 = AccountKeyring(tmp_path / "a")
    sealed = ring1.seal_text("tok", purpose="session", resource="session.json", field_path="tokens.access_token")

    ring2 = AccountKeyring(tmp_path / "b")
    ring2.seal_text("other", purpose="session", resource="session.json", field_path="tokens.access_token")
    with pytest.raises(KeyMismatchError):
        ring2.unseal_text(sealed, purpose="session", resource="session.json", field_path="tokens.access_token")


def test_file_session_storage_encrypts_tokens_and_clears(tmp_path):
    storage = FileSessionStorage(tmp_path)
    session = AuthSession(
        account=AuthAccount(uid="u-1", username="alice", nickname="Alice", email="alice@example.com"),
        tokens=AuthTokens(access_token="cpa_supersecret", refresh_token="cpr_superrefresh", expires_at=time.time() + 3600),
        server_url="http://127.0.0.1:8765",
    )
    path = storage.save(session)
    raw = path.read_text(encoding="utf-8")
    assert "cpa_supersecret" not in raw
    assert "cpr_superrefresh" not in raw
    assert "alice@example.com" in raw

    loaded = storage.load()
    assert loaded is not None
    assert loaded.account.uid == "u-1"
    assert loaded.account.nickname == "Alice"
    assert loaded.tokens.access_token == "cpa_supersecret"
    assert loaded.tokens.refresh_token == "cpr_superrefresh"

    storage.clear()
    assert storage.load() is None


def test_keyring_ignores_legacy_v1_keyblob_and_protector(tmp_path):
    (tmp_path / "protector.bin").write_bytes(b"legacy-dpapi-blob")
    (tmp_path / "keyblob").write_text(
        json.dumps({"version": 1, "key_id": "legacy", "slots": []}),
        encoding="utf-8",
    )
    ring = AccountKeyring(tmp_path)
    sealed = ring.seal_text("tok-v2", purpose="session", resource="session.json", field_path="tokens.access_token")
    assert ring.unseal_text(sealed, purpose="session", resource="session.json", field_path="tokens.access_token") == "tok-v2"
    assert (tmp_path / "protector.v2.bin").is_file()
    assert (tmp_path / "keyblob.v2").is_file()
    # Legacy files are left untouched.
    assert (tmp_path / "protector.bin").read_bytes() == b"legacy-dpapi-blob"
