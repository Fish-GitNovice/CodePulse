"""Worktree 生命周期管理。

一个 Worktree 从生到死要经过创建、进入、退出、删除四个阶段，Manager 负责把它们
串起来并保证并发安全（`asyncio.Lock` 保护 `active` 映射与状态变更）。

两个设计要点值得先说明：

* **进入 Worktree 不改进程 cwd**。进程级 cwd 是全局可变状态，后台子 Agent、并发
  工具调用都会撞上「谁先 chdir」的时序问题。这里的做法是把 Worktree 路径记进
  `WorktreeSession`，工具调用自己从 ctx 取——`os.chdir` 只在退出时做一次兜底。
* **删除前必须确认没有价值**。未提交修改、本地多于 base 的 commit 一律拒绝删除；
  git 命令出错时按「有变更」处理（fail-closed）。LLM 一个错误的 remove 调用不该
  抹掉子 Agent 几个小时的工作。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import hashlib
from pathlib import Path
import tempfile
import time

from .git import git_toplevel, has_unpushed_commits, has_worktree_changes, resolve_head_sha_from_fs, run_git
from .session import WorktreeSession, load_session, save_session
from .setup import DEFAULT_SYMLINK_DIRS, LOCAL_CONFIG_FILES, MAX_INCLUDE_BYTES, perform_post_creation_setup, warn
from .slug import flat_slug, is_ephemeral, unflat_slug, validate_slug
from ..background_registry import _pid_alive
from ..mutations import atomic_write
from ..safe_paths import is_link

WORKTREE_DIRNAME = ".codepulse/worktrees"
SESSION_FILENAME = ".codepulse/worktree_session.json"
BRANCH_PREFIX = "worktree-"
# `git worktree remove` 与 `git branch -D` 之间要留一点时间：太紧会因为 git 的
# lockfile 还没释放而失败。
REMOVE_DELAY_SECONDS = 0.1
DEFAULT_STALE_HOURS = 24


class ExitAction(str, Enum):
    KEEP = "keep"
    REMOVE = "remove"


@dataclass
class ExitOptions:
    discard_changes: bool = False


@dataclass
class ExitReport:
    removed: bool
    path: str
    branch: str


@dataclass
class AutoCleanupReport:
    kept: bool
    path: str = ""
    branch: str = ""


@dataclass
class MergeReport:
    merged: bool
    branch: str
    base_branch: str = ""
    commit: str = ""
    detail: str = ""


class WorktreeHasChangesError(RuntimeError):
    """Worktree 有未提交修改或本地多于 base 的 commit，拒绝删除。"""


@dataclass
class Worktree:
    name: str
    path: str
    branch: str
    based_on: str
    head_commit: str
    created: datetime = field(default_factory=datetime.now)
    manual: bool = False
    owner_pid: int = 0


@contextlib.asynccontextmanager
async def _cross_process_worktree_lock(repo_root: str, *, timeout: float = 30.0):
    """Non-blocking async cross-process lock stored in tempdir (avoids Windows WinError 32 in repo)."""
    norm_key = os.path.normcase(str(Path(repo_root).resolve())) + "::worktree"
    digest = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()
    uid_suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    directory = Path(tempfile.gettempdir()) / f"codepulse-file-locks{uid_suffix}"
    if os.name != "nt":
        if directory.is_symlink():
            raise PermissionError(f"锁目录为符号链接，已拒绝：{directory}")
        directory.mkdir(mode=0o700, exist_ok=True)
    else:
        directory.mkdir(exist_ok=True)
    lock_file = directory / digest
    if os.name != "nt" and lock_file.is_symlink():
        raise PermissionError(f"锁文件为符号链接，已拒绝：{lock_file}")
    deadline = time.monotonic() + timeout
    with lock_file.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        while True:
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
                    raise TimeoutError(f"等待 Worktree 跨进程锁超时：{repo_root}") from exc
                await asyncio.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_UN)


async def _finish_operation(operation) -> None:
    """Keep the manager lock until the Git mutation settles, even on repeated cancellation."""
    task = asyncio.create_task(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


class Manager:
    """一个仓库的 Worktree 管理器；同一时刻只服务一个 codepulse 进程。"""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        symlink_dirs: tuple[str, ...] | list[str] = DEFAULT_SYMLINK_DIRS,
        user_dir: str | Path | None = None,
    ) -> None:
        self.repo_root = str(Path(repo_root).resolve())
        top = git_toplevel(self.repo_root)
        if top is None or os.path.normcase(str(Path(top).resolve())) != os.path.normcase(self.repo_root):
            raise ValueError(f"不是 git 仓库根目录，无法启用 Worktree 隔离：{self.repo_root}")
        self.worktree_dir = Path(self.repo_root) / WORKTREE_DIRNAME
        self.session_file = Path(self.repo_root) / SESSION_FILENAME
        self.metadata_dir = Path(self.repo_root) / ".codepulse" / "worktree_metadata"
        self.symlink_dirs = tuple(symlink_dirs)
        self.lock = asyncio.Lock()
        self.active: dict[str, Worktree] = {}
        self._session: WorktreeSession | None = None
        self.worktree_dir.mkdir(parents=True, exist_ok=True)
        self._load_session()
        self._scan_existing()

    # ── 查询 ──────────────────────────────────────────────────

    def list(self) -> list[Worktree]:
        return sorted(self.active.values(), key=lambda item: item.name)

    def get(self, name: str) -> Worktree | None:
        return self.active.get(name)

    def current_session(self) -> WorktreeSession | None:
        return self._session

    # ── 创建 ──────────────────────────────────────────────────

    async def create(self, name: str, base_ref: str = "HEAD", manual: bool = False) -> Worktree:
        """创建（或快速恢复）一个 Worktree。

        目录已经存在时走快速恢复：只读文件系统还原 HEAD，不启动任何 git 子进程。
        """
        validate_slug(name)
        flat = flat_slug(name)
        if not base_ref or base_ref.startswith("-"):
            raise ValueError(f"无效的基线分支或提交引用：{base_ref!r}")
        wt_path = self.worktree_dir / flat
        branch = f"{BRANCH_PREFIX}{flat}"
        async with self.lock, _cross_process_worktree_lock(self.repo_root):
            if name in self.active:
                raise ValueError(f"Worktree 已存在：{name}")
            existing = {flat_slug(key) for key in self.active}
            existing.update(child.name for child in self.worktree_dir.iterdir())
            if any(other != flat and other.casefold() == flat.casefold() for other in existing):
                raise ValueError(f"Worktree 名称与已有目录大小写冲突：{name}")
            recovered = resolve_head_sha_from_fs(wt_path)
            if recovered is not None:
                worktree = self._recover_worktree(name, wt_path)
                self.active[name] = worktree
                return worktree
            existed_before = wt_path.exists()
            branch_exists = bool(await self._git_or_empty("show-ref", "--verify", f"refs/heads/{branch}"))
            if branch_exists:
                unmerged = await run_git(self.repo_root, "rev-list", "--count", f"{base_ref}..{branch}")
                if not re.fullmatch("[0-9]+", unmerged):
                    raise ValueError(f"无法确认分支 {branch} 的未合并提交数，已取消重置")
                if int(unmerged) > 0:
                    raise ValueError(f"分支 {branch} 已存在且包含 {unmerged} 个未合并提交，已取消重置以防丢失提交")
            added = False

            async def add_worktree() -> None:
                nonlocal added
                # 仅在孤儿分支无未合并提交时用 -B 复用，避免强行重置丢失提交。
                flag = "-B" if branch_exists else "-b"
                await run_git(self.repo_root, "worktree", "add", flag, branch, "--", str(wt_path), base_ref)
                added = True

            try:
                # Wait for Git's result before deciding which paths we own on cancellation.
                await _finish_operation(add_worktree())
                await perform_post_creation_setup(self.repo_root, wt_path, self.symlink_dirs)
                head = await run_git(wt_path, "rev-parse", "HEAD")
                worktree = Worktree(
                    name=name,
                    path=str(wt_path),
                    branch=branch,
                    based_on=base_ref,
                    head_commit=head,
                    manual=manual,
                    owner_pid=os.getpid(),
                )
                self._save_metadata(worktree)
            except BaseException:
                # A failed add may mean a different owner already has this branch.
                # Never delete a branch or directory we have not acquired.
                if added and not existed_before:
                    try:
                        await _finish_operation(self._remove_path(wt_path, "" if branch_exists else branch))
                    except Exception as cleanup_error:
                        warn(f"Worktree 回滚失败，已保留待核对的路径 {wt_path}：{cleanup_error}")
                elif not added and not existed_before:
                    # Partial failure before add completed: remove leftover dir & empty new branch safely.
                    if wt_path.exists() and not is_link(wt_path):
                        try:
                            shutil.rmtree(wt_path)
                        except OSError as rm_err:
                            warn(f"Worktree 半创建目录清理失败 {wt_path}：{rm_err}")
                    with contextlib.suppress(RuntimeError):
                        await run_git(self.repo_root, "worktree", "prune")
                    if not branch_exists:
                        created_branch = await self._git_or_empty("show-ref", "--verify", f"refs/heads/{branch}")
                        if created_branch:
                            ahead_raw = await self._git_or_empty("rev-list", "--count", f"{base_ref}..{branch}")
                            if ahead_raw.strip() == "0":
                                with contextlib.suppress(RuntimeError):
                                    await run_git(self.repo_root, "branch", "-D", branch)
                raise
            self.active[name] = worktree
            return worktree

    # ── 进入与退出 ────────────────────────────────────────────

    async def enter(self, name: str) -> WorktreeSession:
        """进入 Worktree：只记会话状态，**不改进程 cwd**。"""
        async with self.lock:
            worktree = self.active.get(name)
            if worktree is None:
                raise ValueError(f"没有这个 Worktree：{name}")
            session = WorktreeSession(
                original_cwd=str(Path.cwd()),
                worktree_path=worktree.path,
                worktree_name=name,
                original_branch=await self._git_or_empty("rev-parse", "--abbrev-ref", "HEAD"),
                original_head_commit=await self._git_or_empty("rev-parse", "HEAD"),
                session_id=secrets.token_hex(8),
            )
            self._session = session
            save_session(self.session_file, session)
            return session

    def _ignored_data(self, directory: Path, names: str) -> bool:
        # Git ignore rules describe version control, not ownership. Keep local
        # data unless it is generated state or an unchanged setup copy.
        for name in names.split("\0"):
            if not name:
                continue
            if (name.startswith((".codepulse/sessions/", ".codepulse/execution-history/"))
                    or re.fullmatch(r"\.codepulse/(?:journal\.gc\.lock|executions\.sqlite3(?:-wal|-shm)?|"
                                    r"[0-9a-f]{32}\.execution\.lock|metrics/turns/[0-9a-f]{64}\.json)", name)):
                continue
            path = directory / name
            source = Path(self.repo_root) / name
            if is_link(path):
                if name in self.symlink_dirs and path.resolve() == source.resolve():
                    continue
                return True
            if "__pycache__" in path.relative_to(directory).parts and path.suffix == ".pyc":
                continue
            if name in LOCAL_CONFIG_FILES or (directory / ".worktreeinclude").is_file():
                if (source.is_file() and not is_link(source) and path.is_file()
                        and path.stat().st_size == source.stat().st_size <= MAX_INCLUDE_BYTES
                        and source.read_bytes() == path.read_bytes()):
                    continue
            return True
        return False

    async def _must_keep(self, wt: Worktree) -> bool:
        try:
            if not wt.head_commit or is_link(Path(wt.path)):
                return True
            # Check the actual checkout, not just the commits reachable from
            # whatever HEAD now happens to be.
            if await run_git(wt.path, "symbolic-ref", "-q", "HEAD") != f"refs/heads/{wt.branch}":
                return True
            if await has_worktree_changes(wt.path, wt.head_commit):
                return True
            if await run_git(wt.path, "rev-parse", "HEAD") != wt.head_commit:
                return True
            ignored = await run_git(wt.path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
            return await asyncio.to_thread(self._ignored_data, Path(wt.path), ignored)
        except (RuntimeError, OSError, ValueError):
            return True

    async def exit(self, name: str, action: ExitAction = ExitAction.KEEP, opts: ExitOptions | None = None) -> ExitReport:
        """退出当前 Worktree 会话，可选删除。"""
        options = opts or ExitOptions()
        async with self.lock, _cross_process_worktree_lock(self.repo_root):
            worktree = self.active.get(name)
            if worktree is None:
                raise ValueError(f"没有这个 Worktree：{name}")
            session = self._session
            if session is None or session.worktree_name != name:
                raise ValueError(f"当前没有进入 {name}，只能退出当前 Worktree 会话")
            if action is ExitAction.REMOVE and not options.discard_changes:
                if await self._must_keep(worktree):
                    raise WorktreeHasChangesError(
                        f"Worktree {name} 有未提交修改、新增 commit、本地文件或分支已变化；确认要丢弃请显式指定 --discard"
                    )
            # 兜底切回原 cwd：session 期间某个 Bash 调用可能残留过 chdir。
            with contextlib.suppress(OSError):
                os.chdir(session.original_cwd)
            self._session = None
            save_session(self.session_file, None)
            removed = False
            if action is ExitAction.REMOVE:
                await _finish_operation(self._remove_active(worktree, discard=options.discard_changes))
                removed = True
            return ExitReport(removed=removed, path=worktree.path, branch=worktree.branch)

    async def remove(self, name: str, opts: ExitOptions | None = None) -> None:
        """删除一个 Worktree；允许删的不是当前会话，但同样受变更保护。"""
        options = opts or ExitOptions()
        async with self.lock, _cross_process_worktree_lock(self.repo_root):
            worktree = self.active.get(name)
            if worktree is None:
                raise ValueError(f"没有这个 Worktree：{name}")
            if not options.discard_changes and await self._must_keep(worktree):
                raise WorktreeHasChangesError(
                    f"Worktree {name} 有未提交修改、新增 commit、本地文件或分支已变化；确认要丢弃请显式指定 --discard"
                )
            if self._session is not None and self._session.worktree_name == name:
                with contextlib.suppress(OSError):
                    os.chdir(self._session.original_cwd)
                self._session = None
                save_session(self.session_file, None)
            await _finish_operation(self._remove_active(worktree, discard=options.discard_changes))

    async def _remove_active(self, worktree: Worktree, *, prune: bool = True, discard: bool = False) -> None:
        await self._remove_path(Path(worktree.path), worktree.branch, prune=prune,
                                expected_head=None if discard else worktree.head_commit)
        self.active.pop(worktree.name, None)

    async def merge_back(self, name: str, *, allow_dirty: bool = False) -> MergeReport:
        """将 Worktree 分支合并回主仓库；默认拒绝脏主工作区，失败自动 abort。"""
        async with self.lock:
            worktree = self.active.get(name)
            if worktree is None:
                raise ValueError(f"没有这个 Worktree：{name}")
            if not allow_dirty:
                main_status = await run_git(self.repo_root, "status", "--porcelain", "--untracked-files=all", "-z")
                dirty_main = [
                    entry for entry in main_status.split("\0")
                    if entry and not (
                        entry.startswith("?? .codepulse/")
                    )
                ]
                if dirty_main:
                    raise RuntimeError("主仓库存在未提交修改，已取消合并以防覆盖用户工作；请先提交/暂存或显式允许 allow_dirty=True")
            wt_status = await run_git(worktree.path, "status", "--porcelain", "--untracked-files=all", "-z")
            dirty_wt = [
                entry for entry in wt_status.split("\0")
                if entry and not (
                    entry.startswith("?? .codepulse/sessions/")
                    or entry.startswith("?? .codepulse/execution-history/")
                    or entry.startswith("?? .codepulse/executions.sqlite3")
                    or entry == "?? .codepulse/journal.gc.lock"
                    or re.fullmatch(r"\?\? \.codepulse/[0-9a-f]{32}\.execution\.lock", entry)
                    or re.fullmatch(r"\?\? \.codepulse/metrics/turns/[0-9a-f]{64}\.json", entry)
                )
            ]
            if dirty_wt:
                raise RuntimeError(f"Worktree {name} 存在未提交修改，请先在副本中提交后再合并回主仓库")
            base_branch = await self._git_or_empty("rev-parse", "--abbrev-ref", "HEAD")
            try:
                out = await run_git(self.repo_root, "merge", "--no-ff", "--no-edit", worktree.branch)
            except RuntimeError as exc:
                with contextlib.suppress(RuntimeError):
                    await run_git(self.repo_root, "merge", "--abort")
                raise RuntimeError(f"合并 Worktree 分支 {worktree.branch} 失败（已尝试自动中止合并）：{exc}") from exc
            new_head = await self._git_or_empty("rev-parse", "HEAD")
            return MergeReport(
                merged=True,
                branch=worktree.branch,
                base_branch=base_branch,
                commit=new_head,
                detail=out,
            )

    async def auto_cleanup(self, name: str) -> AutoCleanupReport:
        """子 Agent 跑完后的自动清理：干净就删，有东西或失败就留着让主 Agent review。"""
        worktree = self.active.get(name)
        if worktree is None:
            return AutoCleanupReport(kept=False)
        if worktree.manual:
            return AutoCleanupReport(kept=True, path=worktree.path, branch=worktree.branch)
        try:
            await self.remove(name)
        except WorktreeHasChangesError:
            return AutoCleanupReport(kept=True, path=worktree.path, branch=worktree.branch)
        except (RuntimeError, OSError) as exc:
            warn(f"auto_cleanup {name}: {exc}")
            return AutoCleanupReport(kept=True, path=worktree.path, branch=worktree.branch)
        except ValueError:
            return AutoCleanupReport(kept=False)
        return AutoCleanupReport(kept=False)

    # ── 过期清理 ──────────────────────────────────────────────

    async def sweep_stale(self, cutoff: datetime) -> list[str]:
        """清理过期的临时 Worktree，三层过滤 + fail-closed 变更检查。

        只认 `agent-a<7hex>` 这种 SubAgent 临时命名：用户手动创建的 Worktree 永远
        不会被自动清理。
        """
        async with self.lock, _cross_process_worktree_lock(self.repo_root):
            removed: list[str] = []
            if not self.worktree_dir.is_dir():
                return removed
            current = Path(self._session.worktree_path) if self._session is not None else None
            my_pid = os.getpid()
            for child in sorted(self.worktree_dir.iterdir()):
                if is_link(child):
                    warn(f"跳过过期清理中的符号链接/联接目录：{child}")
                    continue
                if not child.is_dir() or not is_ephemeral(child.name):
                    continue
                if current is not None and child == current:
                    continue
                try:
                    modified = datetime.fromtimestamp(child.stat().st_mtime)
                except OSError:
                    continue
                if modified > cutoff:
                    continue
                worktree = self.active.get(unflat_slug(child.name))
                if worktree is None or not worktree.head_commit or worktree.manual:
                    continue
                if worktree.owner_pid and worktree.owner_pid != my_pid and _pid_alive(worktree.owner_pid):
                    continue
                has_changes, has_unpushed = await asyncio.gather(
                    self._must_keep(worktree),
                    has_unpushed_commits(str(child)),
                )
                if has_changes or has_unpushed:
                    continue
                try:
                    await _finish_operation(self._remove_active(worktree, prune=False))
                except RuntimeError as exc:
                    warn(f"sweep {child.name}: {exc}")
                    continue
                removed.append(child.name)
            if removed:
                with contextlib.suppress(RuntimeError):
                    await run_git(self.repo_root, "worktree", "prune")
            return removed

    # ── 内部 ──────────────────────────────────────────────────

    async def _remove_path(self, path: Path, branch: str, *, prune: bool = True,
                           expected_head: str | None = None) -> None:
        """底层删除：git worktree remove + 分支删除 + prune 兜底。"""
        from ..mutations import win_long_path

        def _rmtree_safe(target: Path) -> None:
            def _on_error(func, item, _exc):
                try:
                    os.chmod(item, stat.S_IWRITE)
                    func(item)
                except OSError:
                    raise

            shutil.rmtree(win_long_path(target, force=True), onerror=_on_error)

        io_path = win_long_path(path)
        try:
            await run_git(self.repo_root, "worktree", "remove", "--force", str(path))
        except RuntimeError as exc:
            if expected_head and io_path.exists():
                raise RuntimeError(f"Git 未确认移除，保留工作树：{path}") from exc
            # Explicit discard or cleanup of a failed create.
            if io_path.is_symlink():
                try:
                    io_path.unlink()
                except OSError as rm_exc:
                    with contextlib.suppress(RuntimeError):
                        await run_git(self.repo_root, "worktree", "prune")
                    raise RuntimeError(f"无法删除 Worktree 符号链接（{rm_exc}）：{path}") from rm_exc
            elif io_path.exists():
                try:
                    _rmtree_safe(path)
                except OSError as rm_exc:
                    with contextlib.suppress(RuntimeError):
                        await run_git(self.repo_root, "worktree", "prune")
                    raise RuntimeError(f"无法彻底删除 Worktree 目录（{rm_exc}）：{path}") from rm_exc
            warn(f"worktree remove {path.name}: {exc}")
        await asyncio.sleep(REMOVE_DELAY_SECONDS)
        if io_path.exists():
            # On Windows, git worktree remove may leave deep nested files (>260 chars) behind.
            with contextlib.suppress(OSError):
                _rmtree_safe(path)
        if io_path.exists():
            with contextlib.suppress(RuntimeError):
                await run_git(self.repo_root, "worktree", "prune")
            raise RuntimeError(f"无法彻底删除 Worktree 目录（可能被其他进程占用）：{path}")
        if branch:
            try:
                if expected_head:
                    await run_git(self.repo_root, "update-ref", "-d", f"refs/heads/{branch}", expected_head)
                else:
                    await run_git(self.repo_root, "branch", "-D", branch)
            except RuntimeError as exc:
                warn(f"branch -D {branch}: {exc}")
        if prune:
            with contextlib.suppress(RuntimeError):
                await run_git(self.repo_root, "worktree", "prune")
        (self.metadata_dir / f"{path.name}.json").unlink(missing_ok=True)

    async def _git_or_empty(self, *args: str) -> str:
        try:
            return await run_git(self.repo_root, *args)
        except RuntimeError:
            return ""

    def _load_session(self) -> None:
        try:
            session = load_session(self.session_file)
        except ValueError as exc:
            warn(f"{exc}；已清空会话文件")
            save_session(self.session_file, None)
            return
        if session is None:
            return
        if not Path(session.worktree_path).is_dir():
            warn(f"session worktree gone, cleared: {session.worktree_path}")
            save_session(self.session_file, None)
            return
        self._session = session

    def _scan_existing(self) -> None:
        """把磁盘上已有的 Worktree 还原进 active（纯文件系统读，不调 git）。"""
        if not self.worktree_dir.is_dir():
            return
        for child in sorted(self.worktree_dir.iterdir()):
            if is_link(child):
                warn(f"跳过符号链接/联接目录：{child}")
                continue
            if not child.is_dir():
                continue
            name = unflat_slug(child.name)
            head = resolve_head_sha_from_fs(child)
            if head is None:
                continue
            self.active.setdefault(
                name,
                self._recover_worktree(name, child),
            )

    def _save_metadata(self, worktree: Worktree) -> None:
        data = {
            "name": worktree.name,
            "branch": worktree.branch,
            "based_on": worktree.based_on,
            "head_commit": worktree.head_commit,
            "manual": worktree.manual,
            "created": worktree.created.isoformat(),
            "owner_pid": int(worktree.owner_pid or os.getpid()),
        }
        atomic_write(self.metadata_dir / f"{flat_slug(worktree.name)}.json", json.dumps(data))

    def _recover_worktree(self, name: str, path: Path) -> Worktree:
        # Unknown/legacy baselines are intentionally invalid Git revisions:
        # has_worktree_changes fails closed rather than comparing HEAD to itself.
        worktree = Worktree(name, str(path), f"{BRANCH_PREFIX}{path.name}", "", "", manual=True)
        try:
            data = json.loads((self.metadata_dir / f"{path.name}.json").read_text(encoding="utf-8"))
            if data["name"] != name or data["branch"] != worktree.branch:
                return worktree
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", data["head_commit"]):
                return worktree
            if not isinstance(data["manual"], bool) or not isinstance(data["based_on"], str):
                return worktree
            worktree.created = datetime.fromisoformat(data["created"])
            worktree.head_commit, worktree.based_on, worktree.manual = data["head_commit"], data["based_on"], data["manual"]
            raw_pid = data.get("owner_pid")
            if isinstance(raw_pid, int) and raw_pid > 0:
                worktree.owner_pid = raw_pid
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return worktree


def random_agent_name() -> str:
    """SubAgent 临时 Worktree 的名字：`agent-a<7 位 hex>`。"""
    return f"agent-a{secrets.token_hex(4)[:7]}"


__all__ = [
    "AutoCleanupReport",
    "BRANCH_PREFIX",
    "DEFAULT_STALE_HOURS",
    "ExitAction",
    "ExitOptions",
    "ExitReport",
    "Manager",
    "MergeReport",
    "REMOVE_DELAY_SECONDS",
    "SESSION_FILENAME",
    "WORKTREE_DIRNAME",
    "Worktree",
    "WorktreeHasChangesError",
    "random_agent_name",
]
