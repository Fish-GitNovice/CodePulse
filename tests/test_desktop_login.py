"""浏览器直达登录：不创建弹窗，后台接回账号，并隔离取消后的旧结果。"""

import threading
import time
import urllib.request

import pytest
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication

from codepulse.account import (
    AccountStore, AuthAccount, AuthConfig, AuthSession, AuthTokens, BrowserOpenError,
    ExternalLinkAuthProvider, LocalServiceUnavailableError, SignTimeout, UnreachableError,
)
from codepulse.account.protocol import STEP_BROWSER_OPEN, STEP_STATE_RECEIVED
from codepulse.account.server import AuthServer
from codepulse.desktop.settings.desktop_login import BrowserLogin, AccountSessionEvents


@pytest.fixture(scope="module")
def app():
    application = QApplication.instance() or QApplication([])
    application.setQuitOnLastWindowClosed(False)
    return application


def make_session():
    account = AuthAccount(uid="u-1", nickname="演示账号")
    return AuthSession(account=account,
                       auth=AuthTokens(access_token="A" * 40, refresh_token="R" * 40,
                                       expires_in=3600, domain="127.0.0.1"),
                       accounts=[account], all_accounts=[account])


class StubManager:
    def __init__(self, *, error=None, opened=True):
        self.error = error
        self.opened = opened
        self.login_calls = 0
        self.cancel_calls = 0

    def login(self, *, open_browser, on_step, cancel, **kwargs):
        assert open_browser is True
        self.login_calls += 1
        if self.error is not None:
            raise self.error
        on_step(STEP_STATE_RECEIVED, {"auth_url": "https://sso.test/?state=abc"})
        on_step(STEP_BROWSER_OPEN, {"opened": self.opened})
        return make_session()

    def cancel_login(self):
        self.cancel_calls += 1


def pump(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def login_factory(app, tmp_path):
    created = []

    def build(manager):
        login = BrowserLogin(AccountStore(tmp_path / "home"), manager=manager)
        created.append(login)
        return login

    yield build
    for login in created:
        login.cancel()
        login.deleteLater()
    QApplication.processEvents()


def test_login_creates_no_window_and_returns_account_on_gui_thread(login_factory, app):
    login = login_factory(StubManager())
    windows_before = set(QApplication.topLevelWidgets())
    accounts, threads = [], []
    login.succeeded.connect(lambda account: (accounts.append(account), threads.append(QThread.currentThread())))
    login.start()
    assert pump(lambda: bool(accounts))
    assert accounts[0].uid == "u-1"
    assert threads == [app.thread()]
    assert set(QApplication.topLevelWidgets()) == windows_before
    assert not login.running


@pytest.mark.parametrize("error,match", [
    (SignTimeout("授权超时"), "超时"),
    (UnreachableError("无法连接"), "网络"),
    (LocalServiceUnavailableError("无法连接本地登录服务（http://127.0.0.1:8765）"), "8765"),
    (BrowserOpenError("打开失败"), "默认浏览器"),
])
def test_failures_report_without_a_dialog_and_can_retry(login_factory, error, match):
    manager = StubManager(error=error)
    login = login_factory(manager)
    errors, accounts = [], []
    login.failed.connect(errors.append)
    login.succeeded.connect(accounts.append)
    windows_before = set(QApplication.topLevelWidgets())
    login.start()
    assert pump(lambda: bool(errors))
    assert match in errors[0]
    assert not login.running
    assert set(QApplication.topLevelWidgets()) == windows_before
    manager.error = None
    login.start()
    assert pump(lambda: bool(accounts))
    assert manager.login_calls == 2


def test_browser_open_failure_can_retry_same_authorization(login_factory):
    entered, authorized, finished = threading.Event(), threading.Event(), threading.Event()

    class ManualManager(StubManager):
        def login(self, *, on_step, cancel, **kwargs):
            on_step(STEP_STATE_RECEIVED, {"auth_url": "https://sso.test/?state=abc"})
            on_step(STEP_BROWSER_OPEN, {"opened": False})
            entered.set()
            try:
                authorized.wait(2)
                return make_session()
            finally:
                finished.set()

    manager = ManualManager()
    login = login_factory(manager)
    errors, accounts = [], []
    login.failed.connect(errors.append)
    login.succeeded.connect(accounts.append)
    login.start()
    assert pump(lambda: bool(errors))
    assert "默认浏览器" in errors[0]
    assert manager.cancel_calls == 0
    assert login.running and login.can_resume
    assert not accounts
    urls = []
    login._opener = lambda url: (urls.append(url), True)[1]
    login._last_open = 0
    login.start()
    assert pump(lambda: bool(urls))
    assert urls == ["https://sso.test/?state=abc"]
    assert login.running
    authorized.set()
    assert pump(lambda: bool(accounts))
    assert finished.is_set()


def test_duplicate_click_does_not_start_another_request_or_block_gui(login_factory):
    entered, finished = threading.Event(), threading.Event()

    class WaitingManager(StubManager):
        def login(self, *, cancel, **kwargs):
            self.login_calls += 1
            entered.set()
            cancel.wait(3)
            finished.set()
            return make_session()

    manager = WaitingManager()
    login = login_factory(manager)
    login.start()
    try:
        assert entered.wait(1)
        login.start()
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        assert pump(lambda: bool(ticks))
        assert manager.login_calls == 1
    finally:
        login.cancel()
        assert finished.wait(1)


def test_cancelled_attempt_cannot_complete_or_overwrite_a_new_login(login_factory):
    login = login_factory(StubManager())
    accounts, errors = [], []
    login.succeeded.connect(accounts.append)
    login.failed.connect(errors.append)
    login.start()
    old_attempt = login._attempt
    login.cancel()
    QApplication.processEvents()
    assert not accounts and not errors
    login.start()
    login._step.emit(old_attempt, STEP_STATE_RECEIVED, {"auth_url": "https://old.test"})
    login._done.emit(old_attempt, make_session())
    login._error.emit(old_attempt, "旧错误")
    assert login.auth_url == ""
    assert not accounts and not errors
    assert pump(lambda: bool(accounts))
    assert len(accounts) == 1


def test_real_browser_authorization_returns_and_persists_account_without_a_window(app, tmp_path):
    with AuthServer(allow_test_auth=True) as server:
        opened = []

        def browser(url):
            opened.append(url)
            with urllib.request.urlopen(url + "&auto=1") as response:
                assert response.status == 200
            return True

        provider = ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3), opener=browser)
        store = AccountStore(tmp_path / "real-login", provider=provider)
        login = BrowserLogin(store)
        accounts, errors = [], []
        login.succeeded.connect(accounts.append)
        login.failed.connect(errors.append)
        windows_before = set(QApplication.topLevelWidgets())
        try:
            login.start()
            assert pump(lambda: bool(accounts) or bool(errors))
            assert not errors
            assert len(opened) == 1 and "/sso/authorize?state=" in opened[0]
            assert accounts[0].uid == store.current().uid == "u-1001"
            assert store.storage.load().account.uid == "u-1001"
            assert set(QApplication.topLevelWidgets()) == windows_before
        finally:
            login.cancel()
            store.auth.close()
            login.deleteLater()


def test_closed_browser_can_reopen_the_same_ticket_and_restore_after_restart(app, tmp_path):
    with AuthServer(allow_test_auth=True) as server:
        urls = []
        provider = ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3),
            opener=lambda url: (urls.append(url), True)[1])
        store = AccountStore(tmp_path / "resume", provider=provider)
        login = BrowserLogin(store)
        accounts = []
        login.succeeded.connect(accounts.append)
        restored = None
        try:
            login.start()
            assert pump(lambda: login.can_resume and bool(urls))
            login._last_open = 0
            login.start()
            assert pump(lambda: len(urls) == 2)
            assert urls[0] == urls[1]
            assert len(server.state.states) == 1
            with urllib.request.urlopen(urls[1] + "&auto=1") as response:
                assert response.status == 200
            assert pump(lambda: bool(accounts))
            assert not login.auth_url and not login.can_resume
            restored = AccountStore(store.root)
            assert restored.current().uid == accounts[0].uid
            assert store.auth.token() not in store.storage.path.read_text(encoding="utf-8")
        finally:
            login.cancel()
            store.close()
            if restored is not None:
                restored.close()
            login.deleteLater()


def test_session_events_cross_to_the_gui_and_unsubscribe_on_close(app, tmp_path):
    store = AccountStore(tmp_path / "session-events")
    manager = store.auth
    events = AccountSessionEvents(manager)
    changed, expired, threads = [], [], []
    events.changed.connect(changed.append)
    events.expired.connect(lambda: (expired.append(True), threads.append(QThread.currentThread())))
    manager._session = make_session()

    def emit():
        manager._broadcast()
        manager._notify_expired()

    thread = threading.Thread(target=emit)
    thread.start()
    thread.join(1)
    assert pump(lambda: bool(expired))
    assert len(changed) == 1 and threads == [app.thread()]
    events.close()
    events.close()
    assert not manager._listeners and not manager._expired_listeners
    store.close()
    events.deleteLater()


def test_browser_handoff_is_loaded_and_switch_signal_runs_on_gui_thread(app, tmp_path):
    from dataclasses import replace
    from codepulse.account.storage import FileSessionStorage

    store = AccountStore(tmp_path / "external-login")
    first = make_session()
    store.storage.save(first)
    store.auth.restore()
    events = AccountSessionEvents(store.auth)
    accounts, threads = [], []
    events.external_login.connect(lambda account: (accounts.append(account), threads.append(QThread.currentThread())))
    second_account = AuthAccount(uid="second-user", nickname="Second", email="second@example.com")
    second = replace(first, account=second_account, accounts=[second_account], all_accounts=[second_account])
    other_process = FileSessionStorage(store.config_dir)
    try:
        other_process.save(second)
        assert pump(lambda: len(accounts) == 1)
        assert accounts[0].uid == "second-user"
        assert store.current().uid == "second-user"
        assert threads == [app.thread()]
        other_process.save(second)
        assert pump(lambda: store.auth.revision("storage_session") == other_process.revision())
        assert len(accounts) == 1
    finally:
        events.close()
        store.close()
        events.deleteLater()


def test_local_service_auto_starts_when_installed_for_same_origin(app, tmp_path, monkeypatch):
    import json
    import subprocess
    from types import SimpleNamespace

    store = AccountStore(tmp_path / "home")
    service_dir = store.config_dir / "service"
    (service_dir / "app").mkdir(parents=True)
    controller = service_dir / "app" / "local_service.py"
    controller.write_text("# stub", encoding="utf-8")
    fake_python = service_dir / "python.exe"
    fake_python.write_text("", encoding="utf-8")
    (service_dir / "service.json").write_text(json.dumps({
        "service": "codepulse-local-auth-v1",
        "origin": "http://127.0.0.1:8765",
        "python": str(fake_python),
    }), encoding="utf-8")

    class AutoStartManager(StubManager):
        config = SimpleNamespace(origin="http://127.0.0.1:8765", timeout=300)

        def login(self, **kwargs):
            self.login_calls += 1
            if self.login_calls == 1:
                raise LocalServiceUnavailableError("无法连接本地登录服务（http://127.0.0.1:8765）")
            kwargs["on_step"](STEP_STATE_RECEIVED, {"auth_url": "https://sso.test/?state=auto"})
            kwargs["on_step"](STEP_BROWSER_OPEN, {"opened": True})
            return make_session()

    launched = []

    class FakePopen:
        def __init__(self, command, **_kwargs):
            launched.append(command)
            self.returncode = 0

        def poll(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    manager = AutoStartManager()
    login = BrowserLogin(store, manager=manager)
    accounts = []
    login.succeeded.connect(accounts.append)
    try:
        login.start()
        assert pump(lambda: bool(accounts))
        assert accounts[0].uid == "u-1"
        assert manager.login_calls == 2
        assert len(launched) == 1 and launched[0][3] == str(controller) and launched[0][4] == "start"
    finally:
        login.cancel()
        login.deleteLater()
        store.close()
        QApplication.processEvents()
