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

from datetime import datetime, timedelta, timezone
import importlib.metadata
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET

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


_WINDOWS_WEBENGINE_GPU_TIERS = (
    (),
    # D3D11on12 的 GPU 光栅化会把带圆角的裁剪蒙版（overflow:hidden / border-radius）
    # 左下角弧段退化成一条 45° 斜切弦（头像圆、胶囊徽标被「挡了一角」），
    # 关掉 GPU 光栅化改走 Skia 软件光栅即可消除，同时保留 GPU 合成与加速 2D Canvas。
    ("--use-angle=d3d11on12", "--disable-gpu-rasterization"),
    ("--disable-accelerated-2d-canvas",),
    ("--disable-gpu",),
)
_WINDOWS_WEBENGINE_GPU_TIER_LABELS = (
    "Tier 0 · 硬件加速 (D3D11)",
    "Tier 1 · 硬件加速 (D3D11on12)",
    "Tier 2 · 兼容模式 (软 2D Canvas)",
    "Tier 3 · 安全模式 (纯软件)",
)
_WINDOWS_WEBENGINE_GPU_WORKAROUND_FLAGS = _WINDOWS_WEBENGINE_GPU_TIERS[2]
_WINDOWS_WEBENGINE_SAFE_MODE_FLAGS = _WINDOWS_WEBENGINE_GPU_TIERS[3]
# Every counted crash is already strictly verified (EventID=1000 matching our
# PID + WebEngine/GPU DLL, or abnormal renderProcessTerminated), so step down
# on the first confirmed crash instead of forcing repeated host crashes.
_WEBENGINE_SAFE_MODE_CRASH_THRESHOLD = 1
# PySide6-WebEngine 6.12.x bundles Chromium 140 whose native Windows D3D11
# ANGLE path (rx::StateManager11 in Qt6WebEngineCore.dll) triggers 0xc0000005
# host-process crashes on AMD RDNA3/780M drivers, whereas disabling accelerated
# 2D Canvas drops shadowBlur-heavy games to ~25fps on CPU. Starting auto mode
# at Tier 1 (--use-angle=d3d11on12) routes ANGLE through D3D11on12 on D3D12,
# keeping full 60fps GPU-accelerated 2D Canvas and WebGL with automatic
# single-crash fallback to Tier 2 / Tier 3 if needed. D3D11on12 GPU
# rasterization itself mis-rasterizes rounded-corner clips on the same drivers
# (bottom-left arc collapses into a 45° chord), so Tier 1 also disables GPU
# rasterization and lets Skia raster tiles on CPU.
_CHROMIUM_140_STATE_MANAGER11_MILESTONES = frozenset({"140"})
_WEBENGINE_GPU_CLASS_REG_PATH = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
_WEBENGINE_GPU_CRASH_MODULE_PREFIXES = (
    "qt6webenginecore",
    "qt6quick",
    "libglesv2",
    "libegl",
    "d3d11",
    "d3d12",
    "dxgi",
    "amdxc",
    "amdxx",
    "aticfx",
    "nvwgf",
    "nvoglv",
    "igd",
    "igc",
    "vulkan-1",
)
_ACTIVE_WEBENGINE_GPU_TIER: int | None = None
_EXPLICIT_WEBENGINE_GPU_FLAGS = frozenset({
    "--disable-accelerated-2d-canvas",
    "--enable-accelerated-2d-canvas",
    "--disable-gpu-compositing",
    "--enable-gpu-compositing",
    "--disable-gpu",
    "--use-angle",
    "--use-gl",
    "--in-process-gpu",
})


def webengine_gpu_tier_for_flags(flags: tuple[str, ...]) -> int | None:
    """Return the fallback tier index matching *flags*, or None for custom overrides."""
    try:
        return _WINDOWS_WEBENGINE_GPU_TIERS.index(tuple(flags))
    except ValueError:
        return None


def webengine_gpu_state_path() -> Path:
    """Machine-scoped crash sentinel for Windows QtWebEngine GPU auto-fallback."""
    from codepulse import userdirs

    return userdirs.path("run") / "webengine_gpu_state.json"


def active_webengine_gpu_tier() -> int | None:
    """Return the GPU tier selected during startup, or None when overridden by env flags."""
    return _ACTIVE_WEBENGINE_GPU_TIER


def _windows_gpu_driver_signature() -> str:
    """Read display adapter driver versions from the Windows registry (~1 ms, no WMI/PowerShell)."""
    if os.name != "nt":
        return "none"
    try:
        import winreg
    except ImportError:
        return "none"
    found: set[str] = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WEBENGINE_GPU_CLASS_REG_PATH) as root:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, idx)
                    idx += 1
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub) as adapter:
                        ver, _ = winreg.QueryValueEx(adapter, "DriverVersion")
                        ver_str = str(ver or "").strip()
                        if ver_str:
                            found.add(ver_str)
                except OSError:
                    continue
    except OSError:
        return "unknown"
    return ",".join(sorted(found)) if found else "unknown"


def _current_webengine_version() -> str:
    parts = []
    for key, candidates in (
        ("PySide6", ("PySide6", "PySide6-Essentials", "PySide6_Essentials")),
        ("PySide6-WebEngine", ("PySide6-WebEngine", "PySide6_WebEngine")),
    ):
        found = "none"
        for pkg in candidates:
            try:
                found = importlib.metadata.version(pkg)
                break
            except importlib.metadata.PackageNotFoundError:
                continue
        parts.append(f"{key}=={found}")
    parts.append(f"GPU=={_windows_gpu_driver_signature()}")
    return ";".join(parts)


def _read_webengine_gpu_state(state_path: Path) -> dict:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_webengine_gpu_state(state_path: Path, state: dict) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        pass


def _is_webengine_gpu_module(module_name: str) -> bool:
    name = Path(str(module_name or "")).name.lower()
    if not name:
        return False
    return any(name.startswith(prefix) for prefix in _WEBENGINE_GPU_CRASH_MODULE_PREFIXES)


def _parse_event_pid(raw_pid: str) -> int | None:
    text = str(raw_pid or "").strip()
    if not text:
        return None
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text, 10)
    except ValueError:
        return None


def _parse_wevtutil_gpu_crash(xml_text: str, *, target_pid: int | None) -> dict | None:
    """Return crash details if any EventID=1000 record matches *target_pid* and a GPU/WebEngine module."""
    raw = str(xml_text or "").strip()
    if not raw:
        return None
    try:
        root = ET.fromstring(f"<Events>{raw}</Events>")
    except ET.ParseError:
        return None
    for event in root:
        if not event.tag.endswith("Event"):
            continue
        data: dict[str, str] = {}
        event_time = ""
        for elem in event.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "TimeCreated":
                event_time = elem.attrib.get("SystemTime", "")
            elif tag == "Data":
                name = elem.attrib.get("Name", "")
                if name:
                    data[name] = elem.text or ""
        module = data.get("ModuleName", "") or data.get("ModulePath", "")
        if not _is_webengine_gpu_module(module):
            continue
        if target_pid is not None:
            ev_pid = _parse_event_pid(data.get("ProcessId", ""))
            if ev_pid != target_pid:
                continue
        return {
            "module": Path(module).name,
            "exception": data.get("ExceptionCode", ""),
            "offset": data.get("FaultingOffset", ""),
            "time": event_time,
        }
    return None


def _check_windows_webengine_crash_event(*, pid: int | None, started_at_utc: str = "") -> dict | None:
    """Query Windows Application Event Log (EventID=1000) for a confirmed WebEngine/GPU crash."""
    if os.name != "nt" or not pid:
        return None
    time_filter = ""
    if started_at_utc:
        try:
            dt = datetime.fromisoformat(started_at_utc.replace("Z", "+00:00"))
            start_iso = (dt - timedelta(seconds=5)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            time_filter = f" and TimeCreated[@SystemTime>='{start_iso}']"
        except ValueError:
            time_filter = ""
    from codepulse.child_env import runtime_environment

    query = f"*[System[(EventID=1000){time_filter}]]"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["wevtutil", "qe", "Application", f"/q:{query}", "/f:xml", "/rd:true", "/c:15"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            creationflags=creationflags,
            env=runtime_environment(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_wevtutil_gpu_crash(proc.stdout, target_pid=int(pid))


def _default_webengine_gpu_tier(current_ver: str) -> int:
    """Return the safe baseline GPU tier for ``auto`` mode on *current_ver*.

    Known Chromium 140 builds (``PySide6-WebEngine==*.140``) default to Tier 1
    (``--use-angle=d3d11on12``) to avoid native D3D11 driver crashes while
    preserving full 60fps GPU-accelerated 2D Canvas and WebGL. Newer QtWebEngine
    milestones automatically return to Tier 0.
    """
    for part in str(current_ver or "").split(";"):
        if part.startswith("PySide6-WebEngine=="):
            we_ver = part.split("==", 1)[1].strip()
            segments = [seg for seg in we_ver.split(".") if seg]
            if len(segments) >= 4 and segments[3] in _CHROMIUM_140_STATE_MANAGER11_MILESTONES:
                return 1
            break
    return 0


def _state_tier(state: dict, max_tier: int, *, base_tier: int = 0) -> int:
    if "tier" in state:
        return max(base_tier, min(max_tier, int(state.get("tier") or 0)))
    unclean = max(0, int(state.get("unclean_exits") or 0))
    if bool(state.get("safe_mode")) or unclean >= _WEBENGINE_SAFE_MODE_CRASH_THRESHOLD:
        return max_tier
    return base_tier


def _pinned_tier_from_state(state: dict, max_tier: int) -> int | None:
    raw = state.get("pinned_tier")
    if raw is None or raw == "" or str(raw).lower() == "auto":
        return None
    try:
        return max(0, min(max_tier, int(raw)))
    except (TypeError, ValueError):
        return None


def _reconcile_previous_webengine_exit(
    state: dict,
    *,
    current_ver: str,
    crash_checker=None,
) -> tuple[dict, bool]:
    """Reconcile an in-progress sentinel so non-GPU force kills never downgrade hardware acceleration.

    Returns ``(updated_state, changed)``.
    """
    max_tier = len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1
    base_tier = _default_webengine_gpu_tier(current_ver)
    pinned = _pinned_tier_from_state(state, max_tier)
    if state.get("version") != current_ver:
        # Upgrading PySide6, QtWebEngine, or GPU drivers resets auto-fallback back to
        # the version's baseline tier, while preserving an explicit user-pinned tier.
        effective = pinned if pinned is not None else base_tier
        reset_state = {
            "version": current_ver,
            "tier": effective,
            "unclean_exits": 0,
            "renderer_crashes": 0,
            "in_progress": False,
            "safe_mode": effective >= max_tier,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if pinned is not None:
            reset_state["pinned_tier"] = pinned
        return reset_state, True
    if not state.get("in_progress"):
        if pinned is None and "tier" in state and int(state.get("tier") or 0) < base_tier:
            upgraded = dict(state)
            upgraded["tier"] = base_tier
            upgraded["safe_mode"] = base_tier >= max_tier
            upgraded["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            return upgraded, True
        return state, False

    tier = pinned if pinned is not None else _state_tier(state, max_tier, base_tier=base_tier)
    unclean = max(0, int(state.get("unclean_exits") or 0))
    renderer_crashes = max(0, int(state.get("renderer_crashes") or 0))
    prev_pid = _parse_event_pid(str(state.get("pid") or ""))
    started_at = str(state.get("started_at_utc") or "")

    crash_info = None
    if renderer_crashes > 0:
        crash_info = {
            "module": "renderProcessTerminated",
            "exception": f"count={renderer_crashes}",
            "offset": "",
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    else:
        checker = crash_checker if crash_checker is not None else _check_windows_webengine_crash_event
        crash_info = checker(pid=prev_pid, started_at_utc=started_at)

    updated = dict(state)
    updated["in_progress"] = False
    updated["renderer_crashes"] = 0
    updated["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if crash_info is None:
        # Force-kill, power cut, or unrelated crash — keep the current GPU tier intact.
        updated["tier"] = tier
        updated["unclean_exits"] = 0
        updated["safe_mode"] = tier >= max_tier
        return updated, True

    updated["last_crash"] = crash_info
    if pinned is not None:
        # Respect explicit user pin even if crashes occurred; keep diagnostic last_crash.
        updated["tier"] = pinned
        updated["unclean_exits"] = 0
        updated["safe_mode"] = pinned >= max_tier
        return updated, True

    prev_recorded_tier = max(0, min(max_tier, int(state.get("tier") or 0))) if "tier" in state else 0
    if prev_recorded_tier < base_tier:
        # Previous run crashed on a tier now known to be unsafe for this build:
        # promote straight to the baseline safe tier without burning an extra crash.
        updated["tier"] = base_tier
        updated["unclean_exits"] = 0
    else:
        unclean += 1
        if unclean >= _WEBENGINE_SAFE_MODE_CRASH_THRESHOLD and tier < max_tier:
            updated["tier"] = tier + 1
            updated["unclean_exits"] = 0
        else:
            updated["tier"] = tier
            updated["unclean_exits"] = unclean
    updated["safe_mode"] = updated["tier"] >= max_tier
    return updated, True


def _resolve_webengine_gpu_tier(state: dict, current_ver: str) -> int:
    max_tier = len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1
    base_tier = _default_webengine_gpu_tier(current_ver)
    pinned = _pinned_tier_from_state(state, max_tier)
    if pinned is not None:
        return pinned
    if state.get("version") != current_ver:
        return base_tier
    unclean = max(0, int(state.get("unclean_exits") or 0))
    if "tier" not in state:
        # Backward compatibility with older state files that only tracked safe_mode.
        if bool(state.get("safe_mode")) or unclean >= _WEBENGINE_SAFE_MODE_CRASH_THRESHOLD:
            return max_tier
        return base_tier
    tier = max(base_tier, min(max_tier, int(state.get("tier") or 0)))
    if unclean >= _WEBENGINE_SAFE_MODE_CRASH_THRESHOLD:
        tier = min(tier + 1, max_tier)
    return tier


def configure_windows_webengine_gpu_workaround(
    *,
    state_path: Path | None = None,
    version: str | None = None,
    crash_checker=None,
) -> tuple[str, ...]:
    """Select the QtWebEngine GPU backend on Windows with verified auto-fallback.

    In ``auto`` mode (default), escalates per ``PySide6 + WebEngine + GPU driver``
    version only after confirmed WebEngine/GPU crashes (``renderProcessTerminated``
    or EventID=1000 matching a WebEngine/GPU DLL), never from force-kills or
    unrelated exits:

    * Tier 0 (default): ``()`` — native hardware-accelerated D3D11 (Ganesh).
    * Tier 1: ``--use-angle=d3d11on12 --disable-gpu-rasterization`` — hardware-accelerated
      D3D11on12 backend with CPU tile rasterization (avoids rounded-clip artifacts).
    * Tier 2: ``--disable-accelerated-2d-canvas`` — software 2D Canvas while
      keeping GPU compositing (60fps) and WebGL hardware-accelerated.
    * Tier 3: ``--disable-gpu`` — full software safe mode.

    Upgrading PySide6, PySide6-WebEngine, or the GPU driver automatically resets
    ``auto`` mode back to Tier 0. Explicit user pins via Settings and explicit
    GPU/ANGLE overrides in ``QTWEBENGINE_CHROMIUM_FLAGS`` are always respected.
    """
    global _ACTIVE_WEBENGINE_GPU_TIER
    if os.name != "nt":
        _ACTIVE_WEBENGINE_GPU_TIER = None
        return ()
    tokens = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
    lowered = {tok.split("=", 1)[0].lower() for tok in tokens}
    if lowered & _EXPLICIT_WEBENGINE_GPU_FLAGS:
        _ACTIVE_WEBENGINE_GPU_TIER = None
        return ()
    path = state_path if state_path is not None else webengine_gpu_state_path()
    current_ver = version if version is not None else _current_webengine_version()
    state = _read_webengine_gpu_state(path)
    if state:
        state, changed = _reconcile_previous_webengine_exit(
            state, current_ver=current_ver, crash_checker=crash_checker,
        )
        if changed:
            _write_webengine_gpu_state(path, state)
    tier = _resolve_webengine_gpu_tier(state, current_ver)
    _ACTIVE_WEBENGINE_GPU_TIER = tier
    chosen = _WINDOWS_WEBENGINE_GPU_TIERS[tier]
    to_add = [
        flag for flag in chosen
        if flag.split("=", 1)[0].lower() not in lowered
    ]
    if not to_add:
        return ()
    tokens.extend(to_add)
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(tokens)
    return tuple(to_add)


def record_webengine_launch_start(
    *,
    state_path: Path | None = None,
    version: str | None = None,
    tier: int | None = None,
    safe_mode_active: bool = False,
) -> dict:
    """Mark the current GPU tier as active before WebEngine runs.

    Does not pre-increment ``unclean_exits``; only confirmed renderer crashes
    or EventID=1000 GPU/WebEngine faults count toward downgrading.
    """
    max_tier = len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1
    path = state_path if state_path is not None else webengine_gpu_state_path()
    current_ver = version if version is not None else _current_webengine_version()
    base_tier = _default_webengine_gpu_tier(current_ver)
    state = _read_webengine_gpu_state(path)
    pinned = _pinned_tier_from_state(state, max_tier)
    if state.get("version") != current_ver:
        prev_unclean = 0
        prev_tier = pinned if pinned is not None else base_tier
        last_crash = None
    else:
        prev_unclean = max(0, int(state.get("unclean_exits") or 0))
        prev_tier = pinned if pinned is not None else _state_tier(state, max_tier, base_tier=base_tier)
        last_crash = state.get("last_crash")
    if tier is None:
        effective_tier = max_tier if safe_mode_active else prev_tier
    else:
        effective_tier = max(0, min(max_tier, int(tier)))
    next_unclean = prev_unclean if (state.get("version") == current_ver and effective_tier == prev_tier) else 0
    next_state = {
        "version": current_ver,
        "tier": effective_tier,
        "unclean_exits": next_unclean,
        "renderer_crashes": 0,
        "in_progress": True,
        "safe_mode": effective_tier >= max_tier,
        "pid": os.getpid(),
        "started_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if pinned is not None:
        next_state["pinned_tier"] = pinned
    if last_crash is not None:
        next_state["last_crash"] = last_crash
    _write_webengine_gpu_state(path, next_state)
    return next_state


def record_webengine_renderer_crash(exit_code: int | None = None, *, state_path: Path | None = None) -> None:
    """Record a confirmed QtWebEngine renderer crash for the next-launch GPU tier check."""
    if os.name != "nt":
        return
    path = state_path if state_path is not None else webengine_gpu_state_path()
    state = _read_webengine_gpu_state(path)
    if not state:
        return
    state["renderer_crashes"] = max(0, int(state.get("renderer_crashes") or 0)) + 1
    state["last_crash"] = {
        "module": "renderProcessTerminated",
        "exception": f"exit_code={exit_code}",
        "offset": "",
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_webengine_gpu_state(path, state)


def record_webengine_clean_exit(*, state_path: Path | None = None) -> None:
    """Clear the in-progress sentinel and transient renderer crash counter on clean shutdown.

    Preserves ``unclean_exits`` across clean sessions that did not exercise heavy
    WebEngine pages so intermittent GPU crashes are never erased before escalation.
    """
    path = state_path if state_path is not None else webengine_gpu_state_path()
    state = _read_webengine_gpu_state(path)
    if not state:
        return
    state["in_progress"] = False
    state["renderer_crashes"] = 0
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_webengine_gpu_state(path, state)


def describe_webengine_gpu_state(*, state_path: Path | None = None, version: str | None = None) -> dict:
    """Return a UI-friendly summary of the configured and active WebEngine GPU tier."""
    max_tier = len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1
    path = state_path if state_path is not None else webengine_gpu_state_path()
    current_ver = version if version is not None else _current_webengine_version()
    base_tier = _default_webengine_gpu_tier(current_ver)
    state = _read_webengine_gpu_state(path)
    pinned = _pinned_tier_from_state(state, max_tier)
    mode = str(pinned) if pinned is not None else "auto"
    tier = _resolve_webengine_gpu_tier(state, current_ver) if state else base_tier
    tier = max(0, min(max_tier, tier))
    active = _ACTIVE_WEBENGINE_GPU_TIER if _ACTIVE_WEBENGINE_GPU_TIER is not None else tier
    last_crash = state.get("last_crash") if isinstance(state.get("last_crash"), dict) else None
    return {
        "supported": os.name == "nt",
        "mode": mode,
        "tier": tier,
        "activeTier": active,
        "label": _WINDOWS_WEBENGINE_GPU_TIER_LABELS[tier],
        "activeLabel": _WINDOWS_WEBENGINE_GPU_TIER_LABELS[max(0, min(max_tier, active))],
        "flags": " ".join(_WINDOWS_WEBENGINE_GPU_TIERS[tier]),
        "safeMode": tier >= max_tier,
        "uncleanExits": max(0, int(state.get("unclean_exits") or 0)) if state.get("version") == current_ver else 0,
        "lastCrash": last_crash,
        "needsRestart": active != tier,
    }


def set_webengine_gpu_mode(
    mode: str,
    *,
    state_path: Path | None = None,
    version: str | None = None,
) -> dict:
    """Set GPU mode to ``'auto'`` or a pinned tier ``'0'..'3'`` for the next launch."""
    max_tier = len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1
    path = state_path if state_path is not None else webengine_gpu_state_path()
    current_ver = version if version is not None else _current_webengine_version()
    raw = str(mode or "auto").strip().lower()
    if raw == "auto":
        pinned: int | None = None
        tier = _default_webengine_gpu_tier(current_ver)
    elif raw.isdigit() and 0 <= int(raw) <= max_tier:
        pinned = int(raw)
        tier = pinned
    else:
        raise ValueError(f"Unsupported WebEngine GPU mode: {mode!r}")
    next_state = {
        "version": current_ver,
        "tier": tier,
        "unclean_exits": 0,
        "renderer_crashes": 0,
        "in_progress": False,
        "safe_mode": tier >= max_tier,
        "pid": os.getpid(),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if pinned is not None:
        next_state["pinned_tier"] = pinned
    _write_webengine_gpu_state(path, next_state)
    return describe_webengine_gpu_state(state_path=path, version=current_ver)


def reset_webengine_gpu_state(*, state_path: Path | None = None, version: str | None = None) -> dict:
    """Reset the persisted WebEngine GPU fallback state back to automatic Tier 0."""
    return set_webengine_gpu_mode("auto", state_path=state_path, version=version)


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
    # WebEngine 沙箱 ACL 与 GPU 崩溃对账（含最长 2 秒的 wevtutil 查询）放在启动卡
    # 上屏之后、首次导入 QtWebEngine（desktop_main）之前执行：既保证 Chromium 读到
    # 最终的环境变量，又绝不阻塞双击后启动卡的亮起。
    webengine_sandbox_fallback = configure_windows_webengine_sandbox()
    webengine_gpu_flags = configure_windows_webengine_gpu_workaround()
    active_gpu_tier = active_webengine_gpu_tier()
    if active_gpu_tier is not None:
        record_webengine_launch_start(
            tier=active_gpu_tier,
            safe_mode_active=(active_gpu_tier >= len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1),
        )
        app.aboutToQuit.connect(record_webengine_clean_exit)
    if webengine_sandbox_fallback is not None:
        logging.getLogger(__name__).warning(
            "PySide6 二进制缺少 Users/ALL APPLICATION PACKAGES 读取执行权限（%s），"
            "已自动设置 QTWEBENGINE_DISABLE_SANDBOX=1 以防止右侧预览渲染进程 0xC0000135 崩溃。",
            webengine_sandbox_fallback,
        )
    if active_gpu_tier is not None:
        flags_text = " ".join(webengine_gpu_flags) if webengine_gpu_flags else "<默认>"
        base_gpu_tier = _default_webengine_gpu_tier(_current_webengine_version())
        if active_gpu_tier >= len(_WINDOWS_WEBENGINE_GPU_TIERS) - 1:
            logging.getLogger(__name__).warning(
                "当前运行于 WebEngine 安全模式 Tier %d（QTWEBENGINE_CHROMIUM_FLAGS=%s）。"
                "可在「设置 → 通用 → 运行环境 → 预览渲染加速」切换或删除 %s 重置。",
                active_gpu_tier,
                flags_text,
                webengine_gpu_state_path(),
            )
        elif active_gpu_tier in (0, 1):
            logging.getLogger(__name__).info(
                "已启用 WebEngine 硬件加速档位 Tier %d（QTWEBENGINE_CHROMIUM_FLAGS=%s）；"
                "仅在确认 WebEngine/GPU 崩溃时才会自动降级（可在「设置 → 通用 → 运行环境」切换）。",
                active_gpu_tier,
                flags_text,
            )
        elif active_gpu_tier == base_gpu_tier:
            logging.getLogger(__name__).info(
                "已启用 WebEngine 兼容模式 Tier %d（QTWEBENGINE_CHROMIUM_FLAGS=%s），"
                "规避 Chromium 140 ANGLE D3D11 StateManager11 崩溃并保持 WebGL 硬件加速。",
                active_gpu_tier,
                flags_text,
            )
        else:
            logging.getLogger(__name__).warning(
                "当前运行于 WebEngine 兼容模式 Tier %d（QTWEBENGINE_CHROMIUM_FLAGS=%s）。"
                "可在「设置 → 通用 → 运行环境 → 预览渲染加速」切换或删除 %s 重置。",
                active_gpu_tier,
                flags_text,
                webengine_gpu_state_path(),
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
