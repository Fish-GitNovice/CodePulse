"""会话管理器：提交、刷新调度、401 分支、登出。

这层最容易被写坏的不是「正常路径」，而是三类并发/时序问题，所以每条用例都对准
一个具体事故：旧登录结果把新登出覆盖掉、刷新风暴、一个后台 401 把用户踢下线。
"""

import json
import threading
import time

import pytest

from codepulse.account.manager import AuthManager, MAX_TIMER_SECONDS
from codepulse.account.protocol import AuthConfig, ExternalLinkAuthProvider
from codepulse.account.server import AuthServer
from codepulse.account.session import (
    AuthAccount, AuthError, AuthSession, AuthTokens, SignCanceled, UnauthorizedError,
)
from codepulse.account.storage import FileSessionStorage
from codepulse.account.storage import StorageError
from test_account_protocol import Browser


def make_session(token="A" * 40, *, uid="u-1", enterprise_id="", nickname="小明",
                 expires_in=3600, domain="127.0.0.1"):
    return AuthSession(
        account=AuthAccount(uid=uid, nickname=nickname, phone="13800001234",
                            enterprise_id=enterprise_id,
                            account_type="enterprise" if enterprise_id else "personal"),
        auth=AuthTokens(access_token=token, refresh_token="R" * 40, expires_in=expires_in,
                        refresh_expires_in=expires_in * 2, domain=domain),
        accounts=[AuthAccount(uid=uid, nickname=nickname)],
        all_accounts=[AuthAccount(uid=uid, nickname=nickname)],
    )


class StubProvider:
    """只实现管理器用得到的那几个方法。用于需要精确控制时序的场景。"""

    def __init__(self, session=None, *, config=None, delay=0.0, refresh_result=None,
                 honor_cancel=False):
        self.config = config or AuthConfig()
        self.session = session
        self.delay = delay
        self.refresh_result = refresh_result
        self.honor_cancel = honor_cancel
        self.login_calls = 0
        self.refresh_calls = 0
        self.logout_calls = 0
        self.switch_calls = 0

    def login(self, *, cancel=None, on_step=None, open_browser=True):
        self.login_calls += 1
        if self.honor_cancel and cancel is not None:
            if cancel.wait(self.delay):
                raise SignCanceled("登录已取消")
        else:
            time.sleep(self.delay)
        return self.session

    def refresh_session(self, base):
        self.refresh_calls += 1
        time.sleep(self.delay)
        if self.refresh_result is not None:
            return self.refresh_result
        return base.auth.renewed({"access_token": "N" * 40, "refresh_token": "S" * 40,
                                  "expires_in": 3600, "refresh_expires_in": 7200,
                                  "domain": base.auth.domain}, now=time.time())

    def remove_session(self, _session):
        self.logout_calls += 1
        return True

    def switch_account(self, base, target):
        self.switch_calls += 1
        return base.auth.renewed({"access_token": "W" * 40, "refresh_token": "X" * 40,
                                  "expires_in": 3600}, now=time.time())

    def close(self):
        return None


@pytest.fixture
def storage(tmp_path):
    return FileSessionStorage(tmp_path / "account")


def manager_for(storage, provider, **kwargs):
    kwargs.setdefault("auto_refresh", False)
    return AuthManager(storage, provider, **kwargs)


# ── 提交与恢复 ────────────────────────────────────────────────────────
def test_login_commits_persists_and_survives_a_restart(storage):
    provider = StubProvider(make_session())
    manager = manager_for(storage, provider)
    session = manager.login()
    assert session.account.uid == "u-1"
    assert manager.token() == "A" * 40
    assert storage.path.exists() and not storage.logged_out()

    # 新进程等价：换一套对象重新读盘。
    fresh = manager_for(FileSessionStorage(storage.config_dir), StubProvider())
    assert fresh.session().account.uid == "u-1"


def test_pre_cancelled_login_does_not_reactivate_or_call_the_provider(storage):
    provider = StubProvider(make_session())
    manager = manager_for(storage, provider)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(SignCanceled):
        manager.login(cancel=cancel)
    assert provider.login_calls == 0
    assert not storage.path.exists()


def test_cancellation_during_an_uncooperative_provider_prevents_persistence(storage):
    entered, release = threading.Event(), threading.Event()

    class SlowProvider(StubProvider):
        def login(self, **kwargs):
            entered.set()
            release.wait(2)
            return make_session()

    manager = manager_for(storage, SlowProvider())
    errors = []

    def run():
        try:
            manager.login(cancel=threading.Event())
        except SignCanceled as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(1)
    manager.cancel_login()
    release.set()
    thread.join(1)
    assert not thread.is_alive() and len(errors) == 1
    assert not storage.path.exists()


def test_failed_encrypted_save_keeps_memory_session_and_reports_restart_limit(storage, monkeypatch):
    manager = manager_for(storage, StubProvider(make_session()))

    def failed_save(*args, **kwargs):
        raise StorageError("模拟密钥不可用")

    monkeypatch.setattr(storage, "save", failed_save)
    manager.login()
    assert manager.account().uid == "u-1"
    assert manager.token() == "A" * 40
    assert "重启" in manager.persistence_error
    assert not storage.path.exists()


def test_similar_domain_does_not_trigger_refresh_for_another_origin(storage):
    provider = StubProvider(make_session(), config=AuthConfig(endpoint="https://auth.example.test"))
    manager = manager_for(storage, provider)
    manager.login()
    assert manager.handle_unauthorized(token=manager.token(), path="/v2/plugin/accounts",
                                      endpoint="https://auth.example.test.evil.invalid") is False
    assert provider.refresh_calls == 0


def test_listeners_are_notified_on_commit(storage):
    seen = []
    manager = manager_for(storage, StubProvider(make_session()))
    manager.add_listener(lambda session: seen.append(session and session.account.uid))
    manager.login()
    assert seen == ["u-1"]


def test_a_late_login_result_is_discarded_when_a_newer_operation_won(storage):
    """版本号要防的正是这件事：登出之后，早先发出的登录才返回。"""
    provider = StubProvider(make_session(), delay=0.25)
    manager = manager_for(storage, provider)
    errors = []

    def run():
        try:
            manager.login()
        except SignCanceled as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.05)
    manager.cancel_login()                 # 用户点了取消/关窗
    thread.join(timeout=3)

    assert errors and "取代" in str(errors[0])
    assert manager.session() is None
    assert not storage.path.exists()        # 没有把结果写进磁盘


def test_cancel_login_also_interrupts_a_running_poll(storage):
    """取消位要能打断在途轮询，而不是等它自己超时（最长 5 分钟）。"""
    provider = StubProvider(make_session(), delay=5.0, honor_cancel=True)
    manager = manager_for(storage, provider)
    threading.Timer(0.1, manager.cancel_login).start()
    started = time.time()
    with pytest.raises(SignCanceled):
        manager.login()
    assert time.time() - started < 3


# ── 刷新 ──────────────────────────────────────────────────────────────
def test_refresh_rotates_the_token_and_reschedules(storage):
    provider = StubProvider(make_session())
    manager = manager_for(storage, provider)
    manager.login()
    refreshed = manager.refresh_session(force=True)
    assert refreshed.auth.access_token == "N" * 40
    assert provider.refresh_calls == 1


def test_refresh_cannot_revive_a_session_logged_out_by_another_process(storage):
    entered, release = threading.Event(), threading.Event()

    class SlowProvider(StubProvider):
        def refresh_session(self, base):
            entered.set()
            assert release.wait(3)
            return super().refresh_session(base)

    manager = manager_for(storage, SlowProvider(make_session()))
    manager.login()
    errors = []

    def refresh():
        try:
            manager.refresh_session(force=True)
        except AuthError as exc:
            errors.append(exc)

    thread = threading.Thread(target=refresh)
    thread.start()
    try:
        assert entered.wait(1)
        other = FileSessionStorage(storage.config_dir)
        other.finish_logout(other.begin_logout())
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], SignCanceled)
    assert storage.logged_out() and storage.load() is None
    assert manager.session() is None


def test_late_logout_completion_preserves_a_new_login_and_its_refresh(storage):
    entered, release = threading.Event(), threading.Event()
    class SlowLogoutProvider(StubProvider):
        def remove_session(self, session):
            entered.set()
            assert release.wait(3)
            return True
    provider = SlowLogoutProvider(make_session())
    manager = manager_for(storage, provider)
    manager.login()
    thread = threading.Thread(target=manager.logout)
    thread.start()
    try:
        assert entered.wait(1)
        provider.session = make_session('B' * 40, uid='new-user')
        manager.login()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert manager.account().uid == storage.load().account.uid == 'new-user'
    assert not storage.logged_out()
    assert manager.refresh_session(force=True).account.uid == 'new-user'


def test_refresh_waiters_receive_the_same_failure_instead_of_an_old_session(storage):
    entered, release = threading.Event(), threading.Event()
    class RejectedProvider(StubProvider):
        def refresh_session(self, session):
            entered.set()
            assert release.wait(3)
            raise UnauthorizedError('刷新已失效')
    manager = manager_for(storage, RejectedProvider(make_session()))
    manager.login()
    outcomes = []
    def run():
        try:
            outcomes.append(manager.refresh_session(force=True))
        except AuthError as exc:
            outcomes.append(exc)
    threads = [threading.Thread(target=run) for _ in range(2)]
    try:
        threads[0].start()
        assert entered.wait(1)
        threads[1].start()
        time.sleep(.03)
        release.set()
        for thread in threads:
            thread.join(3)
        assert len(outcomes) == 2 and all(isinstance(item, UnauthorizedError) for item in outcomes)
    finally:
        release.set()
        for thread in threads:
            if thread.ident:
                thread.join(3)


def test_stale_login_cannot_report_a_different_account_than_the_encrypted_vault(storage):
    manager = manager_for(storage, StubProvider(make_session()))
    manager.login()
    newer = make_session('B' * 40, uid='new-user')
    class ConcurrentLoginProvider(StubProvider):
        def login(self, **kwargs):
            FileSessionStorage(storage.config_dir).save(newer)
            return make_session('C' * 40, uid='stale-user')
    manager.provider = ConcurrentLoginProvider()
    with pytest.raises(SignCanceled):
        manager.login()
    assert manager.account().uid == storage.load().account.uid == 'new-user'


def test_refresh_is_cooled_down_after_an_attempt(storage):
    """30 秒冷却：401 风暴里不能让每个请求都去刷一次。"""
    provider = StubProvider(make_session())
    manager = manager_for(storage, provider)
    manager.login()
    manager.refresh_session(force=True)
    manager.refresh_session()                       # 冷却窗口内：直接返回当前会话
    assert provider.refresh_calls == 1


def test_concurrent_refresh_only_hits_the_server_once(storage):
    provider = StubProvider(make_session(), delay=0.2)
    manager = manager_for(storage, provider)
    manager.login()
    threads = [threading.Thread(target=manager.refresh_session, kwargs={"force": True})
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert provider.refresh_calls == 1


def test_two_managers_share_one_real_refresh_and_reuse_the_persisted_result(tmp_path):
    entered, release = threading.Event(), threading.Event()
    outcomes = []
    with AuthServer(allow_test_auth=True) as server:
        config = AuthConfig(endpoint=server.base_url, interval=.02, timeout=3)
        first_provider = ExternalLinkAuthProvider(config, opener=Browser())
        second_provider = ExternalLinkAuthProvider(config)
        first = manager_for(FileSessionStorage(tmp_path / 'account'), first_provider)
        second = manager_for(FileSessionStorage(tmp_path / 'account'), second_provider)
        first.login()
        second.restore()
        old = first.token()
        original_refresh = first_provider.refresh_session
        def slow_refresh(session):
            entered.set()
            assert release.wait(3)
            return original_refresh(session)
        first_provider.refresh_session = slow_refresh
        def run(manager):
            try:
                outcomes.append(manager.refresh_session(force=True))
            except AuthError as exc:
                outcomes.append(exc)
        threads = [threading.Thread(target=run, args=(manager,)) for manager in (first, second)]
        try:
            threads[0].start()
            assert entered.wait(1)
            threads[1].start()
            time.sleep(.05)
            release.set()
            for thread in threads:
                thread.join(5)
            assert all(not thread.is_alive() for thread in threads)
            assert all(isinstance(result, AuthSession) for result in outcomes), outcomes
            assert first.token() == second.token() != old
            assert first.request('GET', 'accounts')['accounts']
        finally:
            release.set()
            for thread in threads:
                if thread.ident:
                    thread.join(3)
            first.close()
            second.close()


def test_refresh_that_changes_the_authority_context_is_rejected(storage):
    """刷新把会话换到了另一个环境/租户：不能把新令牌安静地写进旧身份的目录。

    ``authority_key`` 覆盖账号三元组、idp、部门与域名。刷新响应只带令牌，所以
    实际能被它抓到的是**域名变更**——而域名正是决定「这套令牌属于哪个环境」的
    那一位。
    """
    provider = StubProvider(make_session(),
                            refresh_result=make_session(domain="other.example.com").auth)
    manager = manager_for(storage, provider)
    manager.login()
    expired = []
    manager.on_expired(lambda: expired.append(1))
    with pytest.raises(UnauthorizedError):
        manager.refresh_session(force=True)
    assert expired == [1]


def test_refresh_must_return_a_new_access_token(storage):
    provider = StubProvider(make_session())
    provider.refresh_result = make_session().auth        # 同一张令牌
    manager = manager_for(storage, provider)
    manager.login()
    with pytest.raises(UnauthorizedError, match="新令牌"):
        manager.refresh_session(force=True)


def test_schedule_refresh_caps_a_year_long_delay(storage):
    """一年期的令牌必须切成多段睡：Windows 上单次 wait 超过约 49 天会 OverflowError。"""
    manager = manager_for(storage, StubProvider(make_session(expires_in=31_525_357)),
                          auto_refresh=True)
    manager.login()
    slot = manager.schedule_refresh()
    assert 0 < slot <= MAX_TIMER_SECONDS
    manager.close()


# ── 401 分支 ──────────────────────────────────────────────────────────
def test_401_from_an_old_token_is_ignored(storage):
    manager = manager_for(storage, StubProvider(make_session()))
    manager.login()
    assert manager.handle_unauthorized(token="O" * 40, path="/v2/plugin/accounts") is False


def test_401_on_memory_endpoints_does_not_touch_the_session(storage):
    manager = manager_for(storage, StubProvider(make_session()))
    manager.login()
    assert manager.handle_unauthorized(token="A" * 40, path="/api/memory/list") is False


def test_401_on_the_refresh_endpoint_does_not_recurse(storage):
    manager = manager_for(storage, StubProvider(make_session()))
    manager.login()
    assert manager.handle_unauthorized(token="A" * 40,
                                      path="/v2/plugin/auth/token/refresh") is False


def test_401_from_another_endpoint_is_ignored(storage):
    manager = manager_for(storage, StubProvider(make_session()))
    manager.login()
    assert manager.handle_unauthorized(token="A" * 40, path="/v2/plugin/accounts",
                                       endpoint="https://other.example.com/v2/plugin/accounts") is False


def test_401_on_a_normal_request_refreshes_and_allows_a_retry(storage):
    provider = StubProvider(make_session())
    manager = manager_for(storage, provider)
    manager.login()
    assert manager.handle_unauthorized(token="A" * 40, path="/v2/plugin/accounts",
                                       endpoint="http://127.0.0.1:8765/v2/plugin/accounts") is True
    assert manager.token() == "N" * 40


# ── 身份头与业务请求 ──────────────────────────────────────────────────
def test_headers_inject_identity_and_respect_suppression(storage):
    manager = manager_for(storage, StubProvider(make_session(enterprise_id="ent-1")))
    manager.login()
    headers = manager.headers(path="/v2/plugin/accounts")
    assert headers["Authorization"] == "Bearer " + "A" * 40
    assert headers["X-User-Id"] == "u-1"
    assert headers["X-Enterprise-Id"] == "ent-1"
    assert headers["X-Tenant-Id"] == "ent-1"
    assert headers["X-Domain"] == "127.0.0.1"

    anonymous = manager.headers(path="/v2/plugin/auth/state",
                                extra={"X-No-Authorization": "true", "X-No-User-Id": "true"})
    assert "Authorization" not in anonymous and "X-User-Id" not in anonymous


# ── 与参考服务端联调 ──────────────────────────────────────────────────
def test_request_refreshes_once_then_retries_against_the_real_server(tmp_path):
    server = AuthServer(allow_test_auth=True).start()
    try:
        storage = FileSessionStorage(tmp_path / "account")
        manager = AuthManager(storage, ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3.0),
            opener=Browser()), auto_refresh=False)
        manager.login()
        old = manager.token()
        server.state.grants.pop(old)          # 只让 access 失效，refresh 仍然有效
        payload = manager.request("GET", "accounts")
        assert payload["accounts"]
        assert manager.token() != old
    finally:
        server.stop()


def test_real_server_logout_leaves_a_marker_and_a_backup(tmp_path):
    server = AuthServer(allow_test_auth=True).start()
    try:
        storage = FileSessionStorage(tmp_path / "account")
        manager = AuthManager(storage, ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3.0),
            opener=Browser()), auto_refresh=False)
        manager.login()
        assert server.state.grants                      # 服务端有令牌
        manager.logout()
        assert storage.logged_out() and not storage.path.exists()
        assert not server.state.grants                  # 服务端也吊销了
        assert list(storage.dir.glob("codepulse-desktop.*.info"))
    finally:
        server.stop()


def test_switching_account_commits_the_new_identity(tmp_path):
    server = AuthServer(allow_test_auth=True).start()
    try:
        storage = FileSessionStorage(tmp_path / "account")
        manager = AuthManager(storage, ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3.0),
            opener=Browser()), auto_refresh=False)
        session = manager.login()
        enterprise = next(item for item in session.all_accounts if item.is_enterprise)
        switched = manager.switch_account(enterprise)
        assert switched.account.enterprise_id == "ent-42"
        assert json.loads(storage.path.read_text(encoding="utf-8"))["account"]["enterprise_id"] == "ent-42"
    finally:
        server.stop()
