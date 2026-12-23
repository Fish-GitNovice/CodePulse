"""Interactive PTY terminal manager for CodePulse Next (pywinpty on Windows, pty on POSIX)."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import select
import shutil
import threading
import time
from typing import Any
import uuid

from ..child_env import filtered_environment

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences cleanly for plain-text terminal view fallback."""
    out = _ANSI_OSC_RE.sub("", text)
    out = _ANSI_CSI_RE.sub("", out)
    out = _ANSI_OTHER_RE.sub("", out)
    return out


def _default_shell() -> tuple[str, list[str]]:
    if os.name == "nt":
        for cand in ("pwsh.exe", "powershell.exe", "cmd.exe"):
            found = shutil.which(cand)
            if found:
                if cand.lower().startswith("pwsh") or cand.lower().startswith("powershell"):
                    return found, ["-NoLogo"]
                return found, []
        return "cmd.exe", []
    shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
    return shell, []


@dataclass
class _TerminalSession:
    terminal_id: str
    cwd: Path
    proc: Any
    backend: str
    closed: bool = False
    fd_closed: bool = False
    fd_lock: threading.Lock = field(default_factory=threading.Lock)
    created_at: float = field(default_factory=time.time)
    history: deque[str] = field(default_factory=lambda: deque(maxlen=400))
    subscribers: list[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=list)
    loop: asyncio.AbstractEventLoop | None = None
    reader_thread: threading.Thread | None = None

    def publish(self, event: dict[str, Any] | None) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        for q in list(self.subscribers):
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except RuntimeError:
                pass


class TerminalManager:
    """Manages bounded interactive shells scoped to registered workspaces."""

    MAX_TERMINALS = 6

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _TerminalSession] = {}

    def spawn(self, cwd: Path, *, cols: int = 100, rows: int = 28) -> dict[str, Any]:
        cols = max(20, min(300, int(cols)))
        rows = max(5, min(120, int(rows)))
        with self._lock:
            evicted = None
            if len(self._sessions) >= self.MAX_TERMINALS:
                # Close oldest exited session first if possible.
                oldest = next((s for s in self._sessions.values() if s.closed), None)
                if oldest is None:
                    raise ValueError(f"最多同时打开 {self.MAX_TERMINALS} 个终端")
                evicted = self._sessions.pop(oldest.terminal_id, None)
        if evicted is not None:
            self._terminate_session(evicted)

        shell_exe, shell_args = _default_shell()
        tid = f"term-{uuid.uuid4().hex[:10]}"
        env = filtered_environment()
        env["TERM"] = "xterm-256color"
        env.setdefault("PYTHONIOENCODING", "utf-8")

        loop = asyncio.get_running_loop()
        if os.name == "nt":
            from winpty import PtyProcess
            argv = [shell_exe, *shell_args]
            proc = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(rows, cols))
            backend = "winpty"
        else:
            import pty
            import subprocess
            master_fd, slave_fd = getattr(pty, "openpty")()
            try:
                sub = subprocess.Popen(
                    [shell_exe, *shell_args],
                    cwd=str(cwd),
                    env=env,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    close_fds=True,
                    start_new_session=True,
                )
            except Exception:
                for fd in (master_fd, slave_fd):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
            os.close(slave_fd)
            proc = (sub, master_fd)
            backend = "pty"

        session = _TerminalSession(
            terminal_id=tid,
            cwd=cwd,
            proc=proc,
            backend=backend,
            loop=loop,
        )
        with self._lock:
            self._sessions[tid] = session

        thr = threading.Thread(target=self._read_loop, args=(session,), daemon=True, name=f"cp-term-{tid}")
        session.reader_thread = thr
        thr.start()
        return {
            "terminal_id": tid,
            "cwd": str(cwd),
            "shell": Path(shell_exe).name,
            "backend": backend,
            "cols": cols,
            "rows": rows,
        }

    def _read_loop(self, session: _TerminalSession) -> None:
        try:
            if session.backend == "winpty":
                while not session.closed and session.proc.isalive():
                    try:
                        chunk = session.proc.read(4096)
                    except EOFError:
                        break
                    except Exception:
                        time.sleep(0.03)
                        continue
                    if chunk:
                        text = str(chunk)
                        session.history.append(text)
                        session.publish({"type": "output", "data": text, "plain": strip_ansi(text)})
            else:
                sub, master_fd = session.proc
                try:
                    while not session.closed and sub.poll() is None:
                        if session.fd_closed:
                            break
                        try:
                            ready, _, _ = select.select([master_fd], [], [], 0.1)
                        except (OSError, ValueError):
                            break
                        if not ready:
                            continue
                        if session.closed or session.fd_closed:
                            break
                        try:
                            data = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not data:
                            break
                        text = data.decode("utf-8", errors="replace")
                        session.history.append(text)
                        session.publish({"type": "output", "data": text, "plain": strip_ansi(text)})
                finally:
                    self._close_master_fd(session)
        finally:
            with self._lock:
                session.closed = True
                session.publish({"type": "exit"})
                session.publish(None)

    def subscribe(self, terminal_id: str) -> tuple[_TerminalSession, asyncio.Queue[dict[str, Any] | None], list[str]] | None:
        with self._lock:
            session = self._sessions.get(terminal_id)
            if session is None:
                return None
            q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            replay = list(session.history)
            if session.closed:
                q.put_nowait({"type": "exit"})
                q.put_nowait(None)
            else:
                session.subscribers.append(q)
            return session, q, replay

    def unsubscribe(self, session: _TerminalSession, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            if q in session.subscribers:
                session.subscribers.remove(q)

    def write(self, terminal_id: str, data: str) -> bool:
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None or session.closed:
            return False
        try:
            if session.backend == "winpty":
                session.proc.write(data)
            else:
                with session.fd_lock:
                    if session.fd_closed:
                        return False
                    _sub, master_fd = session.proc
                    os.write(master_fd, data.encode("utf-8"))
            return True
        except Exception:
            return False

    def resize(self, terminal_id: str, cols: int, rows: int) -> bool:
        cols = max(20, min(300, int(cols)))
        rows = max(5, min(120, int(rows)))
        with self._lock:
            session = self._sessions.get(terminal_id)
        if session is None or session.closed:
            return False
        try:
            if session.backend == "winpty":
                session.proc.setwinsize(rows, cols)
                return True
            import fcntl
            import struct
            import termios
            with session.fd_lock:
                if session.fd_closed:
                    return False
                _sub, master_fd = session.proc
                getattr(fcntl, "ioctl")(
                    master_fd,
                    getattr(termios, "TIOCSWINSZ"),
                    struct.pack("HHHH", rows, cols, 0, 0),
                )
            return True
        except Exception:
            return False

    def close(self, terminal_id: str) -> bool:
        with self._lock:
            session = self._sessions.pop(terminal_id, None)
        if session is None:
            return False
        self._terminate_session(session)
        return True

    def close_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for session in items:
            self._terminate_session(session)

    @staticmethod
    def _close_master_fd(session: _TerminalSession) -> None:
        if session.backend != "pty":
            return
        with session.fd_lock:
            if session.fd_closed:
                return
            session.fd_closed = True
            _sub, master_fd = session.proc
            try:
                os.close(master_fd)
            except OSError:
                pass

    @classmethod
    def _terminate_session(cls, session: _TerminalSession) -> None:
        session.closed = True
        try:
            if session.backend == "winpty":
                if session.proc.isalive():
                    session.proc.terminate(force=True)
            else:
                sub, _master_fd = session.proc
                cls._close_master_fd(session)
                if sub.poll() is None:
                    sub.terminate()
        except Exception:
            pass
        session.publish(None)
