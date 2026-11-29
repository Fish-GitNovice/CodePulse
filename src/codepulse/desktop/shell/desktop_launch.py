"""桌面启动入口：单实例守卫 → 账号目录 → 导入界面层。

顺序不是随便排的：

* **守卫要早于任何窗口**。否则第二次双击会先开一扇窗，再自己退出——
  用户看到的是"多了个窗口就没动静"。
* **目录要早于 `desktop_glass` 的导入**。`hook/trust`、`mcp/trust`、
  `permission/trust`、`skills/trust` 都在**导入时**就把 `userdirs.path(...)`
  算成了模块常量；等界面层 import 完再切 `CODEPULSE_HOME`，这些信任库仍然
  指向根目录，账号隔离在那里就是空的（而且会把一个账号的信任决定留给下一个
  账号）。所以这里只 import 账号层，目录切好之后才 import 真正的界面。
  （运行期登录/退出走的也是同一套目录切换，见 `account.activate` 里的
  `refresh_default_paths`。）

**登录不是进客户端的门槛。** 没有账号照样进得去，数据落在根目录；侧栏账号
面板里点「登录」再把这些数据归到账号名下。只有"这次跑在哪个目录"必须提前
定下来。
"""

from __future__ import annotations

import os
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication


APP_USER_MODEL_ID = "CodePulse.Desktop"


def configure_windows_app_id() -> None:
    """为 Windows 任务栏/Alt+Tab 声明独立 AppUserModelID，避免被归入 pythonw 默认图标。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001
        pass


def load_app_icon() -> QIcon:
    """加载多尺寸应用图标（16–256px），供任务栏、Alt+Tab 与窗口标题栏使用。"""
    from codepulse.desktop import ASSETS

    ico = ASSETS / "codepulse.ico"
    if ico.exists():
        icon = QIcon(str(ico))
        if not icon.isNull():
            return icon
    return QIcon()


def apply_app_icon(app: QApplication | None, window=None) -> QIcon:
    """把 CodePulse 应用图标统一挂到 QApplication 与具体顶层窗口。"""
    icon = load_app_icon()
    if icon.isNull():
        return icon
    if app is not None:
        app.setWindowIcon(icon)
    if window is not None:
        window.setWindowIcon(icon)
    return icon


def startup_account(accounts):
    """定下这次启动跑在哪个身份下：有会话切账号目录，没有就以游客身份留在根目录。

    游客身份不是"半残"：根目录本来就是账号层存在之前的那套用户态目录，模型
    配置、会话、权限全都在这里，只是没有账号去认领它们。
    """
    from codepulse.account import activate, deactivate, seed_guest_config

    account = accounts.current()
    if account is None:
        # 上一次登录把根目录的数据搬进了账号目录，config.yaml 也跟着走了；
        # 回收一份回来，否则游客一进来就是「配置错误」。
        deactivate(accounts.root)
        seed_guest_config(accounts.root)
        return None
    activate(account, root=accounts.root)
    return account


def main() -> None:
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme import desktop_theme as theme

    configure_windows_app_id()
    typography.configure_high_dpi()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("CodePulse")
    app.setStyle("Fusion")
    apply_app_icon(app)

    from codepulse.desktop.shell.desktop_instance import SingleInstance, activate_existing_window, notify_already_running

    instance = SingleInstance()
    if not instance.acquire():
        activate_existing_window()
        notify_already_running()
        return
    app.aboutToQuit.connect(instance.release)

    from codepulse.account import AccountStore

    accounts = AccountStore()
    app.aboutToQuit.connect(accounts.close)
    from codepulse.desktop.shell.desktop_logging import configure_desktop_logging

    configure_desktop_logging(accounts.root / "logs", capture_qt=True)
    # Start the independent renderer before importing the full UI. Importing
    # desktop_glass and warming Chromium can block this event loop for seconds.
    from codepulse.desktop.shell.desktop_boot_animation import create_boot_splash
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings
    from codepulse.desktop.shell.desktop_startup_process import IndependentWallpaperReveal

    startup_splash = None
    try:
        candidate = create_boot_splash(open_desktop_settings())
    except (OSError, RuntimeError):
        candidate = None
    if isinstance(candidate, IndependentWallpaperReveal):
        startup_splash = candidate
        startup_splash.show()
        app.processEvents()
    elif candidate is not None:
        candidate.deleteLater()
    startup_account(accounts)
    # 目录定下来之后再读主题：启动画面和客户端要用同一档位。
    _apply_theme(app, theme)

    from codepulse.desktop.desktop_glass import main as desktop_main

    if startup_splash is not None:
        desktop_main(account_store=accounts, startup_splash=startup_splash)
    else:
        desktop_main(account_store=accounts)


def _apply_theme(app, theme) -> None:
    """按已提交的设置先定一次档位，只用于启动画面。"""
    from codepulse.desktop.shell.desktop_panels import committed_theme
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings

    try:
        startup_theme = committed_theme(open_desktop_settings())
    except (OSError, RuntimeError):
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)
