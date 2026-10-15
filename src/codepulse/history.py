"""Persistent prompt history (separate from API conversation history)."""
from __future__ import annotations

import json
from pathlib import Path

from .memory.manager import atomic_write

MAX_ENTRIES = 200
FILENAME = "prompt_history.jsonl"


def load(directory: str | Path) -> list[str]:
    history = []
    try:
        with (Path(directory) / FILENAME).open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    text = json.loads(line).get("text")
                    if isinstance(text, str) and text.strip():
                        history.append(text)
                except (ValueError, AttributeError):
                    continue
    except (OSError, UnicodeError):
        pass
    return history[-MAX_ENTRIES:]


def append(directory: str | Path, text: str) -> None:
    text = text.strip()
    if not text:
        return
    entries = load(directory)
    if not entries or entries[-1] != text:
        entries.append(text)
    atomic_write(Path(directory) / FILENAME, "".join(json.dumps({"text": item}, ensure_ascii=False) + "\n" for item in entries[-MAX_ENTRIES:]))
