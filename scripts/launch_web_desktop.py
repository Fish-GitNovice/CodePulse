"""Launch the Route 3 CodePulse Web/Chromium desktop shell backed by codepulse.server."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import ProxyHandler, build_opener


def _find_chromium_app_browser() -> str | None:
    candidates: list[str] = []
    if os.name == "nt":
        for env_key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "")
            if not base:
                continue
            candidates.extend([
                str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            ])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def _wait_health(port: int, timeout: float = 10.0) -> bool:
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch CodePulse Next (native Chromium shell)")
    parser.add_argument("--project", action="append", default=[], help="Extra workspace root")
    parser.add_argument("--no-browser", action="store_true", help="Start daemon only and print URL")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    run_dir = Path.home() / ".codepulse" / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    fd, ready_file_str = tempfile.mkstemp(prefix="cp-server-", suffix=".json", dir=str(run_dir))
    os.close(fd)
    ready_file = Path(ready_file_str)
    ready_file.unlink(missing_ok=True)
    cmd = [sys.executable, "-u", "-m", "codepulse.server", "--print-ready-json", "--ready-file", str(ready_file)]
    for p in args.project:
        cmd.extend(["--project", p])

    server_proc = subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        text=True,
    )
    try:
        assert server_proc.stdout is not None
        ready_line = server_proc.stdout.readline().strip()
        if not ready_line:
            print("[CodePulse Next] Backend exited before reporting ready URL.", file=sys.stderr)
            return 1
        # Keep draining server stdout in the background so PIPE buffer never deadlocks.
        def _drain_stdout(stream) -> None:
            try:
                for _ in stream:
                    pass
            except Exception:
                pass

        threading.Thread(target=_drain_stdout, args=(server_proc.stdout,), name="cp-next-stdout", daemon=True).start()
        if not ready_file.is_file():
            print("[CodePulse Next] Backend did not write ready credentials file.", file=sys.stderr)
            return 1
        info = json.loads(ready_file.read_text(encoding="utf-8"))
        ready_file.unlink(missing_ok=True)
        port = int(info["port"])
        base_url = str(info.get("base_url") or f"http://127.0.0.1:{port}/")
        url = str(info["url"])
        if not _wait_health(port):
            print("[CodePulse Next] Backend health check timed out.", file=sys.stderr)
            return 1
        print(f"[CodePulse Next] Ready: {base_url}", flush=True)
        if args.no_browser:
            print(base_url, flush=True)
            return server_proc.wait()
        browser = _find_chromium_app_browser()
        if browser:
            # Dedicated profile dir ensures --app waits cleanly until user closes window.
            profile_dir = Path.home() / ".codepulse" / "next_shell_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            win = subprocess.Popen([
                browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1480,920",
                "--no-first-run",
                "--no-default-browser-check",
            ])
            win.wait()
            return 0
        import webbrowser
        webbrowser.open(url)
        return server_proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        ready_file.unlink(missing_ok=True)
        if server_proc.poll() is None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server_proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
