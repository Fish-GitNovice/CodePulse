"""执行后端探测；选定后不静默降级。"""
from __future__ import annotations

import os
import shutil
from enum import StrEnum
from typing import Mapping


class BackendType(StrEnum):
    IN_PROCESS = "in-process"
    TMUX = "tmux"
    ITERM2 = "iterm2"


def detect_backend(env: Mapping[str, str] | None = None, which=None) -> BackendType:
    env = os.environ if env is None else env
    which = shutil.which if which is None else which
    if env.get("TMUX"):
        return BackendType.TMUX
    if env.get("TERM_PROGRAM") == "iTerm.app" and which("it2"):
        return BackendType.ITERM2
    if which("tmux"):
        return BackendType.TMUX
    return BackendType.IN_PROCESS
