"""Desktop UI tests for AccountChip, GearSettingsButton, AccountPopup."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

from codepulse.account import AccountStore, AuthAccount, AuthSession, AuthTokens
from codepulse.desktop.settings.desktop_login import AccountController
from codepulse.desktop.settings.desktop_settings_web import WEB_CATEGORY_IDS
from codepulse.desktop.shell.desktop_account import (
    AccountChip,
    AccountPopup,
    GearSettingsButton,
    POPUP_CARD_INSET,
    _PopupMenuRow,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.usage_stats import UsageEvent, provider_usage_rows


@pytest.fixture()
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeWindow:
    def __init__(self, controller: AccountController, providers=None, sidebar=None):
        self._controller = controller
        self.providers = list(providers or [])
        self.provider_index = 0
        self.navigation_sidebar = sidebar
        self.opened_categories: list[object] = []
        self.usage_opened = 0
        self.shortcuts_opened = 0
        self.applied_themes: list[str] = []
        self.window_bar = SimpleNamespace(shortcuts=self._open_shortcuts)

    def account_controller(self):
        return self._controller

    def open_settings(self, category=None):
        self.opened_categories.append(category)

    def _open_usage(self):
        self.usage_opened += 1

    def _open_shortcuts(self):
        self.shortcuts_opened += 1

    def apply_theme(self, name: str):
        self.applied_themes.append(name)
        theme.set_theme(name, app=QApplication.instance())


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

    # Guest popup offers user manager, shortcuts & login (no settings/sign-out/switch)
    popup_guest = AccountPopup(chip, window=win)
    guest_labels = [lbl.text() for lbl in popup_guest.findChildren(QLabel)]
    assert "未登录" in guest_labels
    assert not any("本地游客模式" in t or "游客" == t for t in guest_labels)
    assert not any(bad in t for t in guest_labels for bad in ("CodePulse v", "本地服务", "远程服务"))
    menu_labels_guest = [b.text() for b in popup_guest.findChildren(_PopupMenuRow)]
    assert menu_labels_guest == ["用户管理", "快捷键", "登录 / 注册"]
    all_labels_guest = [b.text() for b in popup_guest.findChildren(QPushButton)]
    assert "设置" not in all_labels_guest
    assert "个人资料" not in all_labels_guest
    assert "退出登录" not in all_labels_guest
    assert "切换账号" not in all_labels_guest
    assert "今日用量" in all_labels_guest
    assert "当前模型" in all_labels_guest
    popup_guest.close()
    QApplication.processEvents()

    # Errors must not clutter or truncate inside the compact AccountPopup menu.
    controller._last_error = r"本地登录服务启动超时（端口 8765），请查看 C:\Users\admin\.codepulse\account\server.log"
    popup_with_err = AccountPopup(chip, window=win)
    err_texts = [lbl.text() for lbl in popup_with_err.findChildren(QLabel)]
    assert not any("server.log" in t or "启动超时" in t for t in err_texts)
    popup_with_err.close()
    controller._last_error = ""
    QApplication.processEvents()

    # Signed-in without email shows only avatar + display name (no status badge or local/handle subtitle)
    store.auth.set_session(_session("u-7", "fish_handle", "Fish", ""))
    chip.set_account(controller.current_account())
    popup_no_email = AccountPopup(chip, window=win)
    no_email_label_widgets = popup_no_email.findChildren(QLabel)
    no_email_labels = [lbl.text() for lbl in no_email_label_widgets]
    assert "Fish" in no_email_labels
    fish_label = next(lbl for lbl in no_email_label_widgets if lbl.text() == "Fish")
    assert fish_label.font().weight() == 400
    assert "font-weight:400" in fish_label.styleSheet()
    assert not any(
        bad in t for t in no_email_labels for bad in ("已登录", "本地账号", "远程账号", "已加密", "@fish_handle", "CodePulse v", "本地服务", "远程服务")
    )
    popup_no_email.close()
    QApplication.processEvents()

    # Sign in with email shows email under display name (still no status badge)
    store.auth.set_session(_session("u-42", "lin", "林同学", "lin@example.com"))
    chip.set_account(controller.current_account())
    assert "林同学" in chip.accessibleName()

    popup_signed = AccountPopup(chip, window=win)
    signed_labels = [lbl.text() for lbl in popup_signed.findChildren(QLabel)]
    assert "林同学" in signed_labels
    assert "lin@example.com" in signed_labels
    assert not any(
        bad in t for t in signed_labels for bad in ("已登录", "本地账号", "远程账号", "已加密", "CodePulse v", "本地服务", "远程服务")
    )
    menu_labels_signed = [b.text() for b in popup_signed.findChildren(_PopupMenuRow)]
    assert menu_labels_signed == ["用户管理", "切换账号", "快捷键", "退出登录"]

    # Clicking "用户管理" jumps to Settings -> account category
    manager_btn = next(b for b in popup_signed.findChildren(_PopupMenuRow) if b.text() == "用户管理")
    manager_btn.click()
    QApplication.processEvents()
    assert win.opened_categories == ["account"]

    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    chip.deleteLater()
    gear.deleteLater()
    controller.close()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_account_popup_aligned_and_contained_within_left_sidebar(qapp, tmp_path):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    store.auth.set_session(_session("u-7", "fish", "Fish", ""))
    controller = AccountController(store)

    class _Sidebar(QFrame):
        def __init__(self):
            super().__init__()
            self._collapsed = False
            self.setObjectName("aetherSidebar")

        def is_collapsed(self) -> bool:
            return self._collapsed

    host = QWidget()
    host.resize(800, 640)
    host.move(120, 80)
    sidebar = _Sidebar()
    sidebar.setParent(host)
    sidebar.setGeometry(0, 0, 258, 640)
    chip = AccountChip(controller.current_account(), parent=sidebar)
    chip.setGeometry(8, 596, 202, 36)
    host.show()
    QApplication.processEvents()

    win = _FakeWindow(controller, sidebar=sidebar)
    prev_size = typography._ui_font_size
    try:
        for font_size in (14, 16, 18):
            typography.set_ui_font_size(font_size)
            popup = AccountPopup(chip, window=win)
            popup.show_above(chip)
            QApplication.processEvents()

            sb_left = sidebar.mapToGlobal(QPoint(0, 0)).x()
            sb_right = sb_left + sidebar.width()
            card_left = popup.x() + POPUP_CARD_INSET
            card_right = card_left + popup.card_width

            assert popup.width() <= sidebar.width(), (font_size, popup.width(), sidebar.width())
            assert card_left == sb_left + POPUP_CARD_INSET, (font_size, card_left, sb_left)
            assert card_right <= sb_right, (font_size, card_right, sb_right)
            assert popup.card_width >= 240, (font_size, popup.card_width)
            assert popup.y() + popup.height() - POPUP_CARD_INSET <= chip.mapToGlobal(QPoint(0, 0)).y()
            popup.close()
            QApplication.processEvents()

        # Collapsed sidebar falls back to a legible compact width instead of collapsing to 50px
        sidebar._collapsed = True
        sidebar.setGeometry(0, 0, 50, 640)
        chip.set_compact(True)
        popup_collapsed = AccountPopup(chip, window=win)
        assert popup_collapsed.card_width >= 240
        popup_collapsed.close()
        QApplication.processEvents()
    finally:
        typography.set_ui_font_size(prev_size)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        host.close()
        host.deleteLater()
        controller.close()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_account_popup_quick_tiles_theme_shortcuts_and_account_switch(qapp, tmp_path):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    store.auth.set_session(_session("u-1", "alice", "Alice", "alice@example.com"))
    store.auth.set_session(_session("u-2", "fish", "Fish", ""))
    controller = AccountController(store)

    providers = [
        SimpleNamespace(name="DeepSeek", display_name="DeepSeek V3", model="deepseek-chat", provider="deepseek", protocol="openai"),
    ]
    win = _FakeWindow(controller, providers=providers)
    win._usage_page = SimpleNamespace(_dataset=SimpleNamespace(today_tokens=12_400, events=()))
    chip = AccountChip(controller.current_account())

    # 1. Quick stat tiles reflect live data and trigger actions
    popup = AccountPopup(chip, window=win)
    usage_tile = popup.findChild(QPushButton, "accountStatUsage")
    model_tile = popup.findChild(QPushButton, "accountStatModel")
    assert usage_tile is not None and "12.4K" in usage_tile.accessibleName()
    assert model_tile is not None and "DeepSeek" in model_tile.accessibleName()
    usage_tile.click()
    QApplication.processEvents()
    assert win.usage_opened == 1

    popup = AccountPopup(chip, window=win)
    popup.findChild(QPushButton, "accountStatModel").click()
    QApplication.processEvents()
    assert win.opened_categories == ["models"]

    # 2. Shortcuts row opens shortcuts dialog
    popup = AccountPopup(chip, window=win)
    shortcut_btn = next(b for b in popup.findChildren(_PopupMenuRow) if b.text() == "快捷键")
    shortcut_btn.click()
    QApplication.processEvents()
    assert win.shortcuts_opened == 1

    # 3. Remembered account quick-switch switches directly to Alice
    popup = AccountPopup(chip, window=win)
    switch_row = popup.findChild(QPushButton, "accountQuickSwitchRow")
    assert switch_row is not None and switch_row.text() == "Alice"
    switch_row.click()
    QApplication.processEvents()
    assert controller.current_account().uid == "u-1"

    # 4. Inline theme switch triggers opposite theme
    orig_theme = theme.current()
    try:
        target_name = "accountThemeLight" if orig_theme == theme.DARK else "accountThemeDark"
        expected_theme = theme.LIGHT if orig_theme == theme.DARK else theme.DARK
        popup = AccountPopup(chip, window=win)
        popup.findChild(QPushButton, target_name).click()
        QApplication.processEvents()
        assert expected_theme in win.applied_themes
    finally:
        theme.set_theme(orig_theme, app=QApplication.instance())
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
        chip.deleteLater()
        controller.close()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_account_popup_stat_tiles_hug_usage_and_fit_model_name(qapp, tmp_path):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    store.auth.set_session(_session("u-1", "fish", "Fish", "fish@example.com"))
    controller = AccountController(store)
    providers = [
        SimpleNamespace(
            name="dashscope",
            display_name="",
            model="deepseek-v4.1-flash-1017",
            model_label="",
            provider="dashscope",
            protocol="openai-compat",
        ),
    ]

    class _Sidebar(QFrame):
        def __init__(self):
            super().__init__()
            self.setObjectName("aetherSidebar")

        def is_collapsed(self) -> bool:
            return False

    sidebar = _Sidebar()
    sidebar.resize(320, 600)
    win = _FakeWindow(controller, providers=providers, sidebar=sidebar)
    win._usage_page = SimpleNamespace(_dataset=SimpleNamespace(today_tokens=27_500_000, events=()))
    chip = AccountChip(controller.current_account())
    prev_size = typography._ui_font_size
    try:
        from codepulse.desktop.theme.desktop_ui import elide, navigation_font

        # Default card width across 14/16/18px: usage tile stays tight, model name renders untruncated.
        win.navigation_sidebar = None
        for font_size in (14, 16, 18):
            typography.set_ui_font_size(font_size)
            popup = AccountPopup(chip, window=win)
            popup.resize(popup.sizeHint())
            QApplication.processEvents()
            usage_tile = popup.findChild(QPushButton, "accountStatUsage")
            model_tile = popup.findChild(QPushButton, "accountStatModel")
            assert usage_tile is not None and model_tile is not None
            assert usage_tile.width() <= 72, (font_size, usage_tile.width())
            assert model_tile.width() >= usage_tile.width() * 2, (font_size, usage_tile.width(), model_tile.width())
            assert model_tile._value == "DeepSeek-V4.1-Flash"
            assert "DeepSeek-V4.1-Flash-1017" in model_tile.toolTip()
            avail = max(1, int(model_tile.width() - model_tile._PAD_X * 2))
            cap_font = navigation_font(model_tile._CAPTION_FONT_SIZE, 400)
            val_font = model_tile._fitted_value_font(avail, cap_font)
            assert elide(model_tile._value, val_font, avail) == "DeepSeek-V4.1-Flash"
            popup.close()
            QApplication.processEvents()

        # Wide sidebar gives extra room to model tile instead of stretching usage tile.
        win.navigation_sidebar = sidebar
        typography.set_ui_font_size(14)
        popup = AccountPopup(chip, window=win)
        popup.resize(popup.sizeHint())
        QApplication.processEvents()
        usage_tile = popup.findChild(QPushButton, "accountStatUsage")
        model_tile = popup.findChild(QPushButton, "accountStatModel")
        w_14 = usage_tile.width()
        assert w_14 <= 64
        assert model_tile.width() >= 210

        # Live font-size change updates usage tile width via refresh_typography().
        typography.set_ui_font_size(18)
        assert popup.refresh_typography()
        assert usage_tile.width() > w_14
        popup.close()
        QApplication.processEvents()
    finally:
        typography.set_ui_font_size(prev_size)
        sidebar.deleteLater()
        chip.deleteLater()
        controller.close()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_account_popup_stat_tiles_share_value_font_and_baseline(qapp, tmp_path):
    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    store.auth.set_session(_session("u-1", "fish", "Fish", "fish@example.com"))
    controller = AccountController(store)
    providers = [
        SimpleNamespace(
            name="silicon",
            display_name="Sn-DeepSeek-V4-1-Flash",
            model="sn-deepseek-v4-1-flash",
            model_label="Sn-DeepSeek-V4-1-Flash",
            provider="silicon",
            protocol="openai-compat",
        ),
    ]
    win = _FakeWindow(controller, providers=providers)
    win._usage_page = SimpleNamespace(_dataset=SimpleNamespace(today_tokens=11_300_000, events=()))
    chip = AccountChip(controller.current_account())
    prev_size = typography._ui_font_size
    try:
        from PySide6.QtGui import QImage, QPainter

        typography.set_ui_font_size(16)
        popup = AccountPopup(chip, window=win)
        popup.resize(popup.sizeHint())
        QApplication.processEvents()
        usage_tile = popup.findChild(QPushButton, "accountStatUsage")
        model_tile = popup.findChild(QPushButton, "accountStatModel")
        assert usage_tile is not None and model_tile is not None
        assert model_tile._value_font_size < model_tile._VALUE_FONT_SIZE
        assert usage_tile._value_font_size == model_tile._value_font_size

        def _row_bounds(tile):
            dpr = 1.5
            img = QImage(round(tile.width() * dpr), round(tile.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(dpr)
            img.fill(theme.token_color("sheet"))
            with QPainter(img) as painter:
                tile.render(painter, QPoint(0, 0))
            raw = img.convertToFormat(QImage.Format.Format_RGB32)
            bg = raw.pixelColor(raw.width() // 2, 4)
            # Measure main body rows of the second line (ignore 1-2px descender stems).
            y_start = int(raw.height() * 0.5)
            rows = []
            for y in range(y_start, raw.height()):
                diff_cnt = 0
                for x in range(raw.width()):
                    c = raw.pixelColor(x, y)
                    if (abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue())) > 120:
                        diff_cnt += 1
                if diff_cnt > 12:
                    rows.append(y)
            return rows[0], rows[-1]

        def _assert_shared_baseline(usage, model):
            # Different glyphs (notably the p in DeepSeek) have different descenders.
            # Check the real values' top edges, then compare identical ink on both tiles.
            assert _row_bounds(usage)[0] == _row_bounds(model)[0]
            original = model._value
            try:
                model._value = usage._value
                assert _row_bounds(usage) == _row_bounds(model)
            finally:
                model._value = original

        _assert_shared_baseline(usage_tile, model_tile)

        def _value_x_pads(tile):
            dpr = 1.5
            img = QImage(round(tile.width() * dpr), round(tile.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(dpr)
            img.fill(theme.token_color("sheet"))
            with QPainter(img) as painter:
                tile.render(painter, QPoint(0, 0))
            raw = img.convertToFormat(QImage.Format.Format_RGB32)
            bg = raw.pixelColor(raw.width() // 2, 4)
            y_start = int(raw.height() * 0.5)
            xs = []
            for x in range(raw.width()):
                for y in range(y_start, raw.height()):
                    c = raw.pixelColor(x, y)
                    if (abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue())) > 120:
                        xs.append(x)
                        break
            return xs[0], (raw.width() - 1) - xs[-1]

        left_pad, right_pad = _value_x_pads(usage_tile)
        assert abs(left_pad - right_pad) <= 1, (left_pad, right_pad)

        # Switching to a wide sidebar lifts both tiles back to the full value font size.
        class _WideSidebar(QFrame):
            def is_collapsed(self) -> bool:
                return False

        wide = _WideSidebar()
        wide.resize(360, 600)
        win.navigation_sidebar = wide
        popup_wide = AccountPopup(chip, window=win)
        popup_wide.resize(popup_wide.sizeHint())
        QApplication.processEvents()
        u_wide = popup_wide.findChild(QPushButton, "accountStatUsage")
        m_wide = popup_wide.findChild(QPushButton, "accountStatModel")
        assert u_wide._value_font_size == m_wide._value_font_size == float(m_wide._VALUE_FONT_SIZE)
        _assert_shared_baseline(u_wide, m_wide)

        popup_wide.close()
        popup.close()
        wide.deleteLater()
        QApplication.processEvents()
    finally:
        typography.set_ui_font_size(prev_size)
        chip.deleteLater()
        controller.close()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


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


def test_account_popup_menu_rows_center_icons_with_text(qapp, tmp_path):
    from PySide6.QtGui import QImage
    from codepulse.desktop.shell.desktop_account import _ThemeSwitchRow

    store = AccountStore(account_dir=tmp_path / "acct", auto_refresh=False)
    store.auth.set_session(_session("u-1", "fish", "Fish", "fish@example.com"))
    controller = AccountController(store)
    win = _FakeWindow(controller)
    chip = AccountChip(controller.current_account())
    prev_size = typography._ui_font_size
    prev_theme = theme.current()
    try:
        theme.set_theme(theme.DARK, app=QApplication.instance())
        for font_size in (14, 15, 16, 17, 18):
            typography.set_ui_font_size(font_size)
            popup = AccountPopup(chip, window=win)
            popup.show()
            QApplication.processEvents()
            pm = popup.grab()
            dpr = pm.devicePixelRatioF()
            img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
            rows = [
                w for w in popup.findChildren(QWidget)
                if isinstance(w, (_PopupMenuRow, _ThemeSwitchRow))
            ]
            assert len(rows) == 5
            for row in rows:
                g = row.geometry()
                x0 = int(round(g.left() * dpr))
                x1 = int(round((g.right() + 1) * dpr))
                y0 = int(round(g.top() * dpr))
                y1 = int(round((g.bottom() + 1) * dpr))
                bg = img.pixelColor(x0 + 2, y0 + 1)
                icon_ys = []
                text_ys = []
                icon_x_end = x0 + int(30 * dpr)
                text_x_start = x0 + int(28 * dpr)
                text_x_end = min(x1, x0 + int(120 * dpr))
                for y in range(y0, y1):
                    for x in range(x0 + int(6 * dpr), icon_x_end):
                        c = img.pixelColor(x, y)
                        if max(abs(c.red() - bg.red()), abs(c.green() - bg.green()), abs(c.blue() - bg.blue())) > 25:
                            icon_ys.append(y - y0)
                            break
                    for x in range(text_x_start, text_x_end):
                        c = img.pixelColor(x, y)
                        if max(abs(c.red() - bg.red()), abs(c.green() - bg.green()), abs(c.blue() - bg.blue())) > 25:
                            text_ys.append(y - y0)
                            break
                assert icon_ys and text_ys, (font_size, row)
                icon_mid = (icon_ys[0] + icon_ys[-1]) / 2.0
                text_mid = (text_ys[0] + text_ys[-1]) / 2.0
                label = row.text() if isinstance(row, _PopupMenuRow) else "外观主题"
                assert abs(icon_mid - text_mid) <= 0.5, (font_size, dpr, label, icon_ys[0], icon_ys[-1], text_ys[0], text_ys[-1])
            popup.close()
            QApplication.processEvents()
    finally:
        theme.set_theme(prev_theme, app=QApplication.instance())
        typography.set_ui_font_size(prev_size)
        chip.deleteLater()
        controller.close()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
