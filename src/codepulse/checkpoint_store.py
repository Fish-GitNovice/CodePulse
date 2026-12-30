"""Content-addressed message chains; snapshots store one immutable tail ID."""
from __future__ import annotations

import hashlib
import base64
from contextlib import contextmanager
import json
import os
import time
from pathlib import Path
import re
import stat

from .mutations import atomic_write, win_long_path

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    _final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    _final_path.restype = wintypes.DWORD

    def _read_windows_file(path: Path, directory: Path) -> bytes:
        # Reject redirected files before open. Check the handle itself before
        # reading so a rename cannot swap the validated file with another one.
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("检查点消息引用越界")
        # A node is always read to EOF once. Avoid a per-node buffered reader.
        with path.open("rb", buffering=0) as stream:
            handle = msvcrt.get_osfhandle(stream.fileno())
            buffer = ctypes.create_unicode_buffer(512)
            length = _final_path(handle, buffer, len(buffer), 0)
            if length >= len(buffer):
                buffer = ctypes.create_unicode_buffer(length + 1)
                length = _final_path(handle, buffer, len(buffer), 0)
            if not length or length >= len(buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            # Compare the handle's actual parent, not the path passed to open.
            # Avoid parsing another Path unless the spelling differs.
            actual = buffer.value
            if actual.rpartition('\\')[0] != str(directory) and Path(actual).parent != directory:
                raise ValueError("检查点消息引用越界")
            return stream.read()

_HASH = re.compile(r"[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9_-]{43}")
_INLINE_TOOL_BYTES = 16 * 1024


class CollectionProgress:
    """Partial reachability scan, valid for one journal generation only."""

    def __init__(self) -> None:
        self.expired: dict[str, str] | None = None
        self.visited: set[str] = set()
        self.resume: str | None = None


class MessageStore:
    def __init__(self, directory):
        self.directory = Path(directory) / "messages"
        self._resolved_dir = self.directory.resolve()
        self._handle_dir = win_long_path(self._resolved_dir, force=True)
        self.known = set()
        self._seeded = False
        self._last_chain: list[tuple[str, str]] = []
        self._dir_checked = 0

    @contextmanager
    def checked_dir(self):
        """Verify ``self.directory`` once across a batch of content-addressed writes."""
        if self._dir_checked == 0:
            try:
                self.directory.lstat()
            except FileNotFoundError:
                pass
            else:
                if self.directory.resolve() != self._resolved_dir:
                    raise ValueError("检查点消息目录越界")
        self._dir_checked += 1
        try:
            yield
        finally:
            self._dir_checked -= 1

    def _safe_target(self, key: str) -> Path:
        filename = self._filename(key)
        if self._dir_checked > 0:
            target = self._handle_dir / filename
            try:
                info = target.lstat()
            except FileNotFoundError:
                return target
            reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            if not stat.S_ISREG(info.st_mode) or (reparse and (getattr(info, "st_file_attributes", 0) & reparse)):
                raise ValueError("检查点消息引用越界")
            return target
        return win_long_path(self._path(key))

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

    @staticmethod
    def _filename(key):
        if not isinstance(key, str) or not _HASH.fullmatch(key):
            raise ValueError("检查点消息引用无效")
        # Full SHA-256 in a shorter, Windows-safe filename. Deep session paths
        # otherwise cross MAX_PATH merely by adding a hex digest filename.
        filename = base64.urlsafe_b64encode(bytes.fromhex(key)).decode("ascii").rstrip("=")
        return filename + ".json"

    def _path(self, key):
        path = self.directory / self._filename(key)
        if not path.resolve().is_relative_to(self._resolved_dir):
            raise ValueError("检查点消息引用越界")
        return path

    def _put(self, value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return self._publish(raw)

    def _publish(self, raw):
        self._seed_known()
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if key not in self.known:
            target = self._safe_target(key)
            if not target.exists():
                atomic_write(target, raw)
            self.known.add(key)
        return key

    def put_journal_node(self, parent, message):
        # Small tool exchanges contain a call ID and are normally unique.
        # Publish body and edge as one hash-verified object before the SQLite
        # commit. Keep large payloads shareable across branches as before.
        if message.get("tool_uses") or message.get("tool_results"):
            raw = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if len(raw) <= _INLINE_TOOL_BYTES and len(raw.encode("utf-8")) <= _INLINE_TOOL_BYTES:
                # Reuse the canonical body from the size check. The outer keys
                # stay sorted exactly as in _put, including the JSON parent.
                return self._publish('{"inline_tool":' + raw + ',"parent":' + json.dumps(parent) + '}')
            key = self._publish(raw)
        else:
            key = self._put(message)
        return self._put({"parent": parent, "message": key})

    @staticmethod
    def _message_key(node):
        if "inline_tool" in node:
            inline = node["inline_tool"]
            if ("message" in node or not isinstance(inline, dict)
                    or not (inline.get("tool_uses") or inline.get("tool_results"))):
                raise ValueError("检查点工具消息无效")
            return None
        key = node["message"]
        if not isinstance(key, str) or not _HASH.fullmatch(key):
            raise ValueError("检查点消息引用无效")
        return key

    def save(self, messages):
        parent = None
        new_chain: list[tuple[str, str]] = []
        prev = self._last_chain
        matching = True
        with self.checked_dir():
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
        if os.name == "nt" and not str(self._resolved_dir).startswith("\\\\"):
            raw = _read_windows_file(self._handle_dir / self._filename(key), self._handle_dir)
        else:
            raw = win_long_path(self._path(key)).read_bytes()
        if hashlib.sha256(raw).hexdigest() != key:
            raise ValueError("检查点消息内容校验失败")
        return json.loads(raw.decode("utf-8"))

    def load(self, tail):
        messages, visited = [], set()
        while tail is not None:
            if tail in visited:
                raise ValueError("检查点消息链存在循环")
            visited.add(tail)
            node = self._read(tail)
            key = self._message_key(node)
            messages.append(node["inline_tool"] if key is None else self._read(key))
            tail = node["parent"]
        return list(reversed(messages))

    def is_recent_prefix(self, prefix: str, tail: str | None) -> bool:
        """Check adjacent snapshots across compaction without scanning older roots."""
        # A usual turn adds a user/assistant pair and a few tool messages.
        # For longer gaps or unreadable nodes let collect verify all roots.
        if tail == prefix:
            return True
        for _ in range(8):
            if tail is None:
                break
            try:
                node = self._read(tail)
                self._message_key(node)
                tail = node["parent"]
            except (OSError, ValueError, KeyError, TypeError):
                return False
            if tail == prefix:
                return True
        return False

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

    def _expired(self):
        # On Windows scandir already has the modification time. Check ages
        # before opening any chain node, and never follow links to candidates.
        expired = {}
        directory = win_long_path(self.directory)
        try:
            if self.directory.resolve() != self._resolved_dir:
                return None
            cutoff = time.time() - 86_400
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(".json") or not _FILENAME.fullmatch(name[:-5]):
                        continue
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        expired[base64.urlsafe_b64decode(name[:-5] + "=").hex()] = name
        except FileNotFoundError:
            return {} if not directory.exists() else None
        except (OSError, RuntimeError):
            return None
        return expired

    def collect(self, tails, *, progress=None, before_delete=None):
        """Return True at completion, False on failure, None for a bounded pause.

        Automatic journal maintenance can resume a single in-memory scan.
        No open files, locks or database transactions survive a pause.
        Manual and file-history callers still finish in one pass.
        """
        state = progress if progress is not None else CollectionProgress()
        # GetTickCount64 can tick just once every 15.625 ms on Windows.
        # Leave room for the checkpoint transaction around an automatic slice.
        deadline = time.perf_counter() + 0.012 if progress is not None else None
        if state.expired is None:
            state.expired = self._expired()
            if state.expired is None:
                return False
        expired = state.expired
        # FileHistory also uses a full collection to drop references to
        # discarded branches after rewind, even within the grace period.
        reachable = set() if progress is None and before_delete is None else None
        if not expired and reachable is None:
            return True

        # Finish any partially verified prefix FIRST, then check every current
        # database root. New runs can reuse old objects between slices. Previously
        # visited nodes are immutable and their links were verified by _read.
        for tail in (state.resume, *tails):
            while tail is not None and tail not in state.visited:
                try:
                    node = self._read(tail)
                    message, parent = self._message_key(node), node["parent"]
                    if parent is not None and not _HASH.fullmatch(parent):
                        return False
                except (OSError, ValueError, KeyError, TypeError):
                    return False
                state.visited.add(tail)
                if reachable is not None:
                    reachable.add(tail)
                expired.pop(tail, None)
                if message is not None:
                    if reachable is not None:
                        reachable.add(message)
                    expired.pop(message, None)
                tail = parent
                if deadline is not None and time.perf_counter() >= deadline:
                    state.resume = tail
                    return None
        state.resume = None

        # The caller holds the writer lock. Publish invalidation durably before
        # the first unlink of EACH slice, including after an interrupted sweep.
        if expired:
            try:
                # A project directory can be moved or replaced between slices.
                if self.directory.resolve() != self._resolved_dir:
                    return False
            except (OSError, RuntimeError):
                return False
            if before_delete is not None:
                before_delete()
        cutoff = time.time() - 86_400
        while expired:
            key, name = expired.popitem()
            try:
                path = win_long_path(self.directory / name)
                if path.stat(follow_symlinks=False).st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    self.known.discard(key)
            except FileNotFoundError:
                self.known.discard(key)
            except OSError:
                return False
            if expired and deadline is not None and time.perf_counter() >= deadline:
                return None
        if reachable is not None:
            self.known.intersection_update(reachable)
        return True
