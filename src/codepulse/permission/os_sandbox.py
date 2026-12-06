"""OS-level subprocess sandbox primitives for `run` and execution helpers.

Windows uses per-run nested Job Objects (kernel-enforced UI isolation, active
process & memory caps, breakaway disallowed, and atomic kernel tree kill on
timeout/cancellation while preserving intentionally backgrounded launchers on
normal exit). POSIX uses ``bwrap`` (Linux) or ``sandbox-exec`` (macOS) when
present, falling back cleanly to application-level PathSandbox otherwise.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from ..child_env import runtime_environment
from ..shell_runtime import which_without_cwd
from .sandbox import PathSandbox

OS_SANDBOX_ENV = "CODEPULSE_OS_SANDBOX"

# JobObjectBasicUIRestrictions (class 4)
_JOB_OBJECT_BASIC_UI_RESTRICTIONS = 4
# JobObjectExtendedLimitInformation (class 9)
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200

_JOB_OBJECT_UILIMIT_HANDLES = 0x00000001
_JOB_OBJECT_UILIMIT_DISPLAYSETTINGS = 0x00000010
_JOB_OBJECT_UILIMIT_GLOBALATOMS = 0x00000020
_JOB_OBJECT_UILIMIT_DESKTOP = 0x00000040
_JOB_OBJECT_UILIMIT_EXITWINDOWS = 0x00000080
_JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS = 0x00000008

_UI_RESTRICTIONS_DEFAULT = (
    _JOB_OBJECT_UILIMIT_HANDLES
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


def sandbox_enabled() -> bool:
    return os.environ.get(OS_SANDBOX_ENV, "auto").strip().lower() not in {"0", "false", "off", "no"}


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
        ext.BasicLimitInformation.ActiveProcessLimit = max(4, int(active_process_limit))
        max_size_t = ctypes.c_size_t(-1).value
        if memory_limit_bytes > 0 and memory_limit_bytes <= max_size_t:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            ext.JobMemoryLimit = int(memory_limit_bytes)
        ext.BasicLimitInformation.LimitFlags = flags
        kernel32.SetInformationJobObject(
            ctypes.c_void_p(handle),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(ext),
            ctypes.sizeof(ext),
        )

        ui = ui_cls()
        ui.UIRestrictionsClass = _UI_RESTRICTIONS_DEFAULT
        kernel32.SetInformationJobObject(
            ctypes.c_void_p(handle),
            _JOB_OBJECT_BASIC_UI_RESTRICTIONS,
            ctypes.byref(ui),
            ctypes.sizeof(ui),
        )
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
                [bwrap, "--ro-bind", "/", "/", "--", "true"],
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
        candidates.append(sandbox.root)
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
) -> list[str]:
    """Wrap POSIX command argv in bwrap (Linux) or sandbox-exec (macOS) when usable."""
    if _is_nt() or not argv or not sandbox_enabled():
        return argv
    roots = _allowed_roots(sandbox, cwd)
    if sys.platform.startswith("linux"):
        bwrap = _bwrap_available()
        if not bwrap:
            return argv
        wrapped: list[str] = [
            bwrap,
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
        ]
        if read_only:
            wrapped.append("--unshare-net")
        else:
            for root in roots:
                wrapped.extend(["--bind", str(root), str(root)])
        wrapped.extend(["--chdir", str(Path(cwd).resolve(strict=False)), "--"])
        wrapped.extend(argv)
        return wrapped
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        rules = ["(version 1)", "(allow default)", "(deny file-write*)"]
        write_roots = ["/tmp", "/private/tmp", "/private/var/folders"]
        if not read_only:
            write_roots.extend(str(root) for root in roots)
        for root in write_roots:
            rules.append(f'(allow file-write* (subpath "{_sbpl_quote(root)}"))')
        if read_only:
            rules.append("(deny network*)")
        return ["/usr/bin/sandbox-exec", "-p", " ".join(rules), *argv]
    return argv


def os_sandbox_capabilities() -> dict[str, Any]:
    """Report active kernel/OS sandbox capabilities for diagnostics."""
    if _is_nt():
        job = create_run_job()
        ok = job is not None
        if job is not None:
            job.close()
        return {"platform": "windows", "enabled": sandbox_enabled(), "job_object": ok}
    if sys.platform.startswith("linux"):
        bwrap = _bwrap_available() if sandbox_enabled() else None
        return {"platform": "linux", "enabled": sandbox_enabled(), "bwrap": bool(bwrap)}
    if sys.platform == "darwin":
        sb = Path("/usr/bin/sandbox-exec").is_file()
        return {"platform": "darwin", "enabled": sandbox_enabled(), "sandbox_exec": sb}
    return {"platform": sys.platform, "enabled": sandbox_enabled()}
