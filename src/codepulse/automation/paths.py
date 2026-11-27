"""User-owned automation data is kept out of project/repository files."""
from __future__ import annotations

import os
from pathlib import Path

from .. import userdirs


def automation_home() -> Path:
    override = os.environ.get('CODEPULSE_AUTOMATION_HOME', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    return (userdirs.home() / 'automation').resolve()


def ensure_home(home: Path) -> Path:
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        home.chmod(0o700)
    return home
