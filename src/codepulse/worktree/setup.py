"""Worktree 创建后的环境初始化。

`git worktree add` 给出的是一个干净的工作目录，但主仓库里有些运行时依赖不会被
带过去。四类补齐，全部 **best-effort**：任何一步失败只记一行 stderr 警告，绝不
让创建失败——Worktree 本身是可用的，缺个软链不该让子 Agent 起不来。

* A 复制本地配置（`config.yaml` / `settings.local.yaml`）：不入库的密钥与环境变量
* B 配置 git hooks：`core.hooksPath` 不会自动继承，不设的话 worktree 里的 commit
  不会触发 pre-commit 检查
* C 软链大目录（`node_modules` / `.venv` / `vendor`）：每个 Worktree 复制一份会迅速
  吃光磁盘
* D 按 `.worktreeinclude` 复制被忽略但运行需要的文件（典型是 `.env`）
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import sys
from pathlib import Path

from .git import run_git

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


async def _copy_local_configs(repo_root: Path, wt_path: Path, _dirs: tuple[str, ...]) -> None:
    """A：复制不入库的本地配置。"""
    for relative in LOCAL_CONFIG_FILES:
        source = repo_root / relative
        if not source.is_file():
            continue
        destination = wt_path / relative
        if destination.exists():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


async def _setup_git_hooks(repo_root: Path, wt_path: Path, _dirs: tuple[str, ...]) -> None:
    """B：把主仓库的 hooks 路径显式设到 Worktree 上。"""
    husky = repo_root / ".husky"
    if husky.is_dir():
        hooks_path = str(husky)
    else:
        try:
            configured = (await run_git(repo_root, "config", "--get", "core.hooksPath")).strip()
        except RuntimeError:
            configured = ""
        if not configured:
            # Git's default hook directory is not reported by `git config`, but
            # linked worktrees still need an explicit path for their per-worktree
            # config.  Set it only when the directory exists in the source repo.
            default_hooks = repo_root / ".git" / "hooks"
            if not default_hooks.is_dir():
                return
            hooks_path = str(default_hooks)
        else:
            candidate = Path(configured).expanduser()
            if not candidate.is_absolute():
                candidate = repo_root / candidate
            hooks_path = str(candidate)
    await run_git(wt_path, "config", "core.hooksPath", hooks_path)


async def _symlink_large_dirs(repo_root: Path, wt_path: Path, dirs: tuple[str, ...]) -> None:
    """C：软链依赖目录，让所有 Worktree 共享同一份。"""
    for name in dirs:
        source = repo_root / name
        destination = wt_path / name
        if not source.exists() or destination.exists():
            continue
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
    for relative in await list_ignored_files(repo_root):
        if relative.endswith("/") or not _matches(relative, patterns):
            continue
        source = repo_root / relative
        if not source.is_file():
            continue
        try:
            if source.stat().st_size > MAX_INCLUDE_BYTES:
                warn(f"include {relative}: 超过 {MAX_INCLUDE_BYTES} 字节上限，已跳过")
                continue
        except OSError:
            continue
        destination = wt_path / relative
        if destination.exists():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def read_include_patterns(repo_root: str | Path) -> list[str]:
    """读 `.worktreeinclude`（gitignore 风格，每行一个模式）。"""
    path = Path(repo_root) / INCLUDE_FILE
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


async def list_ignored_files(repo_root: str | Path) -> list[str]:
    """列出被 .gitignore 忽略的路径（目录以 / 结尾）。"""
    try:
        out = await run_git(repo_root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    except RuntimeError as exc:
        warn(f"ls-files: {exc}")
        return []
    return [name for name in out.split("\0") if name][:MAX_INCLUDE_FILES]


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
