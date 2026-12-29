"""Auto-start helper for the loopback SQLite authentication service."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .session import AuthConfig, LocalServiceUnavailableError

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_LOG_BYTES = 2 * 1024 * 1024
_LOG_BACKUP_COUNT = 2


def _rotate_log_if_needed(
    log_path: Path,
    *,
    max_bytes: int = _MAX_LOG_BYTES,
    backup_count: int = _LOG_BACKUP_COUNT,
) -> None:
    """Rotate ``account/server.log`` before appending when it exceeds ``max_bytes``."""
    try:
        if not log_path.is_file() or log_path.stat().st_size < max_bytes:
            return
        if backup_count <= 0:
            log_path.unlink(missing_ok=True)
            return
        for idx in range(backup_count, 0, -1):
            src = log_path if idx == 1 else log_path.with_name(f"{log_path.name}.{idx - 1}")
            dst = log_path.with_name(f"{log_path.name}.{idx}")
            if src.is_file():
                src.replace(dst)
    except OSError:
        pass


def _health_state(server_url: str, timeout: float = 0.8) -> str:
    """Return ``'ok'``, ``'conflict'`` (another HTTP service answered), or ``'down'``."""
    try:
        resp = httpx.get(f"{server_url.rstrip('/')}/health", timeout=timeout, trust_env=False)
    except httpx.HTTPError:
        return "down"
    try:
        data = resp.json()
    except ValueError:
        return "conflict"
    if resp.status_code == 200 and isinstance(data, dict) and data.get("ok") is True and data.get("service") == "codepulse-auth-sqlite":
        return "ok"
    return "conflict"


def _health_ok(server_url: str, timeout: float = 0.8) -> bool:
    return _health_state(server_url, timeout=timeout) == "ok"


def ensure_local_service(config: AuthConfig, account_dir: Path, *, wait_seconds: float = 6.0) -> None:
    """Start ``codepulse.account.server`` if *config* points to loopback and is down."""
    if not config.is_local or not config.auto_start_local:
        return
    state = _health_state(config.server_url)
    if state == "ok":
        return

    parsed = urlsplit(config.server_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if state == "conflict":
        raise LocalServiceUnavailableError(
            f"端口 {port} 已被其他本地服务占用，无法启动登录服务（可在账号设置中切换服务地址或先停止旧服务）"
        )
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
    from ..child_env import filtered_environment

    env = filtered_environment()
    env.setdefault("PYTHONUTF8", "1")
    try:
        _rotate_log_if_needed(log_path)
        with open(log_path, "ab") as log_file:
            if sys.platform == "win32":
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env=env,
                    close_fds=True,
                    creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
                )
            else:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env=env,
                    close_fds=True,
                    start_new_session=True,
                )
    except OSError as exc:
        raise LocalServiceUnavailableError(f"无法启动本地登录服务：{exc}") from exc

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        cur = _health_state(config.server_url, timeout=0.6)
        if cur == "ok":
            return
        if cur == "conflict":
            raise LocalServiceUnavailableError(
                f"端口 {port} 已被其他本地服务占用，无法启动登录服务"
            )
        if proc.poll() is not None:
            raise LocalServiceUnavailableError(
                f"本地登录服务启动失败（端口 {port}），请查看 {log_path}"
            )
        time.sleep(0.15)
    raise LocalServiceUnavailableError(
        f"本地登录服务启动超时（端口 {port}），请查看 {log_path}"
    )
