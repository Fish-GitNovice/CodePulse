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

import importlib.util
import logging
import os
from pathlib import Path
import sys
import threading
import time

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication


APP_USER_MODEL_ID = "CodePulse.Desktop"
_APP_ID_REGISTRY_KEY = rf"Software\Classes\AppUserModelId\{APP_USER_MODEL_ID}"
_NATIVE_HICONS: dict[tuple[str, int, int, int, int], tuple[int, int]] = {}


def _app_icon_path() -> Path | None:
    from codepulse.desktop import ASSETS

    ico = ASSETS / "codepulse.ico"
    return ico if ico.is_file() else None


def _register_windows_app_user_model() -> None:
    """在 HKCU 为独立 AppUserModelID 登记名称与图标，避免任务栏回退到 pythonw 空图标。"""
    if os.name != "nt":
        return
    ico = _app_icon_path()
    if ico is None:
        return
    try:
        import winreg

        values = {
            "DisplayName": "CodePulse",
            "IconUri": str(ico),
        }
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            _APP_ID_REGISTRY_KEY,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            for name, value in values.items():
                try:
                    current = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    current = None
                if current != (value, winreg.REG_SZ):
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    except OSError:
        pass


def configure_windows_app_id() -> None:
    """为 Windows 任务栏/Alt+Tab 声明独立 AppUserModelID，避免被归入 pythonw 默认图标。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001
        pass
    _register_windows_app_user_model()


def _load_native_hicons(ico: Path) -> tuple[int, int]:
    """按系统大/小图标尺寸直接加载 .ico 原生 HICON，并缓存在进程生命周期内。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    cx_big = max(32, int(user32.GetSystemMetrics(11) or 32))
    cy_big = max(32, int(user32.GetSystemMetrics(12) or 32))
    cx_small = max(16, int(user32.GetSystemMetrics(49) or 16))
    cy_small = max(16, int(user32.GetSystemMetrics(50) or 16))
    key = (str(ico), cx_big, cy_big, cx_small, cy_small)
    cached = _NATIVE_HICONS.get(key)
    if cached is not None:
        return cached

    load_image = user32.LoadImageW
    load_image.argtypes = (
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    load_image.restype = wintypes.HANDLE
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    hbig = int(load_image(None, str(ico), IMAGE_ICON, cx_big, cy_big, LR_LOADFROMFILE) or 0)
    hsmall = int(load_image(None, str(ico), IMAGE_ICON, cx_small, cy_small, LR_LOADFROMFILE) or 0)
    if hbig or hsmall:
        _NATIVE_HICONS[key] = (hbig, hsmall)
    return hbig, hsmall


def _relaunch_command() -> str | None:
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        return f'"{executable}"' if executable.is_file() else None
    from codepulse.desktop import PROJECT_ROOT

    launcher = PROJECT_ROOT / "scripts" / "launch_desktop.py"
    if not launcher.is_file():
        return None
    executable = Path(sys.executable)
    if executable.name.casefold() == "python.exe":
        windowless = executable.with_name("pythonw.exe")
        if windowless.is_file():
            executable = windowless
    if not executable.is_file():
        return None
    return f'"{executable}" "{launcher}"'


def apply_windows_window_icon(window) -> None:
    """在原生 HWND 就绪后补齐 WM_SETICON、窗口类 GCLP_HICON 与任务栏属性存储。"""
    if os.name != "nt" or window is None:
        return
    internal = getattr(window, "internalWinId", None)
    hwnd = int(internal()) if callable(internal) else 0
    if not hwnd or getattr(window, "_codepulse_native_icon_hwnd", None) == hwnd:
        return
    ico = _app_icon_path()
    if ico is None:
        return
    try:
        import ctypes
        from ctypes import wintypes

        hbig, hsmall = _load_native_hicons(ico)
        user32 = ctypes.windll.user32
        send_message = user32.SendMessageW
        send_message.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        send_message.restype = ctypes.c_ssize_t
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        if hbig:
            send_message(hwnd, WM_SETICON, ICON_BIG, hbig)
        if hsmall or hbig:
            send_message(hwnd, WM_SETICON, ICON_SMALL, hsmall or hbig)

        # Qt 的窗口类默认带着 IDI_APPLICATION（系统空白窗图标）；任务栏首次抓取或
        # 主线程繁忙超时会直接回落到 GCLP_HICON，这里一并替换成 CodePulse 图标。
        set_class_long = getattr(user32, "SetClassLongPtrW", None) or user32.SetClassLongW
        set_class_long.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_void_p)
        set_class_long.restype = ctypes.c_void_p
        GCLP_HICON = -14
        GCLP_HICONSM = -34
        if hbig:
            set_class_long(hwnd, GCLP_HICON, ctypes.c_void_p(hbig))
        if hsmall or hbig:
            set_class_long(hwnd, GCLP_HICONSM, ctypes.c_void_p(hsmall or hbig))
    except Exception:  # noqa: BLE001
        pass

    # InSendMessage() != 0 means we are currently inside an input-synchronous
    # Win32 message; making an out-of-process COM call (SHGetPropertyStoreForWindow)
    # here triggers RPC_E_CANTCALLOUT_ININPUTSYNCCALL (0x8001010d). Defer to next tick.
    try:
        import ctypes as _ct

        if _ct.windll.user32.InSendMessage():
            from PySide6.QtCore import QTimer
            from shiboken6 import isValid

            if isValid(window) and not getattr(window, "_codepulse_native_icon_deferred", False):
                window._codepulse_native_icon_deferred = True
                QTimer.singleShot(0, window, lambda: apply_windows_window_icon(window))
            return
    except Exception:  # noqa: BLE001
        pass

    try:
        import pythoncom
        from win32com.propsys import propsys, pscon

        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        store.SetValue(
            pscon.PKEY_AppUserModel_ID,
            propsys.PROPVARIANTType(APP_USER_MODEL_ID, pythoncom.VT_LPWSTR),
        )
        store.SetValue(
            pscon.PKEY_AppUserModel_RelaunchIconResource,
            propsys.PROPVARIANTType(f"{ico},0", pythoncom.VT_LPWSTR),
        )
        store.SetValue(
            pscon.PKEY_AppUserModel_RelaunchDisplayNameResource,
            propsys.PROPVARIANTType("CodePulse", pythoncom.VT_LPWSTR),
        )
        relaunch = _relaunch_command()
        if relaunch:
            store.SetValue(
                pscon.PKEY_AppUserModel_RelaunchCommand,
                propsys.PROPVARIANTType(relaunch, pythoncom.VT_LPWSTR),
            )
        store.Commit()
    except Exception:  # noqa: BLE001
        pass
    window._codepulse_native_icon_hwnd = hwnd


def load_app_icon() -> QIcon:
    """加载多尺寸应用图标（16–256px），供任务栏、Alt+Tab 与窗口标题栏使用。"""
    from PySide6.QtGui import QGuiApplication

    if QGuiApplication.instance() is None:
        return QIcon()
    ico = _app_icon_path()
    if ico is not None:
        icon = QIcon(str(ico))
        if not icon.isNull():
            return icon
    return QIcon()


def apply_app_icon(app: QApplication | None, window=None) -> QIcon:
    """把 CodePulse 应用图标统一挂到 QApplication 与具体顶层窗口。"""
    icon = load_app_icon()
    if icon.isNull():
        return icon
    if app is not None and hasattr(app, "setWindowIcon"):
        app.setWindowIcon(icon)
    if window is not None:
        window.setWindowIcon(icon)
        apply_windows_window_icon(window)
    return icon


def _release_background_tasks() -> None:
    """退出前把**所有会话**的后台任务一起收掉。

    `closeEvent` 里的面板只清当前会话；`app.quit()` 等路径不走窗口关闭。
    这里再兜一次，只按注册表全量清理，不碰 Qt 对象。
    """
    try:
        from codepulse.background import background_hub

        background_hub().kill_all()
    except Exception:  # noqa: BLE001 - 退出路径不许再抛
        pass


def _has_sandbox_read_acl(path: Path) -> bool:
    """Return True if *path* grants RX access to Users, Everyone, or ALL APPLICATION PACKAGES."""
    if os.name != "nt" or not path.exists():
        return True
    try:
        import ctypes
        import ctypes.wintypes as wt

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = (wt.HLOCAL,)
        kernel32.LocalFree.restype = wt.HLOCAL
        advapi32.GetNamedSecurityInfoW.argtypes = (
            wt.LPCWSTR,
            wt.DWORD,
            wt.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        )
        advapi32.GetNamedSecurityInfoW.restype = wt.DWORD
        p_dacl = ctypes.c_void_p()
        p_sd = ctypes.c_void_p()
        # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=4
        rc = advapi32.GetNamedSecurityInfoW(
            str(path), 1, 4, None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd),
        )
        if rc != 0 or not p_dacl.value:
            return True
        try:
            class _AclSizeInfo(ctypes.Structure):
                _fields_ = [("AceCount", wt.DWORD), ("AclBytesInUse", wt.DWORD), ("AclBytesFree", wt.DWORD)]

            class _AceHeader(ctypes.Structure):
                _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wt.WORD)]

            class _AllowedAce(ctypes.Structure):
                _fields_ = [("Header", _AceHeader), ("Mask", wt.DWORD), ("SidStart", wt.DWORD)]

            advapi32.GetAclInformation.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, wt.DWORD)
            advapi32.GetAclInformation.restype = wt.BOOL
            advapi32.GetAce.argtypes = (ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p))
            advapi32.GetAce.restype = wt.BOOL
            advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
            advapi32.ConvertSidToStringSidW.restype = wt.BOOL

            info = _AclSizeInfo()
            if not advapi32.GetAclInformation(p_dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
                return True
            sandbox_sids = {"S-1-5-32-545", "S-1-1-0", "S-1-15-2-1"}
            rx_mask = 0x1 | 0x20  # FILE_READ_DATA | FILE_EXECUTE
            generic_rx = 0x80000000 | 0x20000000  # GENERIC_READ | GENERIC_EXECUTE
            generic_all = 0x10000000
            for idx in range(info.AceCount):
                p_ace = ctypes.c_void_p()
                if not advapi32.GetAce(p_dacl, idx, ctypes.byref(p_ace)):
                    continue
                hdr = _AceHeader.from_address(p_ace.value)
                if hdr.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                    continue
                ace = _AllowedAce.from_address(p_ace.value)
                sid_ptr = ctypes.c_void_p(p_ace.value + _AllowedAce.SidStart.offset)
                str_sid_ptr = ctypes.c_void_p()
                if advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid_ptr)) and str_sid_ptr.value:
                    sid_text = ctypes.wstring_at(str_sid_ptr.value)
                    kernel32.LocalFree(str_sid_ptr.value)
                    if sid_text in sandbox_sids:
                        mask = ace.Mask
                        if ((mask & rx_mask) == rx_mask
                                or (mask & generic_rx) == generic_rx
                                or bool(mask & generic_all)):
                            return True
            return False
        finally:
            if p_sd.value:
                kernel32.LocalFree(p_sd.value)
    except Exception:  # noqa: BLE001 - diagnostic check must never block startup
        return True


def configure_windows_webengine_stability() -> str | None:
    """Disable ANGLE D3D11 2D canvas acceleration on Windows to prevent in-process GPU crashes.

    PySide6-WebEngine 6.12 on Windows runs Chromium's GPU/ANGLE D3D11 thread inside
    the host pythonw.exe process. Sustained 60 FPS Canvas 2D workloads (e.g. HTML5 games
    with shadows/particles/gradients) trigger a null-pointer Access Violation (0xC0000005)
    at Qt6WebEngineCore.dll + 0xd23c83 (rx::StateManager11::syncPrimitiveTopology), killing
    the entire desktop app. Disabling 2D canvas acceleration keeps WebGL and compositor
    acceleration intact while preventing the crash. Set CODEPULSE_WEBENGINE_ACCEL_2D_CANVAS=1
    to opt out.
    """
    if os.name != "nt":
        return None
    opt_out = os.environ.get("CODEPULSE_WEBENGINE_ACCEL_2D_CANVAS", "").strip().lower()
    if opt_out in {"1", "true", "yes", "on"}:
        return None
    existing = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").strip()
    tokens = existing.split()
    if "--disable-accelerated-2d-canvas" in tokens or "--enable-accelerated-2d-canvas" in tokens:
        return None
    flag = "--disable-accelerated-2d-canvas"
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = f"{existing} {flag}".strip()
    return flag


def configure_windows_webengine_sandbox() -> str | None:
    """Disable Chromium's renderer sandbox when PySide6 DLLs lack sandbox RX ACLs on Windows."""
    if os.name != "nt":
        return None
    if "QTWEBENGINE_DISABLE_SANDBOX" in os.environ:
        return None
    if "--no-sandbox" in os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", ""):
        return None
    spec = importlib.util.find_spec("PySide6")
    if spec is None or not spec.origin:
        return None
    pyside_dir = Path(spec.origin).parent
    for name in ("QtWebEngineProcess.exe", "Qt6WebEngineCore.dll"):
        target = pyside_dir / name
        if target.is_file() and not _has_sandbox_read_acl(target):
            os.environ["QTWEBENGINE_DISABLE_SANDBOX"] = "1"
            return str(target)
    return None


def _report_job_status() -> None:
    """日志就绪后补报 Job Object 的降级情况（绑定发生在配置日志之前）。"""
    try:
        from codepulse.desktop.shell.desktop_process_job import job_status

        status = job_status()
    except Exception:  # noqa: BLE001 - 诊断信息不许影响启动
        return
    logger = logging.getLogger(__name__)
    if status.get("platform") != "nt":
        return
    if not status.get("bound"):
        logger.warning("进程未加入作业对象，强杀后子进程只能靠启动对账回收：%s",
                       status.get("error") or "未知原因")
    elif status.get("nested"):
        logger.warning(
            "当前进程已在宿主作业对象内，常驻服务可能无法脱离；关闭窗口后定时任务可能暂停"
            "（可在设置里启用自动化登录自启动）"
        )


def _reconcile_background_orphans() -> None:
    """启动对账：回收上次运行遗留的后台子进程。

    上次如果是崩溃 / 被强杀结束的，内存登记表随进程消失了，Job Object 也可能
    因为绑定失败或 breakaway 没兜住。磁盘上的 pid 记录是最后一层线索。任何
    失败都只记日志——对账不能成为启动的新故障点。
    """
    logger = logging.getLogger(__name__)
    try:
        from codepulse.background_registry import reconcile

        killed = reconcile()
    except Exception:  # noqa: BLE001 - 启动路径不许因对账失败而中断
        # 用 warning 而不是 debug：这条线失效时用户只会看到"孤儿又回来了"，
        # 没有任何线索可查，等于白做。
        logger.warning("启动对账失败，遗留后台进程未能回收", exc_info=True)
        return
    if killed:
        logger.info("启动对账：回收了 %d 个遗留后台进程", killed)


def _start_orphan_reconcile() -> None:
    """把对账丢到后台线程。

    两个约束一起决定它必须晚、而且必须异步：

    * **晚**：``run/`` 目录跟着 ``CODEPULSE_HOME`` 走，账号目录定档之前读的是
      游客目录，登录状态下崩溃留下的记录根本看不到。
    * **异步**：对账会 ``taskkill``，遗留多时能耗掉整个预算（3 s）。它是兜底，
      不该排在启动卡的临界路径上——用户最初抱怨的就是"双击之后很久没反应"。
    """
    threading.Thread(target=_reconcile_background_orphans, daemon=True,
                     name="bg-orphan-reconcile").start()

def main() -> None:
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme import desktop_theme as theme

    configure_windows_app_id()
    # 必须早于任何子进程：主进程崩溃 / 被任务管理器强杀时，Windows 内核按
    # KILL_ON_JOB_CLOSE 回收整棵树，不需要 Python 侧再有机会执行。
    from codepulse.desktop.shell.desktop_process_job import bind_process_job

    bind_process_job()
    typography.configure_high_dpi()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("CodePulse")
    app.setStyle("Fusion")

    from codepulse.desktop.shell.desktop_instance import SingleInstance, activate_existing_window, notify_already_running

    instance = SingleInstance()
    if not instance.acquire():
        if activate_existing_window():
            notify_already_running()
            return
        # 上一实例可能仍在 closeEvent/收尾释放锁，或正在启动建窗；短暂等待后再判定。
        deadline = time.monotonic() + 3.0
        acquired = False
        while time.monotonic() < deadline:
            time.sleep(0.15)
            if instance.acquire():
                acquired = True
                break
            if activate_existing_window():
                notify_already_running()
                return
        if not acquired:
            notify_already_running()
            return
    apply_app_icon(app)
    # 后台任务先于单实例锁释放：锁本身在最外层 try/finally（app.exec() 与
    # aboutToQuit 全部跑完之后）才释放，避免旧进程尚未收尾就允许新实例启动。
    app.aboutToQuit.connect(_release_background_tasks)

    # 启动卡决定「双击之后有没有反应」，所以它上屏之前只做两件事：单实例守卫、
    # 主题定档。日志配置、界面层导入（≈2 s）、主窗口构造（≈5~10 s）
    # 全部推到启动卡上屏之后。
    from codepulse import userdirs
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings
    # 轻量入口：desktop_panels 的 `committed_theme` 只是两行读取，但导入它要 0.3 s，
    # 而这一步正处在启动卡上屏的临界路径上（实现在 desktop_theme_prefs，只有一份）。
    from codepulse.desktop.theme.desktop_theme_prefs import committed_theme

    try:
        app_settings = open_desktop_settings()
        startup_theme = committed_theme(app_settings)
    except (OSError, RuntimeError):
        app_settings = None
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)

    # Start the independent renderer before importing the full UI. Importing
    # desktop_glass and warming Chromium can block this event loop for seconds.
    from codepulse.desktop.shell import desktop_visual_shell as visual_shell
    from codepulse.desktop.shell.desktop_splash import SplashScreen

    startup_splash = None
    try:
        candidate = visual_shell.create_startup_shell(app_settings)
    except (OSError, RuntimeError):
        candidate = None
    # 只构造一次：旧实现先建一个再删掉、重建一个，白白多付一次底板/线框预计算。
    if isinstance(candidate, SplashScreen):
        candidate.enable_isolated_renderer()
        candidate.show()
        candidate.bump(0.15)
        app.processEvents()
        startup_splash = candidate
    elif candidate is not None:
        candidate.show()
        app.processEvents()
        startup_splash = candidate

    from codepulse.desktop.shell.desktop_logging import configure_desktop_logging

    configure_desktop_logging(userdirs.path("logs"), capture_qt=True, enable_faulthandler=True)

    # 移除登录账号功能后，一次性把旧账号目录（users/*/config.yaml）里的 MCP 服务合并回全局配置。
    try:
        from codepulse.config import migrate_legacy_account_mcp_servers

        migrated_mcp = migrate_legacy_account_mcp_servers()
        if migrated_mcp:
            logging.getLogger(__name__).info(
                "已从旧账号配置迁移 %d 个 MCP 服务到全局配置：%s",
                len(migrated_mcp),
                ", ".join(migrated_mcp),
            )
    except Exception:
        logging.getLogger(__name__).debug("旧账号 MCP 自动迁移失败", exc_info=True)

    # 同样一次性把旧账号目录（users/*/chats 与 users/*/desktop.ini）里的历史对话、空间与活动顺序合并回全局目录。
    try:
        from codepulse.desktop.settings.desktop_settings import migrate_legacy_account_conversations

        migrated_conv = migrate_legacy_account_conversations()
        if migrated_conv.migrated_any:
            logging.getLogger(__name__).info(
                "已从旧账号目录迁移 %d 条默认工作区对话、%d 个工作区、%d 个工作区文件、"
                "%d 份会话路径重写、%d 条活动记录与 %d 条置顶标记",
                len(migrated_conv.sessions),
                len(migrated_conv.projects),
                migrated_conv.workspace_files,
                migrated_conv.rewritten_sessions,
                migrated_conv.activities,
                migrated_conv.pins,
            )
    except Exception:
        logging.getLogger(__name__).debug("旧账号历史对话自动迁移失败", exc_info=True)

    # 绑定发生在日志就绪之前，嵌套告警只能在现在补报。嵌套 job 下
    # CREATE_BREAKAWAY_FROM_JOB 不保证生效（宿主先把进程放进 job 时，子进程
    # 仍留在本 job 里），自动化后台服务因此可能随窗口关闭而停止——定时任务在
    # 应用关着的时候不会跑。这条 warning 让降级可见，而不是悄悄发生。
    _report_job_status()
    # WebEngine 沙箱 ACL 校验与 Windows ANGLE D3D11 稳定性防护放在启动卡上屏之后、
    # 首次导入 QtWebEngine（desktop_main）之前执行，确保 Chromium 能读到最终的环境变量。
    webengine_stability_flag = configure_windows_webengine_stability()
    if webengine_stability_flag is not None:
        logging.getLogger(__name__).info(
            "已启用 Windows WebEngine 稳定性防护参数：%s（避免进程内 ANGLE D3D11 2D 画布闪退）。",
            webengine_stability_flag,
        )
    webengine_sandbox_fallback = configure_windows_webengine_sandbox()
    if webengine_sandbox_fallback is not None:
        logging.getLogger(__name__).warning(
            "PySide6 二进制缺少 Users/ALL APPLICATION PACKAGES 读取执行权限（%s），"
            "已自动设置 QTWEBENGINE_DISABLE_SANDBOX=1 以防止右侧预览渲染进程 0xC0000135 崩溃。",
            webengine_sandbox_fallback,
        )

    # 启动卡已上屏：现在在后台对账上一实例崩溃留下的孤儿，不阻塞启动卡显示。
    _start_orphan_reconcile()

    from codepulse.desktop.desktop_glass import main as desktop_main

    try:
        if startup_splash is not None:
            desktop_main(startup_splash=startup_splash)
        else:
            desktop_main()
    finally:
        instance.release()


def _apply_theme(app, theme) -> None:
    """按已提交的设置先定一次档位，只用于启动画面。"""
    from codepulse.desktop.theme.desktop_theme_prefs import committed_theme
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings

    try:
        startup_theme = committed_theme(open_desktop_settings())
    except (OSError, RuntimeError):
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)
