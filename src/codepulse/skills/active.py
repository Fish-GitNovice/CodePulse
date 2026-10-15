"""已激活 Skill 列表：跨轮持有 SOP 正文，每轮重建环境上下文时重新装配。"""
from __future__ import annotations

import threading

from .types import ActiveEntry


class ActiveSkills:
    """保持激活顺序；重复激活同名 Skill 时原位更新正文。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[ActiveEntry] = []
        self._index: dict[str, int] = {}

    def activate(self, name: str, body: str) -> None:
        with self._lock:
            position = self._index.get(name)
            if position is not None:
                self._entries[position] = ActiveEntry(name, body)
            else:
                self._index[name] = len(self._entries)
                self._entries.append(ActiveEntry(name, body))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._index.clear()

    def snapshot(self) -> list[ActiveEntry]:
        with self._lock:
            return list(self._entries)

    def names(self) -> list[str]:
        with self._lock:
            return [entry.name for entry in self._entries]
