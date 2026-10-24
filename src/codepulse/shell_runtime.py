"""Shell identity and argv shared by command execution and permission checks."""
from __future__ import annotations

import base64
import os
import shutil

SHELL_NAMES = ("cmd", "powershell", "pwsh", "sh", "bash")


def native_shell() -> str:
    return "cmd" if os.name == "nt" else "sh"


def command_identity(command: str, shell: str | None = None) -> str:
    name = shell or native_shell()
    # Existing exact grants remain valid for the original interpreter only.
    return command if name == native_shell() else f"[{name}] {command}"


def shell_argv(command: str, shell: str | None = None) -> tuple[str, list[str]]:
    name = shell or native_shell()
    if name not in SHELL_NAMES:
        raise ValueError(f"未知 Shell：{name}")
    executable = shutil.which(name)
    if not executable:
        raise FileNotFoundError(f"找不到 Shell：{name}；请使用运行环境中已提供的 Shell")
    if name == "cmd":
        # The caller uses create_subprocess_shell to retain cmd/CRT quoting.
        return name, [executable]
    if name in {"powershell", "pwsh"}:
        # Transport the approved source verbatim, without another cmd quoting layer.
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$OutputEncoding = [Console]::OutputEncoding\n"
            + command
            + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return name, [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand", encoded]
    return name, [executable, "-c", command]
