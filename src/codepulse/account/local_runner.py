"""Auto-start helper for the loopback SQLite authentication service."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .session import AuthConfig, LocalServiceUnavailableError

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _health_ok(server_url: str, timeout: float = 0.8) -> bool:
    try:
        resp = httpx.get(f"{server_url.rstrip('/')}/health", timeout=timeout, trust_env=False)
        if resp.status_code != 200:
            return False
        data = resp.json()
        return bool(isinstance(data, dict) and data.get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


def ensure_local_service(config: AuthConfig, account_dir: Path, *, wait_seconds: float = 6.0) -> None:
    """Start ``codepulse.account.server`` if *config* points to loopback and is down."""
    if not config.is_local or not config.auto_start_local:
        return
    if _health_ok(config.server_url):
        return

    parsed = urlsplit(config.server_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme != "http":
        raise LocalServiceUnavailableError("本地登录服务仅支持 http:// 自动启动")

    account_dir.mkdir(parents=True, exist_ok=True)
    db_path = account_dir / "auth.db"
    log_path = account_dir / "server.log"

    cmd = [
        sys.executable,
        "-m",
        "codepulse.account.server",
        "--host",
        host,
        "--port",
        str(port),
        "--db",
        str(db_path),
    ]
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True

    try:
        with open(log_path, "ab") as log_file:
            subprocess.Popen(cmd, stdout=log_file, stderr=log_file, **kwargs)  # type: ignore[arg-type]
    except OSError as exc:
        raise LocalServiceUnavailableError(f"无法启动本地登录服务：{exc}") from exc

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if _health_ok(config.server_url, timeout=0.6):
            return
        time.sleep(0.15)
    raise LocalServiceUnavailableError(
        f"本地登录服务启动超时（端口 {port}），请查看 {log_path}"
    )
