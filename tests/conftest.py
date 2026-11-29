"""测试会话级的全局隔离。

只放"必须对整套测试生效"的东西；单文件内的夹具仍留在各自文件里。
"""

import os

import pytest

# QtWebEngine 在拿不到 GPU 的会话里（offscreen、CI、沙箱终端）建不出 GLES3 共享
# 上下文，页面加载直接以 `loadFinished(False)` 收场，浏览器用例全红。Chromium 的
# 原始报错是：
#   ContextResult::kFatalFailure: Failed to create shared context for virtualization
# 关掉 GPU 交给 SwiftShader 软件光栅化就能正常渲染（慢一点，不影响任何断言）。
#
# 三个约束：
#   1. 必须在任何 `PySide6.QtWebEngine*` 导入之前生效——Chromium 只读一次启动参数。
#      conftest 一定先于测试模块导入，而 pytest 自身不碰 QtWebEngine，所以放这里够早。
#   2. 只放测试侧，不动应用：真实桌面上 GPU 可用，强行禁用只会拖慢页面渲染。
#   3. 用 setdefault，外部已显式配置时尊重外部（例如想跑 GPU 对照）。
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox")

# 账号库的 scrypt 参数降档（生产默认 n=2^17，约 134 MiB / 次验证）：整套
# 账号相关用例会构造几十个 AccountDirectory、跑几百次哈希，全量套件会被
# 这一项拖慢到分钟级。安全默认值在源码里写死，这里只影响测试进程；必须
# 在 codepulse.account.web_accounts 被导入前生效（conftest 先于测试模块）。
os.environ.setdefault("CODEPULSE_SCRYPT_N", "16384")


@pytest.fixture(autouse=True)
def _isolate_application_typography():
    """Font scale is process-wide, just like Qt's palette and application font."""
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.theme import desktop_typography as typography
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
def _isolate_codepulse_home(monkeypatch, tmp_path_factory):
    """Keep every user-level state file out of the real ``~/.codepulse``.

    Permission defaults, hook/config trust stores and the global model config
    all live in the user directory.  A test that forgets to pass ``user_dir``
    must not read or overwrite the developer's real files.
    """
    root = tmp_path_factory.mktemp("codepulse-home")
    monkeypatch.setenv("CODEPULSE_HOME", str(root))
    # Automation has an independent home and may resume on window creation.
    # Never attach test windows to the developer's scheduler or task database.
    monkeypatch.setenv("CODEPULSE_AUTOMATION_HOME", str(root / "automation"))
    # Trust stores are resolved at import time.  Point the module constants at
    # the isolated tree as well, so a test that omits ``trust_path`` cannot
    # read or write the developer's real files.
    from codepulse.hook import trust as hook_trust
    from codepulse.mcp import trust as mcp_trust
    from codepulse.skills import trust as skill_trust
    monkeypatch.setattr(hook_trust, "DEFAULT_TRUST_PATH", root / "hook_trust.yaml")
    monkeypatch.setattr(mcp_trust, "DEFAULT_TRUST_PATH", root / "mcp_trust.yaml")
    # 项目级 Skill 的信任库同样落在用户目录（见 skills/trust.py）：不指走的话
    # 某个用例确认过的 Skill 会写进开发者的真实 ~/.codepulse/skill_trust.yaml。
    monkeypatch.setattr(skill_trust, "DEFAULT_TRUST_PATH", root / "skill_trust.yaml")
    # tui.app snapshots the MCP trust path at import time; only patch it when
    # that module was actually imported, so this fixture stays cheap.
    import sys
    tui_app = sys.modules.get("codepulse.tui.app")
    if tui_app is not None:
        monkeypatch.setattr(tui_app, "MCP_TRUST_PATH", root / "mcp_trust.yaml")
    return root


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

    from codepulse.desktop import desktop_glass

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


@pytest.fixture(autouse=True)
def _isolate_theme_dark():
    """主题明暗状态是模块级全局变量（desktop_theme._dark），用例之间必须还原，
    否则切过暗色主题的用例会把后续全部默认浅色断言染红。"""
    import sys

    mod = sys.modules.get("codepulse.desktop.theme.desktop_theme")
    before = getattr(mod, "_dark", False) if mod is not None else False
    if mod is not None:
        mod._dark = False
    yield
    mod = sys.modules.get("codepulse.desktop.theme.desktop_theme")
    if mod is not None:
        mod._dark = before


def pytest_collection_modifyitems(items):
    """自动为使用桌面 Qt 窗口/控件夹具的用例打上 ``desktop`` 标记，
    方便日常用 ``pytest -m "not desktop"`` 跑秒级逻辑快回归，同时保持默认全量行为不变。"""
    desktop_fixtures = {"window", "qtbot", "qapp", "desktop_window"}
    desktop_mark = pytest.mark.desktop
    for item in items:
        fixturenames = set(getattr(item, "fixturenames", ()))
        if (fixturenames & desktop_fixtures) or "desktop" in item.nodeid.lower():
            item.add_marker(desktop_mark)
