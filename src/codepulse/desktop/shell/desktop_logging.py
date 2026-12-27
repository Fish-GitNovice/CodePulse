"""Desktop diagnostic logging with secret redaction and pythonw stderr capture."""
from __future__ import annotations

import faulthandler
import logging
from pathlib import Path
import sys
import threading

from codepulse.runtime_logging import (
    BACKUP_COUNT as BACKUP_COUNT,
    DedupRateLimitFilter as DedupRateLimitFilter,
    MAX_LOG_BYTES as MAX_LOG_BYTES,
    RedactingFormatter as RedactingFormatter,
    _StderrLoggerStream as _StderrLoggerStream,
    classify_stderr_level as classify_stderr_level,
    configure_app_logging,
)

LOG_FILENAME = "desktop.log"
QT_LOG_FILENAME = "qt.log"
CRASH_LOG_FILENAME = "crash.log"
MAX_CRASH_LOG_BYTES = 1 * 1024 * 1024
_ACTIVE_LOG_PATH: Path | None = None
_FAULT_LOG_HANDLE = None
_QT_LOG_TAG = "_codepulse_qt_log"
_QT_WEBENGINE_NOISE_SUBSTRINGS = (
    "Refused to execute the redirect specified via '<meta http-equiv='refresh'",
    "Blocked script execution in 'http",
    "[fetch request error]",
    "Hydration completed but contains mismatches",
)


def _is_qt_webengine_noise(message: str) -> bool:
    return any(token in message for token in _QT_WEBENGINE_NOISE_SUBSTRINGS)


def _configure_qt_logger(log_dir: Path, *, level: int = logging.INFO) -> logging.Logger:
    """Route Qt/WebEngine messages to a separate rotating, redacted, deduped log."""
    from logging.handlers import RotatingFileHandler

    qt_logger = logging.getLogger("codepulse.qt")
    for existing in list(qt_logger.handlers):
        if getattr(existing, _QT_LOG_TAG, False):
            qt_logger.removeHandler(existing)
            try:
                existing.close()
            except OSError:
                pass
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_dir / QT_LOG_FILENAME,
        maxBytes=MAX_LOG_BYTES,
        backupCount=1,
        encoding="utf-8",
        delay=True,
    )
    setattr(handler, _QT_LOG_TAG, True)
    handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.addFilter(DedupRateLimitFilter())
    qt_logger.addHandler(handler)
    qt_logger.setLevel(min(level, logging.INFO))
    qt_logger.propagate = False
    return qt_logger


def desktop_log_path(log_dir: Path | str | None = None) -> Path:
    if log_dir is None and _ACTIVE_LOG_PATH is not None:
        return _ACTIVE_LOG_PATH
    base = Path(log_dir) if log_dir is not None else Path.home() / ".codepulse" / "logs"
    return base / LOG_FILENAME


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
    fatal_logger = logging.getLogger("codepulse.qt.fatal")
    level_map = {
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }
    previous_handler = [None]

    def qt_handler(msg_type, context, message):
        level = level_map.get(msg_type)
        if level is not None and message:
            if msg_type == QtMsgType.QtFatalMsg:
                qt_logger.log(level, "%s", message)
                fatal_logger.critical("%s", message)
            elif _is_qt_webengine_noise(message):
                qt_logger.debug("%s", message)
            else:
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
    log_file = configure_app_logging(
        LOG_FILENAME,
        base,
        level=level,
        install_hooks=False,
        handler_tag="_codepulse_desktop_log",
        dedup=True,
    )
    _ACTIVE_LOG_PATH = log_file

    try:
        from codepulse.desktop.theme.desktop_settings_io import prune_appearance_logs

        prune_appearance_logs(base)
    except Exception:
        logging.getLogger(__name__).debug("清理过期外观审计日志失败", exc_info=True)

    if not _HOOKS_INSTALLED:
        _HOOKS_INSTALLED = True
        previous_sys_hook = sys.excepthook
        previous_thread_hook = threading.excepthook
        uncaught_logger = logging.getLogger("codepulse.uncaught")

        def handle_exception(exc_type, exc_value, exc_tb):
            if not issubclass(exc_type, KeyboardInterrupt):
                uncaught_logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
                try:
                    from codepulse.observability import emit_alert

                    emit_alert(
                        "uncaught_exception",
                        f"{exc_type.__name__}: {exc_value}",
                        key=exc_type.__name__,
                        severity="critical",
                    )
                except Exception:
                    pass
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
                try:
                    from codepulse.observability import emit_alert

                    emit_alert(
                        "uncaught_thread_exception",
                        f"{name}: {args.exc_type.__name__}: {args.exc_value}",
                        key=f"{name}:{args.exc_type.__name__}",
                        severity="critical",
                    )
                except Exception:
                    pass
            if previous_thread_hook is not None:
                previous_thread_hook(args)

        sys.excepthook = handle_exception
        threading.excepthook = handle_thread_exception

    if capture_qt:
        _configure_qt_logger(base, level=level)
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
