"""Keep machine-driven Git inspection from executing repository-configured hooks."""
from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .child_env import filtered_environment
from .shell_runtime import which_without_cwd


_OVERRIDES = frozenset({
    "GIT_DIR", "GIT_EXEC_PATH", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_EXTERNAL_DIFF",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
})


def _non_interactive_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Git cannot stop to ask a question, and cannot be shadowed by the repo."""
    env = filtered_environment() if base is None else dict(base)
    for name in list(env):
        key = name.upper()
        if key in _OVERRIDES or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            del env[name]
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_PAGER"] = "cat"
    # cmd otherwise searches the working directory before PATH, allowing a
    # project-local git.cmd/python.cmd to impersonate an installed program.
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def git_executable(path: str | None = None) -> str:
    """Resolve a native Git binary independently of the repository's cwd."""
    search = os.environ.get("PATH", "") if path is None else path
    dirs = [entry for entry in search.split(os.pathsep) if Path(entry).is_absolute()]
    git = which_without_cwd("git.exe" if os.name == "nt" else "git", path=os.pathsep.join(dirs))
    if not git or not Path(git).is_absolute():
        raise FileNotFoundError("未找到 Git，请检查 PATH 中的绝对路径")
    return git


def _filter_overrides(work_dir: str | Path, env: dict[str, str], git: str) -> list[tuple[str, str]]:
    """Git has no wildcard override for filter.<driver>.clean. Discover names only."""
    try:
        result = subprocess.run(
            [git, "config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"],
            cwd=work_dir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 1 and not result.stdout:
            return []
        if result.returncode or len(result.stdout) > 32768:
            raise OSError("无法安全读取 Git 过滤器配置")
        drivers = {key.rsplit(".", 1)[0] for key in result.stdout.decode("utf-8").split("\0") if key}
    except (subprocess.SubprocessError, UnicodeError) as exc:
        raise OSError("无法安全读取 Git 过滤器配置") from exc
    if len(drivers) > 64 or any("\n" in key or "\r" in key or "=" in key for key in drivers):
        raise OSError("Git 过滤器配置无效或过多")
    return [(f"{driver}.{setting}", value) for driver in sorted(drivers)
            for setting, value in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false"))]


def inspection_environment(base: Mapping[str, str] | None = None, *,
                           work_dir: str | Path | None = None, git: str | None = None) -> dict[str, str]:
    """Override hook/config execution for probes, never for approved user scripts.

    ``status`` and ``ls-files`` can invoke core.fsmonitor and post-index-change
    hooks. A read-only command name alone is therefore not a safety boundary.
    Command-scoped configuration wins over repository and global settings.
    """
    env = _non_interactive_environment(base)
    # Read-only probes (git status / ls-files) must not take optional index locks
    # or rewrite .git/index mtime, which would otherwise contend with user git
    # commands and invalidate FileListCache across consecutive turns.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    settings = [
        ("core.fsmonitor", "false"),
        ("core.hooksPath", os.devnull),
        ("core.pager", "cat"),
        ("log.showSignature", "false"),
        ("gpg.program", ""),
        ("diff.external", ""),
    ]
    if work_dir is not None:
        settings.extend(_filter_overrides(work_dir, env, git or git_executable(env.get("PATH"))))
    for count, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    return env


def config_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read the configuration the user actually wrote.

    The overrides injected by :func:`inspection_environment` are themselves
    command-scoped configuration. Running ``git config --get core.hooksPath``
    under them answers with the sentinel (``nul`` on Windows) instead of the
    user's value, because the injected key wins — a query must not be able to
    read back its own sandbox. Drop every inherited ``GIT_CONFIG_*`` entry so
    the answer comes from local / global / system config only, while keeping
    the non-interactive hardening.
    """
    env = _non_interactive_environment(base)
    for name in [name for name in env if name.upper().startswith("GIT_CONFIG_")]:
        env.pop(name, None)
    return env


__all__ = ["config_environment", "inspection_environment"]
