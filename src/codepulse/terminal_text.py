"""Shared terminal escape sanitization utilities for headless and TUI output."""
from __future__ import annotations

import re

_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
    r"|\x1b[@-_]"
    r"|\x9b[0-9;?]*[ -/]*[@-~]"
    r"|\x9d[^\x07\x9c]*(?:\x07|\x9c)"
)


def strip_terminal_escapes(text: str) -> str:
    """Strip ANSI/OSC/CSI escape sequences and C0/C1 control chars (keeping \\n and \\t)."""
    if not text:
        return ""
    cleaned = _TERMINAL_ESCAPE_RE.sub("", text)
    return "".join(
        ch for ch in cleaned
        if ch in "\n\t" or (ord(ch) >= 32 and not (0x7F <= ord(ch) <= 0x9F))
    )
