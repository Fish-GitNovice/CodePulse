"""Keep machine-driven Git inspection from executing repository-configured hooks."""
from __future__ import annotations

import os
from collections.abc import Mapping

from .child_env import filtered_environment


def _non_interactive_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Git cannot stop to ask a question, and cannot be shadowed by the repo."""
    env = filtered_environment() if base is None else dict(base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_PAGER"] = "cat"
    # cmd otherwise searches the working directory before PATH, allowing a
    # project-local git.cmd/python.cmd to impersonate an installed program.
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def inspection_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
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
    # This legacy variable is applied after GIT_CONFIG_COUNT by Git and could
    # override the protections below. Other ordinary Git settings are retained.
    env.pop("GIT_CONFIG_PARAMETERS", None)
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    if not 0 <= count <= 1000:
        count = 0
    for key, value in (
        ("core.fsmonitor", "false"),
        ("core.hooksPath", os.devnull),
        ("core.pager", "cat"),
        ("log.showSignature", "false"),
        ("gpg.program", ""),
        ("diff.external", ""),
    ):
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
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
    for name in [name for name in env if name.startswith("GIT_CONFIG_")]:
        env.pop(name, None)
    return env


__all__ = ["config_environment", "inspection_environment"]
