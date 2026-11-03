"""Small thread-safe inbox; only the owning agent mutates its conversation."""
from collections import deque
from threading import Lock
from typing import Callable
from uuid import uuid4


class SteeringInbox:
    def __init__(self, persist: Callable[[str], str] | None = None) -> None:
        self._lock = Lock()
        self._items: deque[tuple[str, str]] = deque()
        self._closed = False
        self._persist = persist

    def submit(self, text: str) -> bool:
        if not isinstance(text, str) or not text.strip() or len(text) > 32000:
            return False
        with self._lock:
            if self._closed or len(self._items) >= 16:
                return False
            text = text.strip()
            identity = self._persist(text) if self._persist is not None else uuid4().hex
            if not identity:
                return False
            self._items.append((identity, text))
            return True

    @property
    def pending(self) -> bool:
        with self._lock:
            return bool(self._items)

    def drain(self) -> list[str]:
        return [text for _, text in self.drain_entries()]

    def drain_entries(self) -> list[tuple[str, str]]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items

    def finish_if_empty(self) -> bool:
        with self._lock:
            if self._items:
                return False
            self._closed = True
            return True

    def open(self) -> None:
        with self._lock:
            self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
