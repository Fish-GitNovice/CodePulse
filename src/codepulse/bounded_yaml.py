"""Resource limits for repository YAML and user-owned authorization records."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent, ScalarEvent

MAX_BYTES = 4 * 1024 * 1024
MAX_EVENTS = 100_000
MAX_DEPTH = 64


class BoundedSafeLoader(yaml.SafeLoader):
    """Count expanded aliases as well as literal nodes, before construction."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._count = 0
        self._collections: list[tuple[str | None, int, int]] = []
        self._anchors: dict[str, tuple[int, int]] = {}

    def get_event(self):
        event = super().get_event()
        self._count += 1
        height = 0
        if isinstance(event, CollectionStartEvent):
            self._collections.append((event.anchor, self._count, 0))
        elif isinstance(event, CollectionEndEvent):
            anchor, start, child_height = self._collections.pop()
            height = child_height + 1
            if anchor is not None:
                self._anchors[anchor] = (self._count - start + 1, height)
        elif isinstance(event, ScalarEvent) and event.anchor is not None:
            self._anchors[event.anchor] = (1, 0)
        elif isinstance(event, AliasEvent):
            if event.anchor not in self._anchors:
                raise yaml.YAMLError("YAML 不允许循环引用或未定义的别名")
            cost, height = self._anchors[event.anchor]
            self._count += cost - 1
        if len(self._collections) + height > MAX_DEPTH or self._count > MAX_EVENTS:
            raise yaml.YAMLError("YAML 嵌套或展开节点数量超过安全上限")
        if height and self._collections:
            name, start, previous = self._collections[-1]
            self._collections[-1] = (name, start, max(height, previous))
        return event


def read_bytes(path: Path) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise yaml.YAMLError("YAML 文件超过 4 MiB 上限")
    return raw


def loads(text: str) -> Any:
    if len(text) > MAX_BYTES:
        raise yaml.YAMLError("YAML 内容过长")
    try:
        return yaml.load(text, Loader=BoundedSafeLoader)
    except (ValueError, RecursionError, OverflowError) as exc:
        raise yaml.YAMLError("YAML 内容无效或过于复杂") from exc


def load(path: Path) -> Any:
    return loads(read_bytes(path).decode("utf-8"))


def dump(data: Any, *, sort_keys: bool = True) -> str:
    """Never replace a valid policy with a document that cannot be read back."""
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=sort_keys)
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("YAML 文件超过 4 MiB 上限，已保留原文件")
    try:
        loads(text)
    except yaml.YAMLError as exc:
        raise ValueError("YAML 内容过于复杂，已保留原文件") from exc
    return text
