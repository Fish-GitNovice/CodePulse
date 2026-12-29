"""已激活 Skill 列表：跨轮持有正文，每次请求作为有来源的临时参考装配。"""
from __future__ import annotations

import threading

from .types import ActiveEntry
from ..prompt.budget import ACTIVE_SKILL_BYTES, ACTIVE_SKILLS_BYTES, data_json


class ActiveSkills:
    """保持激活顺序；重复激活同名 Skill 时原位更新正文。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[ActiveEntry] = []
        self._index: dict[str, int] = {}
        self._sources: dict[str, tuple[str, str]] = {}

    def _validate(self, name: str, body: str, source: str, path: str) -> None:
        def size(n: str, b: str, s: str, p: str) -> int:
            return len(data_json({'name': n, 'body': b, 'source': s, 'path': p}).encode('utf-8'))
        amount = size(name, body, source, path)
        if amount > ACTIVE_SKILL_BYTES:
            raise ValueError(f'Skill {name} 正文超过 {ACTIVE_SKILL_BYTES} 字节注入预算，请拆分正文并将详情移入参考文件。')
        total = 2 + 2 * len(self._entries) + amount + sum(size(entry.name, entry.body, *self._sources[entry.name])
                             for entry in self._entries if entry.name != name)
        if total > ACTIVE_SKILLS_BYTES or (name not in self._index and len(self._entries) >= 16):
            raise ValueError('已激活 Skill 总量超过预算，请开始新会话或减少同时激活的 Skill。')

    def validate(self, name: str, body: str, *, source: str = 'unspecified', path: str = '') -> None:
        with self._lock:
            self._validate(name, body, source, path)

    def activate(self, name: str, body: str, *, source: str = 'unspecified', path: str = '') -> None:
        with self._lock:
            self._validate(name, body, source, path)
            position = self._index.get(name)
            if position is not None:
                self._entries[position] = ActiveEntry(name, body)
            else:
                self._index[name] = len(self._entries)
                self._entries.append(ActiveEntry(name, body))
            self._sources[name] = (source, path)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._index.clear()
            self._sources.clear()

    def deactivate(self, name: str) -> bool:
        """停用单个 Skill，返回是否真的移除。

        删掉中间一条之后 `_index` 里后面的下标全部失效，所以必须重建；只
        `del` 不重建会让下一次「重复激活同名」写到别人的位置上。
        """
        with self._lock:
            position = self._index.get(name)
            if position is None:
                return False
            del self._entries[position]
            self._sources.pop(name, None)
            self._index = {entry.name: index for index, entry in enumerate(self._entries)}
            return True

    def snapshot(self) -> list[ActiveEntry]:
        with self._lock:
            return list(self._entries)

    def names(self) -> list[str]:
        with self._lock:
            return [entry.name for entry in self._entries]

    def prompt_entries(self) -> list[dict[str, str]]:
        with self._lock:
            return [{'name': entry.name, 'body': entry.body,
                     'source': self._sources[entry.name][0], 'path': self._sources[entry.name][1]}
                    for entry in self._entries]

    def clone(self) -> ActiveSkills:
        """Return an isolated copy so child subagents inherit active SOPs without mutating parent state."""
        copied = ActiveSkills()
        with self._lock:
            copied._entries = list(self._entries)
            copied._index = dict(self._index)
            copied._sources = dict(self._sources)
        return copied
