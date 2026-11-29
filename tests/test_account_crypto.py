"""会话加密：字段级 AEAD、AAD 绑定、密钥环。

这里断言的都是「防搬运」性质：密文从 A 字段搬到 B 字段、从 A 会话搬到 B 会话、
从 A 机器搬到 B 机器，都必须解不开。它们是这套方案仅有的自证安全边界。
"""

import json
import os
import shutil
from pathlib import Path

import pytest

from codepulse.account import crypto
from codepulse.account.session import AuthAccount, AuthSession, AuthTokens, KeyMismatchError


def session(token="A" * 40, refresh="R" * 40, *, nickname="小明", phone="13800001234"):
    return AuthSession(
        account=AuthAccount(uid="u-1", nickname=nickname, phone=phone),
        auth=AuthTokens(access_token=token, refresh_token=refresh, expires_in=3600,
                        refresh_expires_in=7200, domain="127.0.0.1"),
        accounts=[AuthAccount(uid="u-1", nickname=nickname), AuthAccount(uid="u-2", nickname="乙")],
        all_accounts=[AuthAccount(uid="u-1", nickname=nickname), AuthAccount(uid="u-2", nickname="乙")],
    )


@pytest.fixture
def ring(tmp_path):
    return crypto.Keyring.load_or_create(tmp_path / "account")


@pytest.fixture
def codec(ring):
    return crypto.FieldCodec(ring.data_key, purpose="codepulse-auth-session",
                             resource_id="auth/codepulse-desktop.info")


# ── 基本往返 ──────────────────────────────────────────────────────────
def test_roundtrip_restores_every_sealed_field(codec):
    payload = codec.encode(session().to_dict())
    assert isinstance(payload["auth"]["access_token"], dict)
    back = AuthSession.from_dict(codec.decode(payload))
    assert back.auth.access_token == "A" * 40
    assert back.auth.refresh_token == "R" * 40
    assert back.account.nickname == "小明"
    assert back.account.phone == "13800001234"
    assert [item.nickname for item in back.all_accounts] == ["小明", "乙"]


def test_timestamps_and_domain_stay_readable(codec):
    """非敏感字段必须保持明文：排查「令牌为什么过期」时靠它们。"""
    payload = codec.encode(session().to_dict())
    assert payload["auth"]["expires_in"] == 3600
    assert payload["auth"]["domain"] == "127.0.0.1"
    assert payload["account"]["uid"] == "u-1"


def test_envelope_carries_suite_keyid_nonce_and_tag(codec, ring):
    sealed = codec.encode(session().to_dict())["auth"]["access_token"]
    assert sealed[crypto.SEALED_MARK] == crypto.SUITE
    assert sealed["key_id"] == ring.key_id
    assert len(sealed["nonce"]) >= 16 and len(sealed["auth_tag"]) >= 20


def test_same_plaintext_gets_a_fresh_nonce(codec):
    one = codec.encode(session().to_dict())["auth"]["access_token"]
    two = codec.encode(session().to_dict())["auth"]["access_token"]
    assert one["nonce"] != two["nonce"] and one["ciphertext"] != two["ciphertext"]


# ── 防搬运 ────────────────────────────────────────────────────────────
def test_ciphertext_cannot_move_between_fields(codec):
    payload = codec.encode(session().to_dict())
    payload["auth"]["refresh_token"] = payload["auth"]["access_token"]
    with pytest.raises(Exception):
        codec.decode(payload)


def test_ciphertext_cannot_move_between_resources(ring):
    """同一个数据密钥，但换个 resource_id 就解不开：A 账号的密文搬不到 B 账号文件。"""
    one = crypto.FieldCodec(ring.data_key, purpose="codepulse-auth-session",
                            resource_id="auth/a.info")
    two = crypto.FieldCodec(ring.data_key, purpose="codepulse-auth-session",
                            resource_id="auth/b.info")
    payload = one.encode(session().to_dict())
    with pytest.raises(Exception):
        two.decode(payload)


def test_ciphertext_cannot_move_between_purposes(ring):
    payload = crypto.FieldCodec(ring.data_key, purpose="other", resource_id="auth/a.info").encode(
        session().to_dict())
    with pytest.raises(Exception):
        crypto.FieldCodec(ring.data_key, purpose="codepulse-auth-session",
                          resource_id="auth/a.info").decode(payload)


def test_other_data_key_is_rejected_before_decryption(ring, tmp_path):
    other = crypto.Keyring.load_or_create(tmp_path / "other")
    payload = crypto.FieldCodec(ring.data_key, purpose="codepulse-auth-session",
                                resource_id="auth/a.info").encode(session().to_dict())
    with pytest.raises(KeyMismatchError):
        crypto.FieldCodec(other.data_key, purpose="codepulse-auth-session",
                          resource_id="auth/a.info").decode(payload)


# ── 密钥环 ────────────────────────────────────────────────────────────
def test_keyring_persists_across_instances(tmp_path):
    first = crypto.Keyring.load_or_create(tmp_path / "account")
    second = crypto.Keyring.load_or_create(tmp_path / "account")
    assert first.data_key == second.data_key
    assert first.key_id == second.key_id


def test_keyblob_does_not_contain_the_data_key(tmp_path):
    ring = crypto.Keyring.load_or_create(tmp_path / "account")
    blob = (tmp_path / "account" / crypto.KEYBLOB_NAME).read_bytes()
    assert ring.data_key not in blob
    record = json.loads(blob.decode("utf-8"))
    assert record["version"] == 1 and record["slots"][0]["type"] == "static-v1"
    assert record["key_id"] == ring.key_id


def test_keyring_refuses_a_foreign_protector(tmp_path):
    """换机器/换用户：protector 打不开 keyblob，必须报错而不是悄悄换一把新密钥。"""
    crypto.Keyring.load_or_create(tmp_path / "account")
    stash = tmp_path / "stash"
    shutil.copytree(tmp_path / "account", stash)
    # 抹掉 protector，模拟「keyblob 还在、本机 protector 变了」
    (tmp_path / "account" / crypto.PROTECTOR_NAME).unlink()
    with pytest.raises(KeyMismatchError):
        crypto.Keyring.load_or_create(tmp_path / "account")
    assert (stash / crypto.KEYBLOB_NAME).exists()


def test_protector_mode_is_reported_honestly(tmp_path):
    protector = crypto.Protector(tmp_path / "protector.bin").load_or_create()
    assert protector.mode in {"dpapi", "file"}
    if protector.mode == "file":
        # 降级路径至少要保证文件只有本人可读。
        assert os.stat(tmp_path / "protector.bin").st_mode & 0o077 == 0


def test_empty_secrets_are_left_alone(codec):
    """空字符串不加密（也不产出 ``$sealed`` 空壳），免得读出来变成 ``{}``。"""
    payload = codec.encode(session(token="").to_dict())
    assert payload["auth"]["access_token"] == ""


def test_production_default_scrypt_n_roundtrip(monkeypatch):
    """Verify the production default scrypt work factor (n=2**17) works end-to-end."""
    import hmac
    import secrets
    from codepulse.account import web_accounts

    monkeypatch.setattr(web_accounts, "_SCRYPT_N", 131072)
    salt = secrets.token_bytes(16)
    digest = web_accounts.password_hash("prod-smoke-pass!", salt)
    assert len(digest) == 32
    assert hmac.compare_digest(web_accounts.password_hash("prod-smoke-pass!", salt), digest)
    assert not hmac.compare_digest(web_accounts.password_hash("wrong-pass!", salt), digest)
