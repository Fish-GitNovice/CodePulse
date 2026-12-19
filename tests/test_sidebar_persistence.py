"""Left navigation: startup restore, toggle sync, and durable state.

The open/closed state lives in ``navigation/collapsed`` and is written only by
explicit user gestures (toolbar button, Ctrl+\\, the View menu, or an edge drag).
Startup has to read that same key, otherwise a relaunch disagrees with the last
thing the user did.
"""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def profile(qapp, monkeypatch, tmp_path):
    path = tmp_path / "desktop.ini"
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="test-model")]))
    # 每台机器的真实 profile 都记着上一次的开合状态，测试要用自己的文件，
    # 否则断言会随本机设置漂移。
    monkeypatch.setattr(
        desktop_glass.SilverDesktopApp, "_make_settings",
        lambda self: QSettings(str(path), QSettings.Format.IniFormat))
    return path


def seed(profile, collapsed):
    settings = QSettings(str(profile), QSettings.Format.IniFormat)
    settings.setValue("navigation/collapsed", collapsed)
    settings.sync()


def saved(profile):
    return QSettings(str(profile), QSettings.Format.IniFormat).value(
        "navigation/collapsed", False, type=bool)


def boot(qapp, tmp_path):
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(1280, 800)
    window.show()
    qapp.processEvents()
    QTest.qWait(80)
    return window


def shutdown(window, qapp):
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_first_launch_opens_the_navigation(profile, qapp, tmp_path):
    """没有历史记录时左栏默认展开——启动不该是一片空白的聊天区。"""
    window = boot(qapp, tmp_path)
    try:
        assert not window.navigation_sidebar.is_collapsed()
        assert window.navigation_sidebar.isVisible()
        assert window.left_rail.isVisible()
        # 按钮「按下」代表已收起，开机状态必须与真实折叠态一致。
        assert window.side_toggle.isChecked() is False
    finally:
        shutdown(window, qapp)


@pytest.mark.parametrize("collapsed", [False, True])
def test_launch_restores_the_last_state(profile, qapp, tmp_path, collapsed):
    seed(profile, collapsed)
    window = boot(qapp, tmp_path)
    try:
        assert window.navigation_sidebar.is_collapsed() is collapsed
        assert window.navigation_sidebar.isVisible()
        assert window.left_rail.isVisible()
        assert window.side_toggle.isChecked() is collapsed
    finally:
        shutdown(window, qapp)


def test_toggle_writes_through_immediately_and_survives_relaunch(
        profile, qapp, tmp_path):
    """点一次按钮就要落盘，重启后回到同一种状态（崩溃/强杀也不丢）。"""
    seed(profile, False)
    window = boot(qapp, tmp_path)
    try:
        window.side_toggle.click()
        qapp.processEvents()
        assert window.navigation_sidebar.is_collapsed() is True
        assert window.navigation_sidebar.isVisible()
        assert window.left_rail.isVisible()
        assert window.side_toggle.isChecked() is True
        # 不等待事件循环空闲：切换本身就是写入点。
        assert saved(profile) is True
    finally:
        shutdown(window, qapp)

    window = boot(qapp, tmp_path)
    try:
        assert window.navigation_sidebar.is_collapsed() is True
        window.side_toggle.click()
        qapp.processEvents()
        assert window.navigation_sidebar.is_collapsed() is False
        assert saved(profile) is False
    finally:
        shutdown(window, qapp)

    window = boot(qapp, tmp_path)
    try:
        assert window.navigation_sidebar.is_collapsed() is False
    finally:
        shutdown(window, qapp)


def test_resume_without_a_session_opens_but_never_closes_the_navigation(
        profile, qapp, tmp_path):
    """/resume 无参数只负责「打开」，侧栏本来就开着时不许把它收起来。"""
    seed(profile, False)
    window = boot(qapp, tmp_path)
    try:
        window.conversation_view._resume_from_command("")
        qapp.processEvents()
        assert window.navigation_sidebar.is_collapsed() is False
        assert saved(profile) is False
    finally:
        shutdown(window, qapp)

    seed(profile, True)
    window = boot(qapp, tmp_path)
    try:
        window.conversation_view._resume_from_command("")
        qapp.processEvents()
        assert window.navigation_sidebar.is_collapsed() is False
    finally:
        shutdown(window, qapp)
