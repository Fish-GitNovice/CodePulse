"""The full-access switch commits one of the two actual worker policies."""
from dataclasses import replace
import ctypes
from ctypes import wintypes
from types import SimpleNamespace
import sys

import pytest
import yaml
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from test_desktop_redesign import app, window  # noqa: F401


@pytest.mark.parametrize("appearance", [theme.LIGHT, theme.DARK])
def test_full_access_dialog_has_clean_corners_without_a_second_outline(window, app, appearance):
    window.apply_theme(appearance)
    selector = window.permission_menu
    selector.showPopup()
    app.processEvents()
    selector.popup.switch.click()
    QTest.qWait(80)
    dialog = selector.confirmation_dialog
    try:
        pixels = dialog.grab().toImage()
        ratio = dialog.devicePixelRatioF()
        for x, y in ((4, 4), (dialog.width()-5, 4),
                     (4, dialog.height()-5), (dialog.width()-5, dialog.height()-5)):
            assert pixels.pixelColor(round(x*ratio), round(y*ratio)).alpha() == 0
        # The dialog paints its 1-physical-pixel border token on the outer edge and sheet inside, with no second outline.
        sheet = theme.token_color("sheet")
        border = theme.token_color("border")
        for px, py in ((pixels.width()//2, 0), (0, pixels.height()//2),
                       (pixels.width()-1, pixels.height()//2), (pixels.width()//2, pixels.height()-1)):
            assert pixels.pixelColor(px, py) == border
        for px, py in ((pixels.width()//2, 3), (3, pixels.height()//2),
                       (pixels.width()-4, pixels.height()//2), (pixels.width()//2, pixels.height()-4)):
            assert pixels.pixelColor(px, py) == sheet
        if sys.platform == "win32" and app.platformName() == "windows":
            user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
            gdi.CreateRectRgn.argtypes = [ctypes.c_int]*4
            gdi.CreateRectRgn.restype = wintypes.HRGN
            user.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
            gdi.PtInRegion.argtypes = [wintypes.HRGN, ctypes.c_int, ctypes.c_int]
            gdi.DeleteObject.argtypes = [wintypes.HANDLE]
            region = gdi.CreateRectRgn(0, 0, 0, 0)
            try:
                assert user.GetWindowRgn(int(dialog.winId()), region)
                # The native hit region uses a slightly blunter corner radius (REGION_CORNER_SCALE);
                # verify the outer tip is clipped while the rounded interior stays inside.
                assert not gdi.PtInRegion(region, round(1*ratio), round(1*ratio))
                assert gdi.PtInRegion(region, round(12*ratio), round(12*ratio))
            finally:
                gdi.DeleteObject(region)
            dwm = ctypes.windll.dwmapi
            dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            color = wintypes.DWORD()
            result = dwm.DwmGetWindowAttribute(int(dialog.winId()), 34, ctypes.byref(color), ctypes.sizeof(color))
            if result == 0:  # DWMWA_BORDER_COLOR is available on Windows 11.
                assert color.value == 0xfffffffe
    finally:
        dialog.reject()


@pytest.mark.parametrize("appearance", [theme.LIGHT, theme.DARK])
def test_full_access_switch_saves_reopens_and_returns_to_default(window, app, appearance):
    window.apply_theme(appearance)
    selector = window.permission_menu
    assert [selector.itemData(index) for index in range(selector.count())] == ["default", "acceptEdits", "bypassPermissions"]
    assert selector.text() == "默认权限"
    selector.showPopup()
    app.processEvents()
    popup = selector.popup
    assert len(popup.findChildren(SettingsSwitch)) == 2
    assert not popup.edit_switch.isChecked()
    assert not popup.switch.isChecked()
    assert "当前为默认权限" in popup.description.text()
    assert "项目内读取和网页查询自动执行" in popup.description.text()
    assert "命令以当前账号执行，不是系统级隔离" in popup.description.text()
    QTest.mouseClick(popup.switch, Qt.MouseButton.LeftButton)
    app.processEvents()
    dialog = selector.confirmation_dialog
    assert dialog is not None and dialog.isVisible()
    assert selector.currentData() == window.permission_mode == "default"
    assert not dialog.allow_button.isEnabled()
    dialog.accept()
    assert selector.currentData() == "default" and dialog.isVisible()
    QTest.mouseClick(dialog.acknowledgement, Qt.MouseButton.LeftButton)
    assert dialog.allow_button.isEnabled()
    QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
    assert window.permission_mode == window.preferences.permission_mode == selector.currentData() == "bypassPermissions"
    assert desktop_panels.load_window_preferences(window.project, 1, settings=window._settings).permission_mode == "bypassPermissions"
    assert selector.confirmation_dialog is None
    selector.showPopup()
    app.processEvents()
    assert selector.popup.switch.isChecked()
    assert "完全访问：" in selector.popup.description.text()
    QTest.mouseClick(selector.popup.switch, Qt.MouseButton.LeftButton)
    assert window.permission_mode == window.preferences.permission_mode == selector.currentData() == "default"
    assert "当前为默认权限" in selector.popup.description.text()
    assert desktop_panels.load_window_preferences(window.project, 1, settings=window._settings).permission_mode == "default"


def test_permission_hint_stays_three_lines_with_a_full_tail(window, app):
    """弹层文案区 228px：两档说明各三行、末行 ≥ 六成宽。

    五行带短尾的旧文案用户已经打回过一次；改文案后这条会拦住超行和短尾。
    """
    from PySide6.QtGui import QTextLayout
    from codepulse.desktop.chat.desktop_permissions import PERMISSION_HINTS
    selector = window.permission_menu
    selector.showPopup()
    app.processEvents()
    width = selector.popup.description.width()
    assert width > 150
    for mode, text in PERMISSION_HINTS.items():
        layout = QTextLayout(text, selector.popup.description.font())
        layout.beginLayout()
        widths = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            widths.append(line.naturalTextWidth())
        layout.endLayout()
        assert len(widths) == 3, (mode, len(widths), widths)
        assert widths[-1] >= width * 0.6, (mode, widths)


def test_restoring_a_legacy_edit_mode_uses_default_permissions(window, app):
    window.preferences = replace(window.preferences, permission_mode="acceptEdits")
    window._restore_preferences()
    assert window.preferences.permission_mode == window.permission_mode == "acceptEdits"
    assert window.permission_menu.currentData() == "acceptEdits"
    window.permission_menu.showPopup()
    assert window.permission_menu.popup.edit_switch.isChecked()
    assert not window.permission_menu.popup.switch.isChecked()
    assert "允许编辑：" in window.permission_menu.popup.description.text()


def test_legacy_edit_mode_is_reported_instead_of_claiming_a_switch(window, app):
    """桌面端恢复克制的 acceptEdits 后，`/permission mode acceptEdits` 可直接切换且不放开完全访问。"""
    assert window._apply_permission_mode("acceptEdits") is True
    assert window.permission_mode == "acceptEdits"
    assert window.permission_menu.currentData() == "acceptEdits"
    # 切换回默认档位仍然照常生效。
    assert window._apply_permission_mode("default") is True
    assert window.permission_mode == "default"


@pytest.mark.parametrize('mode', ['default', 'bypassPermissions'])
def test_desktop_weather_turn_never_opens_an_operation_approval(app, tmp_path, monkeypatch, mode):
    import time
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.shell import desktop_loop
    from codepulse.config import ProviderConfig
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from codepulse.memory.manager import MemoryManager
    from codepulse.tool import Result
    from test_permission_modes import Provider
    config = ProviderConfig('offline', 'openai', 'unused', 'offline', context_window=200_000)
    monkeypatch.setattr(desktop_glass, 'load', lambda _: SimpleNamespace(providers=[config]))
    monkeypatch.setattr('codepulse.desktop.settings.desktop_mcp.load_mcp_servers', lambda *_args, **_kwargs: [])
    provider = Provider([[ToolCallComplete('weather', 'get_weather', {'province': '广西', 'city': '玉林'}),
                          StreamEnd(stop_reason='tool_calls')], [TextDelta('玉林多云'), StreamEnd()],
                         [TextDelta('{"suffix":""}'), StreamEnd()]])
    monkeypatch.setattr(desktop_loop, 'new_provider', lambda _: provider)
    requests, invoked = [], []
    async def weather(self, args):
        invoked.append(args)
        return Result('玉林多云')
    monkeypatch.setattr('codepulse.tool.weather.GetWeather._execute', weather)
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / 'missing-config.yaml'
    window.memory_manager = MemoryManager(tmp_path, user_dir=tmp_path / 'memory-user')
    async def unexpected_approval(*args):
        requests.append(args)
        return 'deny'
    monkeypatch.setattr(window, '_permission_through', unexpected_approval)
    try:
        window.permission_menu.select_mode(mode)
        assert window.permission_mode == mode
        window.input.setPlainText('今天玉林的天气怎么样')
        window.send()
        deadline = time.monotonic() + 8
        while window.busy and time.monotonic() < deadline:
            app.processEvents()
            window._drain()
            time.sleep(.01)
        assert not window.busy and not window._last_error
        assert not requests and len(invoked) == 1 and len(provider.requests) == 2
        # A factual weather reply has no promotional suffix to review.
        assert all(request.output_contract is None for request in provider.requests)
        assert window.conversation.history[-1].content == '玉林多云'
    finally:
        window.close()
        window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_permission_switch_keyboard_cancel_and_external_updates(window, app):
    selector = window.permission_menu
    selector.showPopup()
    app.processEvents()
    QTest.keyClick(selector.popup.switch, Qt.Key.Key_Space)
    assert selector.currentData() == "default"
    dialog = selector.confirmation_dialog
    dialog.acknowledgement.setChecked(True)
    dialog.allow_button.click()
    assert window.permission_mode == "bypassPermissions"
    app.processEvents()
    selector.showPopup()
    app.processEvents()
    with QSignalBlocker(selector):
        selector.setCurrentIndex(0)
    assert not selector.popup.switch.isChecked()
    selector.select_mode("bypassPermissions")
    QTest.keyClick(selector.popup.switch, Qt.Key.Key_Escape)
    assert selector.popup is None
    assert window.permission_mode == "bypassPermissions"
    selector.showPopup()
    app.processEvents()
    QTest.keyClick(selector.popup, Qt.Key.Key_Return)
    assert window.permission_mode == "default"
    selector.setEnabled(False)
    assert selector.popup is None


@pytest.mark.parametrize("dismiss", ["cancel", "close", "escape", "disable"])
def test_cancelling_full_access_never_commits_permissions(window, app, dismiss):
    selector = window.permission_menu
    selector.showPopup()
    app.processEvents()
    selector.popup.switch.click()
    app.processEvents()
    dialog = selector.confirmation_dialog
    assert dialog is not None and dialog.isVisible()
    assert selector.popup is None
    assert window.permission_mode == selector.currentData() == "default"
    assert desktop_panels.load_window_preferences(window.project, 1, settings=window._settings).permission_mode == "default"
    assert dialog._scrim is not None and dialog._scrim.isVisible()
    dialog.acknowledgement.setChecked(True)
    if dismiss == "cancel":
        dialog.cancel_button.click()
    elif dismiss == "close":
        dialog.close_button.click()
    elif dismiss == "escape":
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    else:
        selector.setEnabled(False)
    assert selector.confirmation_dialog is None
    assert window.permission_mode == window.preferences.permission_mode == selector.currentData() == "default"
    assert dialog._scrim is None  # finished 触发 _release_scrim，遮罩已释放
    selector.setEnabled(True)
    selector.showPopup()
    app.processEvents()
    assert not selector.popup.switch.isChecked()
    selector.popup.switch.click()
    assert not selector.confirmation_dialog.acknowledgement.isChecked()
    selector.confirmation_dialog.reject()


def test_pending_project_rules_are_surfaced_and_trusted(window, app):
    path = window.project / ".codepulse" / "permissions.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"rules": [
        {"rule": "run", "effect": "allow"},
        {"rule": "write", "effect": "allow"},
    ]}), encoding="utf-8")
    selector = window.permission_menu
    popup = selector._create_popup()
    try:
        # 权限弹层只保留「完全访问」开关，不再放项目权限配置入口（避免多出按钮/闪窗）。
        assert not any(isinstance(child, QPushButton) for child in popup.findChildren(QPushButton))
    finally:
        popup.close()

    selector._auto_reviewed.clear()
    selector.review_pending(automatic=True)
    app.processEvents()
    dialog = selector.policy_dialog
    assert dialog is not None and dialog.isVisible()
    assert dialog.trust_button.isEnabled()
    dialog.trust_button.click()
    app.processEvents()
    assert selector.policy_dialog is None
    from codepulse.permission.rule import RuleSet
    policies = RuleSet(window.project).policies
    assert policies and policies[0].trusted and not policies[0].pending


def test_opening_a_project_with_pending_policy_opens_the_review(app, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="policy-review-model")]))
    path = tmp_path / ".codepulse" / "permissions.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"rules": [
        {"rule": "run", "effect": "allow"}]}), encoding="utf-8")
    w = desktop_glass.SilverDesktopApp(tmp_path)
    w.show()
    try:
        QTest.qWait(100)
        dialog = w.permission_menu.policy_dialog
        assert dialog is not None and dialog.isVisible()
        assert dialog.trust_button.isEnabled()
    finally:
        w.close()
        w.deleteLater()
        app.processEvents()


def test_permission_selector_stays_clickable_and_syncs_mode_while_busy(window, app, monkeypatch):
    import asyncio
    import threading
    import time
    from codepulse.desktop.shell import desktop_loop
    from codepulse.permission import PermissionEngine

    started = threading.Event()
    release = threading.Event()
    modes_seen = []

    class PausingAgent:
        def __init__(self, *args, permission_engine, **kwargs):
            self.permission_engine = permission_engine

        async def run(self, conv):
            modes_seen.append(self.permission_engine.mode)
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            modes_seen.append(self.permission_engine.mode)
            conv.add_assistant("完成")
            yield SimpleNamespace(text="完成", tool=None, notice=None, err=None)

    monkeypatch.setattr(desktop_loop, "Agent", PausingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: object())
    monkeypatch.setattr(
        desktop_loop,
        "PermissionEngine",
        lambda cwd, **kwargs: PermissionEngine(cwd, user_dir=window.project / "test-home", **kwargs),
    )

    selector = window.permission_menu
    selector.select_mode("bypassPermissions")
    assert window.permission_mode == "bypassPermissions"

    window.input.setPlainText("运行中切换权限")
    window.send()
    assert started.wait(timeout=5)
    app.processEvents()
    assert window.busy
    assert selector.isEnabled()

    # 运行中点权限按钮必须能弹出菜单，并支持关闭完全访问。
    QTest.mouseClick(selector, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert selector.popup is not None and selector.popup.isVisible()
    assert selector.popup.switch.isChecked()
    QTest.mouseClick(selector.popup.switch, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert window.permission_mode == selector.currentData() == "default"
    assert desktop_panels.load_window_preferences(
        window.project, 1, settings=window._settings
    ).permission_mode == "default"

    # 运行中再次开启完全访问仍需走确认框，确认后同步到本轮权限引擎。
    QTest.mouseClick(selector.popup.switch, Qt.MouseButton.LeftButton)
    app.processEvents()
    dialog = selector.confirmation_dialog
    assert dialog is not None and dialog.isVisible()
    dialog.acknowledgement.setChecked(True)
    dialog.allow_button.click()
    app.processEvents()
    assert window.permission_mode == selector.currentData() == "bypassPermissions"

    # 再切回默认权限后放行本轮结束，验证运行中的 PermissionEngine 已同步到最新档位。
    selector.showPopup()
    app.processEvents()
    QTest.mouseClick(selector.popup.switch, Qt.MouseButton.LeftButton)
    app.processEvents()
    selector.popup.close()
    release.set()

    deadline = time.monotonic() + 5
    while window.busy and time.monotonic() < deadline:
        time.sleep(0.01)
        app.processEvents()
    assert not window.busy
    assert modes_seen == ["bypassPermissions", "default"]


@pytest.mark.parametrize("appearance", [theme.LIGHT, theme.DARK])
def test_full_access_compact_dialog_toggles_allow_button(window, app, appearance):
    window.apply_theme(appearance)
    selector = window.permission_menu
    selector.showPopup()
    app.processEvents()
    selector.popup.switch.click()
    app.processEvents()
    dialog = selector.confirmation_dialog
    assert dialog is not None and dialog.isVisible()
    try:
        assert not dialog.allow_button.isEnabled()
        QTest.mouseClick(dialog.acknowledgement, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert dialog.acknowledgement.isChecked()
        assert dialog.allow_button.isEnabled()
    finally:
        dialog.reject()

