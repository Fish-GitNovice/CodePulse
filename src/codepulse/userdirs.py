"""Resolve CodePulse's per-user state directory.

Every security-sensitive user-level file (permission defaults, trust stores,
the global model config) must live outside the project so a cloned repository
cannot ship its own trust decisions.  Centralising the location here also lets
tests redirect the whole user state tree with ``CODEPULSE_HOME`` instead of
monkeypatching half a dozen module constants.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_HOME = "CODEPULSE_HOME"


def home() -> Path:
    """The user-level CodePulse directory (default ``~/.codepulse``)."""
    override = os.environ.get(ENV_HOME, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".codepulse"


def path(name: str) -> Path:
    return home() / name
