"""单实例守卫：同一时间只允许一个桌面窗口持有启动器。

背景（为什么需要这一层）：

双击 `start_codepulse_desktop.bat` 会 `start pythonw.exe scripts/launch_desktop.py`，
每双击一次就多一个**完整窗口**，旧窗口不会退出。多窗口本身不冲突，**冲突发生在关闭时**：
每个进程都会把自己内存里的设置快照写回同一份 `~/.codepulse/desktop.ini`，
后关的覆盖先关的 → 用户刚改成浅色，关掉另一个旧窗口又变回深色。

于是这里做两件事：

* `SingleInstance` —— 用一把**命名互斥体**（Windows）判断"是否已有实例"。
  互斥体由内核持有，进程崩溃即自动释放，不会留下需要手工清理的陈旧锁文件；
  非 Windows 平台退回同一目录下的锁文件 + `msvcrt`/`fcntl` 咨询锁。
* `activate_existing_window()` —— 第二实例把已有窗口**拉到前台**再自己退出，
  而不是静默消失（静默退出会让用户以为启动器坏了，于是再双击一次，又多个窗口）。

调用方拿到 `acquire()` 的 `False` 就表示"已有实例，已尝试激活，可以退出了"。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


MUTEX_NAME = "CodePulseDesktop.SingleInstance"
WINDOW_TITLE = "CodePulse"


class SingleInstance:
    """持有一个进程级锁；`release()` 幂等，进程退出也会被内核回收。"""

    def __init__(self, name: str = MUTEX_NAME):
        self.name = name
        self._handle = None
        self._lock_file = None

    def acquire(self) -> bool:
        """尝试成为唯一实例。已存在则返回 False，且不留下任何持有物。"""
        if os.name == "nt":
            return self._acquire_windows()
        return self._acquire_posix()

    def _acquire_windows(self) -> bool:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # 默认安全描述符 + 已存在时打开而不新建：返回值即为"是否新创建"。
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        # 必须先清零再立刻取：任何中间的 ctypes 调用都会覆盖 last_error，
        # 隔一行读就会恒定拿到 0（那会让"已有实例"永远判成"没有"）。
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, True, self.name)
        error = ctypes.get_last_error()
        if not handle:
            # 拿不到互斥体（权限/内核异常）时按"允许启动"处理：
            # 单实例是体验优化，不该因此让用户完全打不开程序。
            return True
        ERROR_ALREADY_EXISTS = 183
        if error == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def _lock_path(self) -> Path:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
        if self.name == MUTEX_NAME:
            filename = "desktop-instance.lock"
        else:
            import hashlib
            digest = hashlib.sha256(self.name.encode("utf-8")).hexdigest()[:16]
            filename = f"desktop-instance-{digest}.lock"
        return base / ".codepulse" / filename

    def _acquire_posix(self) -> bool:
        path = self._lock_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a+b")
        except OSError:
            return True
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, OSError):
            handle.close()
            return False
        self._lock_file = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            try:
                import ctypes
                from ctypes import wintypes

                close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
                close_handle.argtypes = (wintypes.HANDLE,)
                close_handle.restype = wintypes.BOOL
                close_handle(self._handle)
            except OSError:
                pass
            self._handle = None
        if self._lock_file is not None:
            try:
                self._lock_file.close()
            except OSError:
                pass
            self._lock_file = None


def activate_existing_window(title: str = WINDOW_TITLE) -> bool:
    """把已有窗口拉到前台。返回是否找到了目标窗口。

    按标题前缀匹配，因为真实标题是 `CodePulse · <会话名>`。找不到就返回 False，
    调用方据此决定要不要提示用户。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = (wintypes.HWND,)
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT)
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.EnumWindows.restype = wintypes.BOOL

    matches: list[int] = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        # Browser tabs are also titled "CodePulse". Only our Qt desktop windows
        # may satisfy an activation request from that browser page.
        class_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_name, len(class_name))
        if not class_name.value.startswith("Qt"):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if buffer.value == title:
            matches.insert(0, hwnd)
        elif buffer.value.startswith(title + " · "):
            matches.append(hwnd)
        return True

    user32.EnumWindows(EnumProc(visit), 0)
    if not matches:
        return False

    hwnd = matches[0]
    SW_RESTORE = 9
    HWND_TOP = 0
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE)
    return True


def notify_already_running() -> None:
    """第二实例退出前的用户可见提示。

    **不弹模态框**：守卫的目的是"让路"，不是让用户再点一次确认。
    模态 MessageBox 会让进程一直挂着等点击（实测卡住 >30s），既拖住启动器，
    也让用户怀疑程序卡死。这里改为把已有窗口拉到前台作为主信号，
    提示只写 stderr（终端启动时可见），不阻塞退出。
    """
    message = ("CodePulse 已经在运行，已为你把现有窗口切到前台。\n"
               "如果看不到窗口，请在任务管理器中结束残留的 pythonw.exe 后重试。")
    print(message, file=sys.stderr)
