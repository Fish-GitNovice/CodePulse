"""账号层：会话读写、按身份隔离的数据目录、目录切换的副作用。

这些用例都不碰 Qt、不碰网络：账号层是纯逻辑，界面只是它的调用方。
"""

import os

import pytest

from codepulse import userdirs
from codepulse.account import (
    AccountStore, AuthAccount, AuthSession, AuthTokens, activate, deactivate, masked_phone,
    seed_guest_config,
)


@pytest.fixture(autouse=True)
def restore_home():
    """`activate()` 直接改环境变量，跑完必须还原，否则会污染同进程的其它用例。"""
    before = os.environ.get("CODEPULSE_HOME")
    yield
    if before is None:
        os.environ.pop("CODEPULSE_HOME", None)
    else:
        os.environ["CODEPULSE_HOME"] = before


def make_session(*, uid="u-1", nickname="演示账号", phone="13800001234",
                 enterprise_id="", expires_in=3600, logged_in_at=1_700_000_000.0):
    account = AuthAccount(uid=uid, nickname=nickname, phone=phone, enterprise_id=enterprise_id,
                          account_type="enterprise" if enterprise_id else "personal",
                          enterprise_name="示例科技" if enterprise_id else "")
    return AuthSession(account=account,
                       auth=AuthTokens(access_token="A" * 40, refresh_token="R" * 40,
                                       expires_in=expires_in, refresh_expires_in=expires_in * 2,
                                       domain="127.0.0.1"),
                       accounts=[account], all_accounts=[account], logged_in_at=logged_in_at)


def sign_in(store, **kwargs):
    """把一份会话写进磁盘并重新载入 —— 等价于「刚完成一次登录」。"""
    session = make_session(**kwargs)
    store.storage.save(session)
    store.auth.restore()
    return session.account


@pytest.fixture
def store(tmp_path):
    instance = AccountStore(tmp_path / "home")
    yield instance
    instance.close()


# ── 显示 ──────────────────────────────────────────────────────────────
def test_masked_phone_hides_the_middle():
    assert masked_phone("13800001234") == "138****1234"
    assert masked_phone("") == ""


def test_display_name_prefers_nickname_then_phone_then_uid():
    assert AuthAccount(uid="u", nickname="小明", phone="1").display_name == "小明"
    assert AuthAccount(uid="u", phone="13800001234").display_name == "13800001234"
    assert AuthAccount(uid="u").display_name == "u"


# ── 会话 ──────────────────────────────────────────────────────────────
def test_session_survives_a_restart(store):
    account = sign_in(store)
    assert store.current().id == account.id
    fresh = AccountStore(store.root)
    assert fresh.current().uid == "u-1"
    assert fresh.session().auth.access_token == "A" * 40
    fresh.close()


def test_expired_access_token_still_counts_as_signed_in(store):
    """过期 ≠ 未登录：该做的是刷新，不是把人踢回登录页。"""
    account = sign_in(store, expires_in=1)
    store.session().auth.expires_at = 1.0        # 手动拨到过去
    assert account is not None
    assert store.current() is not None


def test_sign_out_drops_the_session_but_keeps_the_identity_directory(store):
    account = sign_in(store)
    home = store.home_for(account)
    home.mkdir(parents=True)
    store.sign_out()
    assert store.current() is None
    assert store.storage.logged_out()
    assert home.is_dir()          # 数据目录不删：重新登录同一个身份还能接回来


def test_logout_marker_survives_a_restart(store):
    sign_in(store)
    store.sign_out()
    assert AccountStore(store.root).current() is None


def test_switching_identity_reloads_a_different_session(store):
    sign_in(store)
    personal = store.current()
    sign_in(store, enterprise_id="ent-42", nickname="演示账号（示例科技）")
    enterprise = store.current()
    assert personal.id != enterprise.id
    assert enterprise.enterprise_id == "ent-42"


def test_a_corrupted_session_file_reads_as_signed_out(store):
    store.storage.path.parent.mkdir(parents=True, exist_ok=True)
    store.storage.path.write_text("{ not json", encoding="utf-8")
    assert store.current() is None
    assert AccountStore(store.root).current() is None


# ── 数据目录 ──────────────────────────────────────────────────────────
def test_identity_directories_are_distinct_per_enterprise(store):
    """同一个人换企业必须是两个目录，否则 A 的信任决定会留给 B。"""
    personal = make_session().account
    enterprise = make_session(enterprise_id="ent-42").account
    assert store.home_for(personal) != store.home_for(enterprise)
    assert personal.uid == enterprise.uid


def test_activate_points_the_home_at_the_account_directory(store):
    account = sign_in(store)
    home = activate(account, root=store.root)
    assert home == store.root / "users" / account.id
    assert home.is_dir()
    assert userdirs.home() == home
    deactivate(store.root)
    assert userdirs.home() == store.root


def test_first_activation_moves_the_legacy_local_data(tmp_path):
    root = tmp_path / "home"
    (root / "chats").mkdir(parents=True)
    (root / "chats" / "s.json").write_text("{}", encoding="utf-8")
    (root / "desktop.ini").write_text("[x]\n", encoding="utf-8")
    (root / "cache").mkdir()
    store = AccountStore(root)
    account = sign_in(store)

    home = activate(account, root=root)
    assert (home / "desktop.ini").read_text(encoding="utf-8") == "[x]\n"
    assert (home / "chats" / "s.json").exists()
    # 缓存是可重建的中间产物，不该跟着账号搬。
    assert (root / "cache").is_dir()
    assert not (root / "desktop.ini").exists()


def test_second_identity_starts_with_an_empty_directory(tmp_path):
    root = tmp_path / "home"
    store = AccountStore(root)
    first = sign_in(store)
    activate(first, root=root)
    (root / "users" / first.id / "marker").write_text("x", encoding="utf-8")
    deactivate()

    second = sign_in(store, enterprise_id="ent-42")
    home = activate(second, root=root)
    assert home != root / "users" / first.id
    assert not (home / "marker").exists()
    # 账号层自己的数据始终留在根目录，否则登出后就再也找不到它了。
    assert (root / "account" / "auth").is_dir()
    assert (root / "account" / "keyblob").exists()


def test_second_identity_gets_a_model_config_so_it_can_start(tmp_path):
    """新身份目录里没有 config.yaml 时，桌面端会直接以「配置错误」退出。

    模型清单属于这台机器上的这个人，不属于某个身份：新身份继承一份，剩下的
    在设置里改。
    """
    root = tmp_path / "home"
    store = AccountStore(root)
    first = sign_in(store)
    first_home = activate(first, root=root)
    (first_home / "config.yaml").write_text("providers: []\n", encoding="utf-8")
    deactivate(root)

    second = sign_in(store, enterprise_id="ent-42")
    second_home = activate(second, root=root)
    assert (second_home / "config.yaml").read_text(encoding="utf-8") == "providers: []\n"
    store.close()


def test_switching_directories_moves_the_trust_stores_with_the_account(store):
    """信任库路径是**导入期**常量，切目录必须重算，否则会跨账号串号。

    串号的后果不是"看着别扭"：A 账号确认过的 hook/MCP/Skill 会在 B 账号里被当成
    已信任，等于把别人的放行决定继承下来。
    """
    from codepulse.hook import trust as hook_trust
    from codepulse.mcp import trust as mcp_trust
    from codepulse.permission import trust as permission_trust
    from codepulse.skills import trust as skill_trust

    account = sign_in(store)
    home = activate(account, root=store.root)
    assert hook_trust.DEFAULT_TRUST_PATH == home / "hook_trust.yaml"
    assert mcp_trust.DEFAULT_TRUST_PATH == home / "mcp_trust.yaml"
    assert permission_trust.DEFAULT_TRUST_PATH == home / "permission_trust.yaml"
    assert skill_trust.DEFAULT_TRUST_PATH == home / "skill_trust.yaml"

    deactivate(store.root)
    assert hook_trust.DEFAULT_TRUST_PATH == store.root / "hook_trust.yaml"
    assert mcp_trust.DEFAULT_TRUST_PATH == store.root / "mcp_trust.yaml"
    assert permission_trust.DEFAULT_TRUST_PATH == store.root / "permission_trust.yaml"
    assert skill_trust.DEFAULT_TRUST_PATH == store.root / "skill_trust.yaml"


def test_signing_out_borrows_a_model_config_for_the_guest_directory(tmp_path):
    """登录会把根目录的数据整体搬走（含 config.yaml）；退出登录回到游客身份后，
    根目录必须重新有得用，否则桌面端直接以「配置错误」退出。"""
    root = tmp_path / "home"
    store = AccountStore(root)
    account = sign_in(store)
    home = activate(account, root=root)
    (home / "config.yaml").write_text("providers: []\n", encoding="utf-8")
    deactivate(root)
    assert not (root / "config.yaml").exists()

    seeded = seed_guest_config(root)
    assert seeded == root / "config.yaml"
    assert seeded.read_text(encoding="utf-8") == "providers: []\n"
    # 已经有配置就不覆盖：游客自己改过的那份说了算。
    seeded.write_text("providers: [guest]\n", encoding="utf-8")
    assert seed_guest_config(root) is None
    assert (root / "config.yaml").read_text(encoding="utf-8") == "providers: [guest]\n"
    store.close()


# ── 加密状态 ──────────────────────────────────────────────────────────
def test_store_reports_the_encryption_scheme(tmp_path):
    store = AccountStore(tmp_path / "enc")
    label = store.encryption_label()
    assert "AES-256-GCM" in label
    assert "dpapi" in label or "file" in label
