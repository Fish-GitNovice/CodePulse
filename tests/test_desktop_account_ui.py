"""Desktop UI tests for AccountChip, GearSettingsButton, AccountPopup."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from codepulse.account import AccountStore, AuthAccount, AuthSession, AuthTokens
from codepulse.desktop.settings.desktop_login import AccountController
from codepulse.desktop.settings.desktop_settings_web import WEB_CATEGORY_IDS
from codepulse.desktop.shell.desktop_account import (
    AccountChip,
    AccountPopup,
    GearSettingsButton,
)
from codepulse.usage_stats import UsageEvent, provider_usage_rows


@pytest.fixture()
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeWindow:
    def __init__(self, controller: AccountController, providers=None):
        self._controller = controller
        self.providers = list(providers or [])
        self.opened_categories: list[object] = []

    def account_controller(self):
        return self._controller

    def open_settings(self, category=None):
        self.opened_categories.append(category)


def _session(uid: str, username: str, nickname: str, email: str) -> AuthSession:
    return AuthSession(
        account=AuthAccount(uid=uid, username=username, nickname=nickname, email=email),
        tokens=AuthTokens(access_token=f"cpa_{uid}", refresh_token=f"cpr_{uid}", expires_at=time.time() + 3600),
    )


def _event(provider: str, model: str, tokens: int = 150) -> UsageEvent:
    return UsageEvent(
        timestamp=time.time(),
        day="2026-12-19",
        hour=12,
        project_path="C:/proj",
        project_name="proj",
        session_id="s1",
        model=model,
        provider=provider,
        input_tokens=tokens - 50,
        output_tokens=50,
        cached_tokens=0,
        reasoning_tokens=0,
    )


def test_account_chip_and_popup_guest_and_signed_in(qapp, tmp_path):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    controller = AccountController(store)
    win = _FakeWindow(controller)

    chip = AccountChip(controller.current_account())
    assert "未登录" in chip.accessibleName()
    gear = GearSettingsButton()
    assert gear.accessibleName() == "设置"

    # Guest popup offers only user manager + login (no profile/settings/sign-out)
    popup_guest = AccountPopup(chip, window=win)
    labels_guest = [b.text() for b in popup_guest.findChildren(QPushButton)]
    assert labels_guest == ["用户管理", "登录 / 注册"]
    assert "设置" not in labels_guest
    assert "个人资料" not in labels_guest
    assert "退出登录" not in labels_guest
    popup_guest.close()
    QApplication.processEvents()

    # Errors must not clutter or truncate inside the compact AccountPopup menu.
    from PySide6.QtWidgets import QLabel

    controller._last_error = r"本地登录服务启动超时（端口 8765），请查看 C:\Users\admin\.codepulse\account\server.log"
    popup_with_err = AccountPopup(chip, window=win)
    err_texts = [lbl.text() for lbl in popup_with_err.findChildren(QLabel)]
    assert not any("server.log" in t or "启动超时" in t for t in err_texts)
    popup_with_err.close()
    controller._last_error = ""
    QApplication.processEvents()

    # Sign in updates chip & popup options
    store.auth.set_session(_session("u-42", "lin", "林同学", "lin@example.com"))
    chip.set_account(controller.current_account())
    assert "林同学" in chip.accessibleName()

    popup_signed = AccountPopup(chip, window=win)
    labels_signed = [b.text() for b in popup_signed.findChildren(QPushButton)]
    assert labels_signed == ["用户管理", "退出登录"]

    # Clicking "用户管理" jumps to Settings -> account category
    manager_btn = next(b for b in popup_signed.findChildren(QPushButton) if b.text() == "用户管理")
    manager_btn.click()
    QApplication.processEvents()
    assert win.opened_categories == ["account"]

    controller.close()


def test_remembered_accounts_switch_and_encrypt(qapp, tmp_path):
    account_dir = tmp_path / "acct"
    store = AccountStore(account_dir=account_dir, auto_refresh=False)
    controller = AccountController(store)

    alice = _session("u-1", "alice", "Alice", "alice@example.com")
    bob = _session("u-2", "bob", "Bob", "bob@example.com")
    store.auth.set_session(alice)
    store.auth.set_session(bob)
    assert controller.current_account().uid == "u-2"

    # Both accounts are remembered, newest first
    assert [a.uid for a in controller.saved_accounts()] == ["u-2", "u-1"]

    # Tokens in accounts.json stay encrypted
    raw = (account_dir / "accounts.json").read_text(encoding="utf-8")
    assert "cpa_u-1" not in raw and "cpr_u-2" not in raw
    assert json.loads(raw)["version"] == 1

    # Switch between remembered accounts without a new login
    assert controller.switch_account("u-1")
    assert controller.current_account().uid == "u-1"
    assert [a.uid for a in controller.saved_accounts()] == ["u-1", "u-2"]

    assert controller.switch_account("u-2")
    assert controller.current_account().uid == "u-2"

    # Signing out forgets only the active account
    controller.sign_out()
    assert controller.current_account() is None
    assert [a.uid for a in controller.saved_accounts()] == ["u-1"]
    controller.close()


def test_provider_usage_rows_aggregates_tokens():
    providers = [
        SimpleNamespace(name="DeepSeek", display_name="", model="deepseek-chat", provider="deepseek", protocol="openai"),
        SimpleNamespace(name="Claude", display_name="", model="claude-sonnet-4", provider="anthropic", protocol="anthropic"),
    ]
    events = (
        _event("DeepSeek", "deepseek-chat", 1234),
        _event("DeepSeek", "deepseek-chat", 100),
        _event("anthropic", "claude-sonnet-4", 500),
    )
    rows = provider_usage_rows(providers, events)
    assert [r.name for r in rows] == ["DeepSeek", "Claude"]
    assert rows[0].total_tokens == 1334 and rows[0].requests == 2
    assert rows[1].total_tokens == 500 and rows[1].requests == 1


def test_html_settings_registers_account_category():
    assert "account" in WEB_CATEGORY_IDS
    html = Path("src/codepulse/desktop/settings/settings_panel.html").read_text(encoding="utf-8")
    assert 'id: "account"' in html
    assert "account: buildAccountInner" in html
    assert "buildAccount()" in html
    assert "accountStateChanged" in html
    assert "accountStartLogin" in html
    assert "accountSaveNickname" in html


def test_on_worker_done_handles_storage_error_without_sticking(qapp, tmp_path, monkeypatch):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    controller = AccountController(store)
    errors: list[str] = []
    changes: list[bool] = []
    controller.login_failed.connect(errors.append)
    controller.changed.connect(lambda: changes.append(True))

    controller._login_state = "waiting"
    controller._status_text = "正在保存登录状态…"

    def _boom(_session):
        raise RuntimeError("save failed")

    monkeypatch.setattr(store.auth, "set_session", _boom)
    controller._on_worker_done(_session("u-9", "fish", "Fish", "fish@example.com"))

    assert not controller.logging_in
    assert controller.status_text == ""
    assert errors == ["save failed"]
    assert controller.last_error == "save failed"
    assert changes
    controller.close()
