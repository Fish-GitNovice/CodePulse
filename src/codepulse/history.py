"""Persistent prompt history (separate from API conversation history)."""
from __future__ import annotations

import json
from pathlib import Path

from .mutations import atomic_write, file_lock
from .secret_guard import redact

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


def append_memory(entries: list[str], text: str) -> tuple[list[str], bool]:
    text = text.strip()
    if not text:
        return list(entries[-MAX_ENTRIES:]), False
    # 输入框历史不经任何工具，用户直接粘贴的密钥会原样落盘并跨会话保留
    # （2026-11-18 审计 L-2）。这里只服务输入框的补全回放，落盘前统一脱敏，
    # 不参与对话上下文，掩码不影响任何模型输入。
    text = redact(text)[0]
    updated = list(entries)
    changed = not updated or updated[-1] != text
    if changed:
        updated.append(text)
    return updated[-MAX_ENTRIES:], changed


def record_input(host, project: Path, text: str) -> None:
    """Update this window immediately. Only the locked disk append can decide global duplicates."""
    if not text.strip():
        return
    host.prompt_history, _ = append_memory(host.prompt_history, text)
    if getattr(host, "input", None) is not None:
        host.input.history = host.prompt_history
    host._enqueue_persist(append, project / ".codepulse", host.prompt_history[-1])


def save(directory: str | Path, entries: list[str], *, durable: bool = False) -> None:
    target = Path(directory) / FILENAME
    with file_lock(target):
        atomic_write(
            target,
            "".join(json.dumps({"text": item}, ensure_ascii=False) + "\n" for item in entries[-MAX_ENTRIES:]),
            durable=durable,
        )


def append(directory: str | Path, text: str, *, durable: bool = False) -> list[str]:
    target = Path(directory) / FILENAME
    with file_lock(target):
        entries, changed = append_memory(load(directory), text)
        if not text.strip():
            return entries
        if changed or not target.exists():
            atomic_write(
                target,
                "".join(json.dumps({"text": item}, ensure_ascii=False) + "\n" for item in entries[-MAX_ENTRIES:]),
                durable=durable,
            )
        return entries
