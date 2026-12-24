"""Boundary checks for directory trees, hardlinks, and opened file handles."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import sys
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:  # pragma: no cover
    from .permission.sandbox import PathSandbox

MAX_HARDLINK_ALIASES = 256
_ERROR_MORE_DATA = 234
_ERROR_HANDLE_EOF = 38


def is_link(path: Path) -> bool:
    """Treat all Windows reparse points, including junctions, as links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def plain_child(base: Path, relative: Path) -> Path:
    """Validate each component, including a dangling final link."""
    if relative.anchor or ".." in relative.parts or ":" in str(relative) or is_link(base):
        raise ValueError(f"不安全的目录或相对路径：{relative}")
    child = base
    for part in relative.parts:
        child /= part
        if is_link(child):
            raise ValueError(f"不允许符号链接或重解析点：{relative}")
    if not child.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"路径越出目录：{relative}")
    return child


def hardlink_paths(path: Path) -> tuple[Path, ...] | None:
    """Return all hardlink aliases for a regular file, or ``None`` if unverifiable."""
    from .mutations import win_long_path

    io_path = win_long_path(path)
    try:
        info = io_path.lstat()
    except FileNotFoundError:
        return ()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink <= 1:
        return (path,)
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetVolumePathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        kernel32.GetVolumePathNameW.restype = wintypes.BOOL
        kernel32.FindFirstFileNameW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
        )
        kernel32.FindFirstFileNameW.restype = wintypes.HANDLE
        kernel32.FindNextFileNameW.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
        )
        kernel32.FindNextFileNameW.restype = wintypes.BOOL
        kernel32.FindClose.argtypes = (wintypes.HANDLE,)
        kernel32.FindClose.restype = wintypes.BOOL

        target = str(io_path)
        vol_len = max(1024, len(target) + 256)
        vol_buf = ctypes.create_unicode_buffer(vol_len)
        if not kernel32.GetVolumePathNameW(target, vol_buf, vol_len):
            return None
        volume_root = vol_buf.value
        if not volume_root:
            return None

        invalid_handle = wintypes.HANDLE(-1).value
        buf_size = 1024
        buf = ctypes.create_unicode_buffer(buf_size)
        needed = wintypes.DWORD(buf_size)
        handle = kernel32.FindFirstFileNameW(target, 0, ctypes.byref(needed), buf)
        if handle in (None, 0, invalid_handle) and ctypes.get_last_error() == _ERROR_MORE_DATA:
            buf_size = max(buf_size * 2, int(needed.value) + 16)
            buf = ctypes.create_unicode_buffer(buf_size)
            needed = wintypes.DWORD(buf_size)
            handle = kernel32.FindFirstFileNameW(target, 0, ctypes.byref(needed), buf)
        if handle in (None, 0, invalid_handle):
            return None
        aliases: list[Path] = []
        try:
            aliases.append(Path(os.path.join(volume_root, buf.value.lstrip("\\/"))))
            while True:
                if len(aliases) > MAX_HARDLINK_ALIASES:
                    return None
                needed = wintypes.DWORD(buf_size)
                ok = kernel32.FindNextFileNameW(handle, ctypes.byref(needed), buf)
                if not ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_MORE_DATA:
                        buf_size = max(buf_size * 2, int(needed.value) + 16)
                        if buf_size > 65536:
                            return None
                        buf = ctypes.create_unicode_buffer(buf_size)
                        continue
                    if err == _ERROR_HANDLE_EOF:
                        break
                    return None
                aliases.append(Path(os.path.join(volume_root, buf.value.lstrip("\\/"))))
        finally:
            kernel32.FindClose(handle)
        return tuple(aliases)
    except (OSError, AttributeError, ValueError):
        return None


def check_hardlink_safety(
    path: Path,
    sandbox: PathSandbox,
    *,
    tool: str = "read",
) -> tuple[str, str] | None:
    """Validate regular files with ``st_nlink > 1`` against sandbox & secret rules.

    Returns ``None`` when safe, ``("deny", reason)`` when an alias escapes the
    sandbox or hits a secret file (or inside ``root_only`` worktrees), or
    ``("ask", reason)`` when alias enumeration fails (fail-closed).
    """
    from .mutations import win_long_path
    from .permission.rule import secret_file_name, secret_file_reason

    try:
        info = win_long_path(path).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return ("ask", f"无法核验文件硬链接状态，请确认目标可信：{path}")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink <= 1:
        return None
    if sandbox.root_only:
        return ("deny", f"隔离 Worktree 禁止访问硬链接文件（st_nlink={info.st_nlink}）：{path.name}")
    aliases = hardlink_paths(path)
    if aliases is None:
        return ("ask", f"目标为硬链接文件（st_nlink={info.st_nlink}）且无法枚举全部别名，可能关联工作区外或凭据文件：{path.name}")
    for alias in aliases:
        try:
            resolved_alias = sandbox.resolve(alias)
        except (OSError, ValueError, RuntimeError):
            return ("deny", f"硬链接别名无法解析或越界，已拒绝：{path.name}")
        if not sandbox.contains_resolved(resolved_alias):
            return ("deny", f"硬链接文件指向工作区与受信任目录之外，已拒绝：{path.name}")
        secret_hit = (
            secret_file_reason(tool, str(alias))
            or secret_file_reason(tool, str(resolved_alias))
            if tool != "write"
            else (secret_file_name(str(alias)) or secret_file_name(str(resolved_alias)))
        )
        if secret_hit:
            return ("deny", f"硬链接文件关联受保护凭据文件，已拒绝：{path.name}")
    return None


def assert_no_reparse_chain(target: Path, sandbox: PathSandbox) -> None:
    """Re-verify every component under the matching sandbox root has no reparse point."""
    from .mutations import win_long_path
    from .permission.sandbox import SandboxViolation, strip_win_extended_drive

    clean_target = Path(strip_win_extended_drive(str(target))) if os.name == "nt" else target
    roots = (sandbox.root,) if sandbox.root_only else (sandbox.root, *sandbox.extra_roots)
    matched_root: Path | None = None
    for root in roots:
        clean_root = Path(strip_win_extended_drive(str(root))) if os.name == "nt" else root
        try:
            clean_target.relative_to(clean_root)
            matched_root = clean_root
            break
        except ValueError:
            continue
    if matched_root is None:
        try:
            if is_link(win_long_path(clean_target)):
                raise SandboxViolation(f"目标在打开前变为符号链接或重解析点，已拒绝：{target}")
        except OSError:
            pass
        return
    try:
        if is_link(win_long_path(matched_root)):
            raise SandboxViolation(f"工作目录根目录为符号链接或重解析点，已拒绝：{matched_root}")
        current = matched_root
        for part in clean_target.relative_to(matched_root).parts:
            current = current / part
            if is_link(win_long_path(current)):
                raise SandboxViolation(f"路径在校验后包含符号链接或重解析点，已拒绝：{target}")
    except FileNotFoundError:
        return


def _handle_final_path(handle: Any) -> str | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        from .permission.sandbox import strip_win_extended_drive

        try:
            os_handle = msvcrt.get_osfhandle(handle.fileno())
        except (OSError, ValueError, AttributeError):
            return None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFinalPathNameByHandleW.argtypes = (
            wintypes.HANDLE,
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        size = 1024
        buf = ctypes.create_unicode_buffer(size)
        length = kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(os_handle), buf, size, 0)
        if length >= size and length <= 65536:
            buf = ctypes.create_unicode_buffer(length + 16)
            length = kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(os_handle), buf, len(buf), 0)
        if not length or length >= len(buf):
            return None
        return strip_win_extended_drive(buf.value)
    try:
        fd = handle.fileno()
    except (OSError, ValueError, AttributeError):
        return None
    if sys.platform.startswith("linux"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
            if target.startswith("/") and not target.endswith(" (deleted)"):
                return target
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            import fcntl

            f_getpath = getattr(fcntl, "F_GETPATH", 50)
            raw = fcntl.fcntl(fd, f_getpath, b"\x00" * 4096)
            decoded = raw.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
            return decoded if decoded.startswith("/") else None
        except (OSError, ImportError, AttributeError):
            return None
    return None


def verify_safe_target(
    path: Path,
    sandbox: PathSandbox,
    *,
    tool: str = "read",
) -> None:
    """Re-verify reparse/symlink chain and hardlink safety before accessing *path*."""
    from .permission.sandbox import SandboxViolation

    assert_no_reparse_chain(path, sandbox)
    hl = check_hardlink_safety(path, sandbox, tool=tool)
    if hl is not None and hl[0] == "deny":
        raise SandboxViolation(hl[1])


@contextmanager
def open_verified_read(
    path: Path,
    sandbox: PathSandbox,
    *,
    tool: str = "read",
    check_secret: bool = True,
) -> Iterator[BinaryIO]:
    """Open *path* for binary reading with pre-open link/hardlink checks and post-open handle verification."""
    from .mutations import win_long_path
    from .permission.sandbox import SandboxViolation

    verify_safe_target(path, sandbox, tool=tool)
    if os.name == "nt":
        with win_long_path(path).open("rb") as handle:
            verify_opened_handle(handle, sandbox, tool=tool, check_secret=check_secret)
            yield handle
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        linfo = path.lstat()
    except OSError:
        linfo = None
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SandboxViolation(f"目标在打开前变为符号链接，已拒绝：{path}") from exc
        raise
    try:
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        finfo = os.fstat(handle.fileno())
        if not stat.S_ISREG(finfo.st_mode):
            raise SandboxViolation(f"目标不是普通文件，已拒绝读取：{path}")
        if linfo is not None and (finfo.st_dev != linfo.st_dev or finfo.st_ino != linfo.st_ino):
            raise SandboxViolation(f"目标在打开窗口内发生替换，已拒绝读取：{path}")
        verify_opened_handle(handle, sandbox, tool=tool, check_secret=check_secret)
        yield handle


def verify_opened_handle(
    handle: Any,
    sandbox: PathSandbox,
    *,
    tool: str = "read",
    check_secret: bool = True,
) -> None:
    """Confirm the OS handle really points inside *sandbox* and not at a secret file."""
    from .permission.rule import secret_file_reason
    from .permission.sandbox import SandboxViolation

    final_text = _handle_final_path(handle)
    if final_text is None:
        return
    try:
        resolved = sandbox.resolve(final_text)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SandboxViolation(f"无法核验已打开文件句柄的真实路径，已拒绝：{exc}") from exc
    if not sandbox.contains_resolved(resolved):
        raise SandboxViolation(f"已打开文件句柄的真实路径超出沙箱范围，已拒绝：{resolved}")
    if check_secret:
        blocked = secret_file_reason(tool, final_text) or secret_file_reason(tool, str(resolved))
        if blocked is not None:
            raise SandboxViolation(blocked)

