"""Best-effort runtime context kept outside the cacheable system prompt."""

from __future__ import annotations

import os
import platform as platform_module
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Environment:
    working_dir: str
    platform: str
    date: str
    git_status: str
    version: str
    model: str

    def render(self) -> str:
        values = (
            ("工作目录", self.working_dir),
            ("操作系统", self.platform),
            ("日期", self.date),
            ("Git 状态", self.git_status),
            ("CodePulse 版本", self.version),
            ("当前模型", self.model),
        )
        return "运行环境：\n" + "\n".join(f"{key}: {value}" for key, value in values if value)


def gather_environment(version: str, model: str, cwd: str | Path | None = None) -> Environment:
    try:
        working_dir = str(Path(cwd or os.getcwd()).resolve())
    except OSError:
        working_dir = str(cwd or "")

    git_status = ""
    if working_dir:
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=working_dir,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                # pythonw has no console to inherit; keep this per-turn probe hidden.
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
            )
            if result.returncode == 0:
                changed = [line for line in result.stdout.splitlines() if line.strip()]
                git_status = f"{len(changed)} 个文件有改动" if changed else "工作区干净"
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        system = platform_module.system() or sys.platform
    except Exception:
        system = sys.platform
    return Environment(
        working_dir=working_dir,
        platform=system,
        date=date.today().isoformat(),
        git_status=git_status,
        version=version,
        model=model,
    )
