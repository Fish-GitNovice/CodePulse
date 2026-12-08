"""侧栏账号胶囊 + 账号面板。

需求对照（用户给的截图）：
* 侧栏底部那行「设置」换成账号胶囊：圆形头像 + 昵称/号码；
* 点胶囊弹出账号面板，面板里是「个人资料 / 切换账号 / 设置 / 退出登录」；
* 「剩余用量」与左下角那台电脑按用户要求不实现——这里正着断言它们不存在。
"""

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QListWidget, QPushButton, QStackedWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.account import (
    AccountStore, AuthAccount, AuthSession, AuthTokens, activate,
)
from codepulse.desktop.shell.desktop_account import (
    AVATAR_SIZE, CHIP_AVATAR, CHIP_HEIGHT, MENU_REVEAL_MS, AccountChip,
    AccountPopup, SettingsButton, SwitchDialog, _Avatar,
)
from codepulse.desktop.settings.desktop_profile_page import ProfileCard
from codepulse.desktop.theme.desktop_typography import ui_px
from test_desktop_model_settings import qapp, window  # noqa: F401


def write_session(store, *, enterprise=True, nickname="演示账号", phone="13800001234"):
    """把一份会话写进账号层，等价于「刚登录完、窗口重建过」。"""
    personal = AuthAccount(uid="u-1", nickname=nickname, phone=phone)
    accounts = [personal]
    if enterprise:
        accounts.append(AuthAccount(uid="u-1", nickname=f"{nickname}（示例科技）", phone=phone,
                                    account_type="enterprise", enterprise_id="ent-42",
                                    enterprise_name="示例科技"))
    session = AuthSession(account=personal,
                          auth=AuthTokens(access_token="A" * 40, refresh_token="R" * 40,
                                          expires_in=3600, refresh_expires_in=7200,
                                          domain="127.0.0.1"),
                          accounts=accounts, all_accounts=accounts,
                          logged_in_at=1_700_000_000.0)
    store.storage.save(session)
    store.auth.restore()
    return session.account


@pytest.fixture
def signed_in(window, tmp_path):
    store = AccountStore(tmp_path / "acct-home")
    account = write_session(store)
    window._account_store = store
    chip = window.sidebar_navigation.account_chip
    chip.set_state(account)
    QApplication.processEvents()
    yield store, account
    popup = chip.popup
    if popup is not None and popup.isVisible():
        popup.close()
    store.close()


def open_menu(window):
    from codepulse.desktop.shell.desktop_account import open_account_menu

    chip = window.sidebar_navigation.account_chip
    open_account_menu(chip, window.account_store(), window)
    QApplication.processEvents()
    QTest.qWait(MENU_REVEAL_MS + 30)
    return chip, chip.popup


# ── 胶囊与设置按钮 ──────────────────────────────────────────────────────
def test_chip_and_settings_button_share_footer_row_and_guest_state(window):
    chip = window.sidebar_navigation.account_chip
    settings_button = window.sidebar_navigation.settings_destination
    assert isinstance(chip, AccountChip)
    assert isinstance(settings_button, SettingsButton)
    assert chip.parentWidget() is settings_button.parentWidget()
    assert settings_button.x() > chip.x() + chip.width()
    assert settings_button.y() == chip.y()
    assert chip.label == "未登录"
    assert chip.height() == ui_px(CHIP_HEIGHT)
    assert settings_button.height() == ui_px(CHIP_HEIGHT)


def test_footer_settings_button_toggles_the_settings_page(window):
    settings_button = window.sidebar_navigation.settings_destination
    assert isinstance(settings_button, SettingsButton)
    assert not settings_button.isChecked()
    QTest.mouseClick(settings_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._settings_dialog is not None
    assert settings_button.isChecked()
    QTest.mouseClick(settings_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert not settings_button.isChecked()


def test_footer_settings_button_uses_compact_hover_box_and_simple_tooltip(window):
    from PySide6.QtGui import QImage

    settings_button = window.sidebar_navigation.settings_destination
    assert settings_button.toolTip() == "设置"

    settings_button.setChecked(True)
    QApplication.processEvents()
    try:
        dpr = settings_button.devicePixelRatioF() or 1.0
        img = QImage(round(settings_button.width() * dpr), round(settings_button.height() * dpr),
                     QImage.Format.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        sidebar_bg = theme.token_color("sidebar")
        img.fill(sidebar_bg)
        settings_button.render(img)

        cx = img.width() // 2
        assert img.pixelColor(cx, 0) == sidebar_bg
        assert img.pixelColor(0, img.height() // 2) == sidebar_bg
        inset = round(((settings_button.height() - ui_px(28)) / 2 + 2) * dpr)
        assert img.pixelColor(cx, inset) == theme.token_color("session_selected")
    finally:
        settings_button.setChecked(False)
        QApplication.processEvents()


def test_chip_shows_the_nickname_and_keeps_details_out_of_tooltips(signed_in, window):
    _, account = signed_in
    chip = window.sidebar_navigation.account_chip
    assert chip.label == "演示账号"
    # 胶囊上本来就印着昵称；悬停气泡只会重复一遍还带上完整邮箱——不挂 tooltip，
    # 账号菜单开着时它也不会再冒出来挡视线。
    assert chip.toolTip() == ""


def test_chip_label_falls_back_to_the_number_without_a_nickname(signed_in, window, tmp_path):
    store = AccountStore(tmp_path / "no-nick")
    account = write_session(store, enterprise=False, nickname="")
    window.sidebar_navigation.account_chip.set_state(account)
    assert window.sidebar_navigation.account_chip.label == "13800001234"
    store.close()


def test_clicking_the_chip_opens_profile_settings_without_popup(window):
    """未登录状态下点击账号胶囊，不弹账号菜单，直接跳转到设置中的个人资料页。"""
    chip = window.sidebar_navigation.account_chip
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QTest.qWait(30)
    QApplication.processEvents()
    assert chip.popup is None
    page = window._settings_dialog
    assert page is not None and page.isVisible()
    nav = page.findChild(QListWidget, "settingsCategories")
    assert nav.item(nav.currentRow()).text() == "个人资料"
    page.reject()
    QApplication.processEvents()


# ── 面板 ──────────────────────────────────────────────────────────────
def test_clicking_the_chip_while_signed_in_opens_profile_without_popup(signed_in, window):
    chip = window.sidebar_navigation.account_chip
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QTest.qWait(30)
    QApplication.processEvents()
    assert chip.popup is None
    page = window._settings_dialog
    assert page is not None and page.isVisible()
    nav = page.findChild(QListWidget, "settingsCategories")
    assert nav.item(nav.currentRow()).text() == "个人资料"
    page.reject()
    QApplication.processEvents()


def test_account_popup_renders_expected_rows_and_alignment(signed_in, window):
    _, account = signed_in
    chip, popup = open_menu(window)
    assert isinstance(popup, AccountPopup) and popup.isVisible()
    # 顺序与参考图一致；「剩余用量」按用户要求不实现。
    assert list(popup.rows) == ["个人资料", "切换账号", "设置", "退出登录"]
    assert "剩余用量" not in popup.rows
    labels = [label.text() for label in popup.findChildren(QLabel)]
    assert "演示账号" in labels and "138****1234" in labels
    # 固定宽度，只把卡片左缘对齐账号入口，透明投影环另算。
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    anchor = QRect(chip.mapToGlobal(QPoint()), chip.size())
    surface = popup.geometry().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
    assert surface.left() == anchor.left()
    assert popup.width() == ui_px(AccountPopup.WIDTH)
    assert surface.bottom() + 1 <= chip.mapToGlobal(QPoint(0, 0)).y()
    footer = window.navigation_sidebar.account_footer
    assert surface.bottom() + 1 == footer.mapToGlobal(QPoint(0, 0)).y()
    avatar = popup.findChild(_Avatar)
    assert avatar is not None and AVATAR_SIZE == CHIP_AVATAR
    assert avatar.width() == ui_px(CHIP_AVATAR) and avatar.height() == ui_px(CHIP_AVATAR)


def test_switch_row_is_hidden_when_there_is_only_one_identity(window, tmp_path):
    """只有一个身份时「切换账号」点了没有对象，整行不出现。"""
    store = AccountStore(tmp_path / "single")
    account = write_session(store, enterprise=False)
    window._account_store = store
    chip = window.sidebar_navigation.account_chip
    chip.set_state(account)
    _, popup = open_menu(window)
    assert list(popup.rows) == ["个人资料", "设置", "退出登录"]
    popup.close()
    QApplication.processEvents()
    store.close()


def test_switching_account_asks_the_window_to_switch(signed_in, window, monkeypatch):
    calls = []
    monkeypatch.setattr(window, "switch_account", lambda target: calls.append(target.enterprise_id))
    _, popup = open_menu(window)
    popup.rows["切换账号"].click()
    QApplication.processEvents()
    dialog = next((item for item in window.findChildren(SwitchDialog) if item.isVisible()), None)
    assert dialog is not None
    enterprise_row = next(button for button in dialog.rows.values()
                          if button.text().startswith("演示账号（示例科技）"))
    enterprise_row.click()
    QApplication.processEvents()
    assert calls == ["ent-42"]


def test_menu_stays_inside_the_window_when_the_window_is_off_screen_edge(signed_in, window):
    """窗口不在屏幕最左时，面板也必须整体落在窗口里。

    之前定位拿**屏幕**可用区当边界，而胶囊贴着侧栏左缘——「右缘对齐胶囊」算出
    的 x 天生是负的（面板比"胶囊右缘到窗口左缘"的距离宽），只要主窗口不在屏幕
    最左边，屏幕那一夹就等于没夹，面板左缘落到窗口外面，压在窗口外的内容上。
    """
    window.resize(940, 640)
    window.move(220, 140)
    QApplication.processEvents()
    chip, popup = open_menu(window)
    frame = window.geometry()
    box = popup.geometry()
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    # 按卡面检查：透明投影环允许探出窗口左缘，卡面本身严格落在窗口内且左缘对齐胶囊。
    surface = box.adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
    assert surface.left() >= frame.left()
    assert surface.right() <= frame.right()
    assert box.top() >= frame.top()
    assert box.bottom() <= frame.bottom()
    chip_x = chip.mapToGlobal(QPoint()).x()
    assert surface.left() == max(chip_x, frame.left())
    assert popup.width() == ui_px(AccountPopup.WIDTH)
    popup.close()
    QApplication.processEvents()


def test_menu_narrows_instead_of_spilling_out_of_a_narrow_window(signed_in, window):
    """窗口比面板还窄时先收窄面板，而不是压到窗口外。

    用注入的窄边界模拟"窗口被拖得比 300pt 面板还窄"：收窄后行文本自己 elide，
    面板整体仍要落在边界内。
    """
    from codepulse.desktop.shell.desktop_account import place_account_menu
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    chip, popup = open_menu(window)
    origin = chip.mapToGlobal(QPoint(0, 0))
    narrow = QRect(0, origin.y() - 400, 260, 440)
    place_account_menu(popup, chip, bounds=narrow)
    assert popup.width() <= narrow.width()
    surface = popup.geometry().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
    assert surface.left() >= narrow.left()
    assert surface.right() <= narrow.right()
    popup.close()
    QApplication.processEvents()


def test_menu_flips_below_when_the_window_has_no_room_above(signed_in, window):
    """窗口很矮、胶囊上方放不下整块面板时，翻到胶囊下面，而不是顶出窗口。"""
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    from codepulse.desktop.shell.desktop_account import place_account_menu

    chip, popup = open_menu(window)
    anchor = QRect(chip.mapToGlobal(QPoint(0, 0)), chip.size())
    # 上方只留 100px（面板约 235px 高），下方留足空间。
    bounds = QRect(anchor.left() - 300, anchor.top() - 100, 900, 500)
    place_account_menu(popup, chip, bounds=bounds)
    box = popup.geometry()
    # 翻转后卡面顶在胶囊下方 MENU_GAP 处：窗口坐标含透明投影环，卡面 = 窗口顶
    # 再缩一圈 POPUP_MARGIN。
    assert box.top() + POPUP_MARGIN >= anchor.top() + anchor.height()
    assert box.bottom() <= bounds.top() + bounds.height()
    popup.close()
    QApplication.processEvents()


def test_closing_the_account_popup_clears_chip_reference(signed_in, window):
    from shiboken6 import isValid

    chip, popup = open_menu(window)
    QTest.qWait(20)
    popup.close()
    QApplication.processEvents()
    # 弹层是 `WA_DeleteOnClose` 的：收起即析构，所以"关掉了"表现为对象已失效
    # 或已不可见，看哪一种都算通过。
    assert not isValid(popup) or not popup.isVisible()
    assert chip.popup is None


def test_escape_closes_the_menu(signed_in, window):
    from shiboken6 import isValid

    chip, popup = open_menu(window)
    QTest.keyClick(popup, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not isValid(popup) or not popup.isVisible()


def test_settings_row_opens_the_settings_page(signed_in, window, monkeypatch):
    from shiboken6 import isValid

    calls = []
    monkeypatch.setattr(window, "_open_settings_now", lambda: calls.append("opened"))
    _, popup = open_menu(window)
    popup.rows["设置"].click()
    QApplication.processEvents()
    assert calls == ["opened"]
    assert not isValid(popup) or not popup.isVisible()


def test_sign_out_row_asks_the_window_to_sign_out(signed_in, window, monkeypatch):
    calls = []
    monkeypatch.setattr(window, "sign_out", lambda: calls.append("sign-out"))
    _, popup = open_menu(window)
    popup.rows["退出登录"].click()
    QApplication.processEvents()
    assert calls == ["sign-out"]


# ── 个人资料 ──────────────────────────────────────────────────────────
def open_profile_page(window):
    """点「个人资料」→ 设置页应当停在个人资料分类上。"""
    window.open_settings("profile")
    QTest.qWait(60)
    page = window._settings_dialog
    assert page is not None, "点个人资料应当打开设置页"
    nav = page.findChild(QListWidget, "settingsCategories")
    assert nav.item(nav.currentRow()).text() == "个人资料"
    return page, nav


def test_profile_row_lands_on_the_profile_page_in_settings(signed_in, window):
    """「个人资料」不再另开一扇弹窗：点它直接落进设置的第二层。"""
    store, account = signed_in
    _, popup = open_menu(window)
    popup.rows["个人资料"].click()
    QTest.qWait(20)
    page = window._settings_dialog
    assert page is not None, "点个人资料应当打开设置页"
    nav = page.findChild(QListWidget, "settingsCategories")
    assert nav.item(nav.currentRow()).text() == "个人资料"
    page.reject()
    QTest.qWait(10)


def test_profile_page_shows_one_compact_card_without_token_or_storage_details(signed_in, window):
    store, account = signed_in
    page, _nav = open_profile_page(window)
    cards = page.findChildren(ProfileCard)
    assert len(cards) == 1
    assert cards[0].title.text() == account.display_name
    assert cards[0].subtitle.text() == "138****1234"
    assert cards[0].more.text() == "编辑"
    values = " ".join(item.text() for item in cards[0].findChildren(QLabel))
    assert "DeepSeek" not in values and "已登录" not in values
    assert "AES-256-GCM" not in values and "访问令牌" not in values
    content = page.findChild(QStackedWidget, "settingsContents").currentWidget()
    assert [field for field in content.findChildren(QLineEdit)] == []
    page.reject()
    QTest.qWait(10)


def test_profile_card_opens_avatar_and_username_editor(signed_in, window, monkeypatch):
    store, account = signed_in
    page, _nav = open_profile_page(window)
    monkeypatch.setattr(store.auth, "profile", lambda changes=None: account)
    card = page.findChild(ProfileCard)
    card.more.click()
    for _ in range(100):
        QTest.qWait(10)
        if card.editor._loaded:
            break
    assert card.editor.isVisible() and card.editor._loaded
    assert card.editor.username.text() == account.nickname
    assert card.editor.change_avatar.text() == "更换头像"
    # 用户要求去掉「恢复默认头像」入口：头像行只剩「更换头像」，没有清空/重置控件。
    assert not hasattr(card.editor, "reset_avatar")
    assert not [button for button in card.editor.findChildren(QPushButton)
                if "恢复默认头像" in button.toolTip()]
    card.editor.reject()
    page.reject()
    QTest.qWait(10)


def test_profile_page_explains_the_signed_out_state(window):
    """未登录也要能看到这一页：说清为什么是空的，并就地给一个登录入口。"""
    assert window.current_account() is None
    page, _nav = open_profile_page(window)
    texts = [label.text() for label in page.findChildren(QLabel)]
    assert any("未登录" in text for text in texts)
    assert any(button.text() == "登录" for button in page.findChildren(QPushButton))
    page.reject()
    QTest.qWait(10)


def test_profile_page_sign_in_shows_error_when_account_store_is_missing(window):
    page, _nav = open_profile_page(window)
    button = page.findChild(QPushButton, "profileSignInButton")
    error = page.findChild(QLabel, "profileLoginError")
    assert button is not None and error is not None and error.isHidden()
    button.click()
    QApplication.processEvents()
    assert error.isVisible()
    assert "无法登录" in error.text()
    page.reject()
    QTest.qWait(10)


def test_profile_page_sign_in_shows_progress_and_service_error(window, tmp_path):
    from codepulse.account import AuthConfig, ExternalLinkAuthProvider
    from test_desktop_login import pump

    store = AccountStore(
        tmp_path / "unreachable-login",
        provider=ExternalLinkAuthProvider(
            AuthConfig(endpoint="http://127.0.0.1:1", interval=0.02, timeout=1)
        ),
    )
    window._account_store = store
    page, _nav = open_profile_page(window)
    button = page.findChild(QPushButton, "profileSignInButton")
    error = page.findChild(QLabel, "profileLoginError")
    try:
        button.click()
        assert pump(lambda: error.isVisible())
        assert "无法连接本地登录服务" in error.text()
        assert button.isEnabled() and button.text() == "登录"
    finally:
        if window._browser_login is not None:
            window._browser_login.cancel()
        page.reject()
        QTest.qWait(10)
        store.close()


def test_profile_category_stays_put_when_settings_is_already_open(signed_in, window):
    """设置页已经开着时点账号胶囊，是切分类到「个人资料」，不是先关再开。"""
    store, account = signed_in
    window.open_settings()
    QTest.qWait(20)
    page = window._settings_dialog
    nav = page.findChild(QListWidget, "settingsCategories")
    nav.setCurrentRow(category_row("general"))
    chip = window.sidebar_navigation.account_chip
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QTest.qWait(20)
    assert chip.popup is None
    assert window._settings_dialog is page, "已在设置页时不该重建整页"
    assert nav.item(nav.currentRow()).text() == "个人资料"
    page.reject()
    QTest.qWait(10)


def test_help_dialog_offers_diagnostics(signed_in, window):
    """菜单不再暴露「帮助与建议」入口，但 HelpDialog 本身保留；直接构造验证诊断信息可复制。"""
    from codepulse.desktop.shell.desktop_account import HelpDialog

    store, _ = signed_in
    dialog = HelpDialog(window, store)
    dialog.show()
    QApplication.processEvents()
    dialog.copy_diagnostics()
    assert "CodePulse" in QApplication.clipboard().text()
    assert "数据目录" in QApplication.clipboard().text()
    dialog.accept()


def test_menu_uses_the_semantic_palette_in_both_themes(signed_in, window):
    for mode in (theme.LIGHT, theme.DARK):
        window.apply_theme(mode)
        QApplication.processEvents()
        _, popup = open_menu(window)
        image = popup.grab().toImage()
        assert image.pixelColor(image.width() // 2, image.height() - 6).alpha() > 0
        popup.close()
        QApplication.processEvents()


# ── 未登录 ────────────────────────────────────────────────────────────
def test_signed_out_menu_offers_login_and_hides_account_only_rows(window):
    """未登录不是死路：面板里第一项就是「登录」。

    「个人资料 / 退出登录」在未登录时没有对象可指，必须整行不出现——留一个点了
    没反应的入口，比少一行糟。
    """
    assert window.current_account() is None
    _, popup = open_menu(window)
    assert list(popup.rows) == ["登录", "设置"]
    labels = [label.text() for label in popup.findChildren(QLabel)]
    assert "未登录" in labels and "无需登录也能使用" in labels
    popup.close()
    QApplication.processEvents()


def test_login_row_asks_the_window_to_sign_in(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window, "sign_in", lambda: calls.append("sign-in"))
    _, popup = open_menu(window)
    popup.rows["登录"].click()
    QApplication.processEvents()
    assert calls == ["sign-in"]


def test_login_menu_opens_browser_and_receives_account_without_a_dialog(window, tmp_path, monkeypatch):
    import urllib.request

    from PySide6.QtWidgets import QDialog
    from codepulse.account import AuthConfig, ExternalLinkAuthProvider
    from codepulse.account.server import AuthServer
    from test_desktop_login import pump

    def unexpected_dialog(*args, **kwargs):
        raise AssertionError("点击登录不应打开模态弹窗")

    monkeypatch.setattr(QDialog, "exec", unexpected_dialog)
    with AuthServer(allow_test_auth=True) as server:
        urls, accounts = [], []
        provider = ExternalLinkAuthProvider(
            AuthConfig(endpoint=server.base_url, interval=0.02, timeout=3),
            opener=lambda url: (urls.append(url), True)[1])
        store = AccountStore(tmp_path / "menu-browser-login", provider=provider)
        window._account_store = store
        monkeypatch.setattr(window, "_relaunch", accounts.append)
        try:
            _, popup = open_menu(window)
            popup.rows["登录"].click()
            assert pump(lambda: bool(urls))
            assert window.sidebar_navigation.account_chip.popup is None
            assert QApplication.activeModalWidget() is None
            assert not accounts
            assert pump(lambda: window._browser_login.can_resume)
            assert window.sidebar_navigation.account_chip.label == "正在登录…"
            _, waiting = open_menu(window)
            assert list(waiting.rows) == ["登录", "设置"]
            assert waiting.rows["登录"].text() == "登录"
            assert waiting.rows["登录"].isEnabled()
            assert waiting.subtitle.text() == "等待浏览器授权"
            window._browser_login._last_open = 0
            waiting.rows["登录"].click()
            QApplication.processEvents()
            assert pump(lambda: len(urls) == 2)
            assert urls[1] == urls[0]
            assert QApplication.activeModalWidget() is None
            with urllib.request.urlopen(urls[0] + "&auto=1") as response:
                assert response.status == 200
            assert pump(lambda: bool(accounts))
            assert accounts[0].uid == store.current().uid == "u-1001"
        finally:
            window._browser_login.cancel()
            store.auth.close()


def test_login_waits_for_active_work_before_switching_directories(window, tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "deferred-login")
    account = write_session(store)
    window._account_store = store
    switched = []
    monkeypatch.setattr(window, "_relaunch", switched.append)
    window.busy = True
    try:
        window._finish_browser_login(account)
        assert not switched
        assert window._pending_login_account is account
        assert window._login_switch_timer.isActive()
        window.busy = False
        window._apply_pending_login()
        assert switched == [account]
        assert not window._login_switch_timer.isActive()
    finally:
        window.busy = False
        store.close()


def test_expired_session_offers_login_without_a_modal_or_interruption(window, tmp_path):
    store = AccountStore(tmp_path / "expired-session")
    account = write_session(store)
    window._account_store = store
    window.sidebar_navigation.account_chip.set_state(account)
    window._on_account_session_expired()
    assert window.current_account() is None
    chip = window.sidebar_navigation.account_chip
    assert chip.label == "未登录"
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QTest.qWait(30)
    QApplication.processEvents()
    assert chip.popup is None
    page = window._settings_dialog
    assert page is not None and page.isVisible()
    nav = page.findChild(QListWidget, "settingsCategories")
    assert nav.item(nav.currentRow()).text() == "个人资料"
    assert any(button.text() == "登录" for button in page.findChildren(QPushButton))
    page.reject()
    QApplication.processEvents()
    window._on_account_session_changed(store.session())
    assert window.current_account().uid == account.uid
    store.close()


def test_sign_in_moves_the_home_and_rebuilds_the_window(window, tmp_path, monkeypatch):
    """登录成功后必须重建窗口：设置、会话、信任库都是构造时按目录读出来的。"""
    from codepulse import userdirs
    from codepulse.desktop import desktop_glass
    from codepulse.desktop.settings import desktop_login

    store = AccountStore(tmp_path / "login-home")
    account = write_session(store)
    window._account_store = store
    monkeypatch.setattr(desktop_login.BrowserLogin, "start", lambda login: login.succeeded.emit(account))

    built = []

    class Recording:
        def __init__(self, *args, **kwargs):
            built.append(("build", kwargs))

        def show(self):
            built.append(("show", {}))

    monkeypatch.setattr(desktop_glass, "SilverDesktopApp", Recording)
    window.sign_in()
    QApplication.processEvents()

    assert userdirs.home() == store.home_for(account)
    kwargs = next(payload for kind, payload in built if kind == "build")
    assert kwargs["account_store"] is store and kwargs["start_on_home"] is True
    assert ("show", {}) in built
    store.close()


def test_switch_account_moves_the_home_to_the_new_identity(window, tmp_path, monkeypatch):
    """切号不只换令牌：数据目录跟着换，否则企业 A 的会话会出现在企业 B 下。"""
    from codepulse import userdirs
    from codepulse.desktop import desktop_glass

    store = AccountStore(tmp_path / "switch-home")
    write_session(store)
    session = store.session()
    enterprise = next(item for item in session.all_accounts if item.is_enterprise)
    window._account_store = store
    monkeypatch.setattr(store.auth, "switch_account", lambda target: session.switching_to(
        target, session.auth.renewed({"access_token": "B" * 40, "expires_in": 3600})))

    built = []

    class Recording:
        def __init__(self, *_args, **_kwargs):
            built.append("build")

        def show(self):
            built.append("show")

    monkeypatch.setattr(desktop_glass, "SilverDesktopApp", Recording)
    window.switch_account(enterprise)
    QApplication.processEvents()

    assert userdirs.home() == store.home_for(enterprise)
    assert built == ["build", "show"]
    store.close()


def test_sign_out_returns_to_the_guest_directory_without_blocking(window, tmp_path, monkeypatch):
    """退出登录回到游客身份继续用，而不是把人关在门外。"""
    from codepulse import userdirs
    from codepulse.desktop import desktop_glass

    store = AccountStore(tmp_path / "logout-home")
    account = write_session(store)
    window._account_store = store
    activate(account, root=store.root)

    built = []

    class Recording:
        def __init__(self, *_args, **_kwargs):
            built.append("build")

        def show(self):
            built.append("show")

    monkeypatch.setattr(desktop_glass, "SilverDesktopApp", Recording)
    window.sign_out()
    QApplication.processEvents()

    assert store.current() is None
    assert userdirs.home() == store.root
