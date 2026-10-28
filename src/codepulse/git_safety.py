"""Keep machine-driven Git inspection from executing repository-configured hooks."""
from __future__ import annotations

import os
from collections.abc import Mapping


def inspection_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Override hook/config execution for probes, never for approved user scripts.

    ``status`` and ``ls-files`` can invoke core.fsmonitor and post-index-change
    hooks. A read-only command name alone is therefore not a safety boundary.
    Command-scoped configuration wins over repository and global settings.
    """
    env = dict(os.environ if base is None else base)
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
    ):
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["GIT_PAGER"] = "cat"
    # cmd otherwise searches the working directory before PATH, allowing a
    # project-local git.cmd/python.cmd to impersonate an installed program.
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env
