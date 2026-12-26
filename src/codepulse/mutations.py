"""Serialized, atomic file commits with cancellation and checkpoint ownership.

Process-local locks cover all registries/agents. Advisory OS locks additionally
serialize cooperating CodePulse processes. External editors are checked again
before replace; they need not cooperate with our lock protocol.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections.abc import Callable
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
from weakref import WeakValueDictionary
from typing import TYPE_CHECKING, Any, TypeVar

_locks = WeakValueDictionary()
_guard = threading.Lock()
_thread_file_locks = threading.local()
_history = ContextVar("codepulse_mutation_history", default=None)


def _path_lock_for_key(key: str) -> threading.RLock:
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock


def path_lock(path):
    return _path_lock_for_key(os.path.normcase(str(Path(path).resolve())))


@contextmanager
def mutation_history(history):
    token = _history.set(history)
    try:
        yield
    finally:
        _history.reset(token)


class MutationCancelled(Exception):
    pass


class FileConflict(Exception):
    pass


class BackupError(Exception):
    pass


# Windows 上目标正被别的进程读（杀软/索引器/同步盘）时 os.replace 会以
# PermissionError 短暂失败；这类冲突几十毫秒内自行消失，退避重试比让调用方
# 各自加锁更贴近真实原因。
_WRITE_RETRIES = 8


def win_long_path(path: Path | str, *, force: bool = False) -> Path:
    """Apply Windows extended-length prefix when resolved path nears MAX_PATH.

    Uses ``os.path.abspath`` instead of ``Path.resolve`` so symlinks and
    junctions keep their own identity for ``is_symlink``/``isjunction`` checks.
    Pass ``force=True`` for recursive operations (such as ``shutil.rmtree``)
    whose root is below 240 chars but whose descendants may cross MAX_PATH.
    """
    p = Path(path)
    if os.name != "nt":
        return p
    raw_text = str(p)
    if raw_text.startswith("\\\\?\\"):
        return p
    text = os.path.abspath(p)
    if (force or len(text) >= 240) and not text.startswith("\\\\?\\"):
        if text.startswith("\\\\"):
            return Path("\\\\?\\UNC\\" + text[2:])
        return Path("\\\\?\\" + text)
    return p


_acl_warned: set[str] = set()
_acl_warned_lock = threading.Lock()


def restrict_windows_acl(path: Path) -> None:
    """在 Windows 上裁掉继承权限、仅保留当前账户完全控制（失败仅告警一次）。"""
    if os.name != "nt":
        return
    account = os.environ.get("USERNAME") or ""
    if not account:
        return
    domain = os.environ.get("USERDOMAIN", "")
    principal = f"{domain}\\{account}" if domain else account
    import logging
    import subprocess
    from .child_env import filtered_environment

    resolved = win_long_path(Path(path).resolve())
    key = os.path.normcase(str(resolved))
    sys_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    icacls_exe = sys_root / "System32" / "icacls.exe"
    icacls_cmd = str(icacls_exe) if icacls_exe.is_file() else "icacls"
    try:
        result = subprocess.run(
            [icacls_cmd, str(resolved), "/inheritance:r", "/grant:r", f"{principal}:F"],
            capture_output=True, timeout=10, check=False,
            env=filtered_environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            with _acl_warned_lock:
                if key not in _acl_warned:
                    _acl_warned.add(key)
                    logging.getLogger(__name__).warning(
                        "无法收紧 %s 的访问权限（icacls 退出码 %d）", path, result.returncode
                    )
    except (OSError, subprocess.SubprocessError) as exc:
        with _acl_warned_lock:
            if key not in _acl_warned:
                _acl_warned.add(key)
                logging.getLogger(__name__).warning("无法收紧 %s 的访问权限：%s", path, exc)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None, durable: bool = True) -> None:
    """随机临时名 + fsync + 原子替换写文件；共享冲突按退避重试。

    全仓唯一的原子写原语：此前 config/sessions/metrics/account/team/trust 等
    各自手写同一流程，fsync 与临时名策略各不相同——固定 `.tmp` 名会让两个
    写方互踩（sessions.py 修过一次，worktree/session.py 一直还带着），漏掉
    fsync 的会在崩溃后留半截文件。`mode` 在替换前施加到临时文件；当传入
    仅限属主访问的权限位（如 `0o600`）时，Windows 上会在替换后同步收紧 ACL。
    """
    target = win_long_path(path)
    directory = target.parent
    # Creating a directory that already exists is a costly failed write on
    # Windows. Keep the same exclusive temporary-file creation and durability.
    if not directory.is_dir():
        directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".codepulse-", dir=directory)
    published = False
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        if mode is not None:
            try:
                os.chmod(temporary, mode)
            except OSError:
                pass
            if os.name == "nt" and (mode & 0o077) == 0:
                restrict_windows_acl(Path(temporary))
        last: OSError | None = None
        for attempt in range(_WRITE_RETRIES):
            try:
                os.replace(temporary, target)
                published = True
                return
            except OSError as exc:
                last = exc
                time.sleep(0.02 * (attempt + 1))
        assert last is not None  # 只有 replace 反复失败才会走到这里
        raise last
    finally:
        # replace consumed the temporary name. Only failures leave a file to
        # clean up, and we must not remove a new file reusing that name.
        if not published:
            win_long_path(Path(temporary)).unlink(missing_ok=True)


def atomic_write(path: Path, text: str, *, mode: int | None = None, durable: bool = True) -> None:
    """atomic_write_bytes 的文本版（UTF-8、换行不随平台翻译）。"""
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode, durable=durable)


def backup(history, path):
    if history is not None and path.is_relative_to(history.root):
        try:
            history.track_edit(str(path))
        except (OSError, ValueError) as exc:
            raise BackupError(f"无法创建文件备份，未修改文件：{exc}") from exc


def prepare_backup(history, path):
    """Create a staged backup before publishing a file mutation."""
    if history is not None and path.is_relative_to(history.root):
        try:
            cls_track = getattr(type(history), "track_edit", None)
            inst_track = getattr(history, "track_edit", None)
            track_overridden = callable(inst_track) and getattr(inst_track, "__func__", None) is not cls_track
            if not track_overridden and hasattr(history, "prepare_edit") and hasattr(history, "commit_edit"):
                return history.prepare_edit(str(path))
            history.track_edit(str(path))
        except (OSError, ValueError) as exc:
            raise BackupError(f"无法创建文件备份，未修改文件：{exc}") from exc
    return None


def commit_backup(history, token) -> None:
    """Commit a staged backup after file modification succeeds."""
    if history is not None and token is not None and hasattr(history, "commit_edit"):
        history.commit_edit(token)


_LOCK_BUCKETS = 256


@contextmanager
def file_lock(path, operation=None, *, timeout: float = 30.0):
    """Cross-process file lock over a bounded 256-bucket lock pool (zero lock-file leaks)."""
    norm_key = os.path.normcase(str(Path(path).resolve()))
    with _path_lock_for_key(norm_key):
        key = hashlib.sha256(norm_key.encode()).hexdigest()
        held = getattr(_thread_file_locks, "held", None)
        if held is None:
            held = set()
            _thread_file_locks.held = held
        if key in held:
            yield
            return
        bucket = int(key[:8], 16) % _LOCK_BUCKETS
        held_buckets = getattr(_thread_file_locks, "held_buckets", None)
        if held_buckets is None:
            held_buckets = {}
            _thread_file_locks.held_buckets = held_buckets
        # Same thread nesting a different path that hashed to the same OS bucket
        # already owns the process lock for this bucket; refcount to avoid self-deadlock.
        if held_buckets.get(bucket, 0) > 0:
            held.add(key)
            held_buckets[bucket] += 1
            try:
                yield
            finally:
                held.discard(key)
                held_buckets[bucket] -= 1
                if held_buckets[bucket] <= 0:
                    held_buckets.pop(bucket, None)
            return
        uid_suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
        directory = Path(tempfile.gettempdir()) / f"codepulse-file-locks{uid_suffix}"
        if os.name != "nt":
            if directory.is_symlink():
                raise PermissionError(f"锁目录为符号链接，已拒绝：{directory}")
            directory.mkdir(mode=0o700, exist_ok=True)
            st = directory.lstat()
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise PermissionError(f"锁目录属主异常，已拒绝：{directory}")
        elif not directory.is_dir():
            directory.mkdir(exist_ok=True)
        deadline = time.monotonic() + timeout
        lock_file = directory / f"bucket-{bucket:03d}.lock"
        if os.name != "nt" and lock_file.is_symlink():
            raise PermissionError(f"锁文件为符号链接，已拒绝：{lock_file}")
        with lock_file.open("a+b") as handle:
            while True:
                if operation is not None:
                    operation.check()
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, PermissionError) as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待文件锁超时：{path}") from exc
                    time.sleep(.02)
            held.add(key)
            held_buckets[bucket] = 1
            try:
                yield
            finally:
                held.discard(key)
                held_buckets.pop(bucket, None)
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_UN)


class Operation:
    def __init__(self):
        self.cancelled = threading.Event()
        self.committed = False

    def check(self):
        if self.cancelled.is_set() and not self.committed:
            raise MutationCancelled()

    def publish(self, path: Path, data: bytes, expected: bytes | None, *, exclusive=False, sandbox: Any = None):
        self.check()
        target = win_long_path(path)
        if sandbox is not None:
            from .safe_paths import assert_no_reparse_chain
            assert_no_reparse_chain(path, sandbox)
        target.parent.mkdir(parents=True, exist_ok=True)
        if sandbox is not None:
            from .safe_paths import assert_no_reparse_chain
            assert_no_reparse_chain(path, sandbox)
        fd, temporary = tempfile.mkstemp(prefix=".codepulse-write-", dir=target.parent)
        temporary = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if expected is not None and os.name != "nt":
                try:
                    mode = stat.S_IMODE(target.stat().st_mode)
                    os.chmod(temporary, mode)
                except FileNotFoundError:
                    pass
            current = None
            if target.exists():
                with target.open("rb") as stream:
                    if sandbox is not None:
                        from .safe_paths import verify_opened_handle
                        verify_opened_handle(stream, sandbox, tool="write", check_secret=False)
                    current = stream.read(len(expected) + 1 if expected is not None else 1)
            if current != expected:
                if exclusive:
                    raise FileExistsError(path)
                raise FileConflict("文件在读取后已被其他程序修改，请重新读取后再编辑。")
            self.check()
            if sandbox is not None:
                from .safe_paths import assert_no_reparse_chain
                assert_no_reparse_chain(path, sandbox)
            # Once replace begins, cancellation waits for its actual result.
            if exclusive:
                os.link(temporary, target)
            else:
                os.replace(temporary, target)
            self.committed = True
        finally:
            io_temp = win_long_path(temporary)
            try:
                if io_temp.exists():
                    os.chmod(io_temp, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            io_temp.unlink(missing_ok=True)


if TYPE_CHECKING:  # pragma: no cover
    pass

_MutationResult = TypeVar('_MutationResult')


async def run_mutation(root: Path | str, path: Path,
                       action: Callable[[Any, Any], _MutationResult]) -> _MutationResult:
    operation = Operation()
    history = _history.get()

    def work():
        # All checkpoints and restores use this same project transaction lock.
        with file_lock(root, operation), file_lock(path, operation):
            operation.check()
            return action(operation, history)

    task = asyncio.create_task(asyncio.to_thread(work))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            if cancelled and not operation.committed:
                raise asyncio.CancelledError()
            return result
        except asyncio.CancelledError:
            if task.done():
                # Retrieve the worker's real result even on repeated cancel().
                try:
                    result = task.result()
                except MutationCancelled:
                    raise asyncio.CancelledError() from None
                if operation.committed:
                    return result
                raise
            cancelled = True
            operation.cancelled.set()
        except MutationCancelled:
            raise asyncio.CancelledError() from None
