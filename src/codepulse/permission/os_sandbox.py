"""OS-level subprocess sandbox primitives for `run` and execution helpers.

Windows uses per-run nested Job Objects (kernel-enforced UI isolation, active
process & memory caps, breakaway disallowed, and atomic kernel tree kill on
timeout/cancellation while preserving intentionally backgrounded launchers on
normal exit). POSIX uses ``bwrap`` (Linux) or ``sandbox-exec`` (macOS) when
present. Missing isolation primitives prevent sandboxed command execution.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

from ..child_env import runtime_environment
from ..shell_runtime import which_without_cwd
from .sandbox import PathSandbox

OS_SANDBOX_ENV = "CODEPULSE_OS_SANDBOX"
OS_SANDBOX_NET_ENV = "CODEPULSE_OS_SANDBOX_NET"
LINUX_RUNTIME_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64")

# JobObjectBasicUIRestrictions (class 4)
_JOB_OBJECT_BASIC_UI_RESTRICTIONS = 4
# JobObjectExtendedLimitInformation (class 9)
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_JOB_OBJECT_UILIMIT_HANDLES = 0x00000001
_JOB_OBJECT_UILIMIT_READCLIPBOARD = 0x00000002
_JOB_OBJECT_UILIMIT_WRITECLIPBOARD = 0x00000004
_JOB_OBJECT_UILIMIT_DISPLAYSETTINGS = 0x00000010
_JOB_OBJECT_UILIMIT_GLOBALATOMS = 0x00000020
_JOB_OBJECT_UILIMIT_DESKTOP = 0x00000040
_JOB_OBJECT_UILIMIT_EXITWINDOWS = 0x00000080
_JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS = 0x00000008

_UI_RESTRICTIONS_DEFAULT = (
    _JOB_OBJECT_UILIMIT_HANDLES
    | _JOB_OBJECT_UILIMIT_READCLIPBOARD
    | _JOB_OBJECT_UILIMIT_WRITECLIPBOARD
    | _JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS
    | _JOB_OBJECT_UILIMIT_DISPLAYSETTINGS
    | _JOB_OBJECT_UILIMIT_GLOBALATOMS
    | _JOB_OBJECT_UILIMIT_DESKTOP
    | _JOB_OBJECT_UILIMIT_EXITWINDOWS
)

_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000

_DEFAULT_ACTIVE_PROCESS_LIMIT = 128
_DEFAULT_JOB_MEMORY_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB cap per run tree

_BWRAP_OK: bool | None = None


def _is_nt() -> bool:
    return os.name == "nt"


_OS_SANDBOX_OVERRIDE: bool | None = None
_OS_SANDBOX_NET_OVERRIDE: bool | None = None


def set_os_sandbox_enabled(enabled: bool | None) -> None:
    """更新系统级命令沙箱的用户默认偏好（未设置环境变量时生效）。"""
    global _OS_SANDBOX_OVERRIDE
    _OS_SANDBOX_OVERRIDE = None if enabled is None else bool(enabled)


def set_os_sandbox_network_allowed(allowed: bool | None) -> None:
    """更新 POSIX 命令沙箱的网络放行偏好（默认 fail-closed 断网）。"""
    global _OS_SANDBOX_NET_OVERRIDE
    _OS_SANDBOX_NET_OVERRIDE = None if allowed is None else bool(allowed)


def sandbox_enabled() -> bool:
    raw = os.environ.get(OS_SANDBOX_ENV)
    if raw is not None and raw.strip():
        return raw.strip().lower() not in {"0", "false", "off", "no"}
    if _OS_SANDBOX_OVERRIDE is not None:
        return _OS_SANDBOX_OVERRIDE
    return True


def sandbox_network_allowed(*, allow_network: bool | None = None) -> bool:
    """Return whether POSIX OS sandboxing allows outbound network access.

    Defaults strictly to ``False`` (fail-closed: ``--unshare-net`` / ``(deny network*)``).
    Set ``CODEPULSE_OS_SANDBOX_NET=allow`` (or pass ``allow_network=True``) to permit
    network-dependent toolchains (pip/npm/git push) while preserving full filesystem isolation.
    """
    if allow_network is not None:
        return bool(allow_network)
    raw = os.environ.get(OS_SANDBOX_NET_ENV)
    if raw is not None and raw.strip():
        val = raw.strip().lower()
        if val in {"allow", "1", "true", "on", "yes"}:
            return True
        if val in {"deny", "0", "false", "off", "no"}:
            return False
    if _OS_SANDBOX_NET_OVERRIDE is not None:
        return _OS_SANDBOX_NET_OVERRIDE
    return False


class WindowsRunJob:
    """Kernel-enforced per-command Windows Job Object."""

    def __init__(self, handle: int, kernel32: Any) -> None:
        self.handle = handle
        self._kernel32 = kernel32
        self._closed = False
        self.assigned = False

    def assign_pid(self, pid: int | None) -> bool:
        if self._closed or not isinstance(pid, int) or pid <= 0:
            return False
        proc = self._kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
        if not proc:
            return False
        try:
            ok = bool(self._kernel32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(proc)))
            if ok:
                self.assigned = True
            return ok
        finally:
            self._kernel32.CloseHandle(ctypes.c_void_p(proc))

    def assign_handle(self, proc_handle: int | None) -> bool:
        if self._closed or not isinstance(proc_handle, int) or proc_handle <= 0:
            return False
        ok = bool(self._kernel32.AssignProcessToJobObject(ctypes.c_void_p(self.handle), ctypes.c_void_p(proc_handle)))
        if ok:
            self.assigned = True
        return ok

    def terminate(self, exit_code: int = 1) -> bool:
        if self._closed:
            return False
        return bool(self._kernel32.TerminateJobObject(ctypes.c_void_p(self.handle), int(exit_code)))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._kernel32.CloseHandle(ctypes.c_void_p(self.handle))


def _win32_structures() -> tuple[type[ctypes.Structure], type[ctypes.Structure]]:
    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _BasicUiRestrictions(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", ctypes.c_uint32)]

    return _ExtendedLimitInformation, _BasicUiRestrictions


def create_run_job(
    *,
    active_process_limit: int = _DEFAULT_ACTIVE_PROCESS_LIMIT,
    memory_limit_bytes: int = _DEFAULT_JOB_MEMORY_BYTES,
    kill_on_close: bool = False,
) -> WindowsRunJob | None:
    """Create a per-run Windows Job Object with resource & UI isolation limits."""
    if not _is_nt() or not sandbox_enabled():
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.SetInformationJobObject.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        kernel32.TerminateJobObject.restype = ctypes.c_int
        kernel32.TerminateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None

        ext_cls, ui_cls = _win32_structures()
        ext = ext_cls()
        flags = _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        if kill_on_close:
            flags |= _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ext.BasicLimitInformation.ActiveProcessLimit = max(4, int(active_process_limit))
        max_size_t = ctypes.c_size_t(-1).value
        if memory_limit_bytes > 0 and memory_limit_bytes <= max_size_t:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            ext.JobMemoryLimit = int(memory_limit_bytes)
        ext.BasicLimitInformation.LimitFlags = flags
        if not kernel32.SetInformationJobObject(
            ctypes.c_void_p(handle),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(ext),
            ctypes.sizeof(ext),
        ):
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return None

        ui = ui_cls()
        ui.UIRestrictionsClass = _UI_RESTRICTIONS_DEFAULT
        if not kernel32.SetInformationJobObject(
            ctypes.c_void_p(handle),
            _JOB_OBJECT_BASIC_UI_RESTRICTIONS,
            ctypes.byref(ui),
            ctypes.sizeof(ui),
        ):
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return None
        return WindowsRunJob(int(handle), kernel32)
    except (OSError, AttributeError, TypeError):
        return None


def _bwrap_available() -> str | None:
    global _BWRAP_OK
    bwrap = which_without_cwd("bwrap")
    if not bwrap:
        return None
    if _BWRAP_OK is False:
        return None
    if _BWRAP_OK is None:
        try:
            probe = subprocess.run(
                [bwrap, "--unshare-pid", "--unshare-net", "--unshare-ipc", "--ro-bind", "/", "/", "--", "true"],
                capture_output=True,
                timeout=3,
                check=False,
                env=runtime_environment(),
            )
            _BWRAP_OK = probe.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _BWRAP_OK = False
    return bwrap if _BWRAP_OK else None


def _allowed_roots(sandbox: PathSandbox | None, cwd: str) -> list[Path]:
    roots: list[Path] = []
    candidates: list[Path] = [Path(cwd).resolve(strict=False)]
    if sandbox is not None:
        if sandbox.root_only and not sandbox.contains(cwd):
            raise PermissionError("进程工作目录超出隔离工作树")
        candidates.append(sandbox.root)
        if not sandbox.root_only:
            candidates.extend(sandbox.extra_roots)
    seen: set[str] = set()
    for root in candidates:
        key = str(root)
        if key not in seen and root.exists():
            seen.add(key)
            roots.append(root)
    return roots


def _sbpl_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def wrap_posix_command(
    argv: list[str],
    *,
    sandbox: PathSandbox | None,
    cwd: str,
    read_only: bool = False,
    runtime_roots: tuple[Path, ...] = (),
    required: bool = False,
    allow_network: bool | None = None,
) -> list[str]:
    """Wrap POSIX command argv in bwrap (Linux) or sandbox-exec (macOS) when usable."""
    if _is_nt() or not argv or (not required and not sandbox_enabled()):
        return argv
    roots = _allowed_roots(sandbox, cwd)
    net_allowed = sandbox_network_allowed(allow_network=allow_network)
    if sys.platform.startswith("linux"):
        bwrap = _bwrap_available()
        if not bwrap:
            raise PermissionError("系统命令沙箱不可用，无法启动 bubblewrap")
        wrapped: list[str] = [bwrap, "--die-with-parent", "--unshare-pid"]
        if not net_allowed:
            wrapped.append("--unshare-net")
        wrapped.extend(["--unshare-ipc", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])
        # Mount the runtime, not the host filesystem or the user's home.
        for name in (*LINUX_RUNTIME_DIRS, "/etc/ld.so.cache",
                     "/etc/alternatives", "/etc/passwd", "/etc/group", "/etc/localtime", "/etc/ssl/certs",
                     *map(str, runtime_roots)):
            if Path(name).exists():
                wrapped.extend(["--ro-bind", name, name])
        for root in roots:
            wrapped.extend(["--ro-bind" if read_only else "--bind", str(root), str(root)])
        wrapped.extend(["--chdir", str(Path(cwd).resolve(strict=False)), "--"])
        wrapped.extend(argv)
        return wrapped
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        net_rule = "(allow network*)" if net_allowed else "(deny network*)"
        rules = ["(version 1)", "(allow default)", "(deny file-write*)", "(deny file-read*)", net_rule]
        for allowed in ["/System", "/usr", "/bin", "/sbin", "/dev", "/private/etc", "/Library/Frameworks",
                        "/private/tmp", "/tmp", *map(str, runtime_roots), *map(str, roots)]:
            rules.append(f'(allow file-read* (subpath "{_sbpl_quote(allowed)}"))')
        write_roots = ["/tmp", "/private/tmp", "/private/var/folders"]
        if not read_only:
            write_roots.extend(str(root) for root in roots)
        for root in write_roots:
            rules.append(f'(allow file-write* (subpath "{_sbpl_quote(root)}"))')
        return ["/usr/bin/sandbox-exec", "-p", " ".join(rules), *argv]
    raise PermissionError("当前平台无法启动系统命令沙箱")


def restricted_token_enabled() -> bool:
    """Return whether Windows CreateRestrictedToken privilege stripping is enabled."""
    # Legacy "job_only" still enables the sandbox and must not silently
    # downgrade it to an unrestricted job attached after process startup.
    return _is_nt() and sandbox_enabled()


def os_sandbox_capabilities() -> dict[str, Any]:
    """Report active kernel/OS sandbox capabilities for diagnostics."""
    if _is_nt():
        job = create_run_job()
        ok = job is not None
        if job is not None:
            job.close()
        return {
            "platform": "windows",
            "enabled": sandbox_enabled(),
            "job_object": ok,
            "restricted_token": restricted_token_enabled(),
        }
    if sys.platform.startswith("linux"):
        bwrap = _bwrap_available() if sandbox_enabled() else None
        return {"platform": "linux", "enabled": sandbox_enabled(), "bwrap": bool(bwrap)}
    if sys.platform == "darwin":
        sb = Path("/usr/bin/sandbox-exec").is_file()
        return {"platform": "darwin", "enabled": sandbox_enabled(), "sandbox_exec": sb}
    return {"platform": sys.platform, "enabled": sandbox_enabled()}


# Default local admin/power SIDs disabled into SE_GROUP_USE_FOR_DENY_ONLY on Windows
# while keeping Python, PowerShell, and Git able to initialize CRT & Winsock cleanly.
_DEFAULT_DENY_SIDS: tuple[str, ...] = (
    "S-1-5-32-544",  # BUILTIN\Administrators
    "S-1-5-32-547",  # BUILTIN\Power Users
    "S-1-5-114",     # NT AUTHORITY\Local account and member of Administrators group
)
_TOKEN_ACCESS = 0x00EB  # DUPLICATE | QUERY | ADJUST_PRIVILEGES | ADJUST_GROUPS | ASSIGN_PRIMARY
_DISABLE_MAX_PRIVILEGE = 0x1
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_GENERIC_READ = 0x80000000
_FILE_SHARE_RW = 0x00000003
_OPEN_EXISTING = 3
_INFINITE = 0xFFFFFFFF
_ERROR_INVALID_PARAMETER = 87


def create_restricted_token() -> tuple[int, Any, Any, Any] | None:
    """Create a privilege-stripped restricted primary token for child processes.

    Returns ``(token_handle, kernel32, advapi32, CloseTokenHook)`` or ``None``
    when the current environment disables restricted tokens or cannot mint one.
    """
    if not restricted_token_enabled():
        return None
    try:
        from ctypes import wintypes

        kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)

        class _SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.argtypes = ()
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

        kernel32.LocalFree.restype = wintypes.HLOCAL
        kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
        advapi32.ConvertStringSidToSidW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID))
        advapi32.CreateRestrictedToken.restype = wintypes.BOOL
        advapi32.CreateRestrictedToken.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_SID_AND_ATTRIBUTES),
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            ctypes.POINTER(wintypes.HANDLE),
        )

        current_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_ACCESS, ctypes.byref(current_token)):
            return None

        sid_ptrs: list[Any] = []
        deny_sids = (_SID_AND_ATTRIBUTES * len(_DEFAULT_DENY_SIDS))()
        try:
            count = 0
            for sid_str in _DEFAULT_DENY_SIDS:
                ptr = wintypes.LPVOID()
                if advapi32.ConvertStringSidToSidW(sid_str, ctypes.byref(ptr)) and ptr:
                    sid_ptrs.append(ptr)
                    deny_sids[count].Sid = ptr
                    deny_sids[count].Attributes = 0
                    count += 1
            if count != len(_DEFAULT_DENY_SIDS):
                return None
            restricted = wintypes.HANDLE()
            ok = advapi32.CreateRestrictedToken(
                current_token,
                _DISABLE_MAX_PRIVILEGE,
                count,
                deny_sids if count else None,
                0,
                None,
                0,
                None,
                ctypes.byref(restricted),
            )
            if not ok or not restricted.value:
                return None
            return int(restricted.value), kernel32, advapi32, None
        finally:
            kernel32.CloseHandle(current_token)
            for ptr in sid_ptrs:
                kernel32.LocalFree(ptr)
    except (OSError, AttributeError, TypeError):
        return None


class _RestrictedWindowsTransport:
    """Minimal asyncio SubprocessTransport-compatible wrapper for restricted Win32 children."""

    def __init__(self, pid: int, proc_handle: int, kernel32: Any, run_job: WindowsRunJob | None) -> None:
        self._pid = pid
        self._proc_handle = proc_handle
        self._kernel32 = kernel32
        self._run_job = run_job
        self._returncode: int | None = None
        self._closed = False
        self._wait_finished = False
        self._lock = threading.Lock()

    def get_pid(self) -> int:
        return self._pid

    def get_returncode(self) -> int | None:
        return self._returncode

    def get_pipe_transport(self, _fd: int) -> Any:
        return None

    def kill(self) -> None:
        if self._run_job is not None and self._run_job.assigned:
            self._run_job.terminate(1)
            return
        with self._lock:
            if self._wait_finished or not self._proc_handle:
                return
            handle = self._proc_handle
            self._kernel32.TerminateProcess(ctypes.c_void_p(handle), 1)

    def _finish_wait(self, returncode: int) -> None:
        handle_to_close = 0
        with self._lock:
            self._returncode = returncode
            self._wait_finished = True
            if self._closed and self._proc_handle:
                handle_to_close = self._proc_handle
                self._proc_handle = 0
        if handle_to_close:
            self._kernel32.CloseHandle(ctypes.c_void_p(handle_to_close))

    def _close_handle(self) -> None:
        handle_to_close = 0
        with self._lock:
            if self._proc_handle:
                handle_to_close = self._proc_handle
                self._proc_handle = 0
        if handle_to_close:
            self._kernel32.CloseHandle(ctypes.c_void_p(handle_to_close))

    def close(self) -> None:
        handle_to_close = 0
        with self._lock:
            self._closed = True
            if self._wait_finished and self._proc_handle:
                handle_to_close = self._proc_handle
                self._proc_handle = 0
        if handle_to_close:
            self._kernel32.CloseHandle(ctypes.c_void_p(handle_to_close))


def _format_win_env_block(env: dict[str, str] | None) -> Any:
    if env is None:
        return None
    pairs = "".join(f"{k}={v}\0" for k, v in env.items()) + ("\0" if env else "\0\0")
    return ctypes.create_unicode_buffer(pairs)


def _windows_handle_list(kernel32: Any, handles: Any) -> Any:
    """Create a single handle-list attribute. Keep both buffers alive through process creation."""
    from ctypes import wintypes

    initialize = kernel32.InitializeProcThreadAttributeList
    initialize.argtypes = (wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t))
    initialize.restype = wintypes.BOOL
    update = kernel32.UpdateProcThreadAttribute
    update.argtypes = (wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID, ctypes.c_size_t,
                       wintypes.LPVOID, ctypes.POINTER(ctypes.c_size_t))
    update.restype = wintypes.BOOL
    delete = kernel32.DeleteProcThreadAttributeList
    delete.argtypes = (wintypes.LPVOID,)
    delete.restype = None
    size = ctypes.c_size_t()
    # The size query must fail with ERROR_INSUFFICIENT_BUFFER.
    if initialize(None, 1, 0, ctypes.byref(size)) or ctypes.get_last_error() != 122 or not size.value:
        raise PermissionError("无法确定 Windows 进程句柄列表大小")
    attributes = ctypes.create_string_buffer(size.value)
    if not initialize(attributes, 1, 0, ctypes.byref(size)):
        raise PermissionError("无法初始化 Windows 进程句柄列表")
    try:
        if not update(attributes, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles, ctypes.sizeof(handles), None, None):
            raise PermissionError("无法限定 Windows 进程可继承的句柄")
        return attributes
    except BaseException:
        delete(attributes)
        raise


def spawn_restricted_windows(
    loop: Any,
    protocol_factory: Any,
    *,
    command: str | None = None,
    argv: list[str] | None = None,
    executable: str | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin: bytes | None = None,
    run_job: WindowsRunJob | None = None,
) -> tuple[_RestrictedWindowsTransport, Any] | None:
    """Spawn a Windows child under CreateRestrictedToken + suspended Job assignment.

    Returns None if no restricted token was created. Callers requiring
    isolation must refuse to start the command in that case.
    """
    token_bundle = create_restricted_token()
    if token_bundle is None:
        return None
    token_handle, kernel32, advapi32, _ = token_bundle

    import msvcrt
    import threading
    from ctypes import wintypes

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", wintypes.LPVOID)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.CreatePipe.argtypes = (
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    )
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, ctypes.c_uint)

    advapi32.CreateProcessAsUserW.restype = wintypes.BOOL
    advapi32.CreateProcessAsUserW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    )

    if command is not None:
        source_env = env if env is not None else os.environ
        comspec = (
            executable
            or source_env.get("ComSpec")
            or source_env.get("COMSPEC")
            or os.environ.get("ComSpec")
            or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
        )
        app_name: str | None = comspec if os.path.isabs(comspec) else None
        cmd_prefix = f'"{comspec}"' if (" " in comspec and not comspec.startswith('"')) else comspec
        is_cmd_exe = os.path.basename(comspec.strip('"')).lower() == "cmd.exe"
        cmd_line = f'{cmd_prefix} /d /v:off /c "{command}"' if is_cmd_exe else f'{cmd_prefix} /c "{command}"'
    else:
        assert argv is not None
        app_name = executable
        cmd_line = subprocess.list2cmdline([str(arg) for arg in argv])

    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    r_out, w_out = wintypes.HANDLE(), wintypes.HANDLE()
    r_err, w_err = wintypes.HANDLE(), wintypes.HANDLE()
    r_in, w_in = wintypes.HANDLE(), wintypes.HANDLE()
    nul_handle = wintypes.HANDLE()
    spawn_ok = False

    def _safe_close_handle(handle: Any) -> None:
        raw = handle.value if hasattr(handle, "value") else handle
        val = int(raw or 0)
        if val and val != -1:
            kernel32.CloseHandle(ctypes.c_void_p(val))
            if hasattr(handle, "value"):
                handle.value = None

    stdin_handed_off = False
    stdout_handed_off = False
    stderr_handed_off = False
    wait_handed_off = False
    try:
        if not kernel32.CreatePipe(ctypes.byref(r_out), ctypes.byref(w_out), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel32.CreatePipe(ctypes.byref(r_err), ctypes.byref(w_err), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        for handle in (r_out, r_err):
            if not kernel32.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, 0):
                raise ctypes.WinError(ctypes.get_last_error())

        if stdin is not None:
            if not kernel32.CreatePipe(ctypes.byref(r_in), ctypes.byref(w_in), ctypes.byref(sa), 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if not kernel32.SetHandleInformation(w_in, _HANDLE_FLAG_INHERIT, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            stdin_child = r_in
        else:
            nul_raw = kernel32.CreateFileW(
                "NUL", _GENERIC_READ, _FILE_SHARE_RW, ctypes.byref(sa), _OPEN_EXISTING, 0, None
            )
            if not nul_raw or nul_raw == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            nul_handle = wintypes.HANDLE(nul_raw)
            stdin_child = nul_handle

        extended = _STARTUPINFOEXW()
        si = extended.StartupInfo
        si.cb = ctypes.sizeof(extended)
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdInput = stdin_child
        si.hStdOutput = w_out
        si.hStdError = w_err
        pi = _PROCESS_INFORMATION()

        cmd_buf = ctypes.create_unicode_buffer(cmd_line)
        env_buf = _format_win_env_block(env)
        flags = _CREATE_NO_WINDOW | _CREATE_UNICODE_ENVIRONMENT | _CREATE_SUSPENDED | _EXTENDED_STARTUPINFO_PRESENT
        cwd_arg = str(cwd) if cwd is not None else None

        # bInheritHandles must be TRUE for the three standard handles. Without
        # this explicit list a concurrent spawn could also inherit other pipes.
        handles = (wintypes.HANDLE * 3)(si.hStdInput, si.hStdOutput, si.hStdError)
        attributes = _windows_handle_list(kernel32, handles)
        try:
            extended.lpAttributeList = ctypes.addressof(attributes)
            ok = advapi32.CreateProcessAsUserW(
                ctypes.c_void_p(token_handle), app_name, cmd_buf, None, None, True,
                flags, env_buf, cwd_arg, ctypes.byref(si), ctypes.byref(pi),
            )
            if not ok:
                err = ctypes.get_last_error()
                if err == _ERROR_INVALID_PARAMETER:
                    raise PermissionError("Windows 拒绝受限进程的启动参数，命令未执行")
                raise ctypes.WinError(err)
        finally:
            kernel32.DeleteProcThreadAttributeList(attributes)

        # Close child-side handle copies in the parent immediately so pipe EOF fires cleanly.
        _safe_close_handle(w_out)
        _safe_close_handle(w_err)
        _safe_close_handle(r_in)
        _safe_close_handle(nul_handle)

        proc_handle = int(pi.hProcess)
        thread_handle = int(pi.hThread)
        try:
            if run_job is None or not run_job.assign_handle(proc_handle):
                raise PermissionError("无法将挂起的命令加入 Windows 作业对象")
            if kernel32.ResumeThread(ctypes.c_void_p(thread_handle)) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            kernel32.TerminateProcess(ctypes.c_void_p(proc_handle), 1)
            _safe_close_handle(proc_handle)
            raise
        finally:
            _safe_close_handle(thread_handle)

        try:
            protocol = protocol_factory()
            transport = _RestrictedWindowsTransport(int(pi.dwProcessId), proc_handle, kernel32, run_job)
            protocol.connection_made(transport)

            if stdin is not None and w_in.value:
                in_fd = msvcrt.open_osfhandle(int(w_in.value), os.O_WRONLY)
                stdin_handed_off = True
                stdin_bytes = bytes(stdin)

                def _write_stdin() -> None:
                    try:
                        view = memoryview(stdin_bytes)
                        offset = 0
                        while offset < len(view):
                            offset += os.write(in_fd, view[offset:])
                    except OSError:
                        pass
                    finally:
                        try:
                            os.close(in_fd)
                        except OSError:
                            pass

                try:
                    threading.Thread(target=_write_stdin, daemon=True, name="codepulse-sandbox-stdin").start()
                except BaseException:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass
                    raise
            elif w_in.value:
                _safe_close_handle(w_in)
                stdin_handed_off = True

            def _call_loop(fn: Any, *args: Any) -> bool:
                try:
                    if loop is None:
                        fn(*args)
                        return True
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(fn, *args)
                        return True
                except RuntimeError:
                    pass
                return False

            def _pump_pipe(fd_num: int, raw_handle: Any) -> None:
                os_fd: int | None = None
                err_seen: BaseException | None = None
                should_drop = getattr(protocol, "should_drop", None)
                dropping = False
                try:
                    os_fd = msvcrt.open_osfhandle(int(raw_handle.value), os.O_RDONLY)
                    while True:
                        chunk = os.read(os_fd, 65536)
                        if not chunk:
                            break
                        if dropping:
                            continue
                        if callable(should_drop) and should_drop(fd_num):
                            dropping = True
                            continue
                        _call_loop(protocol.pipe_data_received, fd_num, chunk)
                except OSError as exc:
                    err_seen = exc
                finally:
                    if os_fd is not None:
                        try:
                            os.close(os_fd)
                        except OSError:
                            pass
                    else:
                        _safe_close_handle(raw_handle)
                    _call_loop(protocol.pipe_connection_lost, fd_num, err_seen)

            def _wait_process() -> None:
                try:
                    kernel32.WaitForSingleObject(ctypes.c_void_p(proc_handle), _INFINITE)
                    rc = wintypes.DWORD(1)
                    kernel32.GetExitCodeProcess(ctypes.c_void_p(proc_handle), ctypes.byref(rc))
                    exit_code = int(rc.value)
                except OSError:
                    exit_code = 1

                def _notify_exit() -> None:
                    transport._finish_wait(exit_code)
                    protocol.process_exited()

                if not _call_loop(_notify_exit):
                    # Event loop already closed: still finalize handle ownership so proc_handle never leaks.
                    transport._finish_wait(exit_code)
                    transport.close()

            threading.Thread(target=_pump_pipe, args=(1, r_out), daemon=True, name="codepulse-sandbox-stdout").start()
            stdout_handed_off = True
            threading.Thread(target=_pump_pipe, args=(2, r_err), daemon=True, name="codepulse-sandbox-stderr").start()
            stderr_handed_off = True
            threading.Thread(target=_wait_process, daemon=True, name="codepulse-sandbox-wait").start()
            wait_handed_off = True
            spawn_ok = True
            return transport, protocol
        except BaseException:
            if not wait_handed_off:
                kernel32.TerminateProcess(ctypes.c_void_p(proc_handle), 1)
                _safe_close_handle(proc_handle)
            raise
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(token_handle))
        if not spawn_ok:
            for handle, owned in (
                (r_out, stdout_handed_off),
                (w_out, False),
                (r_err, stderr_handed_off),
                (w_err, False),
                (r_in, False),
                (w_in, stdin_handed_off),
                (nul_handle, False),
            ):
                if not owned:
                    _safe_close_handle(handle)
