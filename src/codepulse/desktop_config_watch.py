"""Reload the active model catalogue after external config edits."""
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer

from .config import config_version, project_config_path, user_config_path


class ModelConfigWatch(QObject):
    """Debounce saves, rearm replaced files, and defer changes during a turn."""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self._closed = False
        self._seen = None
        self.watcher = QFileSystemWatcher(self)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(200)
        self.debounce.timeout.connect(self.check_now)
        self.watcher.fileChanged.connect(self._schedule)
        self.watcher.directoryChanged.connect(self._schedule)
        # Also covers missed native notifications and not-yet-created parents.
        self.poll = QTimer(self)
        self.poll.setInterval(1000)
        self.poll.timeout.connect(self.check_now)
        self.reset()
        self.poll.start()

    def _schedule(self, _path):
        if not self._closed:
            self.debounce.start()

    def _signature(self):
        path = Path(self.host._model_config_path()).resolve()
        try:
            version = config_version(path)
        except OSError as exc:
            version = type(exc).__name__
        return path, version

    def _sync_paths(self):
        candidates = {Path(self.host._model_config_path()).resolve(),
                      project_config_path(self.host.project).resolve(),
                      user_config_path(self.host.user_config_path).resolve()}
        paths = set()
        for path in candidates:
            if path.is_file():
                paths.add(str(path))
            parent = path.parent
            while not parent.is_dir() and parent != parent.parent:
                parent = parent.parent
            if parent.is_dir():
                paths.add(str(parent))
        watched = set(self.watcher.files()) | set(self.watcher.directories())
        if removed := watched-paths:
            self.watcher.removePaths(sorted(removed))
        if added := paths-watched:
            self.watcher.addPaths(sorted(added))

    def reset(self):
        """A project switch or settings save already published the new config."""
        if self._closed:
            return
        self.debounce.stop()
        self._sync_paths()
        self._seen = self._signature()

    def check_now(self):
        if self._closed:
            return
        self._sync_paths()
        current = self._signature()
        if current == self._seen or self.host.busy or self.host._input_locked:
            return
        # Remember invalid revisions too: report once, retry on the next edit.
        self._seen = current
        self.host._reload_model_config()

    def close(self):
        self._closed = True
        self.debounce.stop()
        self.poll.stop()
        paths = self.watcher.files()+self.watcher.directories()
        if paths:
            self.watcher.removePaths(paths)
