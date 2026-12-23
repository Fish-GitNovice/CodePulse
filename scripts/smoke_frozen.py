"""Exercise the actual bundled workers in an empty project without the checkout."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler, build_opener


def wait_ready(proc, probe):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Worker exited early with {proc.returncode}")
        try:
            if probe():
                return
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.25)
    raise TimeoutError("Worker failed its readiness check")


def smoke(binary: Path, root: Path):
    env = {k: v for k, v in os.environ.items()
           if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "QT_QPA_PLATFORM"}}
    env.update(CODEPULSE_HOME=str(root), CODEPULSE_AUTOMATION_HOME=str(root / "automation"))
    options = dict(cwd=root, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    exe = [str(binary), "-m"]
    opener = build_opener(ProxyHandler({}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def health():
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=1) as response:
            data = json.load(response)
            return data.get("ok") and data.get("service") == "codepulse-auth-sqlite"

    for _ in range(2):
        with subprocess.Popen([*exe, "codepulse.account.server", "--port", str(port),
                               "--db", str(root / "auth.db")], **options) as service:
            try:
                wait_ready(service, health)
            finally:
                service.terminate()
                service.wait(timeout=15)
    print("Local account service start, health and restart passed", flush=True)

    def worker(*args, payload=None):
        return subprocess.run([*exe, *args], input=payload, capture_output=True, timeout=30, **options)

    document = worker("codepulse.pdf_worker", payload=b"{}")
    document.check_returncode()
    if json.loads(document.stdout).get("status") != "error":
        raise RuntimeError("Missing PDF worker response")
    print("PDF worker dispatch and JSON response passed", flush=True)

    automation = "codepulse.automation"
    with subprocess.Popen([*exe, automation, "serve"], **options) as service:
        try:
            wait_ready(service, lambda: worker(automation, "status").returncode == 0)
            worker(automation, "stop").check_returncode()
            service.wait(timeout=30)
            if service.returncode:
                raise RuntimeError("Scheduler did not exit normally")
        finally:
            if service.poll() is None:
                service.terminate()
                service.wait(timeout=15)
    print("Scheduler service start, status and shutdown passed", flush=True)

    for _ in range(2):
        window = worker("codepulse.desktop.shell.desktop_smoke")
        window.check_returncode()
    print("Isolated desktop window, settings, shutdown and restart passed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="codepulse-frozen-") as directory:
        smoke(args.binary.resolve(strict=True), Path(directory))
