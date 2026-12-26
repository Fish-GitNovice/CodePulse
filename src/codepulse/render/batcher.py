"""Compatibility shim: FrameBatcher now lives in ``codepulse.desktop.chat.frame_batcher``.

Keeping this lazy re-export preserves existing callers and tests without leaking
any Qt/PySide6 import into the core ``codepulse.render`` package.
"""
from __future__ import annotations

import importlib
import time  # noqa: F401 — kept for legacy monkeypatch compatibility (test_frame_batcher.py)
from typing import Any


def __getattr__(name: str) -> Any:
    if name == "FrameBatcher":
        module = importlib.import_module("codepulse.desktop.chat.frame_batcher")
        return module.FrameBatcher
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({"FrameBatcher", "time"})
