"""Bounded directory-list cache; file contents and permissions are never cached."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import os
from pathlib import Path
import threading
import time

from ..permission.sandbox import PathSandbox


def _stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino
    except OSError:
        return None


@dataclass
class _Entry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    paths: tuple[Path, ...] = ()
    watched: dict = field(default_factory=dict)
    expires: float = 0.


class FileListCache:
    def __init__(self, *, ttl=2., capacity=8, max_directories=512, max_bytes=4 * 1024 * 1024):
        self.ttl, self.capacity = ttl, capacity
        self.max_directories, self.max_bytes = max_directories, max_bytes
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def _watch(self, root, ignored):
        watched = {}
        sandbox = PathSandbox(root)
        # Existing empty directories matter too: a new untracked file does
        # not change the Git index or its more distant ancestors' mtimes.
        def fail(error):
            raise error
        for directory, dirs, _files in os.walk(root, followlinks=False, onerror=fail):
            path = Path(directory)
            if len(watched) // 2 >= self.max_directories:
                return None  # Keep very large trees on the uncached path.
            watched[path] = _stamp(path)
            watched[path / '.gitignore'] = _stamp(path / '.gitignore')
            dirs[:] = [name for name in dirs if name not in ignored
                       and not (path / name).is_symlink() and sandbox.contains(path / name)]
        for parent in (root, *root.parents):
            watched[parent / '.gitignore'] = _stamp(parent / '.gitignore')
            marker = parent / '.git'
            watched[marker] = _stamp(marker)
            if marker.is_file():
                with marker.open(encoding='utf-8') as stream:
                    value = stream.read(4096).strip()
                if not value.startswith('gitdir:'):
                    return None
                git = (parent / value[7:].strip()).resolve()
            elif marker.is_dir():
                git = marker
            else:
                continue
            common = git
            common_file = git / 'commondir'
            watched[common_file] = _stamp(common_file)
            if common_file.is_file():
                with common_file.open(encoding='utf-8') as stream:
                    common = (git / stream.read(4096).strip()).resolve()
            for path in (git / 'index', common / 'info/exclude', common / 'config'):
                watched[path] = _stamp(path)
            break
        # Custom external excludes can also change; the short TTL is the
        # fallback for configuration outside this bounded set of fingerprints.
        for path in (Path.home() / '.gitconfig', Path.home() / '.config/git/ignore'):
            watched[path] = _stamp(path)
        return watched

    def files(self, root, loader, *, ignored, limit, budget=None):
        root = root.resolve()
        with self.lock:
            entry = self.entries.pop(root, None) or _Entry()
            self.entries[root] = entry
            while len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
        # Separate roots do not serialize their Git processes behind one lock.
        with entry.lock:
            if (entry.expires > time.monotonic() and entry.watched
                    and all(_stamp(path) == stamp for path, stamp in entry.watched.items())):
                return entry.paths
            entry.expires = 0.
            try:
                watched = self._watch(root, ignored)
            except (OSError, ValueError, RuntimeError):
                watched = None
            paths = []
            for path in loader(root):
                paths.append(path)
                if len(paths) >= limit:
                    break
            result = tuple(paths)
            # budget 被 deadline/上限打断（reasons 非空）说明清单只是部分结果：
            # 不能当完整清单缓存，否则 2s 内的后续搜索会拿残缺列表。
            complete = budget is None or not budget.reasons
            if (complete and watched
                    and sum(len(os.fsencode(path)) for path in paths) <= self.max_bytes
                    and all(_stamp(path) == stamp for path, stamp in watched.items())):
                entry.paths, entry.watched = result, watched
                entry.expires = time.monotonic() + self.ttl
            return result


file_lists = FileListCache()
