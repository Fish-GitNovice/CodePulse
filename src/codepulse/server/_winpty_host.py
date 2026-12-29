"""Isolated Windows ConPTY host subprocess so pywinpty handles/threads reclaim on exit.

Protocol:
- Parent writes one newline-terminated JSON object on stdin:
  {"argv": [...], "cwd": "...", "env": {...}, "cols": 100, "rows": 28, "backend": null}
- Host writes one newline-terminated JSON response on stdout:
  {"ok": true, "pid": <shell_pid>}  or  {"ok": false, "error": "..."}
- After handshake:
  - stdout carries raw UTF-8 PTY output bytes until EOF.
  - stdin carries binary frames: 1-byte opcode + 4-byte big-endian uint32 length + payload:
      b'I': raw UTF-8 input bytes to write to PTY
      b'R': JSON {"rows": int, "cols": int}
      b'Q': terminate child tree and exit immediately
  - Closing stdin (EOF) triggers the same cleanup as b'Q'.
"""
from __future__ import annotations

import json
import os
from shutil import which
import struct
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO

_FRAME_HEADER = struct.Struct(">BI")


def _kill_tree(pid: int) -> None:
    if not isinstance(pid, int) or pid <= 0:
        return
    # This helper runs as a standalone script, outside the package.
    # Use the system executable directly and pass only its required root.
    root = os.environ.get("SystemRoot", r"C:\Windows")
    if not os.path.isabs(root):
        return
    try:
        subprocess.run(
            [os.path.join(root, "System32", "taskkill.exe"), "/PID", str(pid), "/T", "/F"],
            env={"SystemRoot": root},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _read_exact(stream: BinaryIO, count: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            return None
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _reply(payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def main() -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    try:
        line = stdin.readline()
        if not line:
            return 1
        spec = json.loads(line.decode("utf-8"))
        argv = list(spec.get("argv") or [])
        if not argv:
            raise ValueError("empty argv")
        cwd = str(spec.get("cwd") or os.getcwd())
        env_map = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
        cols = max(20, min(300, int(spec.get("cols") or 100)))
        rows = max(5, min(120, int(spec.get("rows") or 28)))
        backend = spec.get("backend")

        from winpty import PTY

        exe = which(str(argv[0]), path=env_map.get("PATH", os.defpath))
        if exe is None:
            raise FileNotFoundError(f"executable not found: {argv[0]}")
        env_block = "\0".join(f"{k}={v}" for k, v in env_map.items()) + "\0"
        cmdline = " " + subprocess.list2cmdline([exe, *argv[1:]][1:]) if len(argv) > 1 else ""

        pty = PTY(cols, rows, backend=int(backend) if backend is not None else None)
        if cmdline:
            pty.spawn(exe, cwd=cwd, env=env_block, cmdline=cmdline)
        else:
            pty.spawn(exe, cwd=cwd, env=env_block)
    except Exception as exc:
        try:
            _reply({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        except OSError:
            pass
        return 1

    shell_pid = int(getattr(pty, "pid", 0) or 0)
    try:
        _reply({"ok": True, "pid": shell_pid})
    except OSError:
        _kill_tree(shell_pid)
        return 1

    stop = threading.Event()

    def _control_loop() -> None:
        try:
            while not stop.is_set():
                header = _read_exact(stdin, _FRAME_HEADER.size)
                if header is None:
                    break
                opcode, length = _FRAME_HEADER.unpack(header)
                if length > 16 * 1024 * 1024:
                    break
                payload = _read_exact(stdin, length) if length else b""
                if payload is None:
                    break
                if opcode == ord("I"):
                    if pty.isalive():
                        pty.write(payload.decode("utf-8", errors="replace"))
                elif opcode == ord("R"):
                    dims = json.loads(payload.decode("utf-8"))
                    pty.set_size(
                        max(20, min(300, int(dims["cols"]))),
                        max(5, min(120, int(dims["rows"]))),
                    )
                elif opcode == ord("Q"):
                    break
        except Exception:
            pass
        finally:
            stop.set()
            try:
                pty.cancel_io()
            except Exception:
                pass
            if pty.isalive():
                _kill_tree(shell_pid)

    ctrl_thread = threading.Thread(target=_control_loop, daemon=True, name="winpty-ctrl")
    ctrl_thread.start()

    try:
        while not stop.is_set():
            try:
                data = pty.read(blocking=True)
            except Exception:
                break
            if data:
                try:
                    stdout.write(str(data).encode("utf-8", errors="replace"))
                    stdout.flush()
                except OSError:
                    break
            elif pty.iseof() or not pty.isalive():
                break
            else:
                time.sleep(0.005)
    finally:
        stop.set()
        try:
            pty.cancel_io()
        except Exception:
            pass
        if pty.isalive():
            _kill_tree(shell_pid)
        try:
            stdout.close()
        except OSError:
            pass
    # Exiting lets Windows reclaim 100% of pywinpty's native ConPTY handles immediately.
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
