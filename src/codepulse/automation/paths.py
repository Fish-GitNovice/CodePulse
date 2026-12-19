"""User-owned automation data is kept out of project/repository files."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess

from .. import userdirs
from ..child_env import runtime_environment


_RESTRICTED_PATHS: dict[str, tuple[int, int, int]] = {}


def restrict_to_current_user(path: Path) -> None:
    """Restrict a file or directory to the current OS account only."""
    try:
        resolved = path.resolve()
        st = resolved.stat()
        fingerprint = (st.st_dev, st.st_ino, st.st_ctime_ns)
        cache_key = os.path.normcase(str(resolved))
    except OSError:
        resolved, fingerprint, cache_key = path, None, ''
    if cache_key and _RESTRICTED_PATHS.get(cache_key) == fingerprint:
        return
    if os.name != 'nt':
        mode = 0o700 if resolved.is_dir() else 0o600
        resolved.chmod(mode)
        if cache_key and fingerprint is not None:
            _RESTRICTED_PATHS[cache_key] = fingerprint
        return
    account = os.environ.get('USERNAME') or ''
    domain = os.environ.get('USERDOMAIN') or ''
    if not account:
        import getpass

        try:
            account = getpass.getuser() or ''
        except Exception:
            account = ''
    if not account:
        logging.getLogger(__name__).warning('无法确定当前用户名，跳过收紧 %s 的访问权限', path)
        return
    principal = f'{domain}\\{account}' if domain else account
    grant = f'{principal}:(OI)(CI)F' if resolved.is_dir() else f'{principal}:F'
    from .spawn import windows_hidden_process_kwargs
    try:
        res = subprocess.run(
            ['icacls', str(resolved), '/inheritance:r', '/grant:r', grant],
            capture_output=True, timeout=10, check=False,
            env=runtime_environment(),
            **windows_hidden_process_kwargs(),
        )
        if res.returncode != 0:
            logging.getLogger(__name__).warning(
                '无法收紧 %s 的访问权限：icacls 退出码 %s', path, res.returncode
            )
        elif cache_key and fingerprint is not None:
            _RESTRICTED_PATHS[cache_key] = fingerprint
    except (OSError, subprocess.SubprocessError) as exc:
        logging.getLogger(__name__).warning('无法收紧 %s 的访问权限：%s', path, exc)


def automation_home() -> Path:
    override = os.environ.get('CODEPULSE_AUTOMATION_HOME', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    return (userdirs.home() / 'automation').resolve()


def ensure_home(home: Path) -> Path:
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    restrict_to_current_user(home)
    return home
