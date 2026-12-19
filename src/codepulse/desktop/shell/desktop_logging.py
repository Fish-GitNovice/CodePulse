"""Desktop diagnostic logging with secret redaction and pythonw stderr capture."""
from __future__ import annotations

import faulthandler
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading

from codepulse.secret_guard import redact

LOG_FILENAME = "desktop.log"
CRASH_LOG_FILENAME = "crash.log"
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_CRASH_LOG_BYTES = 1 * 1024 * 1024
BACKUP_COUNT = 3
_ACTIVE_LOG_PATH: Path | None = None
_FAULT_LOG_HANDLE = None


def desktop_log_path(log_dir: Path | str | None = None) -> Path:
    if log_dir is None and _ACTIVE_LOG_PATH is not None:
        return _ACTIVE_LOG_PATH
    base = Path(log_dir) if log_dir is not None else Path.home() / ".codepulse" / "logs"
    return base / LOG_FILENAME


class RedactingFormatter(logging.Formatter):
    """Mask API keys, tokens and credentials before any log record hits disk."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        masked, _hits = redact(rendered)
        return masked


class _StderrLoggerStream:
    """Capture ``print(..., file=sys.stderr)`` when pythonw.exe has no console."""

    encoding = "utf-8"
    _MAX_BUFFER = 8192

    def __init__(self, logger_name: str = "codepulse.stderr") -> None:
        self._logger = logging.getLogger(logger_name)
        self._buffer = ""
        self._lock = threading.Lock()
        self._local = threading.local()

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return 0
        if getattr(self._local, "emitting", False):
            return len(text)
        lines: list[str] = []
        with self._lock:
            self._buffer += text.replace("\r\n", "\n")
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line.strip():
                    lines.append(line.rstrip())
            if len(self._buffer) >= self._MAX_BUFFER:
                if self._buffer.strip():
                    lines.append(self._buffer.rstrip())
                self._buffer = ""
        self._emit(lines)
        return len(text)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        if getattr(self._local, "emitting", False):
            return
        with self._lock:
            pending = self._buffer.strip()
            self._buffer = ""
        if pending:
            self._emit([pending])

    def _emit(self, lines: list[str]) -> None:
        if not lines:
            return
        self._local.emitting = True
        try:
            for line in lines:
                self._logger.warning("%s", line)
        finally:
            self._local.emitting = False


_HOOKS_INSTALLED = False
_QT_HANDLER_INSTALLED = False


def _install_qt_message_handler() -> None:
    global _QT_HANDLER_INSTALLED
    if _QT_HANDLER_INSTALLED:
        return
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except ImportError:
        return
    _QT_HANDLER_INSTALLED = True
    qt_logger = logging.getLogger("codepulse.qt")
    level_map = {
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }
    previous_handler = [None]

    def qt_handler(msg_type, context, message):
        level = level_map.get(msg_type)
        if level is not None and message:
            qt_logger.log(level, "%s", message)
        prev = previous_handler[0]
        if prev is not None:
            prev(msg_type, context, message)

    previous_handler[0] = qInstallMessageHandler(qt_handler)


def _enable_faulthandler(log_dir: Path) -> None:
    global _FAULT_LOG_HANDLE
    if _FAULT_LOG_HANDLE is not None:
        return
    crash_file = log_dir / CRASH_LOG_FILENAME
    try:
        mode = "w" if crash_file.is_file() and crash_file.stat().st_size > MAX_CRASH_LOG_BYTES else "a"
        handle = crash_file.open(mode, encoding="utf-8", buffering=1)
        faulthandler.enable(file=handle, all_threads=True)
        _FAULT_LOG_HANDLE = handle
    except (OSError, RuntimeError, ValueError):
        pass


def configure_desktop_logging(
    log_dir: Path | str | None = None,
    *,
    level: int = logging.INFO,
    capture_qt: bool = False,
    enable_faulthandler: bool = False,
) -> Path:
    """Attach a rotating redacted file handler and capture missing stderr/unhandled errors."""
    global _HOOKS_INSTALLED, _ACTIVE_LOG_PATH

    base = Path(log_dir) if log_dir is not None else Path.home() / ".codepulse" / "logs"
    log_file = base / LOG_FILENAME
    log_file.parent.mkdir(parents=True, exist_ok=True)
    _ACTIVE_LOG_PATH = log_file

    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_codepulse_desktop_log", False):
            root.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                pass

    handler = RotatingFileHandler(
        log_file,
        maxBytes=MAX_LOG_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
        delay=True,
    )
    handler._codepulse_desktop_log = True  # type: ignore[attr-defined]
    handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)

    if sys.stderr is None:
        sys.stderr = _StderrLoggerStream()

    if not _HOOKS_INSTALLED:
        _HOOKS_INSTALLED = True
        previous_sys_hook = sys.excepthook
        previous_thread_hook = threading.excepthook
        uncaught_logger = logging.getLogger("codepulse.uncaught")

        def handle_exception(exc_type, exc_value, exc_tb):
            if not issubclass(exc_type, KeyboardInterrupt):
                uncaught_logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
            if previous_sys_hook is not None:
                previous_sys_hook(exc_type, exc_value, exc_tb)

        def handle_thread_exception(args):
            if not issubclass(args.exc_type, SystemExit):
                name = getattr(args.thread, "name", "thread")
                uncaught_logger.critical(
                    "Uncaught thread exception in %s",
                    name,
                    exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                )
            if previous_thread_hook is not None:
                previous_thread_hook(args)

        sys.excepthook = handle_exception
        threading.excepthook = handle_thread_exception

    if capture_qt:
        _install_qt_message_handler()
    if enable_faulthandler:
        _enable_faulthandler(base)

    return log_file


def read_recent_log_issues(log_path: Path | str | None = None, *, max_lines: int = 8) -> list[str]:
    """Return the most recent warning/error entries from desktop.log."""
    path = Path(log_path) if log_path is not None else desktop_log_path()
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > 65536:
                handle.seek(size - 65536)
            raw = handle.read().decode("utf-8", "replace")
        if size > 65536 and "\n" in raw:
            raw = raw.split("\n", 1)[1]
    except OSError:
        return []
    issues = [
        line.strip()[:220]
        for line in raw.splitlines()
        if any(tag in line for tag in ("[WARNING]", "[ERROR]", "[CRITICAL]"))
    ]
    return issues[-max_lines:]
