"""Best-effort runtime context kept outside the cacheable system prompt."""

from __future__ import annotations

import os
import platform as platform_module
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from ..git_safety import git_executable, inspection_environment
from ..shell_runtime import SHELL_NAMES, is_wsl_bash_stub, native_shell, which_shell


_SHELLS_CACHE: tuple[str, object, str] | None = None
_SYSTEM_NAME_CACHE: str | None = None


def _system_name() -> str:
    """Cache platform.system() to avoid repeated Windows WMI queries on the GUI thread."""
    global _SYSTEM_NAME_CACHE
    if _SYSTEM_NAME_CACHE is not None:
        return _SYSTEM_NAME_CACHE
    if sys.platform == "win32":
        value = "Windows"
    else:
        try:
            value = platform_module.system() or sys.platform
        except Exception:
            value = sys.platform
    _SYSTEM_NAME_CACHE = value
    return value


def _available_shells() -> str:
    """Cache PATH scan for available shells across repeated environment snapshots."""
    global _SHELLS_CACHE
    path_env = os.environ.get("PATH", "")
    which_fn = shutil.which
    cached = _SHELLS_CACHE
    if cached is not None and cached[0] == path_env and cached[1] is which_fn:
        return cached[2]
    found_names: list[str] = []
    for name in SHELL_NAMES:
        resolved = which_shell(name, exclude_wsl_stub=True)
        if resolved and not is_wsl_bash_stub(resolved):
            found_names.append(name)
    value = ", ".join(found_names)
    _SHELLS_CACHE = (path_env, which_fn, value)
    return value


@dataclass(frozen=True)
class Environment:
    working_dir: str
    platform: str
    date: str
    git_status: str
    version: str
    model: str
    shell: str = ""
    available_shells: str = ""
    python_executable: str = ""
    project_python: str = ""
    command_python: str = ""
    reasoning: str = ""
    context_window: str = ""

    def render(self) -> str:
        values = (
            ("工作目录", self.working_dir),
            ("操作系统", self.platform),
            ("run 默认 Shell", self.shell),
            ("可用 Shell", self.available_shells),
            ("应用 Python", self.python_executable),
            ("项目 Python", self.project_python),
            ("命令行 Python（后台服务使用此程序）", self.command_python),
            ("日期", self.date),
            ("Git 状态", self.git_status),
            ("CodePulse 版本", self.version),
            ("当前模型", self.model),
            ("推理强度", self.reasoning),
            ("上下文窗口", self.context_window),
            (
                "上下文管理",
                "应用会在接近阈值时自动压缩较早历史并落盘大型工具结果；模型无法准确估算已用 token，切勿因担心上下文将满或被截断而提前停下或询问是否继续"
                if self.context_window
                else "",
            ),
        )
        return "运行环境：\n" + "\n".join(f"{key}: {value}" for key, value in values if value)


def _has_git_worktree(working_dir: str) -> bool:
    # Git also accepts an explicit environment-selected repository. Worktrees
    # use a .git file, and a project may be nested below the repository root.
    if os.environ.get('GIT_DIR') or os.environ.get('GIT_WORK_TREE'):
        return True
    path = Path(working_dir)
    try:
        return any((parent / '.git').exists() for parent in (path, *path.parents))
    except OSError:
        return True  # Let Git resolve unusual filesystem layouts itself.


def _context_window_text(value: Any) -> str:
    """上下文窗口归一成 "262144 tokens"；未知或非法一律空串（整行省略）。"""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"{value} tokens" if value > 0 else ""
    text = str(value or "").strip()
    return text


def gather_environment(version: str, model: str, cwd: str | Path | None = None, *, include_git: bool = True,
                       reasoning_label: str = "", context_window: int | str = "") -> Environment:
    try:
        working_dir = str(Path(cwd or os.getcwd()).resolve())
    except OSError:
        working_dir = str(cwd or "")

    git_status = ""
    if working_dir and include_git and _has_git_worktree(working_dir):
        try:
            # Filter discovery and status share one best-effort prompt budget.
            # Never fall back to running status without the inspection overrides.
            deadline = time.monotonic() + 2.0
            git = git_executable()
            env = inspection_environment(work_dir=working_dir, git=git)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("git status", 2.0)
            if sys.platform == "win32":
                result = subprocess.run(
                    [git, "status", "--porcelain"],
                    env=env,
                    cwd=working_dir,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=remaining,
                    check=False,
                    # pythonw has no console to inherit; keep this per-turn probe hidden.
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                result = subprocess.run(
                    [git, "status", "--porcelain"],
                    env=env,
                    cwd=working_dir,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=remaining,
                    check=False,
                )
            if result.returncode == 0 and (not result.stdout or result.stdout.endswith(b"\n")):
                # Porcelain quotes embedded newlines. Counting records as bytes
                # avoids a locale-dependent decode and a second copy of every path.
                changed = result.stdout.count(b"\n")
                git_status = f"{changed} 个文件有改动" if changed else "工作区干净"
        except (OSError, subprocess.SubprocessError):
            pass

    system = _system_name()
    project_python = ""
    for relative in (".venv/Scripts/python.exe", ".venv/bin/python", "venv/Scripts/python.exe", "venv/bin/python"):
        candidate = Path(working_dir) / relative
        if candidate.is_file():
            project_python = str(candidate)
            break
    if project_python:
        command_python: Path | None = Path(project_python).absolute()
    else:
        from ..python_runtime import command_python as select_command_python
        command_python = select_command_python(working_dir)
    return Environment(
        working_dir=working_dir,
        platform=system,
        date=date.today().isoformat(),
        git_status=git_status,
        version=version,
        model=model,
        shell=native_shell(),
        available_shells=_available_shells(),
        python_executable="" if getattr(sys, "frozen", False) else sys.executable,
        project_python=project_python,
        command_python=str(command_python) if command_python else "未检测到可用的 Python 解释器",
        reasoning=str(reasoning_label or "").strip(),
        context_window=_context_window_text(context_window),
    )
