"""CLI entrypoint for the CodePulse local Web desktop backend daemon."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket

import uvicorn

from .app import ServerState, create_app


def _pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", preferred))
        return int(sock.getsockname()[1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodePulse local backend server (loopback only)")
    parser.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (0 = auto)")
    parser.add_argument("--project", action="append", default=[], help="Extra workspace root directory")
    parser.add_argument("--print-ready-json", action="store_true", help="Print ready URL+token JSON line to stdout")
    args = parser.parse_args(argv)

    port = _pick_port(args.port)
    extra = [Path(p) for p in args.project if p]
    state = ServerState(
        extra_projects=extra,
        allowed_hosts={f"127.0.0.1:{port}", f"localhost:{port}"},
    )
    app = create_app(state)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)

    def _trigger_shutdown() -> None:
        server.should_exit = True

    state.shutdown_callback = _trigger_shutdown
    url = f"http://127.0.0.1:{port}/#token={state.token}"
    if args.print_ready_json:
        print(json.dumps({"url": url, "port": port, "token": state.token}, ensure_ascii=False), flush=True)
    else:
        print(f"[CodePulse Server] Listening on http://127.0.0.1:{port}/", flush=True)
        print(f"[CodePulse Server] Open: {url}", flush=True)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
