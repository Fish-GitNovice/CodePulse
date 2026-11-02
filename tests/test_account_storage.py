"""会话落盘：原子写、revision、登出标记、备份、外部变更监听。

这些性质对应的是「进程被杀 / 两个窗口同时写 / 上次登出没清干净」这几类真实事故，
不是理论洁癖。断言方式尽量走磁盘上的字节（有没有明文、标记文件在不在），
而不是只看内存里的对象。
"""

import json
import sys
import time

import pytest

from codepulse.account import crypto
from codepulse.account.session import AuthAccount, AuthSession, AuthTokens
from codepulse.account.storage import FileSessionStorage, SessionWatcher, StaleRevision, StorageError


def make_session(token="A" * 40, *, uid="u-1", nickname="小明", domain="127.0.0.1"):
    return AuthSession(
        account=AuthAccount(uid=uid, nickname=nickname, phone="13800001234"),
        auth=AuthTokens(access_token=token, refresh_token="R" * 40, expires_in=3600,
                        refresh_expires_in=7200, domain=domain),
        accounts=[AuthAccount(uid=uid, nickname=nickname)],
        all_accounts=[AuthAccount(uid=uid, nickname=nickname)],
    )


@pytest.fixture
def storage(tmp_path):
    return FileSessionStorage(tmp_path / "account")


# ── 读写 ──────────────────────────────────────────────────────────────
def test_save_then_load_roundtrips(storage):
    revision = storage.save(make_session())
    assert revision >= 1
    loaded = storage.load()
    assert loaded is not None and loaded.account.uid == "u-1"
    assert loaded.auth.access_token == "A" * 40


def test_tokens_and_nickname_never_hit_the_disk_in_plaintext(storage):
    session = make_session()
    storage.save(session)
    raw = storage.path.read_text(encoding="utf-8")
    assert session.auth.access_token not in raw
    assert session.auth.refresh_token not in raw
    assert "小明" not in raw
    assert "13800001234" not in raw
    # 但结构本身可读：域名、有效期这些诊断信息必须能直接看到。
    record = json.loads(raw)
    assert record["auth"]["domain"] == "127.0.0.1"
    assert record["auth"]["expires_in"] == 3600


def test_file_is_readable_by_owner_only(storage):
    """POSIX 上靠 0600 权限位；Windows 上真正的边界是用户配置目录的 ACL + DPAPI。"""
    storage.save(make_session())
    if sys.platform == "win32":
        pytest.skip("Windows 的 chmod 只改只读位，隔离由用户目录 ACL 与 DPAPI 提供")
    assert storage.path.stat().st_mode & 0o077 == 0


def test_saving_again_bumps_the_revision(storage):
    first = storage.save(make_session())
    second = storage.save(make_session("B" * 40))
    assert second == first + 1
    assert json.loads(storage.path.read_text(encoding="utf-8"))["revision"] == second


def test_save_refuses_when_the_disk_copy_is_newer(storage):
    first = storage.save(make_session())
    other = FileSessionStorage(storage.config_dir)
    other.save(make_session("B" * 40), expected_revision=first)   # 另一个进程写了一次
    with pytest.raises(StaleRevision):
        storage.save(make_session("C" * 40), expected_revision=first)


def test_session_without_a_token_is_refused(storage):
    with pytest.raises(StorageError, match="没有可用的访问令牌"):
        storage.save(make_session(""))


def test_missing_file_reads_as_signed_out(storage):
    assert storage.load() is None


def test_corrupted_file_is_quarantined_instead_of_being_overwritten(storage):
    storage.save(make_session())
    storage.path.write_text("{ not json", encoding="utf-8")
    assert storage.load() is None
    # 原始字节必须还在（改名保留），否则出了问题无从回滚。
    kept = list(storage.dir.glob("codepulse-desktop.info.corrupt-*"))
    assert kept and kept[0].read_text(encoding="utf-8") == "{ not json"


def test_session_encrypted_by_another_key_is_quarantined(storage, tmp_path):
    storage.save(make_session())
    # 换掉数据密钥：能读文件、但解不开。必须是**新实例**——同一个进程里的旧实例
    # 已经把数据密钥缓存在内存里，删文件不会让它忘掉。
    (storage.config_dir / crypto.KEYBLOB_NAME).unlink()
    (storage.config_dir / crypto.PROTECTOR_NAME).unlink()
    fresh = FileSessionStorage(storage.config_dir)
    assert fresh.load() is None
    assert list(storage.dir.glob("codepulse-desktop.info.key-mismatch-*"))


# ── 登出标记 ──────────────────────────────────────────────────────────
def test_logout_marker_hides_the_session_even_if_the_file_survives(storage):
    storage.save(make_session())
    token = storage.begin_logout()
    assert token and storage.logged_out()
    # 文件仍在，但标记存在即视为未登录：这就是「登出不会因崩溃而复活」。
    assert storage.path.exists()
    assert storage.load() is None


def test_finish_logout_moves_the_session_to_a_backup(storage):
    storage.save(make_session())
    token = storage.begin_logout()
    assert storage.finish_logout(token) is True
    assert not storage.path.exists()
    backups = list(storage.dir.glob("codepulse-desktop.*.info"))
    assert len(backups) == 1
    # 备份里仍然是密文，可以直接拿去做取证/回滚。
    assert "A" * 40 not in backups[0].read_text(encoding="utf-8")


def test_finish_logout_gives_up_when_another_process_signed_in(storage):
    storage.save(make_session())
    token = storage.begin_logout()
    storage.begin_logout()                    # 另一个进程重新登录，标记被覆盖
    assert storage.finish_logout(token) is False
    assert storage.path.exists()


def test_late_logout_cleanup_preserves_a_real_new_login(storage):
    storage.save(make_session())
    token = storage.begin_logout()
    other = FileSessionStorage(storage.config_dir)
    other.save(make_session("B" * 40, uid="new-user"))
    assert not storage.logged_out()
    assert storage.finish_logout(token) is False
    assert storage.load().account.uid == "new-user"


def test_saving_clears_a_stale_logout_marker(storage):
    storage.save(make_session())
    storage.begin_logout()
    storage.save(make_session("B" * 40))
    assert not storage.logged_out()
    assert storage.load() is not None


def test_backups_are_pruned_to_five(storage):
    for index in range(8):
        storage.save(make_session(f"{index:040d}"))
        storage.finish_logout(storage.begin_logout())
    assert len(list(storage.dir.glob("codepulse-desktop.*.info"))) <= 5


# ── 监听 ──────────────────────────────────────────────────────────────
def test_watcher_fires_only_after_an_external_change(storage, monkeypatch):
    storage.save(make_session())
    hits = []
    watcher = SessionWatcher(storage, lambda: hits.append(1))
    assert watcher.poll_once() is False           # 基准：没变
    other = FileSessionStorage(storage.config_dir)
    other.save(make_session("B" * 40))
    # 刚写完的 300ms 内是「自写静默窗口」；跨进程的真实场景里另一个进程有自己的
    # 时钟，这里把时钟推过去模拟「静默窗口已过」。
    later = time.time() + 5
    monkeypatch.setattr(storage, "_clock", lambda: later)
    assert watcher.poll_once() is True
    assert hits == [1]
    assert watcher.poll_once() is False           # 不重复报


def test_watcher_ignores_its_own_write_window(storage, monkeypatch):
    storage.save(make_session())
    now = {"value": 1000.0}
    storage._clock = lambda: now["value"]
    watcher = SessionWatcher(storage, lambda: None)
    storage.save(make_session("B" * 40))          # 自己写的：_writing_until 生效
    assert watcher.poll_once() is False
    now["value"] += 1.0                            # 过了静默窗口，外部变化才该报
    storage.path.touch()
    assert watcher.poll_once() is True


def test_watcher_thread_starts_and_stops_cleanly(storage):
    storage.save(make_session())
    hits = []
    watcher = storage.watcher(lambda: hits.append(1)).start()
    try:
        FileSessionStorage(storage.config_dir).save(make_session("B" * 40))
        deadline = time.time() + 3
        while time.time() < deadline and not hits:
            time.sleep(0.05)
    finally:
        watcher.stop()
    assert hits
    assert watcher._thread is None
