"""Worktree 创建后的环境初始化。

`git worktree add` 给出的是一个干净的工作目录，但主仓库里有些运行时依赖不会被
带过去。四类补齐，全部 **best-effort**：任何一步失败只记一行 stderr 警告，绝不
让创建失败——Worktree 本身是可用的，缺个软链不该让子 Agent 起不来。

* A 复制本地配置（`config.yaml` / `settings.local.yaml`）：不入库的密钥与环境变量
* B 继承主仓库**显式配置**的 `core.hooksPath`：Git 不会自动把它带进 Worktree。
  仅看到 `.husky/` 目录不代表启用 hooks——仓库内容不能自行触发执行
* C 软链大目录（`node_modules` / `.venv` / `vendor`）：每个 Worktree 复制一份会迅速
  吃光磁盘
* D 按 `.worktreeinclude` 复制被忽略但运行需要的文件（典型是 `.env`）
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import shutil
import sys
from pathlib import Path

from .. import git_exclude
from ..safe_paths import plain_child
from .git import run_git, run_git_config

LOCAL_CONFIG_FILES = (
    ".codepulse/config.yaml",
    ".codepulse/settings.local.yaml",
    ".codepulse/settings.local.json",
    ".codepulse/config.json",
)
DEFAULT_SYMLINK_DIRS = ("node_modules", ".venv", "vendor")
INCLUDE_FILE = ".worktreeinclude"
# 复制被忽略文件时的护栏：这些通常是 .env 之类的小文件。
MAX_INCLUDE_BYTES = 5 * 1024 * 1024
MAX_INCLUDE_FILES = 200


def warn(message: str) -> None:
    print(f"[worktree] warning: {message}", file=sys.stderr)


async def perform_post_creation_setup(
    repo_root: str | Path,
    wt_path: str | Path,
    symlink_dirs: tuple[str, ...] | list[str] = DEFAULT_SYMLINK_DIRS,
) -> list[str]:
    """依次跑四类初始化，返回失败的步骤描述（已同时打到 stderr）。"""
    root, target = Path(repo_root), Path(wt_path)
    directories = tuple(symlink_dirs)
    steps = (
        ("copy_local_configs", _copy_local_configs),
        ("setup_git_hooks", _setup_git_hooks),
        ("symlink_large_dirs", _symlink_large_dirs),
        ("copy_included_ignored", _copy_included_ignored),
    )
    failures: list[str] = []
    for name, step in steps:
        try:
            await step(root, target, directories)
        except Exception as exc:  # noqa: BLE001 - best-effort：任何失败都不该中断创建
            failures.append(f"{name}: {exc}")
            warn(f"setup {name}: {exc}")
    return failures


def _copy_paths(root: Path, worktree: Path, name: str) -> tuple[Path, Path] | None:
    try:
        src = plain_child(root, Path(name))
        dst = plain_child(worktree, Path(name))
        if not src.exists() or dst.exists():
            return None
        return src, dst
    except (OSError, ValueError) as exc:
        warn(f"copy {name}: {exc}")
        return None


def _copy_exclusive(root: Path, worktree: Path, name: str) -> None:
    paths = _copy_paths(root, worktree, name)
    if paths is None:
        return
    source, destination = paths
    if not source.is_file() or source.stat().st_nlink != 1:
        return
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    shutil.copymode(source, destination)


async def _copy_local_configs(repo_root: Path, wt_path: Path, _dirs: tuple[str, ...]) -> None:
    """A：复制不入库的本地配置。

    复制前先把 `.codepulse/` 写进目标 Worktree 的 Git 本地排除规则。新
    Worktree 未必继承主仓库的 `.gitignore` 覆盖；一旦明文密钥出现在
    `git status` 里，用户很容易在提交时顺手带上。目标已被跟踪时不复制。
    """
    for relative in LOCAL_CONFIG_FILES:
        paths = _copy_paths(repo_root, wt_path, relative)
        if paths is None or not paths[0].is_file():
            continue
        source, destination = paths
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not await asyncio.to_thread(git_exclude.ensure_ignored, destination):
            warn(f"copy {relative}: 目标文件会被 Git 跟踪，已跳过明文配置")
            continue
        await asyncio.to_thread(_copy_exclusive, repo_root, wt_path, relative)


async def _setup_git_hooks(repo_root: Path, wt_path: Path, _dirs: tuple[str, ...]) -> None:
    """B：只继承主仓库显式配置的 ``core.hooksPath``。

    目录存在不等于启用：`.husky/pre-commit`、`.git/hooks/pre-commit` 都可能
    随仓库一起进来。自动把它们设成 Worktree 的 hooks 路径，等于让仓库内容
    在用户机器上执行。用户自己在主仓库 config 里写下的路径才算明确同意。
    """
    try:
        # 必须是"读用户配置"的环境：探测环境会往命令级配置里塞
        # `core.hooksPath=<devnull>` 来阻止仓库内容执行，那条注入本身会被
        # `git config --get` 读回来（Windows 上就是 `nul`），用户真实配置
        # 永远读不到，Worktree 于是继承一个不存在的 hooks 目录。
        configured = (await run_git_config(repo_root, "config", "--get", "core.hooksPath")).strip()
    except RuntimeError:
        return
    if not configured:
        return
    if os.getenv("CODEPULSE_WORKTREE_HOOKS", "").strip().lower() != "inherit":
        if (wt_path / ".git").is_file():
            # Linked worktrees inherit the main repo's .git/config unless overridden.
            await run_git_config(repo_root, "config", "extensions.worktreeConfig", "true")
            await run_git_config(wt_path, "config", "--worktree", "core.hooksPath", os.devnull)
        warn("已忽略主仓库的 core.hooksPath（Worktree 内的 git 操作不会执行该 hook），需要继承请设置 CODEPULSE_WORKTREE_HOOKS=inherit")
        return
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    if (wt_path / ".git").is_file():
        await run_git_config(repo_root, "config", "extensions.worktreeConfig", "true")
        await run_git_config(wt_path, "config", "--worktree", "core.hooksPath", str(candidate))
    else:
        await run_git_config(wt_path, "config", "core.hooksPath", str(candidate))


async def _symlink_large_dirs(repo_root: Path, wt_path: Path, dirs: tuple[str, ...]) -> None:
    """C：软链依赖目录，让所有 Worktree 共享同一份。

    注意：此类链接指向主仓库依赖树，仅供运行依赖复用；受限文件工具的
    ``root_only`` 边界仍会拒绝通过重解析点读写主仓库目录。
    """
    for name in dirs:
        paths = _copy_paths(repo_root, wt_path, name)
        if paths is None:
            continue
        source, destination = paths
        try:
            os.symlink(source, destination, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            # Windows 未开开发者模式时会失败；这是可接受的降级。
            warn(f"symlink {name}: {exc}")


async def _copy_included_ignored(repo_root: Path, wt_path: Path, _dirs: tuple[str, ...]) -> None:
    """D：按 .worktreeinclude 复制被忽略但运行需要的文件。"""
    patterns = read_include_patterns(repo_root)
    if not patterns:
        return
    matched = 0
    for relative in await list_ignored_files(repo_root, limit=None):
        if relative.endswith("/") or not _matches(relative, patterns):
            continue
        matched += 1
        if matched > MAX_INCLUDE_FILES:
            break
        paths = _copy_paths(repo_root, wt_path, relative)
        if paths is None:
            continue
        source, destination = paths
        if not source.is_file():
            continue
        try:
            if source.stat().st_size > MAX_INCLUDE_BYTES:
                warn(f"include {relative}: 超过 {MAX_INCLUDE_BYTES} 字节上限，已跳过")
                continue
        except OSError:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_copy_exclusive, repo_root, wt_path, relative)


def read_include_patterns(repo_root: str | Path) -> list[str]:
    """读 `.worktreeinclude`（gitignore 风格，每行一个模式）。"""
    try:
        path = plain_child(Path(repo_root), Path(INCLUDE_FILE))
    except (OSError, ValueError):
        return []
    if not path.is_file():
        return []
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        # Patterns are later joined to the worktree destination.  Reject
        # absolute paths and parent segments before any filesystem operation.
        candidate = Path(text.replace("\\", "/"))
        if candidate.is_absolute() or ".." in candidate.parts:
            warn(f"include pattern {text!r}: path traversal pattern skipped")
            continue
        patterns.append(text)
    return patterns


async def list_ignored_files(repo_root: str | Path, *, limit: int | None = MAX_INCLUDE_FILES) -> list[str]:
    """列出被 .gitignore 忽略的路径（目录以 / 结尾）。"""
    try:
        out = await run_git(repo_root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    except RuntimeError as exc:
        warn(f"ls-files: {exc}")
        return []
    names = [name for name in out.split("\0") if name]
    return names[:limit] if limit is not None else names


def _matches(relative: str, patterns: list[str]) -> bool:
    """整条相对路径或文件名命中任一模式即可。"""
    candidate = Path(relative.replace("\\", "/"))
    if candidate.is_absolute() or ".." in candidate.parts:
        return False
    name = relative.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(name, pattern) for pattern in patterns)


__all__ = [
    "DEFAULT_SYMLINK_DIRS",
    "INCLUDE_FILE",
    "LOCAL_CONFIG_FILES",
    "MAX_INCLUDE_BYTES",
    "list_ignored_files",
    "perform_post_creation_setup",
    "read_include_patterns",
    "warn",
]
