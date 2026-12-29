"""Git 子进程封装与两个关键判定。

三条原则：

* **永远不等待用户输入**：所有 git 命令都注入 `GIT_TERMINAL_PROMPT=0` 与
  `GIT_ASKPASS=""`，并把 stdin 指向 DEVNULL。少了这个，需要凭证的 git 命令会把
  进程挂在那里等人敲键盘。
* **不阻塞事件循环**：全部走 `asyncio.create_subprocess_exec`。
* **变更检查 fail-closed**：判断「这个 Worktree 有没有值得保留的东西」时，只要
  git 命令本身出错，就当作「有变更」——宁可多留一个目录，也不误删别人的工作。
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from pathlib import Path

from ..hook.executor import _spawn_protected
from ..git_safety import config_environment, git_executable, inspection_environment
from ..process_runtime import kill_process_tree

GIT_TIMEOUT = 60.0


def _git_env() -> dict[str, str]:
    return inspection_environment()


async def run_git(work_dir: str | Path, *args: str) -> str:
    """在指定目录跑一条 git 命令，返回 stdout（去尾换行）；失败抛 RuntimeError。"""
    try:
        git = await asyncio.to_thread(git_executable)
        if args and args[0] in {
            "status", "diff", "show", "log", "worktree",
            "add", "commit", "checkout", "switch", "merge", "reset", "cherry-pick", "restore",
        }:
            env = await asyncio.to_thread(inspection_environment, work_dir=work_dir, git=git)
        else:
            env = _git_env()
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    return await _run_git(work_dir, args, env, git)


async def run_git_config(work_dir: str | Path, *args: str) -> str:
    """跑一条**读写用户配置**的 git 命令。

    `run_git` 的注入环境里带着 `core.hooksPath=<devnull>` 这类命令级配置，
    用来阻止仓库内容在探测时执行。它们本身也是配置：`git config --get
    core.hooksPath` 会先读到我们自己的哨兵值（Windows 上是 `nul`），把用户
    真实写下的路径盖掉——于是 Worktree 继承了一个不存在的 hooks 目录。
    凡是要按"用户配置了什么"做决定的命令，都走这一条。
    """
    return await _run_git(work_dir, args, config_environment())


async def _kill_git_process(process: asyncio.subprocess.Process) -> None:
    # 终止整棵 git 进程树并回收；超时预算与兜底统一走共享实现。
    await kill_process_tree(process)


async def _run_git(work_dir: str | Path, args, env, git: str | None = None) -> str:
    # _spawn_protected：取消/超时落在进程创建窗口内时也回收进程树，避免孤儿 git。
    try:
        executable = git or await asyncio.to_thread(git_executable)
        process = await _spawn_protected(asyncio.create_subprocess_exec(
            executable, *args,
            cwd=str(work_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
        ))
    except OSError as exc:
        raise RuntimeError(f"无法启动 git {' '.join(args)}：{exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT)
    except asyncio.TimeoutError:
        await _kill_git_process(process)
        raise RuntimeError(f"git {' '.join(args)} 超时（{GIT_TIMEOUT:g}s）") from None
    except asyncio.CancelledError:
        await asyncio.shield(_kill_git_process(process))
        raise
    if process.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} 失败（exit {process.returncode}）：{detail}")
    return stdout.decode("utf-8", "replace").rstrip("\r\n")


def git_toplevel(path: str | Path) -> str | None:
    """同步取仓库根目录（仅构造 Manager 时用一次）；不是 git 仓库返回 None。"""
    try:
        result = subprocess.run(
            [git_executable(), "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            env=_git_env(),
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


async def has_worktree_changes(wt_path: str | Path, base_commit: str) -> bool:
    """Worktree 里有没有值得保留的东西：未提交修改，或本地多于 base 的 commit。

    任何 git 调用出错都返回 True（fail-closed）。
    """
    if not base_commit:
        return True
    try:
        # `.codepulse/sessions/` 是运行时自己写的诊断日志（requests.jsonl、工具结果
        # 归档）与 `.codepulse/metrics/turns/` 的轮次遥测，不是子 Agent 留下的工作。
        # 不排除它们的话，哪怕子 Agent 一个字没改，
        # 跑完的 worktree 也永远"有未跟踪文件"，auto_cleanup 就从不清理了。
        # A failing probe must still wait for the other subprocess to drain,
        # even if its filter discovery / process creation has not yet finished.
        status, ahead = await asyncio.gather(
            run_git(wt_path, "status", "--porcelain", "--untracked-files=all", "-z", "--", "."),
            run_git(wt_path, "rev-list", "--count", f"{base_commit}..HEAD"),
            return_exceptions=True,
        )
        if isinstance(status, BaseException):
            raise status
        if isinstance(ahead, BaseException):
            raise ahead
    except RuntimeError:
        return True
    # Ignore only untracked generated logs and runtime execution state. Tracked files
    # in those directories still belong to the user and prevent destructive cleanup.
    if any(entry and not (
        entry.startswith("?? .codepulse/sessions/")
        or entry.startswith("?? .codepulse/execution-history/")
        or re.fullmatch(r"\?\? \.codepulse/executions\.sqlite3(?:-shm|-wal)?", entry)
        or entry == "?? .codepulse/journal.gc.lock"
        or re.fullmatch(r'\?\? \.codepulse/[0-9a-f]{32}\.execution\.lock', entry)
        or re.fullmatch(r'\?\? \.codepulse/metrics/turns/[0-9a-f]{64}\.json', entry)
    ) for entry in status.split('\0')):
        return True
    try:
        return int(ahead.strip() or "0") > 0
    except ValueError:
        return True


async def has_unpushed_commits(wt_path: str | Path) -> bool:
    """HEAD 是否存在没进任何 remote 的 commit。

    仓库没有配置 remote 时这条命令会把所有 commit 都算成「未推送」——这正是我们
    想要的保守行为：没有远端可比对时，一律当作还有未推送的工作，不删。
    """
    try:
        out = await run_git(wt_path, "rev-list", "--max-count=1", "HEAD", "--not", "--remotes")
    except RuntimeError:
        return True
    return bool(out.strip())


def resolve_head_sha_from_fs(wt_path: str | Path) -> str | None:
    """纯文件系统读取还原 HEAD commit SHA；失败返回 None。

    这是「快速恢复」路径：只读几个小文件（毫秒级），不启动任何 git 子进程。
    大仓库里 `git fetch` 光本地 commit-graph 扫描就要好几秒，而 Agent 反复进出
    同一个 Worktree 的场景很常见，这点差别很可观。

    注意 linked worktree 的引用不在自己的 gitdir 里：`<wt>/.git` 是个指针文件，
    指向主仓库的 `.git/worktrees/<name>`，而 refs 目录在 `commondir` 指向的位置。
    """
    root = Path(wt_path)
    try:
        pointer = root / ".git"
        if pointer.is_dir():
            gitdir = pointer
        else:
            text = pointer.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = Path(text.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (root / gitdir).resolve()
        if not gitdir.is_dir():
            return None

        common = gitdir
        common_file = gitdir / "commondir"
        if common_file.is_file():
            raw = common_file.read_text(encoding="utf-8", errors="replace").strip()
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = (gitdir / candidate).resolve()
            if candidate.is_dir():
                common = candidate

        head = (gitdir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
        if not head.startswith("ref:"):
            return head or None  # detached HEAD：HEAD 里直接就是 SHA
        ref = head.split(":", 1)[1].strip()
        ref_file = common / ref
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8", errors="replace").strip() or None
        packed = common / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith(("#", "^")) or not line.strip():
                    continue
                sha, _, name = line.partition(" ")
                if name.strip() == ref:
                    return sha.strip() or None
        return None
    except (OSError, ValueError, IndexError):
        return None


__all__ = [
    "GIT_TIMEOUT",
    "git_toplevel",
    "has_unpushed_commits",
    "has_worktree_changes",
    "resolve_head_sha_from_fs",
    "run_git",
    "run_git_config",
]
