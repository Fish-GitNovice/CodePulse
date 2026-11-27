"""Content-addressed message chains; snapshots store one immutable tail ID."""
from __future__ import annotations

import hashlib
import base64
import json
from pathlib import Path
import re

from .memory.manager import atomic_write

_HASH = re.compile(r"[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9_-]{43}")


class MessageStore:
    def __init__(self, directory):
        self.directory = Path(directory) / "messages"
        self.known = set()

    def _path(self, key):
        if not isinstance(key, str) or not _HASH.fullmatch(key):
            raise ValueError("检查点消息引用无效")
        # Full SHA-256 in a shorter, Windows-safe filename. Deep session paths
        # otherwise cross MAX_PATH merely by adding a hex digest filename.
        filename = base64.urlsafe_b64encode(bytes.fromhex(key)).decode("ascii").rstrip("=")
        path = self.directory / (filename + ".json")
        if not path.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError("检查点消息引用越界")
        return path

    def _put(self, value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if key not in self.known:
            path = self._path(key)
            if not path.exists():
                atomic_write(path, raw)
            self.known.add(key)
        return key

    def save(self, messages):
        parent = None
        for message in messages:
            parent = self._put({"parent": parent, "message": self._put(message)})
        return parent

    def _read(self, key):
        raw = self._path(key).read_text(encoding="utf-8")
        if hashlib.sha256(raw.encode("utf-8")).hexdigest() != key:
            raise ValueError("检查点消息内容校验失败")
        return json.loads(raw)

    def load(self, tail):
        messages, visited = [], set()
        while tail is not None:
            if tail in visited:
                raise ValueError("检查点消息链存在循环")
            visited.add(tail)
            node = self._read(tail)
            messages.append(self._read(node["message"]))
            tail = node["parent"]
        return list(reversed(messages))

    def collect(self, tails):
        """Remove only our hash-named, no-longer-referenced immutable objects."""
        keep = set()
        for tail in tails:
            while tail is not None and tail not in keep:
                try:
                    node = self._read(tail)
                    message_key = node["message"]
                    parent_key = node["parent"]
                except (OSError, ValueError, KeyError, TypeError):
                    break
                keep.update((tail, message_key))
                tail = parent_key
        if self.directory.exists():
            for path in self.directory.glob("*.json"):
                if _FILENAME.fullmatch(path.stem) and base64.urlsafe_b64decode(path.stem + "=").hex() not in keep:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
        self.known.intersection_update(keep)
