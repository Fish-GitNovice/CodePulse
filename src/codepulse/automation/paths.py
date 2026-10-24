"""User-owned automation data is kept out of project/repository files."""
from __future__ import annotations

import os
from pathlib import Path


def automation_home() -> Path:
    return Path(os.environ.get('CODEPULSE_AUTOMATION_HOME') or Path.home() / '.codepulse' / 'automation').resolve()


def ensure_home(home: Path) -> Path:
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        home.chmod(0o700)
    return home
