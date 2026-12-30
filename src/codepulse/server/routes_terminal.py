"""Interactive PTY terminal and isolated static preview routes for ``codepulse.server``."""
from __future__ import annotations

import asyncio
import subprocess
from typing import Any, AsyncIterator, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from ..child_env import runtime_environment
from ..tool.static_preview import DESKTOP_PREVIEW_TOKEN, previews
from .helpers import AuthRouteFn, GuardFn, _read_json_dict, _safe_error_message, _sse_frame
from .state import ServerState
from .turn_hub import HEARTBEAT_SECONDS


def build_terminal_and_preview_routes(
    state: ServerState,
    guard: GuardFn,
    auth_route: AuthRouteFn,
    *,
    find_chromium: Callable[[], str | None],
    popen_fn: Callable[..., Any],
) -> list[Route]:
    """Return interactive PTY terminal and HTML preview routes."""

    def _check_terminal_project(tid: str, raw_proj: Any) -> Response | None:
        if state.multi_user or raw_proj or len(state.projects()) > 1:
            if not raw_proj:
                return JSONResponse({"error": "必须指定 project"}, status_code=400)
            try:
                project = state.resolve_project(str(raw_proj))
            except PermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
            except (ValueError, FileNotFoundError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            if not state.terminals.belongs_to_project(tid, project):
                return JSONResponse({"error": "终端不属于当前项目或用户"}, status_code=403)
        return None

    async def spawn_terminal_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            cols = int(body.get("cols") or 100) if isinstance(body, dict) else 100
            rows = int(body.get("rows") or 28) if isinstance(body, dict) else 28
        except (ValueError, TypeError):
            return JSONResponse({"error": "cols 和 rows 必须是整数"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project") if isinstance(body, dict) else None)
            loop = asyncio.get_running_loop()
            info = await asyncio.to_thread(state.terminals.spawn, project, cols=cols, rows=rows, loop=loop)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("启动终端失败", exc)}, status_code=500)
        return JSONResponse(info)

    async def stream_terminal_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        if not state.terminals.exists(tid):
            return JSONResponse({"error": "终端不存在"}, status_code=404)
        proj_err = _check_terminal_project(tid, request.query_params.get("project"))
        if proj_err is not None:
            return proj_err

        async def _term_stream() -> AsyncIterator[bytes]:
            sub = state.terminals.subscribe(tid)
            if sub is None:
                return
            term_session, q, replay = sub
            try:
                from .terminal import strip_ansi
                if replay:
                    joined = "".join(replay)
                    yield _sse_frame("output", {"data": joined, "plain": strip_ansi(joined)})
                while True:
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        yield b": ping\n\n"
                        continue
                    if event is None:
                        break
                    yield _sse_frame(event["type"], event)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                state.terminals.unsubscribe(term_session, q)

        return StreamingResponse(
            _term_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    async def terminal_input_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        data = str(body.get("data") or "")
        proj_err = _check_terminal_project(tid, body.get("project") or request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.write, tid, data)
        return JSONResponse({"ok": ok})

    async def terminal_resize_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        try:
            cols = int(body.get("cols") or 100)
            rows = int(body.get("rows") or 28)
        except (ValueError, TypeError):
            return JSONResponse({"error": "cols 和 rows 必须是整数"}, status_code=400)
        proj_err = _check_terminal_project(tid, body.get("project") or request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.resize, tid, cols, rows)
        return JSONResponse({"ok": ok})

    async def close_terminal_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        tid = request.path_params["terminal_id"]
        proj_err = _check_terminal_project(tid, request.query_params.get("project"))
        if proj_err is not None:
            return proj_err
        ok = await asyncio.to_thread(state.terminals.close, tid)
        return JSONResponse({"ok": ok})

    async def start_preview_endpoint(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        try:
            project = state.resolve_project(body.get("project"))
            target = state.resolve_sandbox_path(project, str(body.get("rel") or ""))
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if target.suffix.lower() not in {".html", ".htm"}:
            return JSONResponse({"error": "仅支持预览 .html / .htm 文件"}, status_code=400)
        if not target.is_file():
            return JSONResponse({"error": "HTML 文件不存在"}, status_code=404)
        try:
            info = await asyncio.to_thread(previews.start, target)
        except Exception as exc:
            return JSONResponse({"error": _safe_error_message("启动预览服务失败", exc)}, status_code=500)
        host_hdr = (request.headers.get("host") or "").strip()
        if host_hdr:
            state.register_frame_ancestor(f"http://{host_hdr}")
        sep = "&" if "?" in info["url"] else "?"
        iframe_url = f"{info['url']}{sep}_cp_preview={DESKTOP_PREVIEW_TOKEN}"
        return JSONResponse({
            "url": iframe_url,
            "direct_url": info["url"],
            "path": info["path"],
            "rel": target.relative_to(project).as_posix(),
            "reused": bool(info.get("reused")),
        })

    async def open_external_preview(request: Request) -> Response:
        blocked = guard(request)
        if blocked is not None:
            return blocked
        body, err = await _read_json_dict(request)
        if err is not None or body is None:
            return err or JSONResponse({"error": "无效的 JSON 请求体"}, status_code=400)
        url = str(body.get("url") or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme != "http" or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
            return JSONResponse({"error": "仅允许打开本机预览地址"}, status_code=400)
        if not (parsed.port and previews.has_port(parsed.port)):
            return JSONResponse({"error": "预览服务端口未注册"}, status_code=400)
        exe = find_chromium()
        if not exe:
            return JSONResponse({"error": "未找到 Chrome 或 Edge 可执行文件"}, status_code=404)
        # Always replace any existing/spoofed _cp_preview query param with the live token.
        clean_params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "_cp_preview"]
        clean_params.append(("_cp_preview", DESKTOP_PREVIEW_TOKEN))
        launch_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(clean_params), parsed.fragment))
        try:
            popen_fn(
                [exe, f"--app={launch_url}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=runtime_environment(),
            )
        except OSError as exc:
            return JSONResponse({"error": _safe_error_message("启动独立窗口失败", exc)}, status_code=500)
        return JSONResponse({"ok": True, "url": launch_url})

    return [
        Route("/api/terminal", auth_route(spawn_terminal_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}/stream", auth_route(stream_terminal_endpoint), methods=["GET"]),
        Route("/api/terminal/{terminal_id}/input", auth_route(terminal_input_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}/resize", auth_route(terminal_resize_endpoint), methods=["POST"]),
        Route("/api/terminal/{terminal_id}", auth_route(close_terminal_endpoint), methods=["DELETE"]),
        Route("/api/preview/start", auth_route(start_preview_endpoint), methods=["POST"]),
        Route("/api/preview/open-external", auth_route(open_external_preview), methods=["POST"]),
    ]
