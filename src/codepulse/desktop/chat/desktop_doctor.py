"""Desktop self-diagnostics (/doctor): environment, logs, configs, and live MCP probes."""
from __future__ import annotations

from pathlib import Path
import sys

from codepulse.desktop.shell.desktop_logging import desktop_log_path
from codepulse.doctor import (
    describe_yaml_file as _describe_yaml_file,
    resolve_stdio_command as _resolve_stdio_command,
    run_doctor_check as _run_core_doctor_check,
)


def _stderr_status() -> str:
    err = sys.stderr
    if err is None:
        return "未挂载（None）"
    if type(err).__name__ == "_StderrLoggerStream":
        return "已接管并写入 desktop.log"
    return "标准错误流可用"


async def run_doctor_check(
    project: Path | str,
    *,
    user_config: Path | str | None = None,
    log_dir: Path | str | None = None,
    active_cwd: Path | str | None = None,
    model_name: str = "",
    permission_mode: str = "",
    probe_mcp: bool = True,
) -> tuple[str, list[tuple[str, str]]]:
    """Collect host, config, log, and MCP diagnostics for Desktop ``/doctor``."""
    return await _run_core_doctor_check(
        project,
        user_config=user_config,
        log_dir=log_dir,
        log_path=desktop_log_path(log_dir),
        stderr_status=_stderr_status(),
        active_cwd=active_cwd,
        model_name=model_name,
        permission_mode=permission_mode,
        probe_mcp=probe_mcp,
    )


__all__ = [
    "_describe_yaml_file",
    "_resolve_stdio_command",
    "_stderr_status",
    "run_doctor_check",
]
