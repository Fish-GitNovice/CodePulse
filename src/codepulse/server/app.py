"""Loopback Starlette HTTP + SSE backend driving CodePulse's headless Core Agent."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import mimetypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .. import sessions as sessions
from ..user_scope import current_user_scope
from .helpers import (
    MAX_DIR_ENTRIES as MAX_DIR_ENTRIES,
    MAX_FILE_READ_BYTES as MAX_FILE_READ_BYTES,
    MAX_FILE_WRITE_BYTES as MAX_FILE_WRITE_BYTES,
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_TURN as MAX_IMAGES_PER_TURN,
    VALID_PERMISSION_DECISIONS as VALID_PERMISSION_DECISIONS,
    VALID_PERMISSION_MODES as VALID_PERMISSION_MODES,
    _auth_ok as _auth_ok,
    _display_config_path as _display_config_path,
    _file_format as _file_format,
    _is_hidden_transcript_message as _is_hidden_transcript_message,
    _is_loopback_host as _is_loopback_host,
    _mask_secret as _mask_secret,
    _mutate_raw_user_config as _mutate_raw_user_config,
    _origin_allowed as _origin_allowed,
    _parse_image_attachments as _parse_image_attachments,
    _provider_summary as _provider_summary,
    _put_bounded_nowait as _put_bounded_nowait,
    _read_ini_project_paths as _read_ini_project_paths,
    _read_json_dict as _read_json_dict,
    _read_raw_user_config as _read_raw_user_config,
    _run_git as _run_git,
    _safe_error_message as _safe_error_message,
    _safe_error_text as _safe_error_text,
    _sanitize_target_display as _sanitize_target_display,
    _save_text_version as _save_text_version,
    _serialize_block as _serialize_block,
    _sse_frame as _sse_frame,
    _valid_session_id as _valid_session_id,
    _write_raw_user_config as _write_raw_user_config,
    discover_projects as discover_projects,
    AuthRouteFn,
    GuardFn,
    make_auth_guards,
    serialize_message as serialize_message,
)
from .routes_sessions import build_session_routes
from .routes_terminal import build_terminal_and_preview_routes
from .routes_workspace import build_workspace_routes
from .state import ServerState as ServerState


def _find_chromium_executable() -> str | None:
    """Locate system Edge or Chrome executable for standalone ``--app`` preview windows."""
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


def _runtime_routes(state: ServerState, _guard: GuardFn, _auth_route: AuthRouteFn) -> list[Route]:
    async def auth_me(request: Request) -> Response:
        scope = current_user_scope()
        if not state.multi_user or scope is None:
            return JSONResponse({"mode": "single_user"})
        return JSONResponse({
            "mode": "multi_user",
            "user_id": scope.user_id,
            "tenant_id": scope.tenant_id,
            "role": scope.role,
            "username": scope.username,
        })

    async def health(request: Request) -> Response:
        blocked = _guard(request, require_auth=False)
        if blocked is not None:
            return blocked
        from .. import __version__
        from ..llm.concurrency import concurrency_stats
        from ..observability import runtime_metrics_snapshot

        llm = concurrency_stats()
        snap = runtime_metrics_snapshot()
        return JSONResponse({
            "status": "ok",
            "version": __version__,
            "backend": "codepulse.server",
            "auth_mode": "multi_user" if state.multi_user else "single_user",
            "uptime_s": snap["uptime_s"],
            "active_runs": sum(1 for rec in list(state._active_turns.values()) if not getattr(rec, "done", False)),
            "max_active_turns": state.max_active_turns,
            "rejected_turns_total": state.rejected_turns_total,
            "open_handles": snap.get("open_handles"),
            "private_bytes": snap.get("private_bytes"),
            "llm_in_flight": llm["total_in_flight"],
            "llm_queued": llm["total_queued"],
        })

    async def metrics_endpoint(request: Request) -> Response:
        blocked = _guard(request, require_auth=True)
        if blocked is not None:
            return blocked
        if state.multi_user:
            scope = current_user_scope()
            if scope is None or not scope.is_admin:
                return JSONResponse({"error": "需要管理员权限"}, status_code=403)
        from ..observability import format_prometheus_metrics, measure_event_loop_lag_ms, runtime_metrics_snapshot

        active_runs = sum(1 for rec in list(state._active_turns.values()) if not getattr(rec, "done", False))
        lag_ms = await measure_event_loop_lag_ms()
        snap = runtime_metrics_snapshot(extra={
            "active_runs": active_runs,
            "active_sessions": len(state._active_turns),
            "max_active_turns": state.max_active_turns,
            "rejected_turns_total": state.rejected_turns_total,
            "runtime_pool_size": state.runtime_pool.size(),
            "tasks": state.runtime_pool.task_metrics_snapshot(),
            "pending_permissions": len(state._pending_permissions),
            "event_loop_lag_ms": lag_ms,
        })
        if (request.query_params.get("format") or "").strip().lower() == "prometheus":
            return Response(format_prometheus_metrics(snap), media_type="text/plain; version=0.0.4; charset=utf-8")
        return JSONResponse(snap)

    return [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/auth/me", _auth_route(auth_me), methods=["GET"]),
        Route("/api/metrics", _auth_route(metrics_endpoint), methods=["GET"]),
    ]


def _discovery_routes(state: ServerState, _guard: GuardFn, _auth_route: AuthRouteFn) -> list[Route]:
    async def bootstrap(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        projects = state.projects()
        active = projects[0] if projects else None
        allowed_modes = (
            VALID_PERMISSION_MODES
            if state.can_bypass_permissions()
            else (VALID_PERMISSION_MODES - {"bypassPermissions"})
        )
        scope = current_user_scope()
        scoped_cfg = state.config_file_for(scope) if (state.multi_user and scope is not None and not scope.is_admin) else None
        return JSONResponse({
            "projects": [{"path": str(p), "name": p.name or str(p)} for p in projects],
            "active_project": str(active) if active is not None else "",
            "providers": _provider_summary(active, user_config_file=scoped_cfg) if active is not None else [],
            "permission_modes": sorted(allowed_modes),
            "has_chromium_app": _find_chromium_executable() is not None,
        })

    async def list_projects(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        projects = state.projects()
        return JSONResponse({
            "projects": [{"path": str(p), "name": p.name or str(p)} for p in projects],
        })

    async def list_providers(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        try:
            project = state.resolve_project(request.query_params.get("project"))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        scope = current_user_scope()
        scoped_cfg = state.config_file_for(scope) if (state.multi_user and scope is not None and not scope.is_admin) else None
        return JSONResponse({"providers": _provider_summary(project, user_config_file=scoped_cfg)})

    return [
        Route("/api/bootstrap", _auth_route(bootstrap), methods=["GET"]),
        Route("/api/projects", _auth_route(list_projects), methods=["GET"]),
        Route("/api/providers", _auth_route(list_providers), methods=["GET"]),
    ]


def _frontend_routes(state: ServerState, _guard: GuardFn) -> list[Route]:
    async def serve_spa(request: Request) -> Response:
        blocked = _guard(request, require_auth=False)
        if blocked is not None:
            return blocked
        rel = request.path_params.get("asset_path", "").lstrip("/")
        if rel == "favicon.ico":
            return Response(status_code=204)
        if state.web_dir is None:
            if rel:
                return JSONResponse({"error": "not_found"}, status_code=404)
            return JSONResponse(
                {"ok": True, "service": "CodePulse API"},
                headers={
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "X-Frame-Options": "DENY",
                    "Cache-Control": "no-store",
                },
            )
        if rel:
            candidate = (state.web_dir / rel).resolve()
            if not candidate.is_relative_to(state.web_dir) or not candidate.is_file():
                return JSONResponse({"error": "not_found"}, status_code=404)
            media, _ = mimetypes.guess_type(str(candidate))
            return FileResponse(
                candidate,
                media_type=media or "application/octet-stream",
                headers={
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store",
                },
            )
        index_path = state.web_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse({"error": "index.html missing"}, status_code=404)
        return FileResponse(
            index_path,
            media_type="text/html; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; "
                    "script-src 'self'; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob:; "
                    "font-src 'self' data:; "
                    "connect-src 'self'; "
                    "frame-src http://127.0.0.1:* http://localhost:*; "
                    "object-src 'none'; "
                    "base-uri 'none'; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    return [
        Route("/", serve_spa, methods=["GET"]),
        Route("/{asset_path:path}", serve_spa, methods=["GET"]),
    ]


def create_app(state: ServerState) -> Starlette:
    """Construct the Starlette ASGI app serving REST, SSE, PTY terminal, and the desktop Web SPA."""
    _guard, _auth_route = make_auth_guards(state)

    async def shutdown_endpoint(request: Request) -> Response:
        blocked = _guard(request)
        if blocked is not None:
            return blocked
        if state.multi_user:
            scope = current_user_scope()
            if scope is None or not scope.is_admin:
                return JSONResponse({"error": "需要管理员权限"}, status_code=403)

        def _schedule_shutdown() -> None:
            if state._shutdown_task is None or state._shutdown_task.done():
                state._shutdown_task = asyncio.create_task(state.shutdown())

        asyncio.get_running_loop().call_later(0.05, _schedule_shutdown)
        return JSONResponse({"ok": True})

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        if state.idle_sweep_interval_seconds > 0 and (state._sweep_task is None or state._sweep_task.done()):
            state._sweep_task = asyncio.create_task(state._idle_sweep_loop())
        try:
            yield
        finally:
            sweep_task = state._sweep_task
            state._sweep_task = None
            if sweep_task is not None and not sweep_task.done():
                sweep_task.cancel()
                await asyncio.gather(sweep_task, return_exceptions=True)
            await state.shutdown()

    routes = [
        *_runtime_routes(state, _guard, _auth_route),
        *_discovery_routes(state, _guard, _auth_route),
        *build_session_routes(state, _guard, _auth_route),
        *build_workspace_routes(state, _guard, _auth_route),
        *build_terminal_and_preview_routes(
            state,
            _guard,
            _auth_route,
            find_chromium=lambda: _find_chromium_executable(),
            popen_fn=lambda *args, **kwargs: subprocess.Popen(*args, **kwargs),
        ),
        Route("/api/shutdown", _auth_route(shutdown_endpoint), methods=["POST"]),
        *_frontend_routes(state, _guard),
    ]

    return Starlette(debug=False, routes=routes, lifespan=lifespan)
