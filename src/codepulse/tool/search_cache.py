"""Bounded directory-list cache; file contents and permissions are never cached."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Callable, NoReturn

from ..permission.sandbox import PathSandbox

if TYPE_CHECKING:  # pragma: no cover
    from .search import ScanBudget

_Metadata = tuple[int, int, int, int]


@dataclass(frozen=True)
class _RecentDirectory:
    metadata: _Metadata
    names: frozenset[str]


_Stamp = _Metadata | _RecentDirectory


def _local_git_directory(base: Path, raw: str) -> Path | None:
    # Resolving a UNC path can already contact the remote host on Windows.
    value = raw.strip()
    if not value or "\x00" in value or value.replace("\\", "/").startswith("//"):
        return None
    try:
        path = (base / value).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return None if str(path).replace("\\", "/").startswith("//") else path


def _stamp(path: Path) -> _Metadata | None:
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino
    except OSError:
        return None


def _unchanged(path: Path, stamp: _Stamp | None) -> bool:
    current = _stamp(path)
    if not isinstance(stamp, _RecentDirectory):
        return current == stamp
    directory = getattr(os, 'O_DIRECTORY', None)
    nofollow = getattr(os, 'O_NOFOLLOW', None)
    if current != stamp.metadata or directory is None or nofollow is None:
        return False
    # Do not follow a directory replaced with a symlink after the metadata check.
    try:
        fd = os.open(path, os.O_RDONLY | directory | nofollow)
        try:
            count = 0
            with os.scandir(fd) as entries:
                for item in entries:
                    if item.name not in stamp.names:
                        return False
                    count += 1
            return count == len(stamp.names)
        finally:
            os.close(fd)
    except OSError:
        return False


@dataclass
class _Entry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    paths: tuple[Path, ...] = ()
    watched: dict[Path, _Stamp | None] = field(default_factory=dict)
    expires: float = 0.
    loading: threading.Event | None = None
    owner: int | None = None


def _is_reparse_or_link(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    reparse_flag = 0x400 if os.name == 'nt' else 0
    if reparse_flag and (getattr(st, 'st_file_attributes', 0) & reparse_flag):
        return True
    import stat as stat_mod
    return stat_mod.S_ISLNK(st.st_mode)


def _safe_subpath(ancestor: Path, root: Path, ignored: Collection[str]) -> bool:
    try:
        rel_parts = root.relative_to(ancestor).parts
    except ValueError:
        return False
    if not rel_parts or any(part in ignored for part in rel_parts):
        return False
    current = ancestor
    for part in rel_parts:
        current = current / part
        if _is_reparse_or_link(current):
            return False
        try:
            if (current / '.git').exists():
                return False
        except OSError:
            return False
    return True


class FileListCache:
    def __init__(self, *, ttl: float = 2., capacity: int = 8,
                 max_directories: int = 2048, max_bytes: int = 4 * 1024 * 1024) -> None:
        self.ttl, self.capacity = ttl, capacity
        self.max_directories, self.max_bytes = max_directories, max_bytes
        self.entries: OrderedDict[tuple[Path, frozenset[str]], _Entry] = OrderedDict()
        self.lock = threading.Lock()

    def _watch(self, root: Path, ignored: Collection[str]) -> dict[Path, _Stamp | None] | None:
        watched: dict[Path, _Stamp | None] = {}
        sandbox = PathSandbox(root)
        reparse_flag = 0x400 if os.name == 'nt' else 0

        def _is_safe_subdir(child: Path) -> bool:
            try:
                st = os.lstat(child)
            except OSError:
                return False
            if reparse_flag and (getattr(st, 'st_file_attributes', 0) & reparse_flag):
                return sandbox.contains(child)
            import stat as stat_mod
            if stat_mod.S_ISLNK(st.st_mode):
                return False
            return True

        # Existing empty directories matter too: a new untracked file does
        # not change the Git index or its more distant ancestors' mtimes.
        def fail(error: OSError) -> NoReturn:
            raise error
        name_bytes = 0
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail):
            path = Path(directory)
            if len(watched) // 2 >= self.max_directories:
                return None  # Keep very large trees on the uncached path.
            stamp = _stamp(path)
            if stamp is None:
                return None
            # POSIX directory stamps can stay identical through a burst of
            # creates and deletes in one clock tick. Keep membership only for
            # recently changed directories, using the walk we already performed.
            if os.name == 'posix' and abs(time.time_ns() - stamp[0]) < 1_000_000_000:
                names = frozenset(dirs).union(files)
                name_bytes += sum(len(os.fsencode(name)) + 64 for name in names)
                if name_bytes > self.max_bytes:
                    return None
                watched[path] = _RecentDirectory(stamp, names)
            else:
                watched[path] = stamp
            watched[path / '.gitignore'] = _stamp(path / '.gitignore')
            dirs[:] = [name for name in dirs if name not in ignored and _is_safe_subdir(path / name)]
        for parent in (root, *root.parents):
            watched[parent / '.gitignore'] = _stamp(parent / '.gitignore')
            marker = parent / '.git'
            if (marker.is_symlink() or marker.is_junction()):
                return None
            watched[marker] = _stamp(marker)
            if marker.is_file():
                with marker.open(encoding='utf-8') as stream:
                    value = stream.read(4096).strip()
                if not value.startswith('gitdir:'):
                    return None
                resolved = _local_git_directory(parent, value[7:])
                if resolved is None:
                    return None
                git = resolved
            elif marker.is_dir():
                git = marker
            else:
                continue
            common = git
            common_file = git / 'commondir'
            if common_file.is_symlink() or common_file.is_junction():
                return None
            watched[common_file] = _stamp(common_file)
            if common_file.is_file():
                with common_file.open(encoding='utf-8') as stream:
                    resolved = _local_git_directory(git, stream.read(4096))
                    if resolved is None:
                        return None
                    common = resolved
            for path in (git / 'index', common / 'info/exclude', common / 'config'):
                watched[path] = _stamp(path)
            break
        # Custom external excludes can also change; the short TTL is the
        # fallback for configuration outside this bounded set of fingerprints.
        for path in (Path.home() / '.gitconfig', Path.home() / '.config/git/ignore'):
            watched[path] = _stamp(path)
        return watched

    def _acquire_entry(self, root: Path, ignored: Collection[str]) -> _Entry:
        key = (root, frozenset(ignored))
        with self.lock:
            entry = self.entries.pop(key, None) or _Entry()
            self.entries[key] = entry
            while len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
            return entry

    @staticmethod
    def _fresh_paths(entry: _Entry) -> tuple[Path, ...] | None:
        if (entry.expires > time.monotonic() and entry.watched
                and all(_unchanged(path, stamp) for path, stamp in entry.watched.items())):
            return entry.paths
        return None

    def _safe_watch(self, root: Path, ignored: Collection[str]) -> dict[Path, _Stamp | None] | None:
        try:
            return self._watch(root, ignored)
        except (OSError, ValueError, RuntimeError):
            return None

    def _maybe_store(self, entry: _Entry, paths: list[Path], watched: dict[Path, _Stamp | None] | None,
                     budget: 'ScanBudget | None' = None, *, limit: int = 0,
                     store_locked: bool = False) -> tuple[Path, ...]:
        result = tuple(paths)
        # budget 被 deadline/上限打断（reasons 非空）说明清单只是部分结果：
        # 不能当完整清单缓存，否则后续搜索会拿残缺列表。
        complete = (budget is None or not (budget.reasons or budget.skipped)) and not (limit and len(paths) >= limit)
        if (complete and watched
                and sum(len(os.fsencode(path)) for path in paths) <= self.max_bytes
                and all(_unchanged(path, stamp) for path, stamp in watched.items())):
            if store_locked:
                entry.paths, entry.watched = result, watched
                entry.expires = time.monotonic() + self.ttl
            else:
                with entry.lock:
                    entry.paths, entry.watched = result, watched
                    entry.expires = time.monotonic() + self.ttl
        return result

    def _ancestor_paths(self, root: Path, ignored: Collection[str]) -> tuple[Path, ...] | None:
        scope = frozenset(ignored)
        with self.lock:
            candidates = [
                (ancestor, self.entries[ancestor, scope])
                for ancestor in root.parents
                if (ancestor, scope) in self.entries
            ]
        if not candidates:
            return None
        root_str = str(root)
        root_norm = os.path.normcase(root_str.rstrip(os.sep) if len(root_str) > 3 else root_str)
        prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
        for ancestor, ancestor_entry in candidates:
            if not _safe_subpath(ancestor, root, ignored):
                continue
            with ancestor_entry.lock:
                cached = self._fresh_paths(ancestor_entry)
            if cached is not None:
                return tuple(
                    path for path in cached
                    if os.path.normcase(str(path)).startswith(prefix)
                )
        return None

    def stream(self, root: Path, loader: Callable[[Path], Iterable[Path]], *,
               ignored: Collection[str], limit: int,
               budget: 'ScanBudget | None' = None,
               should_store: Callable[[], bool] | None = None) -> Iterator[tuple[Path, bool]]:
        """Yield ``(path, from_cache)`` lazily so early-break searches stay bounded.

        Cache hits replay stored paths immediately with ``from_cache=True`` so
        callers re-verify filesystem/link safety. Cache misses stream items from
        ``loader(root)`` one by one and populate the cache only once the stream
        completes cleanly without interruption or early break.
        """
        root = root.resolve()
        entry = self._acquire_entry(root, ignored)
        with entry.lock:
            cached = self._fresh_paths(entry)
        if cached is None:
            cached = self._ancestor_paths(root, ignored)
        if cached is not None:
            for path in cached[:limit]:
                yield path, True
            return

        # Only a complete stream can satisfy another caller. Never hold a
        # mutex across a yield, or wait indefinitely on a paused consumer.
        with entry.lock:
            cached = self._fresh_paths(entry)
            ready = entry.loading
            leader = threading.Event() if cached is None and ready is None else None
            if leader is not None:
                entry.loading = leader
                entry.owner = threading.get_ident()
            owner = entry.owner
        try:
            if cached is None and ready is not None and owner != threading.get_ident():
                wait = 2.0
                if budget is not None:
                    wait = min(wait, max(0., (budget.deadline - time.monotonic()) / 2))
                if ready.wait(wait):
                    with entry.lock:
                        cached = self._fresh_paths(entry)
            if budget is not None and not budget.available():
                return
            if cached is not None:
                for path in cached[:limit]:
                    yield path, True
                return
            yield from self._load(entry, root, loader, ignored, limit, budget, should_store)
        finally:
            if leader is not None:
                with entry.lock:
                    entry.loading = None
                    entry.owner = None
                    leader.set()

    def _load(self, entry: _Entry, root: Path, loader: Callable[[Path], Iterable[Path]],
              ignored: Collection[str], limit: int, budget: 'ScanBudget | None',
              should_store: Callable[[], bool] | None) -> Iterator[tuple[Path, bool]]:
        watched = self._safe_watch(root, ignored)
        paths: list[Path] = []
        exhausted = False
        iterator = iter(loader(root))
        try:
            while True:
                try:
                    path = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                paths.append(path)
                yield path, False
                if len(paths) >= limit:
                    exhausted = True
                    break
        finally:
            close = getattr(iterator, 'close', None)
            if callable(close):
                close()
        if exhausted and (should_store is None or should_store()):
            self._maybe_store(entry, paths, watched, budget, limit=limit)

    def files(self, root: Path, loader: Callable[[Path], Iterable[Path]], *,
              ignored: Collection[str], limit: int,
              budget: 'ScanBudget | None' = None) -> tuple[Path, ...]:
        root = root.resolve()
        entry = self._acquire_entry(root, ignored)
        # Separate roots do not serialize their Git processes behind one lock.
        with entry.lock:
            cached = self._fresh_paths(entry)
            if cached is not None:
                return cached[:limit]
            ancestor_cached = self._ancestor_paths(root, ignored)
            if ancestor_cached is not None:
                return ancestor_cached[:limit]
            entry.expires = 0.
            watched = self._safe_watch(root, ignored)
            paths: list[Path] = []
            for path in loader(root):
                paths.append(path)
                if len(paths) >= limit:
                    break
            return self._maybe_store(entry, paths, watched, budget, limit=limit, store_locked=True)


file_lists = FileListCache(ttl=15.)
