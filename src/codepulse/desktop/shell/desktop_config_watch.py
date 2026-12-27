"""Reload the active model catalogue after external config edits."""
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer

from codepulse import config_trust
from codepulse.config import config_version, magpie_overlay_path, project_config_path, user_config_path

# `Path.resolve()` goes through Win32 realpath, which opens a handle per call and
# is slow when a filter driver (AV) sits in front of the directory. The poll runs
# every second, so resolve each binding once and reuse it. A rename changes the
# input string and therefore the key, so the cache cannot go stale silently.
_RESOLVED: dict[str, Path] = {}


def _resolved(path) -> Path:
    path = Path(path)
    key = str(path)
    cached = _RESOLVED.get(key)
    if cached is not None:
        return cached
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    if len(_RESOLVED) > 32:
        _RESOLVED.clear()
    _RESOLVED[key] = resolved
    return resolved


class ModelConfigWatch(QObject):
    """Debounce saves, rearm replaced files, and defer changes during a turn."""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self._closed = False
        self._seen = None
        self._version_token = None
        self._version = None
        self.watcher = QFileSystemWatcher(self)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(200)
        self.debounce.timeout.connect(self.check_now)
        self.watcher.fileChanged.connect(self._schedule)
        self.watcher.directoryChanged.connect(self._schedule)
        # Also covers missed native notifications and not-yet-created parents.
        self.poll = QTimer(self)
        self.poll.setInterval(4000)
        self.poll.timeout.connect(self.check_now)
        self.reset()
        self.poll.start()

    def _schedule(self, path):
        if not self._closed:
            # Same-size rewrites can preserve timestamps. A native file
            # notification should always trigger a fresh content comparison.
            if path not in self.watcher.directories():
                self._version_token = None
            if not self.debounce.isActive():
                self.debounce.start()

    def _trust_path(self):
        return _resolved(getattr(self.host, "config_trust_path", None) or config_trust.default_path())

    def _file_version(self, path: Path):
        try:
            stat = path.stat()
        except OSError:
            return None
        return (path, stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _signature(self):
        primary = _resolved(self.host._model_config_path())
        user_cfg = _resolved(user_config_path(self.host.user_config_path))
        proj_cfg = _resolved(project_config_path(self.host.project))
        magpie_cfg = _resolved(magpie_overlay_path())
        paths = tuple(dict.fromkeys((primary, user_cfg, proj_cfg, magpie_cfg, self._trust_path())))
        token = tuple(self._file_version(path) for path in paths)
        if self._version_token == token:
            return primary, self._version
        versions = []
        for p in paths:
            try:
                versions.append(config_version(p))
            except OSError as exc:
                versions.append(type(exc).__name__)
        version = tuple(versions)
        self._version_token, self._version = token, version
        return primary, version

    def _sync_paths(self):
        try:
            user_cfg = _resolved(user_config_path(self.host.user_config_path))
            candidates = {_resolved(self.host._model_config_path()),
                          _resolved(project_config_path(self.host.project)),
                          user_cfg, self._trust_path()}
        except OSError:
            return
        paths = set()
        for path in candidates:
            try:
                if path.is_file():
                    paths.add(str(path))
                # Never pin a project workspace root directory in QFileSystemWatcher:
                # on Windows, watching a directory holds an open OS handle (WinError 32)
                # that blocks deleting/recreating the space. Only watch the user-level
                # config directory; project config creation is already covered by self.poll.
                if path == user_cfg:
                    parent = path.parent
                    while not parent.is_dir() and parent != parent.parent:
                        parent = parent.parent
                    if parent.is_dir():
                        paths.add(str(parent))
            except OSError:
                continue
        watched = set(self.watcher.files()) | set(self.watcher.directories())
        if removed := watched - paths:
            self.watcher.removePaths(sorted(removed))
        if added := paths - watched:
            self.watcher.addPaths(sorted(added))

    def unwatch_project(self, project):
        """Immediately release any watcher handles under a removed or cleared project."""
        if self._closed:
            return
        root = _resolved(project)
        watched = self.watcher.files() + self.watcher.directories()
        stale = []
        for item in watched:
            try:
                if Path(item).resolve().is_relative_to(root):
                    stale.append(item)
            except (OSError, ValueError):
                continue
        if stale:
            self.watcher.removePaths(stale)

    def reset(self):
        """A project switch or settings save already published the new config."""
        if self._closed:
            return
        self.debounce.stop()
        self._sync_paths()
        self._seen = self._signature()

    def check_now(self):
        if self._closed or self.host.busy or self.host._input_locked:
            return
        self._sync_paths()
        current = self._signature()
        if current == self._seen:
            return
        # Remember invalid revisions too: report once, retry on the next edit.
        self._seen = current
        cache = getattr(getattr(self.host, "_model_runtime", None), "config_cache", None)
        if cache is not None:
            cache.clear()
        self.host._reload_model_config()

    def close(self):
        self._closed = True
        self.debounce.stop()
        self.poll.stop()
        paths = self.watcher.files()+self.watcher.directories()
        if paths:
            self.watcher.removePaths(paths)
