"""Content-addressed message chains; snapshots store one immutable tail ID."""
from __future__ import annotations

import hashlib
import base64
import json
import os
from pathlib import Path
import re

from .mutations import atomic_write, win_long_path

_HASH = re.compile(r"[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9_-]{43}")


class MessageStore:
    def __init__(self, directory):
        self.directory = Path(directory) / "messages"
        self._resolved_dir = self.directory.resolve()
        self.known = set()
        self._seeded = False
        self._last_chain: list[tuple[str, str]] = []

    def _seed_known(self) -> None:
        if self._seeded:
            return
        self._seeded = True
        try:
            with os.scandir(win_long_path(self.directory)) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(".json"):
                        stem = name[:-5]
                        if _FILENAME.fullmatch(stem):
                            self.known.add(base64.urlsafe_b64decode(stem + "=").hex())
        except OSError:
            pass

    def _path(self, key):
        if not isinstance(key, str) or not _HASH.fullmatch(key):
            raise ValueError("检查点消息引用无效")
        # Full SHA-256 in a shorter, Windows-safe filename. Deep session paths
        # otherwise cross MAX_PATH merely by adding a hex digest filename.
        filename = base64.urlsafe_b64encode(bytes.fromhex(key)).decode("ascii").rstrip("=")
        path = self.directory / (filename + ".json")
        if not path.resolve().is_relative_to(self._resolved_dir):
            raise ValueError("检查点消息引用越界")
        return path

    def _put(self, value):
        self._seed_known()
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if key not in self.known:
            path = self._path(key)
            if not win_long_path(path).exists():
                atomic_write(path, raw)
            self.known.add(key)
        return key

    def save(self, messages):
        parent = None
        new_chain: list[tuple[str, str]] = []
        prev = self._last_chain
        matching = True
        for idx, message in enumerate(messages):
            msg_key = self._put(message)
            if matching and idx < len(prev) and prev[idx][0] == msg_key and prev[idx][1] in self.known:
                parent = prev[idx][1]
            else:
                matching = False
                parent = self._put({"parent": parent, "message": msg_key})
            new_chain.append((msg_key, parent))
        self._last_chain = new_chain
        return parent

    def _read(self, key):
        raw = win_long_path(self._path(key)).read_text(encoding="utf-8")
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

    def chain_counts(self, tail):
        """沿消息链回溯，返回 `{节点key: 从该节点到根的消息条数}`。

        供旧检查点延迟补消息数用：同一会话的各快照共享链的前缀，走一遍
        最新链就能顺带回答更早快照的条数。_read 自带哈希校验，损坏链在
        这里抛 ValueError，由调用方决定降级。
        """
        order: list[str] = []
        seen: set[str] = set()
        node = tail
        while node is not None:
            if node in seen:
                raise ValueError("检查点消息链存在循环")
            seen.add(node)
            parent = self._read(node).get("parent")
            order.append(node)
            node = parent
        total = len(order)
        return {item: total - idx for idx, item in enumerate(order)}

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
                    # A partial traversal cannot prove that any object is orphaned.
                    return
                keep.update((tail, message_key))
                tail = parent_key
        io_dir = win_long_path(self.directory)
        if io_dir.exists():
            try:
                with os.scandir(io_dir) as entries:
                    names = [entry.name for entry in entries if entry.name.endswith(".json")]
            except OSError:
                names = []
            for name in names:
                stem = name[:-5]
                if _FILENAME.fullmatch(stem) and base64.urlsafe_b64decode(stem + "=").hex() not in keep:
                    try:
                        win_long_path(self.directory / name).unlink(missing_ok=True)
                    except OSError:
                        pass
        self.known.intersection_update(keep)
