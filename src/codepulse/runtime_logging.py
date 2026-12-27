"""Shared rotating, redacted runtime logging and uncaught-exception hooks."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
import threading
import time
from typing import Iterator

from .secret_guard import redact

MAX_LOG_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3
_DEDUP_WINDOW_SECONDS = 60.0
_DEDUP_BURST_LIMIT = 3
_HOOK_LOCK = threading.Lock()
_HOOKS_INSTALLED = False
_LOG_TRACE_CONTEXT: ContextVar[dict[str, str] | None] = ContextVar("codepulse_log_trace_context", default=None)
_TRACE_CONTEXT_KEYS = ("trace_id", "span_id", "turn_id", "session_id", "execution_id", "parent_turn_id")


@contextmanager
def bind_log_context(**fields: str) -> Iterator[None]:
    """Bind trace/session/execution identifiers onto log records in the current task."""
    current = dict(_LOG_TRACE_CONTEXT.get() or {})
    for key in _TRACE_CONTEXT_KEYS:
        val = fields.get(key)
        if val:
            current[key] = str(val)
    token = _LOG_TRACE_CONTEXT.set(current)
    try:
        yield
    finally:
        try:
            _LOG_TRACE_CONTEXT.reset(token)
        except ValueError:
            # Async generators may be closed from a different context during teardown.
            pass


def update_log_context(**fields: str) -> None:
    """Mutate the bound log context in-place when IDs (e.g. execution_id) become known mid-turn."""
    existing = _LOG_TRACE_CONTEXT.get()
    if existing is None:
        return
    for key in _TRACE_CONTEXT_KEYS:
        val = fields.get(key)
        if val:
            existing[key] = str(val)


def current_log_context() -> dict[str, str]:
    """Return a copy of the currently bound log trace identifiers."""
    return dict(_LOG_TRACE_CONTEXT.get() or {})


def format_log_context(ctx: dict[str, str] | None = None) -> str:
    data = ctx if ctx is not None else _LOG_TRACE_CONTEXT.get()
    if not data:
        return ""
    parts = [f"{key}={data[key]}" for key in _TRACE_CONTEXT_KEYS if data.get(key)]
    return f" [{' '.join(parts)}]" if parts else ""

_LEVEL_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(?:^|\s)\[?(?:CRITICAL|FATAL)\]?(?::|\s|$)", re.I), logging.CRITICAL),
    (re.compile(r"(?:^|\s)(?:\[?ERROR\]?:|\[ERROR\]|Traceback \(most recent call last\):)", re.I), logging.ERROR),
    (re.compile(r"(?:^|\s)(?:\[?WARN(?:ING)?\]?:|\[WARN(?:ING)?\]|\[config\]\s*warning:)", re.I), logging.WARNING),
    (re.compile(r"(?:^|\s)(?:\[INFO\]|INFO:)", re.I), logging.INFO),
    (re.compile(r"(?:^|\s)(?:\[DEBUG\]|DEBUG:)", re.I), logging.DEBUG),
)


def classify_stderr_level(line: str) -> int:
    """Infer logging severity from a stderr line instead of flattening everything to WARNING."""
    text = (line or "").strip()
    if not text:
        return logging.INFO
    for pattern, level in _LEVEL_PATTERNS:
        if pattern.search(text):
            return level
    return logging.WARNING


class RedactingFormatter(logging.Formatter):
    """Mask API keys, tokens and credentials and append trace context before hitting disk."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        ctx_suffix = format_log_context()
        if ctx_suffix:
            rendered = rendered + ctx_suffix
        masked, _hits = redact(rendered)
        return masked


class DedupRateLimitFilter(logging.Filter):
    """Suppress flooding of identical log records while periodically reporting dropped counts."""

    def __init__(
        self,
        *,
        window_seconds: float = _DEDUP_WINDOW_SECONDS,
        burst_limit: int = _DEDUP_BURST_LIMIT,
        max_keys: int = 512,
    ) -> None:
        super().__init__()
        self._window = max(1.0, float(window_seconds))
        self._burst = max(1, int(burst_limit))
        self._max_keys = max(64, int(max_keys))
        self._lock = threading.Lock()
        self._state: dict[tuple[str, int, str], list[float | int]] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.CRITICAL:
            return True
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        key = (record.name, record.levelno, msg[:240])
        now = time.monotonic()
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                if len(self._state) >= self._max_keys:
                    stale = [k for k, v in self._state.items() if now - float(v[0]) >= self._window]
                    for k in stale:
                        self._state.pop(k, None)
                    if len(self._state) >= self._max_keys:
                        self._state.pop(next(iter(self._state)), None)
                self._state[key] = [now, 1, 0]
                return True
            window_start, emitted, suppressed = float(entry[0]), int(entry[1]), int(entry[2])
            if now - window_start >= self._window:
                if suppressed > 0:
                    record.msg = f"{msg} (suppressed {suppressed} repeated messages in last {int(self._window)}s)"
                    record.args = ()
                self._state[key] = [now, 1, 0]
                return True
            if emitted < self._burst:
                entry[1] = emitted + 1
                return True
            entry[2] = suppressed + 1
            return False


class _StderrLoggerStream:
    """Capture ``print(..., file=sys.stderr)`` when no console stream exists."""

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
                self._logger.log(classify_stderr_level(line), "%s", line)
        finally:
            self._local.emitting = False


def install_exception_hooks() -> None:
    """Install process-wide sys/threading uncaught exception hooks once."""
    global _HOOKS_INSTALLED
    with _HOOK_LOCK:
        if _HOOKS_INSTALLED:
            return
        _HOOKS_INSTALLED = True
        previous_sys_hook = sys.excepthook
        previous_thread_hook = threading.excepthook
        uncaught_logger = logging.getLogger("codepulse.uncaught")

        def handle_exception(exc_type, exc_value, exc_tb):
            if not issubclass(exc_type, KeyboardInterrupt):
                uncaught_logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
                try:
                    from .observability import emit_alert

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
                    from .observability import emit_alert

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


def configure_app_logging(
    filename: str = "cli.log",
    log_dir: Path | str | None = None,
    *,
    level: int = logging.INFO,
    install_hooks: bool = True,
    handler_tag: str = "_codepulse_app_log",
    dedup: bool = True,
) -> Path:
    """Attach a rotating redacted file handler without emitting noise to stdout/stderr."""
    base = Path(log_dir) if log_dir is not None else Path.home() / ".codepulse" / "logs"
    log_file = base / filename
    log_file.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, handler_tag, False):
            root.removeHandler(existing)
            try:
                existing.close()
            except OSError:
                pass

    handler = RotatingFileHandler(
        log_file,
        maxBytes=MAX_LOG_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
        delay=True,
    )
    setattr(handler, handler_tag, True)
    handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    if dedup:
        handler.addFilter(DedupRateLimitFilter())
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)

    if sys.stderr is None:
        sys.stderr = _StderrLoggerStream()
    if install_hooks:
        install_exception_hooks()
    return log_file
