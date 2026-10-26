"""测试会话级的全局隔离。

只放"必须对整套测试生效"的东西；单文件内的夹具仍留在各自文件里。
"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_application_typography():
    """Font scale is process-wide, just like Qt's palette and application font."""
    from PySide6.QtWidgets import QApplication
    from codepulse import desktop_typography as typography
    app_before = QApplication.instance()
    font_before = app_before.font() if app_before is not None else None

    def reset():
        app = QApplication.instance()
        controller = getattr(app, "_codepulse_typography", None)
        if controller is not None:
            controller.apply(typography.BODY_SIZE)
        else:
            typography.set_ui_font_size(typography.BODY_SIZE)

    reset()
    yield
    reset()
    app = QApplication.instance()
    if app is not None and font_before is not None:
        app.setFont(font_before)


@pytest.fixture(autouse=True)
def _isolate_permission_trust(monkeypatch, tmp_path):
    from codepulse.permission import trust
    monkeypatch.setattr(trust, "DEFAULT_TRUST_PATH", tmp_path / "permission-trust.yaml")


@pytest.fixture(autouse=True)
def _isolate_qsettings(tmp_path):
    """把桌面端设置重定向到临时目录，切断跨进程残留。

    桌面端用 `QSettings("CodePulse", "Desktop")` 记住窗口几何、背景图、最近项目、goal 等。
    Windows 上默认格式是注册表，于是这些值**跨进程留存**：某个用例构造 `SilverDesktopApp`
    时会把 `tmp_path` 写进真实的 `projects/paths`，下一次跑测试、甚至用户打开应用，
    侧栏里就冒出一堆 pytest 临时目录（已真实发生过——注册表里攒了 242 条全是测试目录）。

    关键：这里**不能**用 `QSettings.setDefaultFormat(IniFormat) + setPath` 来隔离——实测
    那套对这种「组织名/应用名」形式的构造不生效，`format()` 仍是 NativeFormat、落点仍是
    注册表。正确的做法是把 `SilverDesktopApp._make_settings` 这个工厂指到临时 ini 文件。
    用 `_pytest.monkeypatch` 的类而不是函数级 `monkeypatch` fixture，因为它要活整个会话。
    """
    from _pytest.monkeypatch import MonkeyPatch
    from PySide6.QtCore import QSettings

    from codepulse import desktop_glass

    # Reopening within a test keeps settings; unrelated test projects never
    # enter each other's now-global recent-conversation list.
    ini = tmp_path / "desktop.ini"

    def isolated():
        return QSettings(str(ini), QSettings.Format.IniFormat)

    mp = MonkeyPatch()
    mp.setattr(desktop_glass.SilverDesktopApp, "_make_settings", staticmethod(isolated))
    mp.setattr(desktop_glass.SilverDesktopApp, "_general_chat_project", staticmethod(lambda: tmp_path / "general-chats"))
    mp.setattr(desktop_glass.SilverDesktopApp, "_background_storage_dir", staticmethod(lambda: tmp_path / "desktop-backgrounds"))
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _isolate_session_cache(monkeypatch, tmp_path_factory):
    """把磁盘解析缓存重定向到测试目录，绝不碰用户级 ~/.codepulse/cache。

    每条用例一个独立缓存根：用例内多次读取共享它（这才测得到跨"进程"命中），
    用例之间互不可见，避免留下跨用例的脏数据。
    """
    root = tmp_path_factory.mktemp("session-cache")
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(root))
    return root


@pytest.fixture(autouse=True)
def _restore_session_client():
    """会话作用域是进程级的，用例之间必须还原。

    构造 `SilverDesktopApp` 会把作用域设成 desktop（真实进程里就是"这个进程是桌面端"），
    但同一个 pytest 进程后面还要跑终端用例；不还原的话，后面的用例会往
    `sessions/desktop/` 里写、再按终端路径去断言，失败原因极难定位。
    """
    from codepulse import sessions

    before = sessions.current_client()
    yield
    sessions.set_client(before)


@pytest.fixture(autouse=True)
def _no_leaked_worker_thread():
    """每个用例收尾时，不许留下 `codepulse-worker` 线程。

    桌面宿主在 `TurnRunner.worker_loop()` 里起一个常驻 proactor 循环线程，
    正常由 `closeEvent` 停掉。一旦某个用例忘了关，进程里就会攒下一堆活着的
    IOCP 循环——表现是"单文件跑没问题、多个文件连着跑偶发 access violation"。
    这条守卫把"泄漏"变成确定性失败，而不是随机崩溃。
    """
    import threading

    def worker_threads():
        return [t for t in threading.enumerate() if t.name == "codepulse-worker" and t.is_alive()]

    before = len(worker_threads())
    yield
    leaked = worker_threads()
    if len(leaked) > before:
        names = ", ".join(t.name for t in leaked)
        raise AssertionError(
            f"用例结束仍残留 {len(leaked) - before} 个 worker 线程（{names}）；"
            "窗口没关干净或 worker 循环没停。"
        )
