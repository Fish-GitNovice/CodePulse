"""CLI entrypoint for the CodePulse local Web desktop backend daemon."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket

import uvicorn

from ..mutations import atomic_write
from .app import ServerState, create_app


def _pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", preferred))
        return int(sock.getsockname()[1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodePulse local backend server (loopback only)")
    parser.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (0 = auto)")
    parser.add_argument("--project", action="append", default=[], help="Extra workspace root directory")
    parser.add_argument("--ready-file", default="", help="Write ready URL+token JSON to an owner-only file")
    parser.add_argument(
        "--print-ready-json",
        action="store_true",
        help="Print ready base URL JSON (without token) to stdout",
    )
    parser.add_argument(
        "--allow-bypass-permissions",
        action="store_true",
        help="Allow clients (admin-only in multi-user mode) to request bypassPermissions mode",
    )
    parser.add_argument("--auth-db", default="", help="Enable multi-user mode backed by auth SQLite DB")
    parser.add_argument("--auth-server", default="", help="Enable multi-user mode verified against account server URL")
    parser.add_argument("--workspaces-root", default="", help="Root directory for isolated per-user workspaces")
    args = parser.parse_args(argv)

    port = _pick_port(args.port)
    extra = [Path(p) for p in args.project if p]
    auth_db = None
    if args.auth_db:
        from ..account.server import AuthDatabase

        auth_db = AuthDatabase(args.auth_db)
    state = ServerState(
        extra_projects=extra,
        allowed_hosts={f"127.0.0.1:{port}", f"localhost:{port}"},
        allow_bypass_permissions=args.allow_bypass_permissions,
        auth_db=auth_db,
        auth_server_url=args.auth_server or None,
        workspaces_root=Path(args.workspaces_root) if args.workspaces_root else None,
    )
    app = create_app(state)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)

    def _trigger_shutdown() -> None:
        server.should_exit = True

    state.shutdown_callback = _trigger_shutdown
    base_url = f"http://127.0.0.1:{port}/"
    auth_url = f"{base_url}#token={state.token}"
    if args.ready_file:
        atomic_write(
            Path(args.ready_file),
            json.dumps({"url": auth_url, "base_url": base_url, "port": port, "token": state.token}, ensure_ascii=False),
            mode=0o600,
        )
    if args.print_ready_json:
        print(json.dumps({"url": base_url, "port": port}, ensure_ascii=False), flush=True)
    else:
        print(f"[CodePulse Server] Listening on {base_url}", flush=True)
        if args.ready_file:
            print(f"[CodePulse Server] Ready credentials written to {args.ready_file}", flush=True)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
